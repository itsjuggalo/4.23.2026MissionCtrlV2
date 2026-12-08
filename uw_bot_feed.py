#!/usr/bin/env python3
"""
uw_bot_feed.py — scheduled Unusual Whales bot option-flow cards (Mike, 2026-12-05).

Sends the UW bot's `/flow_ticker <TICKER> <premium> ALL` slash command once per premium
choice the bot offers, for SOXL (and, when enabled, each stock SOXL holds), into
#uw-bot-option-feed. The UW bot answers each command with an image card in that channel.

Why Mike's USER session: a Discord bot cannot invoke another bot's slash commands, so the
command is sent the way the Discord client sends it (one REST interaction per card).
Pacing and stop rules are Mike's: `spacing_s` apart (75 s), and the run STOPS at the first
HTTP error, rate-limit or captcha. Display-only: nothing here feeds a signal, level or score.

  uw_bot_feed.py --dry-run            # print the plan, send nothing
  uw_bot_feed.py                      # SOXL: every UW premium choice, then the house /flow SOXL (5 commands)
  uw_bot_feed.py --set earnings       # SOXL holdings with earnings inside the window: one UW card + house /flow each
  uw_bot_feed.py --holdings           # this run also covers every stock SOXL holds
  uw_bot_feed.py --tickers SOXL,NVDA  # one-off list
  uw_bot_feed.py --refresh-holdings   # re-pull SOXL holdings from Direxion, then exit
  uw_bot_feed.py --only extra         # the UW chart commands in config "extras" (19:52 ET run), nothing else

UW charts (Mike 2026-12-07 22:5x ET, "add top 4"): /netflow, /options_activity, /flow_expiry and /cumulative_volume
for each configured ticker (not holdings), in their own run before the 20:00 one so the 20:10 ET review has them.
Option values are given by the choice NAME the Discord client shows and resolved live to the bot's value; a chart
command the bot no longer offers is skipped with a loud line, the others still go.

House /flow (Mike 2026-12-06): after a ticker's UW cards the run also sends Synth Control's `/flow ticker:<T>`
(FlowGreeks + Firebase relay prints from flow.db), so each SOXL run is 5 slash commands. `--set earnings` covers
only the SOXL holdings whose next earnings report is inside the window MissionCtrl computes
(`python -m pipeline.intel.earn_window --json`, one home for that rule); if that lookup fails nothing is sent.

Config: uw_bot_feed_config.json (next to this file). Premium choices are read LIVE from the
bot's command definition on every run, never hard-coded.
Log:    ~/.openclaw/workspace/state/uw_bot_feed_log.jsonl (one row per command, times in ET).
Exit:   0 ok / skipped (non-trading day) · 1 stopped on an error · 75 another run holds the lock.
"""
import argparse
import csv
import fcntl
import io
import json
import os
import secrets
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

ET = ZoneInfo("America/New_York")
HERE = Path(__file__).resolve().parent
CONFIG = HERE / "uw_bot_feed_config.json"
STATE = Path.home() / ".openclaw" / "workspace" / "state"
LOG = STATE / "uw_bot_feed_log.jsonl"
HOLDINGS = STATE / "uw_bot_feed_holdings.json"
LOCK = STATE / "uw_bot_feed.lock"
API = "https://discord.com/api/v9"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
DISCORD_EPOCH_MS = 1420070400000


class Stop(Exception):
    """The run must stop now (Mike's rule: first error / rate-limit / captcha)."""


def now_et() -> datetime:
    return datetime.now(ET)


def stamp() -> str:
    return now_et().strftime("%Y-%m-%d %H:%M:%S ET")


def say(msg: str, err: bool = False) -> None:
    print(f"[{stamp()}] {msg}", file=sys.stderr if err else sys.stdout, flush=True)


def load_config() -> dict:
    return json.loads(CONFIG.read_text())


def _token() -> str:
    sys.path.insert(0, str(Path.home() / ".openclaw"))
    from vault import get_secret  # noqa: E402
    tok = get_secret("discord_user.token")
    if not tok:
        raise Stop("no discord_user.token in the vault (run: discord_user.py set-token)")
    return tok.strip()


