#!/usr/bin/env python3
"""shock_guard.py — headline/market shock detector + tiered capital protection.

The hole this fills (2026-06-10): nothing watched VIX, SPY velocity, or news.
A Trump-post tariff shock (Apr 2025 style: post 9:37 ET, market moved in 2-3 min)
would have sailed straight past every existing guard. Price is ground truth here;
news only ARMS a watch state — price action must confirm before anything fires.

Detectors (full mode = market hours, every 2 min; light mode = off-hours, every 10):
  * SPY 1-min return z-score (Yahoo chart endpoint, no key; second Yahoo host as the fallback)
  * VIX level tiers (Yahoo chart endpoint, no key): >=25 STRESS / >=30 CRISIS / >=40 PANIC
  * VIX term structure: VIX/VIX3M >= 1.0 (backwardation) escalates STRESS->CRISIS gate
  * BTC 15-min velocity (Yahoo): 24/7 risk proxy, off-hours early warning (alert-only)
  * Headline poll (local /api/market-news), keyword pre-filter (tariff/fed/war/...) -> arms WATCH only

State machine (state file survives runs; debounce stops whipsaw on fake headlines):
  CALM -> WATCH  (headline hit, or one soft trigger)
  WATCH/CALM -> CRISIS  needs 2 consecutive trigger runs, OR one extreme print
                        (VIX>=40 or z<=-3.5) which fires immediately.
Actions on CRISIS (tiered, all wired to EXISTING enforcement):
  L1  touch ~/.openclaw/decipher_HALT  (BEST-3 shows TA research picks only and opens no paper entries while it
      is set; decipher stopped reading it 2026-09-15; nothing places or blocks broker orders)
      + LOUD Telegram via @PipelineSignals_Bot with reason + what was done
  L2  write ~/.openclaw/decipher_STRESS json (decipher tightens trail + scales size)
      — STRESS also engages alone at VIX>=25 without CRISIS (silent note)
  L3  list every DTE<=2 option position on boba+jazzy paper; if the flag file
      (RETIRED 2026-10-20 + this change: the guard reads no account; it only prints advisory text) (was: PAPER ONLY —
      Robinhood positions get the alert text telling Mike exactly what to close)
Recovery: HALT is NEVER auto-removed. When calm holds 30 min, guard sends a
stand-down note. To clear: Mike replies RESUME to @PipelineSignals_Bot (option-scraper
pipeline/digest/telegram_dm_responder.py, cron every minute; clears HALT + STRESS), or Claude runs
`python3 shock_guard.py --resume` on Mike's word (clears HALT; STRESS then auto-clears under VIX_CLEAR).
STRESS auto-clears at VIX<23 (hysteresis).

Off switch: touch ~/.openclaw/shock_guard_OFF.
Events log: ~/logs/shock_events.jsonl (scoreboard auditor grades detectors from it).
Test: DRY=1 python3 shock_guard.py   (no files touched, no sends, prints decisions)
Force a level for plumbing test: DRY=1 FORCE_LEVEL=CRISIS python3 shock_guard.py
"""
from __future__ import annotations

import json
import os
import statistics
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.http_retry import request as http_request, CAT_RATELIMIT  # noqa: E402
from lib.alert_gate import should_send, mark_sent  # noqa: E402
import tg_format as tgf  # noqa: E402  (2026-09-15 Telegram format sweep)

ET = ZoneInfo("America/New_York")
SEC = Path.home() / ".openclaw" / "secrets"
OC = Path.home() / ".openclaw"
STATE_DIR = OC / "workspace" / "state"
STATE = STATE_DIR / "shock_guard_state.json"
HALT_FILE = OC / "decipher_HALT"
STRESS_FILE = OC / "decipher_STRESS"
OFF_FILE = OC / "shock_guard_OFF"
EVENTS = Path.home() / "logs" / "shock_events.jsonl"

