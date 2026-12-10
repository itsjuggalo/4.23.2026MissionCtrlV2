#!/usr/bin/env python3
"""AInvest Flow Desk (file name kept so cron and the wrapper need no change). API data only (DECISIONS R57,
Mike 2026-12-09: "Use the Ainvest api instead"): no login cookie, no browser, no AIME chat text.

Card per flow ticker: the option-scraper digest's flow facts, plus from the AInvest Data API the analyst consensus,
recent insider trades, recent US Congress trades and news headlines, each labelled "AInvest" with the API's own data
date. A value the API did not return is named as missing with the reason. No score, no recommendation, no levels,
no sizing. Request budget: ainvest_flow_desk_config.json; when it (or AInvest's 4014 limit) is hit the run says so
and exits 4.

Modes:  --digest (30-min read)  --t0 (new T0/T1 mega flows only)  --dry (render, no post)  --post
Exit:   0 ok | 1 lost Discord chunk | 3 no key | 4 budget or rate limit hit | 5 stale digest (post blocked) | 6 API error
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ainvest_api as api  # noqa: E402
import requests  # noqa: E402

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "ainvest_flow_desk_config.json"
DIGEST = Path("/AIWorkWSL/trading/signals/option-scraper/data/digest_context.json")
WEBHOOK_FILE = Path.home() / ".openclaw" / "secrets" / "discord_webhook_flow_alerts"
STATE_DIR = Path.home() / ".openclaw" / "state" / "ainvest_flow_desk"
STATE = Path.home() / ".openclaw" / "workspace" / "directives" / "aime_flow_desk_state.json"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"
T0_PREFIXES = ("T0", "T1")       # digest labels are T0_MEGA, T1_HUGE, T2_BIG
USERNAME = "AInvest Flow Desk"


def load_config() -> dict:
    return json.loads(CONFIG.read_text())


def load_digest() -> dict:
    try:
        return json.loads(DIGEST.read_text())
    except Exception:
        return {}


def digest_age_min(d: dict) -> float | None:
    s = str(d.get("generated_at_et") or "").replace(" ET", "")
    try:
        t = datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=api.ET)
    except ValueError:
        return None
    return (datetime.now(api.ET) - t).total_seconds() / 60


def top_flow_tickers(d: dict, limit: int = 5) -> list[dict]:
    dirs = d.get("direction_per_ticker", []) or []
    big = d.get("repeating_large_flows", []) or []
    picked: dict[str, dict] = {}
    for row in dirs[:limit]:
        sym = row.get("symbol")
        if sym:
            picked[sym] = {"symbol": sym, "lean": row.get("lean"), "net_premium": row.get("net_premium"),
                           "conviction_pct": row.get("conviction_pct"), "big": []}
    for f in big:
        sym = f.get("symbol")
        if sym:
            picked.setdefault(sym, {"symbol": sym, "lean": None, "big": []})["big"].append(f)
    return list(picked.values())[:limit]


def t0_flows(d: dict) -> list[dict]:
    return [f for f in (d.get("repeating_large_flows", []) or [])
            if str(f.get("premium_tier") or f.get("tier") or "").upper().startswith(T0_PREFIXES)]


# ------------------------------------------------------------------ fetching
def make_fetcher(cfg: dict, run_state: dict):
    """Returns fetch(symbol) -> {"consensus","insider","congress","news"} (each parsed, with fetched_et)."""
    try:
        key = api.load_key()
    except api.ApiError as e:
        raise SystemExit(f"{e}") from None
    budget = api.Budget(cfg["budget"], STATE_DIR / "budget.json")
    client = api.Client(key, budget, cache_dir=STATE_DIR / "cache")
    parsers = {"consensus": api.parse_consensus, "insider": api.parse_insider,
               "congress": api.parse_congress, "news": api.parse_news}
    ttl = cfg["ttl_seconds"]

    def fetch(sym: str) -> dict:
        out = {}
        for name, ep in cfg["endpoints"].items():
            if not ep.get("enabled"):
                out[name] = api.missing(ep.get("reason", "disabled in config"))
                continue
            params = {"tickers": sym, "size": 3} if name == "news" else {"ticker": sym}
            try:
                r = client.get(ep["path"], params, ttl[name])
            except (api.RateLimited, api.BudgetExceeded):
                raise
            except api.ApiError as e:
                run_state["api_errors"] = run_state.get("api_errors", 0) + 1
                out[name] = api.missing(f"AInvest call failed ({e})")
                continue
            out[name] = parsers[name](r["body"]) | {"fetched_et": r["fetched_et"]}
        return out
    return fetch


# ------------------------------------------------------------------ rendering
def _money(x) -> str:
    return f"${x:,.0f}"


def _flow_line(t: dict, d: dict) -> str:
    bits = []
    if t.get("lean"):
        np_ = (t.get('net_premium') or 0) / 1e6
        bits.append(f"{t['lean']} net {'-' if np_ < 0 else ''}${abs(np_):.1f}M ({t.get('conviction_pct')}% conv)")
    for f in (t.get("big") or [])[:2]:
        bits.append(f"{f.get('repeat_count', '?')}x {f.get('aggressor', '')} {f.get('block_type', '')} {f.get('type', '')} "
                    f"${f.get('strike', '')} ~${(f.get('premium_usd') or 0) / 1e6:.1f}M [{f.get('premium_tier') or f.get('tier', '')}]")
    return "Flow (option-scraper digest, " + str(d.get("generated_at_et", "time not given")) + "): " + (
        " · ".join(bits) if bits else "no net-premium or large-flow row for this ticker")


def _consensus_line(r: dict) -> str:
    if r["status"] != "ok":
        return f"Analyst consensus: missing — {r['reason']}"
    s = (f"Analyst consensus (AInvest; data date not given by API; fetched {r.get('fetched_et', '?')}): "
         f"{r['rating']} · {r['buy']} buy / {r['hold']} hold / {r['sell']} sell of {r['count']} ratings")
    if r.get("tp_avg") is not None:
        s += f" · price target avg {_money(r['tp_avg'])} (low {_money(r['tp_low'])}, high {_money(r['tp_high'])}; {r['tp_count']} targets)"
    return s


def _trade_line(label: str, r: dict, shown: int, who) -> str:
    if r["status"] != "ok":
        return f"{label}: missing — {r['reason']}"
    s = (f"{label} (AInvest; newest trade {r['latest_trade_date']}, newest filing {r['latest_filing_date']}; fetched "
         f"{r.get('fetched_et', '?')}): last {r['n']} returned = {r['buys']} buys / {r['sells']} sells"
         + (f" / {r['other']} other" if r["other"] else ""))
    for x in r["rows"][:shown]:
        s += f"\n    trade: {who(x)} · {x['trade_type']} · trade date {x['trade_date']}"
    return s


def _insider_who(x) -> str:
    who = f"{x['name']} ({x['position']})" if x.get("position") else f"{x['name']} (position not given)"
    if x.get("shares_chg") is not None and x.get("price") is not None:
        who += f" {x['shares_chg']:+,} sh at {_money(x['price'])} (as reported)"
    return who


def _congress_who(x) -> str:
    return f"{x['name']} ({str(x['party'] or '?')[:1]}-{x['state']}) {x['size']}"


def _news_line(r: dict) -> str:
    if r["status"] != "ok":
        return f"News headlines: missing — {r['reason']}"
    s = f"News headlines (AInvest; fetched {r.get('fetched_et', '?')}):"
    for x in r["rows"][:3]:
        s += f"\n    {x['published_et'] or 'time not given'} · {x['title']} ({x['source'] or 'source not given'})"
    return s


def render(tickers: list[dict], d: dict, instant: bool, fetch, cfg: dict, stale: bool = False) -> str:
    head = "🟣 **AInvest Flow Desk — instant T0/T1**" if instant else "🟣 **AInvest Flow Desk — 30-min read**"
    parts = [f"{head}  ·  digest as of _{d.get('generated_at_et', 'time not given')}_  ·  card built {api.now_et()}"]
    if stale:
        parts.append(f"⚠️ **STALE digest** — older than {cfg['digest_max_age_min']} min; flow lines below are not current.")
    for t in tickers:
        r = fetch(t["symbol"])
        parts += ["", f"**{t['symbol']}**", "• " + _flow_line(t, d), "• " + _consensus_line(r["consensus"]),
                  "• " + _trade_line("Insider trades", r["insider"], cfg["insider_rows_shown"], _insider_who),
                  "• " + _trade_line("Congress trades", r["congress"], cfg["congress_rows_shown"], _congress_who),
                  "• " + _news_line(r["news"])]
    parts += ["", "_Sources: AInvest Data API (openapi.ainvest.com) and the option-scraper flow digest. Facts only, no advice. "
              "Dates are the API's own; times ET._"]
    return "\n".join(parts)


# ------------------------------------------------------------------ discord
def chunk(msg: str, cap: int = 1900) -> list[str]:
    """Split on blank lines (one ticker per chunk where possible); hard-split only a block longer than the cap."""
    out, cur = [], ""
    for block in msg.split("\n\n"):
        while len(block) > cap:
            if cur:
                out.append(cur); cur = ""
            out.append(block[:cap]); block = block[cap:]
        if cur and len(cur) + 2 + len(block) > cap:
            out.append(cur); cur = ""
        cur = f"{cur}\n\n{block}" if cur else block
    if cur:
        out.append(cur)
    return out


def post_discord(msg: str) -> int:
    url = WEBHOOK_FILE.read_text().strip()
    sent = 0
    for part in chunk(msg):
        r = requests.post(url, json={"username": USERNAME, "content": part},
                          headers={"User-Agent": UA}, timeout=15)
        sent += 1 if r.status_code in (200, 204) else 0
        time.sleep(0.4)
    return sent


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {}


def save_state(s: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(s))


def _flow_key(f: dict) -> str:
    return f"{f.get('symbol')}:{f.get('strike')}:{f.get('repeat_count')}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--digest", action="store_true")
    ap.add_argument("--t0", action="store_true")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--post", action="store_true")
    a = ap.parse_args()
    instant = a.t0 and not a.digest
    posting = a.post and not a.dry
    cfg = load_config()
    d = load_digest()
    if not d:
        print("no digest_context.json — nothing to do")
        return 0
    age = digest_age_min(d)
    stale = age is None or age > cfg["digest_max_age_min"]
    if stale and posting:
        print(f"STALE digest (age {age if age is None else round(age)} min, max {cfg['digest_max_age_min']}) — post blocked, fail closed")
        return 5

    shown_flows: list[dict] = []
    if instant:
        seen = set(load_state().get("seen_t0", []))
        fresh = [f for f in t0_flows(d) if _flow_key(f) not in seen]
        if not fresh:
            print("no new T0/T1 flow")
            return 0
        syms = list(dict.fromkeys(f["symbol"] for f in fresh if f.get("symbol")))[:cfg["max_tickers"]]
        shown_flows = [f for f in fresh if f.get("symbol") in syms]
        tickers = [{"symbol": s, "big": [f for f in fresh if f.get("symbol") == s]} for s in syms]
    else:
        tickers = top_flow_tickers(d)[:cfg["max_tickers"]]
        if not tickers:
            print("no flow tickers this window")
            return 0

    run_state: dict = {}
    fetch = make_fetcher(cfg, run_state)
    try:
        msg = render(tickers, d, instant, fetch, cfg, stale=stale)
    except (api.BudgetExceeded, api.RateLimited) as e:
        print(f"AInvest request budget reached — nothing posted ({e}). Limits: ainvest_flow_desk_config.json")
        return 4
    if run_state.get("api_errors"):
        print(f"WARNING: {run_state['api_errors']} AInvest call(s) failed; the card names them as missing")
    if not posting:
        print("===== DRY RUN — would post to flow-alerts =====\n")
        print(msg)
        return 6 if run_state.get("api_errors") else 0
    n = post_discord(msg)
    want = len(chunk(msg))
    print(f"posted {n}/{want} chunk(s) to flow-alerts")
    if n == want and instant:
        st = load_state()
        st["seen_t0"] = list(set(st.get("seen_t0", [])) | {_flow_key(f) for f in shown_flows})
        save_state(st)
    if n != want:
        return 1
    return 6 if run_state.get("api_errors") else 0


if __name__ == "__main__":
    raise SystemExit(main())