def _call(method: str, path: str, tok: str, **kw) -> requests.Response:
    """One REST call. Any non-2xx stops the run; nothing is retried."""
    r = requests.request(method, API + path, timeout=30, headers={
        "Authorization": tok, "User-Agent": UA, "Content-Type": "application/json"}, **kw)
    if r.status_code == 429:
        raise Stop(f"rate-limited by Discord on {method} {path.split('?')[0]} (HTTP 429)")
    if r.status_code == 401:
        raise Stop("HTTP 401: the Discord user token is dead (run: discord_user.py set-token)")
    if not r.ok:
        body = r.text[:200].replace("\n", " ")
        flag = " (captcha)" if "captcha" in body.lower() else ""
        raise Stop(f"HTTP {r.status_code}{flag} on {method} {path.split('?')[0]}: {body}")
    return r


# ── SOXL holdings (Direxion daily holdings file) ──────────────────────────────
def parse_holdings_csv(text: str) -> dict:
    """Direxion holdings CSV → {'as_of': 'YYYY-MM-DD', 'tickers': [...by weight, heaviest first]}."""
    start = text.index('"TradeDate"')
    rows = [r for r in csv.DictReader(io.StringIO(text[start:])) if (r.get("StockTicker") or "").strip()]
    if not rows:
        raise ValueError("no stock rows in the holdings file")
    rows.sort(key=lambda r: -float(r.get("HoldingsPercent") or 0))
    as_of = datetime.strptime(rows[0]["TradeDate"].split()[0], "%m/%d/%Y").strftime("%Y-%m-%d")
    return {"as_of": as_of, "tickers": [r["StockTicker"].strip().upper() for r in rows]}


def refresh_holdings(cfg: dict) -> dict:
    r = requests.get(cfg["holdings_url"], headers={"User-Agent": UA}, timeout=30)
    r.raise_for_status()
    data = parse_holdings_csv(r.text)
    data.update(source=cfg["holdings_url"], fetched_at=stamp())
    STATE.mkdir(parents=True, exist_ok=True)
    HOLDINGS.write_text(json.dumps(data, indent=1))
    return data


def holdings(cfg: dict) -> dict:
    """Cached holdings, re-pulled when older than holdings_max_age_days. A failed re-pull keeps the
    last list and says so loudly; with no list at all the run stops (never a guessed list)."""
    cached = json.loads(HOLDINGS.read_text()) if HOLDINGS.exists() else None
    age_days = (time.time() - HOLDINGS.stat().st_mtime) / 86400 if cached else None
    if cached and age_days <= cfg["holdings_max_age_days"]:
        return cached
    try:
        return refresh_holdings(cfg)
    except Exception as e:  # noqa: BLE001
        if not cached:
            raise Stop(f"SOXL holdings unavailable ({cfg['holdings_url']}): {e}")
        say(f"WARNING: holdings refresh failed ({e}); using the STALE list as of {cached['as_of']} "
            f"({age_days:.0f} days old)", err=True)
        return cached


def ticker_list(cfg: dict, override: str | None, with_holdings: bool = False) -> tuple[list[str], str]:
    if override:
        return [t.strip().upper() for t in override.split(",") if t.strip()], "command line"
    out = [t.upper() for t in cfg["tickers"]]
    note = "config tickers"
    if cfg.get("include_holdings") or with_holdings:
        h = holdings(cfg)
        out += [t for t in h["tickers"] if t not in out]
        note = f"config tickers + {len(h['tickers'])} SOXL holdings (Direxion, as of {h['as_of']})"
    return out, note


# ── the UW command ────────────────────────────────────────────────────────────
def command_index(cfg: dict, tok: str) -> list[dict]:
    return _call("GET", f"/guilds/{cfg['guild_id']}/application-command-index", tok).json().get("application_commands", [])


def find_command(cfg: dict, tok: str, index: list[dict] | None = None, app_id: str | None = None,
                 name: str | None = None) -> dict:
    app_id, name = app_id or cfg["uw_app_id"], name or cfg["command"]
    for c in index if index is not None else command_index(cfg, tok):
        if c.get("application_id") == app_id and c.get("name") == name:
            return c
    who = "the UW bot" if app_id == cfg["uw_app_id"] else "the house bot (Synth Control)"
    raise Stop(f"{who} no longer offers /{name} in this server")