# thresholds (practitioner consensus, see TELEGRAM-TRADER-COPILOT-PLAN.md item 41)
VIX_STRESS, VIX_CRISIS, VIX_PANIC = 25.0, 30.0, 40.0
VIX_CLEAR = 23.0                      # hysteresis for STRESS auto-clear
Z_CRISIS, Z_EXTREME = -2.5, -3.5
# Absolute 1-min move floor for the z-trigger. On an ultra-quiet tape the trailing
# stdev collapses toward zero, so a trivial blip explodes the z-score (a -0.26% SPY
# move read z -8.32 on 2026-06-17 and latched a false CRISIS). A genuine crash bar
# moves materially; require |move| >= this before the z-score can count as a trigger.
Z_MIN_MOVE_PCT = 0.40
# Closing-bell z-artifact guard (GATED, flag defaults OFF). The 15:59→16:00 closing-auction
# 1-min bar prints an outsized return that, on an otherwise quiet tape, detonates the z-score
# and can latch a false CRISIS right at the bell (see project-codex-sweep-phases: the Jun-26
# trip). When SHOCK_EXCLUDE_CLOSING_BAR=1, drop any bar stamped 15:59 ET or later from the SPY
# z-score window. Default OFF = today's behavior; Mike flips it to arm.
EXCLUDE_CLOSING_BAR = os.environ.get("SHOCK_EXCLUDE_CLOSING_BAR", "0") == "1"
BTC_15M_PCT = -3.0
# News is slow-moving and only ARMS an advisory WATCH (price action drives CRISIS), so it does
# not need the 2-min price cadence. Polling it every ~5 min keeps the local aggregator load down
# with no impact on shock latency.
NEWS_POLL_SEC = 300
NEWS_KEYWORDS = ("tariff", "trump", "truth social", "fed ", "federal reserve",
                 "rate hike", "emergency", "halt", "war ", "strike on", "nuclear",
                 "invasion", "default", "bank failure", "circuit breaker", "china")
DRY = os.environ.get("DRY") == "1"

# 2026-09-15 free-first sourcing; this change drops the Alpaca fallback entirely (market-data §1). Yahoo's chart endpoint
# (no key, one request) is the SPY-bar source, with its second host as the only fallback; the missionctrl market-news
# API (the free aggregator NewsPanel reads) is the only headline source. A double failure raises the BLIND alert.
LOCAL_NEWS_URL = "http://localhost:3000/api/market-news"
NEWS_STALE_MIN = 30      # route cache is 5 min; older than this = the route is serving a dead snapshot
_NEWS_WHY = "localhost market-news failed"
BLIND_ALERT_KEY = "shock_guard_blind"
BLIND_ALERT_REPEAT_SEC = 6 * 3600   # alert_gate cooldown for the SHOCK GUARD BLIND ping

UA = {"User-Agent": "Mozilla/5.0 (MissionControl shock-guard)"}


def _secret(name: str) -> str | None:
    p = SEC / name
    return p.read_text(encoding="utf-8").strip() if p.exists() else None


def _get(url: str, headers: dict | None = None, timeout: int = 15,
         retries: int = 1) -> dict | None:
    # Shared retry wrapper: one backoff retry on transient 429/5xx/timeout, then None.
    # Contract UNCHANGED — a data miss returns None and never triggers a halt (the state
    # machine only escalates on positive VIX/z/BTC signals), it just leaves the guard blind
    # for this run. 429 is expected noise under provider rate limits (~38 spam
    # lines/day), so it is NOT logged as an error; genuine failures (DNS/5xx/timeout) still
    # surface. The retry makes the guard LESS blind through transient rate-limit blips.
    res = http_request(url, headers={**UA, **(headers or {})}, timeout=timeout, retries=retries)
    if res.ok:
        return res.json
    if res.category != CAT_RATELIMIT:
        print(f"[guard] GET {url.split('?')[0]} failed: {res.error or res.category}",
              file=sys.stderr)
    return None


def now_et() -> datetime:
    return datetime.now(tz=ET)


def market_open() -> bool:
    n = now_et()
    return n.weekday() <= 4 and 925 <= n.hour * 100 + n.minute <= 1605


# --------------------------------------------------------------------------- #
# Detectors
# --------------------------------------------------------------------------- #
def yahoo_last(symbol: str, interval: str = "5m", rng: str = "1d") -> list[float]:
    """Closing prices for symbol from Yahoo's public chart endpoint (no key)."""
    d = _get(f"https://query1.finance.yahoo.com/v8/finance/chart/"
             f"{urllib.parse.quote(symbol)}?interval={interval}&range={rng}")
    try:
        closes = d["chart"]["result"][0]["indicators"]["quote"][0]["close"]
        return [c for c in closes if c is not None]
    except (TypeError, KeyError, IndexError):
        return []


