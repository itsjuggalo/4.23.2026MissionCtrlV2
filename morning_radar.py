#!/usr/bin/env python3
"""morning_radar.py — 9:12 ET "big move THIS morning?" radar (advisory-only, P0 2026-07-07).

The evening pre_breakout_scan (17:30) finds coiled springs for TOMORROW; this answers
"which spring is firing TODAY, before the open?" using the signals that actually lead
a big day (premarket volume anomaly + gap) filtered by posture (EMA20/50 + MACD
histogram inflection — confirmation, not triggers, per Mike's coaching doctrine).

Universe = latest evening scan picks (scan_history) + CORE stocks. The holdings leg
(coach_verdicts.json) was removed 2026-10-23: holdings views were retired 2026-09-12 (archive + restore line:
/AIWorkWSL/archive/2026-10-23-retired/holdings-legs/README.md). Stocks only (premarket is a stock concept; crypto
is covered 24/7 by btc_desk + coach alerts).

Scoring (explainable, 0-20+):
  premarket vol ratio vs prior premarkets  ->  3 x min(ratio, 6)   (the tell)
  gap % vs prior close                     ->  1.5 x min(|gap|, 6) (the confirmation)
  reclaim/lose EMA20 premarket             ->  +3                  (coil trigger)
  MACD hist rising 3d & near zero-cross    ->  +2                  (about to turn)
  tight coil yesterday (range < 0.6xATR)   ->  +2                  (spring loaded)

Cron: 12 9 * * 1-5 -> --send (>> ~/logs/missionctrl/coach.log). Never raises.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import traceback
from datetime import datetime, time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
HOME = Path.home()
DB = HOME / "portfolio" / "mike.sqlite"
TG_FLEET = HOME / "scripts" / "tg_fleet.py"
TG_FN = "trading_command"
CORE_STOCKS = ["QQQ", "IBIT"]
MAX_UNIVERSE = 35


def tg(msg: str) -> None:
    try:
        subprocess.run([sys.executable, str(TG_FLEET), "send", TG_FN, msg],
                       capture_output=True, timeout=30)
    except Exception:
        pass


def now_et() -> datetime:
    return datetime.now(tz=ET)


def universe() -> dict[str, str]:
    """symbol -> tag (scan|core). Stocks only."""
    uni: dict[str, str] = {}
    for s in CORE_STOCKS:
        uni[s] = "core"
    # 2026-10-23 (standard #4): scan_history carries a max age (fact_policies factor_daily); it stopped 2026-09-11, so
    # it does not feed the radar now. The holdings leg is gone (retired data; see the module docstring).
    try:
        import state_guard as SG
    except Exception:  # noqa: BLE001 — no age check = core list only (fail closed)
        return dict(list(uni.items())[:MAX_UNIVERSE])
    try:
        import sqlite3
        if not SG.sqlite_status(DB, "SELECT MAX(scanned_at) FROM scan_history", "factor_daily").ok:
            return dict(list(uni.items())[:MAX_UNIVERSE])
        con = sqlite3.connect(str(DB))
        rows = con.execute(
            "SELECT symbol FROM scan_history WHERE scanned_at = "
            "(SELECT MAX(scanned_at) FROM scan_history) ORDER BY score DESC LIMIT 10"
        ).fetchall()
        con.close()
        for (s,) in rows:
            uni.setdefault(s, "scan")
    except Exception:
        pass
    return dict(list(uni.items())[:MAX_UNIVERSE])


def ema(series, span: int):
    return series.ewm(span=span, adjust=False).mean()


def daily_posture(daily) -> dict[str, dict]:
    """Per symbol: ema20/50, macd hist last 3, ATR, yesterday range/close.
    Uses bars strictly BEFORE today (ET) so 'close' = prior session even if today's
    partial/final bar is already in the frame (correct at any run hour)."""
    out: dict[str, dict] = {}
    today = now_et().date()
    keep = [d for d in daily.index if d.date() < today]
    daily = daily.loc[keep]
    closes = daily["Close"]
    highs, lows = daily["High"], daily["Low"]
    for sym in closes.columns:
        try:
            c = closes[sym].dropna()
            if len(c) < 40:
                continue
            e20, e50 = ema(c, 20), ema(c, 50)
            macd = ema(c, 12) - ema(c, 26)
            hist = macd - ema(macd, 9)
            h3 = [float(x) for x in hist.iloc[-3:]]
            hi, lo = highs[sym].dropna(), lows[sym].dropna()
            tr = (hi - lo).iloc[-15:]
            atr = float(tr.mean()) if len(tr) else 0.0
            out[sym] = {
                "close": float(c.iloc[-1]), "ema20": float(e20.iloc[-1]),
                "ema50": float(e50.iloc[-1]), "hist3": h3, "atr": atr,
                "yrange": float(hi.iloc[-1] - lo.iloc[-1]) if len(hi) else 0.0,
            }
        except Exception:
            continue
    return out


RH_TOKEN = HOME / ".openclaw" / "secrets" / "robinhood-brokerage-token.txt"   # keeper's read-only token
SRC_RH = "Robinhood ext-hours 5m bars"
SRC_YF = "yfinance prepost 1m (not Robinhood)"


def rh_pm_volumes(symbols: list[str], batch: int = 50) -> dict[str, dict]:
    """symbol -> {pm_vol (today 04:00-09:29 ET), pm_base (median of prior premarkets), pm_last} from Robinhood
    `marketdata/historicals` 5-minute bars, bounds=extended, span=week (read-only; replaces the Alpaca IEX leg
    2026-10-23). {} on any failure -> the yfinance prepost frame stands, labelled not Robinhood."""
    import urllib.request
    if not RH_TOKEN.exists():
        return {}
    today = now_et().date()
    out: dict[str, dict] = {}
    for i in range(0, len(symbols), batch):
        path = (f"marketdata/historicals/?symbols={','.join(symbols[i:i + batch])}"
                "&interval=5minute&span=week&bounds=extended")
        try:
            req = urllib.request.Request("https://api.robinhood.com/" + path,
                                         headers={"Authorization": "Bearer " + RH_TOKEN.read_text().strip(),
                                                  "Accept": "application/json"})
            results = json.loads(urllib.request.urlopen(req, timeout=20).read()).get("results") or []
        except Exception:
            continue
        for res in results:
            days: dict = {}
            last = None
            for h in (res or {}).get("historicals") or []:
                if h.get("interpolated"):
                    continue
                t = datetime.fromisoformat(h["begins_at"].replace("Z", "+00:00")).astimezone(ET)
                if dtime(4, 0) <= t.time() < dtime(9, 30):
                    days[t.date()] = days.get(t.date(), 0.0) + float(h.get("volume") or 0)
                    if t.date() == today:
                        last = float(h["close_price"])
            prior = sorted(v for d, v in days.items() if d != today and v > 0)
            if res.get("symbol") and days:
                out[res["symbol"]] = {"pm_vol": days.get(today, 0.0),
                                      "pm_base": prior[len(prior) // 2] if prior else 0.0, "pm_last": last}
    return out


def premarket_stats(intraday, symbols: list[str]) -> dict[str, dict]:
    """Per symbol: today's premarket (04:00-09:29 ET) last price + vol, vs prior-day
    premarket median vol from the same 1m prepost frame."""
    import pandas as pd  # noqa: F401
    out: dict[str, dict] = {}
    try:
        idx = intraday.index.tz_convert(ET)
    except Exception:
        return out
    today = now_et().date()
    pm_mask = [(dtime(4, 0) <= t.time() < dtime(9, 30)) for t in idx]
    for sym in symbols:
        try:
            vol = intraday["Volume"][sym]
            px = intraday["Close"][sym]
            pm_v = vol[pm_mask]
            pm_p = px[pm_mask]
            days = {}
            for t, v in pm_v.dropna().items():
                days.setdefault(t.tz_convert(ET).date(), []).append(float(v))
            today_vol = sum(days.get(today, [])) or 0.0
            prior = sorted(sum(vs) for d, vs in days.items() if d != today and sum(vs) > 0)
            base = prior[len(prior) // 2] if prior else 0.0
            pm_today_px = pm_p.dropna()
            pm_today_px = pm_today_px[[t.tz_convert(ET).date() == today for t in pm_today_px.index]]
            last_pm = float(pm_today_px.iloc[-1]) if len(pm_today_px) else None
            out[sym] = {"pm_vol": today_vol, "pm_base": base,
                        "ratio": (today_vol / base) if base > 0 else 0.0,
                        "pm_last": last_pm}
        except Exception:
            continue
    return out


SRC_POSTURE_RH = "Robinhood daily"


def rh_daily_frame(symbols: list[str], _fetch=None):
    """Daily bars for the posture math from Robinhood (shared loader lib/daily_bars -> missionctrl bars.get_bars), shaped like
    yf.download(group_by="column"): (Open|High|Low|Close|Volume, SYM) columns, naive session-date index. Returns
    (frame or None, symbols Robinhood served). Closes are split-adjusted RAW (yfinance auto_adjust also folded dividends in).
    A symbol the loader answers from a non-Robinhood source is left out so the caller can label its fallback."""
    import pandas as pd
    try:
        if _fetch is None:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from lib.daily_bars import fetch_daily as _fetch
        rows, src = _fetch(symbols, days=90, workers=1)
    except Exception as e:  # noqa: BLE001
        print(f"[morning_radar] Robinhood daily bars unavailable ({type(e).__name__}): yfinance fallback, not Robinhood", flush=True)
        return None, set()
    cols, served = {}, set()
    for sym, bs in rows.items():
        if not bs or not str(src.get(sym, "")).lower().startswith("robinhood"):
            continue
        idx = pd.DatetimeIndex([pd.Timestamp(b["t"][:10]) for b in bs])
        for fld, k in (("Open", "o"), ("High", "h"), ("Low", "l"), ("Close", "c"), ("Volume", "v")):
            cols[(fld, sym)] = pd.Series([b[k] for b in bs], index=idx)
        served.add(sym)
    if not cols:
        return None, set()
    return pd.DataFrame(cols), served


POSTURE_SRC = {"label": SRC_POSTURE_RH}


def build_signals() -> tuple[list[dict], int]:
    import pandas as pd
    import yfinance as yf
    uni = universe()
    syms = sorted(uni)
    daily, served = rh_daily_frame(syms)
    rest = [s for s in syms if s not in served]
    POSTURE_SRC["label"] = SRC_POSTURE_RH if not rest else (
        "yfinance daily (not Robinhood)" if not served else f"{SRC_POSTURE_RH} + yfinance daily for {len(rest)} (not Robinhood)")
    if rest:   # Robinhood did not serve these: Yahoo daily, labelled in the card footer
        yd = yf.download(" ".join(rest), period="4mo", interval="1d",
                         progress=False, threads=True, group_by="column", auto_adjust=True)
        if len(rest) == 1 and not isinstance(yd.columns, pd.MultiIndex):
            yd.columns = pd.MultiIndex.from_product([yd.columns, rest])
        yd.index = yd.index.tz_localize(None) if getattr(yd.index, "tz", None) else yd.index
        daily = yd if daily is None else pd.concat([daily, yd], axis=1)
    intra = yf.download(" ".join(syms), period="5d", interval="1m", prepost=True,
                        progress=False, threads=True, group_by="column", auto_adjust=True)
    posture = daily_posture(daily)
    pm = premarket_stats(intra, syms)
    for m in pm.values():
        m["src"] = SRC_YF
    for sym, av in rh_pm_volumes(syms).items():   # Robinhood first; yfinance prepost stays as the labelled fallback
        m = pm.setdefault(sym, {"pm_vol": 0.0, "pm_base": 0.0, "ratio": 0.0, "pm_last": None})
        m["src"] = SRC_RH
        m["pm_vol"], m["pm_base"] = av["pm_vol"], av["pm_base"]
        if av["pm_last"] is not None:
            m["pm_last"] = av["pm_last"]
        if av["pm_base"] > 0:
            m["ratio"] = av["pm_vol"] / av["pm_base"]
        else:
            m["ratio"] = 1.0 if av["pm_vol"] > 0 else 0.0  # traded premarket, no baseline — neutral
    rows: list[dict] = []
    for sym in syms:
        p, m = posture.get(sym), pm.get(sym)
        if not p or not m:
            continue
        ref = m["pm_last"] if m["pm_last"] else p["close"]
        gap = 100.0 * (ref - p["close"]) / p["close"] if p["close"] else 0.0
        score, why = 0.0, []
        if m["ratio"] >= 1.5:
            score += 3 * min(m["ratio"], 6)
            why.append(f"PM vol {m['ratio']:.1f}x")
        if abs(gap) >= 1.0:
            score += 1.5 * min(abs(gap), 6)
            why.append(f"gap {gap:+.1f}%")
        if p["close"] < p["ema20"] <= ref or (ref >= p["ema20"] and abs(ref - p["ema20"]) / p["ema20"] < 0.01 <= m["ratio"]):
            score += 3
            why.append("reclaiming EMA20")
        elif p["close"] > p["ema20"] > ref:
            score += 3
            why.append("LOSING EMA20")
        h = p["hist3"]
        if len(h) == 3 and h[0] < h[1] < h[2] and h[2] < 0 and p["atr"] and abs(h[2]) < 0.15 * p["atr"]:
            score += 2
            why.append("MACD hist rising toward cross")
        if p["atr"] and p["yrange"] < 0.6 * p["atr"]:
            score += 2
            why.append("coiled (tight day)")
        rows.append({"sym": sym, "tag": uni[sym], "score": round(score, 1), "src": m.get("src", SRC_YF),
                     "gap": round(gap, 1), "ratio": round(m["ratio"], 1),
                     "why": why, "ema20": p["ema20"], "close": p["close"]})
    rows.sort(key=lambda r: -r["score"])
    return rows, len(syms)


def card(rows: list[dict], nsyms: int, top: int) -> str:
    ts = now_et().strftime("%Y-%m-%d %H:%M ET")
    hot = [r for r in rows[:top] if r["score"] >= 4]
    lines = [f"📡 MORNING RADAR — {ts} ({nsyms} names)"]
    if not hot:
        lines.append("😴 quiet morning — no name shows unusual premarket volume/gap. "
                     "Don't force a trade today.")
    for r in hot:
        tag = {"scan": "🌙 last-night pick", "core": "🏛 core"}[r["tag"]]
        lines.append(f"• *{r['sym']}* [{r['score']}] {tag} — " + " · ".join(r["why"]))
    if hot:
        lines.append("Rules: no chase >+15%/5d. Momentum observation only.")
    srcs = sorted({r["src"] for r in rows})
    if srcs:
        lines.append("PM volume/price: " + " + ".join(srcs) + " · posture: " + POSTURE_SRC["label"])
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--send", action="store_true")
    ap.add_argument("--top", type=int, default=5)
    args = ap.parse_args()
    try:
        rows, nsyms = build_signals()
        msg = card(rows, nsyms, args.top)
        print(msg)
        if args.send:
            tg(msg)
        print(f"[morning_radar] {now_et():%Y-%m-%d %H:%M ET} — scored {len(rows)}/{nsyms}, "
              f"sent={args.send}", flush=True)
    except Exception:
        print(f"[morning_radar] FAILED {now_et():%Y-%m-%d %H:%M ET}\n{traceback.format_exc()}",
              flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