def option(cmd: dict, name: str) -> dict:
    for o in cmd.get("options") or []:
        if o["name"] == name:
            return o
    raise Stop(f"/{cmd['name']} has no '{name}' option any more; the UW bot changed the command")


def premium_choices(cmd: dict) -> list[str]:
    vals = [c["value"] for c in option(cmd, "premium").get("choices") or []]
    if not vals:
        raise Stop(f"/{cmd['name']} offers no premium choices; the UW bot changed the command")
    return vals


def build_payload(cfg: dict, cmd: dict, ticker: str, premium: str, session_id: str, nonce: str) -> dict:
    side = cfg["side_filter"]
    if side not in [c["value"] for c in option(cmd, "side_filter").get("choices") or []]:
        raise Stop(f"side filter '{side}' is not a choice of /{cmd['name']} any more")
    opts = [{"type": 3, "name": "ticker", "value": ticker},
            {"type": 3, "name": "premium", "value": premium},
            {"type": 3, "name": "side_filter", "value": side}]
    if cfg.get("limit"):
        if cfg["limit"] not in [c["value"] for c in option(cmd, "limit").get("choices") or []]:
            raise Stop(f"limit {cfg['limit']} is not a choice of /{cmd['name']}")
        opts.append({"type": 4, "name": "limit", "value": cfg["limit"]})
    return {"type": 2, "application_id": cfg["uw_app_id"], "guild_id": cfg["guild_id"],
            "channel_id": cfg["channel_id"], "session_id": session_id, "nonce": nonce,
            "analytics_location": "slash_ui",
            "data": {"version": cmd["version"], "id": cmd["id"], "name": cmd["name"], "type": 1,
                     "options": opts, "application_command": cmd, "attachments": []}}


def build_house_payload(cfg: dict, cmd: dict, ticker: str, session_id: str, nonce: str) -> dict:
    """Synth Control's /flow ticker:<T>: every other option is left at the command's own default."""
    opt = option(cmd, cfg["house"]["ticker_option"])
    return {"type": 2, "application_id": cfg["house"]["app_id"], "guild_id": cfg["guild_id"],
            "channel_id": cfg["channel_id"], "session_id": session_id, "nonce": nonce,
            "analytics_location": "slash_ui",
            "data": {"version": cmd["version"], "id": cmd["id"], "name": cmd["name"], "type": 1,
                     # a server-registered (guild) command must name its guild, or Discord answers
                     # 400 "Unknown Integration" (seen live 2026-12-06)
                     **({"guild_id": cmd["guild_id"]} if cmd.get("guild_id") else {}),
                     "options": [{"type": opt["type"], "name": opt["name"], "value": ticker}],
                     "application_command": cmd, "attachments": []}}


def earnings_names(cfg: dict, run=None) -> tuple[list[dict], str]:
    """SOXL holdings inside the earnings window, from MissionCtrl (one home for the rule). Fails closed."""
    import subprocess
    holdings(cfg)                                     # refreshes the Direxion list when it is older than the max age
    e = cfg["earnings"]
    try:
        r = (run or subprocess.run)(e["window_cmd"], cwd=e["window_cwd"], capture_output=True, text=True,
                                    timeout=e["window_timeout_s"])
    except Exception as ex:  # noqa: BLE001
        raise Stop(f"earnings window lookup did not run ({type(ex).__name__}: {str(ex)[:120]})")
    if r.returncode != 0:
        raise Stop(f"earnings window lookup failed (exit {r.returncode}): {(r.stderr or r.stdout).strip()[-200:]}")
    try:
        doc = json.loads(r.stdout[r.stdout.index("{"):])
        names = [{"ticker": n["ticker"].upper(), "date": n["date"], "days_away": n.get("days_away")}
                 for n in doc["names"]]
    except Exception as ex:  # noqa: BLE001
        raise Stop(f"earnings window lookup returned no usable JSON ({type(ex).__name__})")
    names = names[: e["max_names"]]
    note = (f"{len(names)} SOXL holding(s) reporting within {doc.get('window_days', '?')} days: "
            + (", ".join(f"{n['ticker']} {n['date']}" for n in names) or "none")
            + (f"; {len(doc.get('skipped') or [])} more left out by the cap" if doc.get("skipped") else ""))
    return names, note