def check_vix() -> dict:
    vix3m = yahoo_last("^VIX3M")           # VIX3M is not on Robinhood ("missing instrument", probed 2026-12-07): Yahoo, not Robinhood
    v = None
    try:   # VIX itself: Robinhood's index first (DECISIONS R48); Yahoo ^VIX below is the backup
        import price_guard
        rq = price_guard.index_quote("^VIX")
        if rq and rq["source"] == "Robinhood index":
            v = rq["price"]
    except Exception:
        pass
    if v is None:
        vix = yahoo_last("^VIX")
        v = vix[-1] if vix else None
    ratio = (v / vix3m[-1]) if (v and vix3m and vix3m[-1]) else None
    return {"vix": round(v, 2) if v else None,
            "backwardation": bool(ratio and ratio >= 1.0),
            "ratio": round(ratio, 3) if ratio else None}


def _is_closing_bar(ts_iso: str) -> bool:
    """True if an Alpaca bar timestamp falls in the closing-auction window (>=15:59 ET).
    Never raises — a bad/missing timestamp is treated as not-closing (keeps the bar)."""
    if not ts_iso:
        return False
    try:
        dt = datetime.fromisoformat(ts_iso.replace("Z", "+00:00")).astimezone(ET)
    except Exception:
        return False
    return dt.hour >= 16 or (dt.hour == 15 and dt.minute >= 59)


