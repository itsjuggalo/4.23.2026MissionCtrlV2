#!/usr/bin/env python3
"""macro_calendar_alert.py — make the trading op EVENT-AWARE (the gap that let FOMC
sneak up on 2026-06-16). READ-ONLY: pulls scheduled macro catalysts + earnings on
held names and pushes a heads-up to Telegram. Never trades, never gates anything.

Reliable floor (no API needed): embedded 2026 FOMC decision days + computed monthly
NFP (first Friday). CPI, PPI, the jobs report and PCE come from MissionCtrl's official
release-date chain (pipeline/intel/macro_dates.py: BLS schedule, BEA schedule, FRED
release calendar), each shown with its time and source; a date no source can give is
named in the message with every source tried, never guessed (2026-12-09: Finnhub's
free tier blocks its economic calendar, so CPI and PPI were silently missing).
Layered on top, best-effort: Finnhub economic calendar and Finnhub earnings filtered
to held tickers.

  macro_calendar_alert.py                 # print digest (no send) — default
  macro_calendar_alert.py --send          # push to trading_command Telegram bot
  macro_calendar_alert.py --send --t1     # evening T-1 mode: emphasise TOMORROW
  macro_calendar_alert.py --days 10       # lookahead window (default 7)
Run with ~/.venv/bin/python (for lib.* imports); falls back to stdlib if run bare.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

SEC = Path.home() / ".openclaw" / "secrets"
ET = timezone(timedelta(hours=-4))  # EDT; ET label only, dates are what matter

# ── Reliable floor: 2026 FOMC decision days (published by the Fed, second meeting day) ──
FOMC_2026 = [
    "2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17",
    "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09",  # Dec 8-9 per federalreserve.gov, checked 2026-11-10 (was 12-16)
]
# His current stock names (from the 2026-06-16 eval) — earnings filter seed, unioned
# with the watchlist + live flow-relay tickers in held_tickers() below.
SEED_TICKERS = ["MU", "ORCL", "NFLX", "SMCI", "SOFI", "COIN", "NIO", "QQQ", "KLAR"]


def et_today() -> date:
    return datetime.now(timezone.utc).astimezone(ET).date()


def finnhub_key() -> str | None:
    for n in ("finnhub.key", "finnhub_api_key", "finnhub-api-key.txt", "FINNHUB_API_KEY"):
        p = SEC / n
        if p.exists():
            k = p.read_text().strip()
            if k:
                return k
    return None


def _get_json(url: str, timeout: int = 12):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except Exception:
        return None


def first_friday(y: int, m: int) -> date:
    d = date(y, m, 1)
    return d + timedelta(days=(4 - d.weekday()) % 7)  # weekday 4 == Friday


def embedded_macro(start: date, end: date) -> list[dict]:
    """FOMC decision days + NFP (first Friday) within [start, end]. Always available."""
    out = []
    for s in FOMC_2026:
        d = date.fromisoformat(s)
        if start <= d <= end:
            out.append({"date": d, "event": "FOMC decision + dot-plot + Powell ~2:00 PM ET",
                        "impact": "high", "tag": "🏛️ FOMC"})
    m = date(start.year, start.month, 1)
    for _ in range(4):  # cover up to ~4 months of lookahead
        nfp = first_friday(m.year, m.month)
        if start <= nfp <= end:
            out.append({"date": nfp, "event": "Non-Farm Payrolls / jobs report 8:30 AM ET",
                        "impact": "high", "tag": "📊 Jobs"})
        m = (m.replace(day=28) + timedelta(days=7)).replace(day=1)
    return out


MC_REPO = Path("/AIWorkWSL/web/missionctrl")
OFFICIAL_KINDS = {"cpi": "📈 CPI", "ppi": "📈 PPI", "jobs": "📊 Jobs", "pce": "📈 PCE"}   # FOMC stays with FOMC_2026


def _official_get() -> dict:
    """MissionCtrl's release-date chain (official free sources; one headless-Chrome read of the BLS pages a day)."""
    if str(MC_REPO) not in sys.path:
        sys.path.insert(0, str(MC_REPO))
    from pipeline.intel import macro_dates
    return macro_dates.get()