def build_jobs(cfg: dict, tickers: list[str], premiums: list[str], house: bool, extras: bool = False) -> list[dict]:
    """Per ticker: one UW card per premium choice, then the house /flow, then (extras) the UW chart commands for the
    configured tickers only. Order matters: SOXL's cards go first."""
    jobs = []
    for t in tickers:
        jobs += [{"ticker": t, "kind": "uw", "premium": p} for p in premiums]
        if house:
            jobs.append({"ticker": t, "kind": "house", "premium": "-"})
        if extras and t in cfg.get("tickers", []):
            jobs += [{"ticker": t, "kind": "extra", "premium": "-", "name": e["name"], "options": e.get("options") or {}}
                     for e in (cfg.get("extras") or {}).get("commands") or []]
    return jobs


def build_extra_payload(cfg: dict, cmd: dict, ticker: str, chosen: dict, session_id: str, nonce: str) -> dict:
    """A UW chart command: ticker + each configured option, a choice given by the name the client shows."""
    opts = [{"type": option(cmd, "ticker")["type"], "name": "ticker", "value": ticker}]
    for name, want in chosen.items():
        o = option(cmd, name)
        if o.get("choices"):
            hit = [c["value"] for c in o["choices"] if c["name"] == want or c["value"] == want]
            if not hit:
                raise Stop(f"'{want}' is not a choice of /{cmd['name']} {name} any more")
            want = hit[0]
        opts.append({"type": o["type"], "name": name, "value": want})
    return {"type": 2, "application_id": cfg["uw_app_id"], "guild_id": cfg["guild_id"],
            "channel_id": cfg["channel_id"], "session_id": session_id, "nonce": nonce,
            "analytics_location": "slash_ui",
            "data": {"version": cmd["version"], "id": cmd["id"], "name": cmd["name"], "type": 1,
                     **({"guild_id": cmd["guild_id"]} if cmd.get("guild_id") else {}),
                     "options": opts, "application_command": cmd, "attachments": []}}


def snowflake_now() -> int:
    return (int(time.time() * 1000) - DISCORD_EPOCH_MS) << 22


def match_reply(cfg: dict, m: dict, after_id: int, ticker: str, me_id: str, kind: str = "uw",
                name: str | None = None) -> dict | None:
    """The bot's finished answer to OUR command, or None (someone else's, another ticker's, or still thinking)."""
    app_id = cfg["house"]["app_id"] if kind == "house" else cfg["uw_app_id"]
    name = name or (cfg["house"]["command"] if kind == "house" else cfg["command"])
    if int(m["id"]) <= after_id or m.get("author", {}).get("id") != app_id:
        return None
    inter = m.get("interaction") or m.get("interaction_metadata") or {}
    if (inter.get("name") or "").split(" ")[0] != name or (inter.get("user") or {}).get("id") != me_id:
        return None
    emb = (m.get("embeds") or [{}])[0]
    att = m.get("attachments") or []
    title = emb.get("title") or (m.get("content") or "")[:120] or (att[0].get("filename", "") if att else "")
    if not title:                                      # still "thinking…"
        return None
    if kind != "house" and emb and not title.upper().startswith(ticker.upper()):
        return None                                    # a card for another ticker
    return {"message_id": m["id"], "title": title.replace("\n", " ")[:120],
            "has_image": bool(emb.get("image") or att)}


def wait_for_card(cfg: dict, tok: str, after_id: int, ticker: str, me_id: str, kind: str = "uw",
                  name: str | None = None) -> dict | None:
    """Poll the channel for the bot's answer to OUR command. None = no reply within reply_timeout_s."""
    deadline = time.time() + cfg["reply_timeout_s"]
    while time.time() < deadline:
        time.sleep(4)
        for m in _call("GET", f"/channels/{cfg['channel_id']}/messages?limit=10", tok).json():
            hit = match_reply(cfg, m, after_id, ticker, me_id, kind, name)
            if hit:
                return hit
    return None