def _yahoo_spy_bars(host: str = "query1") -> list[dict]:
    """KEPT ON YAHOO (RH switch 2026-12-07): Robinhood serves no 1-minute bars (5/10-minute minimum), and the z-score below
    is defined on 1-minute returns, so a 5-minute substitute would change the statistic and its thresholds.
    SPY 1-min bars from Yahoo's free chart endpoint (no key, one request) — primary
    source. Shaped like Alpaca's bars ({"t": iso_ts, "c": close}) so the z-score/
    closing-bar logic below doesn't care which source fed it."""
    d = _get(f"https://{host}.finance.yahoo.com/v8/finance/chart/SPY"
             "?interval=1m&range=1d&includePrePost=false")
    try:
        result = d["chart"]["result"][0]
        ts = result["timestamp"]
        closes = result["indicators"]["quote"][0]["close"]
    except (TypeError, KeyError, IndexError):
        return []
    bars = []
    for t, c in zip(ts, closes):
        if c is None:
            continue
        iso = datetime.fromtimestamp(t, tz=ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ")
        bars.append({"t": iso, "c": c})
    return bars[-40:]


def check_spy_z() -> dict:
    """z-score of the latest 1-min SPY return vs the trailing 20 bars. Yahoo (free, no
    key) is the primary source — one request/tick; the second Yahoo host is tried when the first comes
    back empty, so a single-host outage does not blind the guard."""
    bars = _yahoo_spy_bars()
    source = "yahoo"
    if not bars:   # same free provider, second host (no Alpaca: market-data §1)
        bars = _yahoo_spy_bars("query2")
        source = "yahoo-q2"
    # 09:30–09:31 ET: the first 1-min bar has not printed yet, so "empty" is normal, not an
    # outage (it produced a false BLIND at exactly 09:30 on 4 of 5 sessions, audit 2026-11-10).
    _n = now_et()
    opening = _n.hour == 9 and _n.minute in (30, 31)
    blind = not bars and not opening   # both sources came back empty this tick — a real outage
    if EXCLUDE_CLOSING_BAR:
        bars = [b for b in bars if not _is_closing_bar(b.get("t"))]
    closes = [b["c"] for b in bars if b.get("c")]
    if len(closes) < 15:
        return {"z": None, "source": source if bars else None, "blind": blind}
    rets = [(b - a) / a for a, b in zip(closes, closes[1:])]
    last, hist = rets[-1], rets[:-1]
    sd = statistics.pstdev(hist)
    if not sd:
        return {"z": None, "source": source, "blind": blind}
    z = (last - statistics.fmean(hist)) / sd
    return {"z": round(z, 2), "last_ret_pct": round(last * 100, 3),
            "source": source, "blind": blind}


def check_btc() -> dict:
    # crypto: on Yahoo, doctrine says Coinbase then Kraken; Robinhood bars for BTC are not available to our token
    # (RH switch 2026-12-07). Not changed here: alert-only early-warning proxy.
    closes = yahoo_last("BTC-USD", interval="5m", rng="1d")  # Yahoo rejects range=1h
    if len(closes) < 4:
        return {"btc_15m_pct": None}
    pct = (closes[-1] - closes[-4]) / closes[-4] * 100
    return {"btc_15m_pct": round(pct, 2)}


def _local_news() -> list[dict] | None:
    """missionctrl's free news aggregator — primary source. None on fetch failure
    (distinct from an empty-but-successful [] response)."""
    # 20 s, not 8: the route answers in ~9 s whenever a feed is slow (its own ROUTE_TIMEOUT_MS
    # is 9000), so the old 8 s limit turned every cold poll into a false BLIND (audit 2026-11-10).
    global _NEWS_WHY
    _NEWS_WHY = "localhost market-news failed"
    d = _get(LOCAL_NEWS_URL, timeout=20)
    if d is None:
        return None
    # A 200 that is only the route's last-good cache is not news: when its fan-out hangs it
    # keeps serving the old snapshot (stale:true). Older than NEWS_STALE_MIN = blind, said so.
    try:
        upd = datetime.fromisoformat(str(d.get("updated")).replace("Z", "+00:00"))
        age_min = (datetime.now(ZoneInfo("UTC")) - upd).total_seconds() / 60
    except Exception:
        age_min = None
    if age_min is not None and age_min > NEWS_STALE_MIN:
        _NEWS_WHY = (f"localhost market-news serving a stale snapshot from "
                     f"{upd.astimezone(ET).strftime('%a %m-%d %H:%M')} ET")
        return None
    return d.get("news") or []


def check_news(state: dict) -> tuple[list[str], bool]:
    """Keyword-filtered headlines since the last poll. Local `/api/market-news` (free,
    no key) is the only source. Returns (headlines,
    blind) — blind means it failed to return data this tick (an outage),
    not just 'nothing new/keyword-matching', which is the normal case almost every run."""
    items = _local_news()
    blind = items is None
    items = items or []

    # De-dup against the newest publish time we've already seen. The local feed has no
    # server-side "since" cursor (unlike Alpaca's old `start` param), so filtering happens
    # here instead — same net effect: only headlines newer than last poll count as fresh.
    seen = state.get("news_seen_at")
    newest = seen
    fresh = []
    for it in items:
        ts = it.get("publishedAt") or it.get("created_at")
        if seen and ts and ts <= seen:
            continue
        fresh.append(it)
        if ts and (not newest or ts > newest):
            newest = ts
    if newest:
        state["news_seen_at"] = newest

    hits = []
    for it in fresh:
        head = (it.get("headline") or "").lower()
        if any(k in head for k in NEWS_KEYWORDS):
            hits.append(it.get("headline", "")[:140])
    return hits[:5], blind


# --------------------------------------------------------------------------- #
# Actions
# --------------------------------------------------------------------------- #
def telegram(text: str, loud: bool) -> None:
    if DRY:
        print(f"DRY telegram (loud={loud}):\n{text}\n")
        return
    # Vault-backed fleet route (flow_signals = @PipelineSignals_Bot, where Mike already watches).
    # tg_push itself falls back to telegram-bot-token.txt.
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from lib.notify import tg_push
        if tg_push(text, "flow_signals", loud=loud,
                   fallback_token_file="telegram-bot-token.txt"):
            return
    except Exception as e:  # noqa: BLE001
        print(f"[guard] fleet route failed: {e}", file=sys.stderr)
    # No raw Bot API call here (script-standard #6): tg_push already tries the fleet lane, then the token file.
    print("[guard] TELEGRAM SEND FAILED — fleet route and token-file fallback both down; alert not delivered",
          file=sys.stderr)


def alert_blind(reasons: list[str]) -> None:
    """One gated 'SHOCK GUARD BLIND' ping to system_health when a detector's primary AND
    fallback both failed on the same tick — replaces the old silent-empty-dict behavior
    that let the CRISIS/HALT trigger run dark for a whole session with nothing surfaced
    to Mike outside a `tail shock_guard.log`. Fingerprinted on the set of failed sources
    (via lib.alert_gate) so a standing outage reminds once per BLIND_ALERT_REPEAT_SEC
    instead of firing every 2 minutes."""
    fp = "|".join(sorted(reasons))
    ok, why = should_send(BLIND_ALERT_KEY, fp, repeat_after=BLIND_ALERT_REPEAT_SEC)
    text = tgf.join(
        tgf.hdr("🩶", "Shock Guard — Blind"),
        tgf.section("Failed sources"),
        *(tgf.row(r) for r in reasons),
        tgf.footer("CRISIS/HALT detection is degraded until this clears — both the "
                   "free source and its fallback failed on the same tick."))
    if DRY:
        print(f"DRY blind-alert (gate={ok}, {why}):\n{text}\n")
        return
    if not ok:
        log_event("blind_gated", {"reasons": reasons, "why": why})
        return
    sent = None
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from lib.notify import tg_push
        # flow_signals, the shock_guard lane in the fleet charter (eval 10-23 §17; was trading_command). Not
        # system_health: that lane is machine health only (2026-09-28).
        sent = tg_push(text, "flow_signals", loud=True)
    except Exception as e:  # noqa: BLE001
        print(f"[guard] blind-alert send failed: {e}", file=sys.stderr)
    if sent:
        mark_sent(BLIND_ALERT_KEY, fp)
    log_event("blind_alert", {"reasons": reasons, "sent": bool(sent)})


def log_event(kind: str, detail: dict) -> None:
    EVENTS.parent.mkdir(parents=True, exist_ok=True)
    rec = {"ts_et": now_et().isoformat(), "kind": kind, **detail}
    if DRY:
        print(f"DRY event: {json.dumps(rec)}")
        return
    with open(EVENTS, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")


def crisis_close_l3(reason: str) -> str:
    """Advisory text only. Alpaca paper positions/orders are not part of the architecture (global doctrine, W5 R4
    2026-10-20): the guard no longer reads any account, so it cannot list holdings. Mike checks his own short-dated
    options in Robinhood."""
    log_event("l3_advisory", {"reason": reason})
    return "Check your own 0-2 DTE option positions in Robinhood (the guard reads no account)."


# --------------------------------------------------------------------------- #
# State machine
# --------------------------------------------------------------------------- #
def load_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {"level": "CALM", "trigger_runs": 0, "last_alert": 0,
                "calm_since": None, "news_since": None}


def resume(halt_path: Path = HALT_FILE, state_path: Path = STATE) -> str:
    """Clear the crisis flag and set the state back to CALM (Mike's call; same effect on HALT as his RESUME reply).
    Keeps every other state field. Sends nothing; STRESS then auto-clears on the next run if VIX is under VIX_CLEAR."""
    had_flag = halt_path.exists()
    try:
        st = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        st = None
    was = (st or {}).get("level")
    if not had_flag and was != "CRISIS":
        return "no crisis flag set and state is not CRISIS: nothing to clear"
    halt_path.unlink(missing_ok=True)
    if st is not None:
        st.update({"level": "CALM", "calm_since": None, "calm_notes": 0, "trigger_runs": 0})
        state_path.write_text(json.dumps(st), encoding="utf-8")
    log_event("resume", {"had_flag": had_flag, "was_level": was})
    return f"cleared: crisis flag {'removed' if had_flag else 'was not set'}; state {was} -> CALM"


def main() -> int:
    if "--resume" in sys.argv[1:]:
        print(resume())
        return 0
    if OFF_FILE.exists():
        return 0
    full = market_open()
    n = now_et()
    if not full and n.minute % 10 != 0 and not DRY and not os.environ.get("FORCE_LEVEL"):
        return 0          # light mode: only act on 10-minute boundaries off-hours

    st = load_state()
    STATE_DIR.mkdir(parents=True, exist_ok=True)

    vix_d = check_vix()
    btc_d = check_btc()
    spy_d = check_spy_z() if full else {"z": None}
    news_blind = False
    # Throttle the news poll to NEWS_POLL_SEC; reuse the last headlines in between so a CRISIS
    # confirmed on price mid-window still carries the headline context. FORCE_LEVEL/DRY always poll.
    if os.environ.get("FORCE_LEVEL") or DRY or \
            time.time() - st.get("last_news_poll", 0) >= NEWS_POLL_SEC:
        headlines, news_blind = check_news(st)
        st["last_news_poll"] = time.time()
        st["last_headlines"] = headlines
    else:
        headlines = st.get("last_headlines", [])

    # Double-failure guard (2026-09-15): if BOTH Yahoo hosts (SPY) or the local
    # news feed came back empty this tick, the detector isn't "quiet" — it's blind. Ping
    # once (gated, 6h cooldown) instead of the old silent-empty-dict behavior, which let
    # the CRISIS/HALT trigger run dark for a full session with nothing in the log Mike
    # would ever see outside a tail of shock_guard.log.
    blind_reasons = []
    if full and spy_d.get("blind"):
        blind_reasons.append("SPY bars (Yahoo query1 + query2 both empty)")
    if news_blind:
        blind_reasons.append(f"news ({_NEWS_WHY})")
    if blind_reasons:
        alert_blind(blind_reasons)

    vix = vix_d.get("vix")
    z = spy_d.get("z")
    btc = btc_d.get("btc_15m_pct")

    triggers, extreme = [], False
    if vix is not None and vix >= VIX_CRISIS:
        triggers.append(f"VIX {vix:g} >= {VIX_CRISIS:g}")
        extreme = extreme or vix >= VIX_PANIC
    if z is not None and z <= Z_CRISIS and abs(spy_d.get("last_ret_pct") or 0) >= Z_MIN_MOVE_PCT:
        triggers.append(f"SPY 1-min z {z:g} (move {spy_d.get('last_ret_pct')}%)")
        extreme = extreme or z <= Z_EXTREME
    if vix is not None and vix >= VIX_STRESS and vix_d.get("backwardation"):
        triggers.append(f"VIX {vix:g} + term-structure backwardation "
                        f"(VIX/VIX3M {vix_d.get('ratio')})")
    if not full and btc is not None and btc <= BTC_15M_PCT:
        # off-hours proxy: warn loudly, arm WATCH, but never CRISIS on BTC alone
        if time.time() - st.get("last_btc_alert", 0) > 3600:
            telegram(tgf.join(
                tgf.hdr("⚠️", "Shock Guard — Off-Hours Proxy"),
                tgf.row("BTC 15m", tgf.pct(btc)),
                tgf.row("VIX last", vix if vix is not None else "?"),
                tgf.footer("Possible gap risk at next open.")), loud=True)
            st["last_btc_alert"] = time.time()
        st["level"] = max_level(st["level"], "WATCH")
        log_event("btc_proxy", {"btc_15m_pct": btc, "vix": vix})

    forced = os.environ.get("FORCE_LEVEL")
    if forced:
        triggers = [f"FORCED {forced} (plumbing test)"]
        extreme = forced == "CRISIS"

    # --- escalation -------------------------------------------------------- #
    if triggers:
        st["trigger_runs"] = st.get("trigger_runs", 0) + 1
        st["calm_since"] = None
        st["calm_notes"] = 0   # a fresh trigger re-arms the stand-down notice
    else:
        st["trigger_runs"] = 0

    crisis_now = bool(triggers) and (extreme or st["trigger_runs"] >= 2)

    if headlines and st["level"] == "CALM" and not crisis_now:
        st["level"] = "WATCH"
        st["watch_armed_at"] = time.time()
        # ADD de-bloat (2026-06-15): WATCH is internal-only — no Telegram ping.
        # "Headline watch armed, no action taken" fired ~15×/day on keyword hits
        # (trump/china/fed/halt/war) = pure noise for an ADD trader. Price must
        # CONFIRM (escalate to CRISIS below) before Mike hears anything. Event is
        # still logged for the scoreboard auditor; CRISIS is the only shock that pings.
        log_event("watch_armed", {"headlines": headlines, "vix": vix, "z": z})

    if crisis_now and st["level"] != "CRISIS":
        st["level"] = "CRISIS"
        reason = "; ".join(triggers)
        if not DRY:
            HALT_FILE.write_text(f"shock_guard {n.isoformat()}: {reason}\n")
            STRESS_FILE.write_text(json.dumps({
                "set_at": n.isoformat(), "vix": vix, "reason": reason,
                "trail_giveback_mult": 0.6,
                "size_mult": round(min(1.0, 15.0 / vix), 2) if vix else 0.5}))
        l3 = crisis_close_l3(reason)
        blocks = [tgf.hdr("🚨", "Shock Guard — Crisis"),
                  tgf.section("Trigger"), tgf.esc(reason)]
        if headlines:
            blocks.append("headlines: " + tgf.esc(" | ".join(headlines)))
        blocks += [tgf.section("Done automatically"),
                   "1. Crisis flag set: BEST-3 shows research picks only, no paper entries (nothing places broker orders)",
                   "2. Stress flag set (decipher_STRESS)",
                   tgf.section("0-2 DTE options (these die first in a crash)"),
                   l3,
                   "\n"
                   f"Reply {tgf.b('RESUME')} here when you want flow picks back on."]
        telegram(tgf.join(*blocks), loud=True)
        log_event("crisis", {"reason": reason, "vix": vix, "z": z,
                             "headlines": headlines})
    elif st["level"] == "CRISIS" and not triggers:
        # crisis condition gone — start/continue the calm clock
        if st.get("calm_since") is None:
            st["calm_since"] = time.time()
            st["calm_notes"] = 0
        else:
            elapsed = time.time() - st["calm_since"]
            notes = st.get("calm_notes", 0)
            # De-spam (2026-06-15): the stand-down used to re-ping every 30 min for the
            # whole session (~10×/day on 06-13) because calm_since reset each fire. Now it
            # sends ONCE at 30 min, then at most ONE quiet backstop ~4h later, then goes
            # silent. HALT stays ON until Mike replies RESUME (dm_responder clears it) or --resume runs;
            # we just stop nagging. Any fresh trigger re-arms the whole clock above.
            due = (notes == 0 and elapsed >= 1800) or (notes == 1 and elapsed >= 4 * 3600)
            if due:
                tail = ("Crisis flag still set — reply <b>RESUME</b> to clear it."
                        if notes == 0 else
                        "Crisis flag is STILL set (no RESUME seen) — reply <b>RESUME</b> when ready. "
                        "This is the last reminder.")
                telegram(tgf.join(
                    tgf.hdr("✅", "Shock Guard — Calm"),
                    tgf.row("VIX", vix if vix is not None else "?"), tail),
                    loud=False)
                st["calm_notes"] = notes + 1
                log_event("calm_notice", {"vix": vix, "note": notes + 1})
    elif st["level"] == "WATCH" and time.time() - st.get("watch_armed_at", 0) > 1800 \
            and not triggers:
        st["level"] = "CALM"  # watch expires after 30 quiet minutes

    # --- STRESS layer (independent of CRISIS, hysteresis clear) ------------- #
    if vix is not None and not DRY:
        if vix >= VIX_STRESS and not STRESS_FILE.exists():
            STRESS_FILE.write_text(json.dumps({
                "set_at": n.isoformat(), "vix": vix, "reason": f"VIX {vix:g}",
                "trail_giveback_mult": 0.6,
                "size_mult": round(min(1.0, 15.0 / vix), 2)}))
            telegram(tgf.join(
                tgf.hdr("🟠", "Shock Guard — Stress"),
                tgf.row("VIX", f"{vix:g}"),
                "Stress flag set (decipher_STRESS).",
                tgf.footer(f"Auto-clears under VIX {VIX_CLEAR:g}.")), loud=False)
            log_event("stress_on", {"vix": vix})
        elif vix < VIX_CLEAR and STRESS_FILE.exists() and st["level"] != "CRISIS":
            STRESS_FILE.unlink(missing_ok=True)
            telegram(tgf.join(
                tgf.hdr("🟢", "Shock Guard — Stress Cleared"),
                tgf.row("VIX", f"{vix:g}")), loud=False)
            log_event("stress_off", {"vix": vix})

    if DRY:
        print(json.dumps({"level": st["level"], "triggers": triggers,
                          "vix": vix_d, "spy": spy_d, "btc": btc_d,
                          "headlines": headlines}, indent=1))
    else:
        STATE.write_text(json.dumps(st), encoding="utf-8")
    return 0


def max_level(a: str, b: str) -> str:
    order = {"CALM": 0, "WATCH": 1, "CRISIS": 2}
    return a if order.get(a, 0) >= order.get(b, 0) else b


if __name__ == "__main__":
    raise SystemExit(main())