def official_macro(start: date, end: date, get=None) -> tuple[list[dict], list[str], set[str]]:
    """(events inside [start, end], missing-data lines, kinds whose source answered) for CPI, PPI, jobs and PCE.
    A kind whose every source failed gives one line naming the sources tried; nothing is guessed."""
    try:
        doc = (get or _official_get)()
    except Exception as ex:  # noqa: BLE001 — reported in the message, never silent
        why = f"CPI, PPI, jobs report and PCE dates UNAVAILABLE: the MissionCtrl release-date lookup failed ({type(ex).__name__})"
        return [], [why], set()
    events, missing, answered = [], [], set()
    kinds = doc.get("kinds") or {}
    for kind in OFFICIAL_KINDS:
        k = kinds.get(kind) or {"status": "UNAVAILABLE", "tried": []}
        name = k.get("name") or kind.upper()
        if k.get("status") == "UNAVAILABLE":
            tried = "; ".join(f"{t.get('source')} ({t.get('error') or 'no date'})" for t in k.get("tried") or [])
            missing.append(f"{name} date UNAVAILABLE. Tried: {tried or 'no source ran'}")
            continue
        answered.add(kind)
    for e in doc.get("events") or []:
        if e.get("kind") not in answered:
            continue
        d = date.fromisoformat(e["date"])
        if not start <= d <= end:
            continue
        when = f" {e['time']}" if e.get("time") else ""
        src = e.get("source_short") or e.get("source") or "source not named"
        events.append({"date": d, "event": f"{e['name']}{when} ({src})", "impact": "high",
                       "tag": OFFICIAL_KINDS[e["kind"]]})
    return events, missing, answered


_FEED = {"econ_raw": None}   # raw Finnhub econ rows seen (None = call failed/blocked)


def finnhub_econ(key: str, start: date, end: date) -> list[dict]:
    """Best-effort US economic calendar (CPI/PCE/retail/etc). [] if free-tier blocked."""
    url = (f"https://finnhub.io/api/v1/calendar/economic?from={start}&to={end}&token={key}")
    j = _get_json(url)
    if not j or "economicCalendar" not in j:
        return []
    _FEED["econ_raw"] = len(j.get("economicCalendar") or [])
    out = []
    for e in j.get("economicCalendar", []):
        if (e.get("country") or "").upper() not in ("US", "USA", "UNITED STATES"):
            continue
        imp = (e.get("impact") or "").lower()
        if imp not in ("high", "medium"):
            continue
        ev = e.get("event", "")
        if not any(k in ev.lower() for k in ("cpi", "pce", "ppi", "gdp", "retail", "unemploy",
                                             "payroll", "fomc", "fed", "inflation", "jobless")):
            continue
        try:
            d = date.fromisoformat((e.get("time") or e.get("date") or "")[:10])
        except Exception:
            continue
        out.append({"date": d, "event": ev, "impact": "high" if imp == "high" else "med",
                    "tag": "📈 Econ"})
    return out


def held_tickers() -> set[str]:
    """Earnings-filter ticker set: seed names + watchlist + live flow-relay tickers,
    padded with a static index fallback. Was a live Alpaca/Robinhood holdings read
    (top_tickers + ARIES /api/brokers/robinhood); retired 2026-09-15 — portfolio
    views retired site-wide 2026-09-12, no live holdings feed exists to read."""
    tk = set(SEED_TICKERS) | {"SPY", "QQQ", "IWM", "DIA"}
    try:
        wl = json.loads((Path.home() / ".openclaw" / "data" / "watchlist.json").read_text())
        tk |= {str(t).upper() for t in wl}
    except Exception:
        pass
    j = _get_json("http://localhost:3000/api/firebase-relay", timeout=6)
    if isinstance(j, dict):
        for sig in j.get("signals", []) or []:
            t = str((sig or {}).get("ticker", "")).upper()
            if t:
                tk.add(t)
    return tk


def finnhub_earnings(key: str, start: date, end: date, tickers: set[str]) -> list[dict]:
    url = f"https://finnhub.io/api/v1/calendar/earnings?from={start}&to={end}&token={key}"
    j = _get_json(url)
    if not j:
        return []
    out = []
    for e in j.get("earningsCalendar", []):
        sym = (e.get("symbol") or "").upper()
        if sym not in tickers:
            continue
        try:
            d = date.fromisoformat(e.get("date", ""))
        except Exception:
            continue
        hour = {"bmo": "pre-mkt", "amc": "after close"}.get((e.get("hour") or "").lower(), "")
        out.append({"date": d, "event": f"{sym} earnings {hour}".strip(),
                    "impact": "high", "tag": "💵 Earnings"})
    return out