def log_row(row: dict) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def is_trading_day() -> bool:
    try:
        sys.path.insert(0, "/AIWorkWSL/web/missionctrl/pipeline")
        from market_clock import clock
        return bool(clock.is_trading_day(now_et().date()))
    except Exception as e:  # noqa: BLE001
        say(f"WARNING: market calendar unavailable ({e}); falling back to Mon-Fri", err=True)
        return now_et().weekday() < 5


def plan_text(cfg: dict, jobs: list[dict], premiums: list[str], note: str) -> str:
    n = len(jobs)
    tickers = list(dict.fromkeys(j["ticker"] for j in jobs))
    house = sum(j["kind"] == "house" for j in jobs)
    extra = [j["name"] for j in jobs if j["kind"] == "extra"]
    mins = (n - 1) * cfg["spacing_s"] / 60 if n else 0
    return (f"PLAN: {n} command(s) for {len(tickers)} ticker(s) ({n - house - len(extra)} UW card(s) + {house} house /flow"
            + (f" + {len(extra)} UW chart(s): /" + ", /".join(dict.fromkeys(extra)) if extra else "") + "), "
            f"{cfg['spacing_s']} s apart, about {mins:.0f} min in total\n"
            + (f"  UW      : /{cfg['command']} <ticker> <premium> {cfg['side_filter']}"
               f"{' limit ' + str(cfg['limit']) if cfg.get('limit') else ''}  premiums: {', '.join(premiums)}\n"
               if n - house - len(extra) else "")
            + (f"  house   : /{cfg['house']['command']} {cfg['house']['ticker_option']}:<ticker> (Synth Control, flow.db)\n"
               if house else "")
            + f"  tickers : {', '.join(tickers) or 'none'}  ({note})\n"
            f"  channel : {cfg['channel_id']}")


def run(args) -> int:
    cfg = load_config()
    if args.refresh_holdings:
        h = refresh_holdings(cfg)
        say(f"holdings refreshed: {len(h['tickers'])} stocks as of {h['as_of']}: {', '.join(h['tickers'])}")
        return 0
    if not args.dry_run and not args.any_day and not is_trading_day():
        say("not a trading day: skipped, nothing sent")
        return 0
    tok = _token()
    index = command_index(cfg, tok)
    cmd = find_command(cfg, tok, index)
    house_on = bool(cfg.get("house", {}).get("enabled")) and args.only in (None, "house")
    extra_cmds = {}
    if args.only == "extra":
        for e in (cfg.get("extras") or {}).get("commands") or []:
            try:
                extra_cmds[e["name"]] = find_command(cfg, tok, index, cfg["uw_app_id"], e["name"])
            except Stop as ex:            # one chart the bot dropped does not stop the others
                say(f"SKIPPED /{e['name']}: {ex}", err=True)
    house_cmd = find_command(cfg, tok, index, cfg["house"]["app_id"], cfg["house"]["command"]) if house_on else None
    premiums = premium_choices(cmd)
    if args.set == "earnings" and not args.tickers:
        names, note = earnings_names(cfg)
        tickers = [n["ticker"] for n in names]
        wanted = cfg["earnings"]["premiums"]
        gone = [p for p in wanted if p not in premiums]
        if gone:
            raise Stop(f"premium choice(s) {', '.join(gone)} are not offered by /{cmd['name']} any more")
        premiums = wanted
    else:
        tickers, note = ticker_list(cfg, args.tickers, args.holdings)
    jobs = [j for j in build_jobs(cfg, tickers, premiums, house_on, args.only == "extra")
            if args.only in (None, j["kind"]) and (j["kind"] != "extra" or j["name"] in extra_cmds)]
    jobs = jobs[: args.max or None]
    say(plan_text(cfg, jobs, premiums, note))
    if not jobs:
        say("nothing to send: no ticker is inside the window today")
        return 0

    def payload(job: dict, session: str, nonce: str) -> dict:
        if job["kind"] == "house":
            return build_house_payload(cfg, house_cmd, job["ticker"], session, nonce)
        if job["kind"] == "extra":
            return build_extra_payload(cfg, extra_cmds[job["name"]], job["ticker"], job["options"], session, nonce)
        return build_payload(cfg, cmd, job["ticker"], job["premium"], session, nonce)

    if args.dry_run:
        say("DRY RUN: nothing sent. First and last payload options: "
            + json.dumps(payload(jobs[0], "dry", "0")["data"]["options"]) + " ... "
            + json.dumps(payload(jobs[-1], "dry", "0")["data"]["options"]))
        return 0

    STATE.mkdir(parents=True, exist_ok=True)
    lock = LOCK.open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        say("another uw_bot_feed run holds the lock: skipped, nothing sent", err=True)
        return 75

    me_id = _call("GET", "/users/@me", tok).json()["id"]
    session_id = secrets.token_hex(16)
    run_id = now_et().strftime("%Y%m%d-%H%M")
    sent = missed = streak = 0
    for i, job in enumerate(jobs):
        ticker, premium, kind = job["ticker"], job["premium"], job["kind"]
        t0 = time.time()
        row = {"run": run_id, "set": args.set, "n": i + 1, "of": len(jobs), "ticker": ticker, "premium": premium,
               "command": (cfg["command"] if kind == "uw" else "uw:" + job["name"] if kind == "extra"
                           else "house:" + cfg["house"]["command"]),
               "side_filter": cfg["side_filter"] if kind == "uw" else None, "sent_at": stamp()}
        try:
            after = snowflake_now()
            _call("POST", "/interactions", tok, data=json.dumps(payload(job, session_id, str(after))))
            card = wait_for_card(cfg, tok, after, ticker, me_id, kind, job.get("name"))
        except Stop as e:
            row.update(status="STOPPED", error=str(e))
            log_row(row)
            say(f"STOPPED at {i + 1}/{len(jobs)} ({ticker} {premium}): {e}. "
                f"{sent} card(s) arrived before the stop; {len(jobs) - i - 1} command(s) not sent.", err=True)
            return 1
        if card:
            sent, streak = sent + 1, 0
            row.update(status="ok", **card)
            say(f"{i + 1}/{len(jobs)} ok   {ticker:5} {('/' + job['name']) if kind == 'extra' else premium:7} -> {card['title']}")
        else:
            missed, streak = missed + 1, streak + 1
            row.update(status="no_reply")
            say(f"{i + 1}/{len(jobs)} NO CARD within {cfg['reply_timeout_s']} s: {ticker} "
                f"{('/' + job['name']) if kind == 'extra' else premium}", err=True)
        log_row(row)
        if streak >= cfg["max_consecutive_no_reply"]:
            say(f"STOPPED: {streak} commands in a row got no reply. "
                f"{len(jobs) - i - 1} command(s) not sent.", err=True)
            return 1
        if i + 1 < len(jobs):
            time.sleep(max(0.0, cfg["spacing_s"] - (time.time() - t0)))
    say(f"DONE: {sent} card(s) arrived, {missed} without a card, of {len(jobs)} command(s)")
    return 1 if missed else 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Scheduled UW bot /flow_ticker cards")
    ap.add_argument("--dry-run", action="store_true", help="print the plan, send nothing")
    ap.add_argument("--tickers", help="comma-separated one-off ticker list")
    ap.add_argument("--holdings", action="store_true", help="also send every stock SOXL holds (this run only)")
    ap.add_argument("--set", choices=("soxl", "earnings"), default="soxl",
                    help="soxl = the configured tickers (default); earnings = SOXL holdings inside the earnings window")
    ap.add_argument("--only", choices=("uw", "house", "extra"),
                    help="send only the UW cards, only the house /flow, or only the UW chart commands (config extras)")
    ap.add_argument("--max", type=int, default=0, help="send at most N commands")
    ap.add_argument("--any-day", action="store_true", help="run even when the market is closed today")
    ap.add_argument("--refresh-holdings", action="store_true", help="re-pull SOXL holdings, then exit")
    try:
        return run(ap.parse_args())
    except Stop as e:
        say(f"STOPPED before sending: {e}", err=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