def build(days: int):
    today = et_today()
    end = today + timedelta(days=days)
    key = finnhub_key()
    events = embedded_macro(today, end)
    official, missing, answered = official_macro(today, end)
    if "jobs" in answered:      # the BLS date replaces the first-Friday guess (wrong when that Friday is a holiday)
        events = [e for e in events if e["tag"] != "📊 Jobs"]
    events += official
    if key:
        events += finnhub_econ(key, today, end)
        events += finnhub_earnings(key, today, end, held_tickers())
    # de-dup (date, first 6 words) and sort
    seen, uniq = set(), []
    for e in sorted(events, key=lambda x: (x["date"], x["impact"] != "high")):
        k = (e["date"], e["event"][:18].lower())
        if k in seen:
            continue
        seen.add(k)
        uniq.append(e)
    return today, uniq, missing


def render(today: date, events: list[dict], t1: bool, missing: list[str] | tuple = ()) -> tuple[str, bool]:
    tom = today + timedelta(days=1)
    t0 = [e for e in events if e["date"] == today]
    t_next = [e for e in events if e["date"] == tom]
    later = [e for e in events if e["date"] > tom]
    high_soon = any(e["impact"] == "high" for e in t0 + t_next)
    L = ["📅 <b>MACRO / EVENT RADAR</b> — " + today.strftime("%a %b %-d")]
    def fmt(e):
        dd = e["date"]
        when = "TODAY" if dd == today else ("TOMORROW" if dd == tom else dd.strftime("%a %b %-d"))
        return f"{e['tag']} <b>{when}</b> — {e['event']}"
    if t0:
        L += ["", "🔴 <b>TODAY:</b>"] + [f"• {fmt(e)}" for e in t0]
    if t_next:
        L += ["", ("⚠️ <b>TOMORROW</b> — prep today:" if t1 else "🟠 <b>TOMORROW:</b>")]
        L += [f"• {fmt(e)}" for e in t_next]
    if later:
        L += ["", f"🗓️ <b>Next {len(later)} ahead:</b>"] + [f"• {fmt(e)}" for e in later[:8]]
    if not events:
        if _FEED["econ_raw"]:
            L += ["", "Clear runway — no scheduled high-impact catalysts in window."]
        else:
            L += ["", "Calendar feed returned nothing — UNAVAILABLE (embedded FOMC/NFP only). "
                      "Verify CPI/PPI/jobless dates manually."]
    if missing:
        L += [""] + [f"⚠️ {x}" for x in missing]
    L += ["", "<i>Heads-up only.</i>"]   # R32 (eval 10-23): the old footer told Mike to size down; no size advice
    return "\n".join(L), high_soon


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--send", action="store_true")
    ap.add_argument("--t1", action="store_true", help="evening T-1 mode (emphasise tomorrow)")
    a = ap.parse_args()
    today, events, missing = build(a.days)
    msg, high = render(today, events, a.t1, missing)
    if not a.send:
        print(msg.replace("<b>", "").replace("</b>", "").replace("<i>", "").replace("</i>", ""))
        print(f"\n[dry-run] would send={'LOUD' if high else 'quiet'} · {len(events)} events", flush=True)
        return
    import hashlib
    state_f = Path.home() / ".openclaw" / "state" / "macro_cal_last.json"
    digest = hashlib.sha1(msg.encode()).hexdigest()
    try:
        last = json.loads(state_f.read_text())
    except Exception:
        last = {}
    if last.get("date") == str(today) and last.get("hash") == digest:
        print("[macro-cal] identical to earlier send today — skipped", flush=True)
        return
    try:
        from lib.notify import tg_push
        fn = tg_push(msg, "trading_command", loud=high,
                     fallback_token_file="telegram_laptopclaude_bot_token")
        print(f"[macro-cal] sent via {fn} (loud={high}, {len(events)} events)", flush=True)
        try:
            state_f.write_text(json.dumps({"date": str(today), "hash": digest}))
        except Exception:
            pass
    except Exception as e:
        print(f"[macro-cal] send FAILED: {e}", flush=True)


if __name__ == "__main__":
    main()
