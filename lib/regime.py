#!/usr/bin/env python3
"""regime.py — lightweight market-regime read (VIX + SPY trend + BTC).

A cheap, honest heuristic the command-center embed and the bot's sidebar presence
both consume so they speak one language: RISK-ON / NEUTRAL / RISK-OFF. Not a
forecast — just "what kind of tape is this right now" so flow gets the right
benchmark. SPY/VIX from Robinhood (quote.v1 + lib/rh_daily bars; Yahoo only as a labelled fallback);
BTC stays Yahoo (crypto: doctrine says Coinbase, not changed here). 90s file cache so the 2-3 min loops don't
hammer it. Never raises; returns a NEUTRAL stub on any failure.

  regime() -> {state, emoji, label, vix, spy_chg, spy_slope, btc_chg, line}
"""
from __future__ import annotations

import json
import time
from pathlib import Path

CACHE = Path("/tmp/mc_regime_cache.json")
TTL = 90  # seconds


def _stub() -> dict:
    return {"state": "NEUTRAL", "emoji": "🟡", "label": "NEUTRAL",
            "vix": None, "spy_chg": None, "spy_slope": None, "btc_chg": None,
            "line": "Regime: NEUTRAL (no data)"}


def _rh_quote(sym: str):
    """(price, pct change vs prior regular close, provider) from quote.v1 (Robinhood first). (None, None, None) on failure."""
    try:
        import price_guard
        q = (price_guard.QC.get_canonical_quotes([sym]) or [None])[0] or {}
        if q.get("price") is None:
            return None, None, None
        return float(q["price"]), (q.get("change") or {}).get("pct"), (q.get("source") or {}).get("provider")
    except Exception:
        return None, None, None


def _spy_slope(price):
    """% move across the last 10 daily closes. Robinhood daily bars end at the last COMPLETED session until hours after
    the close, so today's quote is appended as the newest point when the series stops before today (the old Yahoo
    series carried today's partial bar)."""
    import datetime as _dt
    from zoneinfo import ZoneInfo
    from lib import rh_daily
    df, _src = rh_daily.daily("SPY", "1mo")
    closes = [float(x) for x in df["Close"].tolist()]
    if price is not None and df.index[-1].date() < _dt.datetime.now(ZoneInfo("America/New_York")).date():
        closes.append(float(price))
    closes = closes[-10:]
    return (closes[-1] - closes[0]) / closes[0] * 100 if len(closes) >= 2 and closes[0] else 0.0


def _compute() -> dict:
    import yfinance as yf   # BTC-USD only (crypto: Yahoo here, doctrine says Coinbase; not changed) + labelled fallbacks

    def _chg(sym, period="2d", interval="1d"):
        h = yf.Ticker(sym).history(period=period, interval=interval)
        if len(h) < 2:
            return None, None
        prev = float(h["Close"].iloc[-2])
        last = float(h["Close"].iloc[-1])
        return last, ((last - prev) / prev * 100 if prev else 0.0)

    # SPY: Robinhood quote.v1 for last + day change; 10 daily closes (Robinhood) for slope. Yahoo only if both fail.
    spy_last, spy_chg, _prov = _rh_quote("SPY")
    try:
        spy_slope = _spy_slope(spy_last)
    except Exception:
        spy_slope = 0.0
    if spy_last is None or spy_chg is None:   # Yahoo, not Robinhood: quote.v1 gave no SPY price/change
        y_last, y_chg = _chg("SPY")
        spy_last = spy_last if spy_last is not None else y_last
        spy_chg = spy_chg if spy_chg is not None else y_chg

    vix_last = None
    try:   # VIX: Robinhood's index first (DECISIONS R48); Yahoo ^VIX is the backup
        import price_guard
        rq = price_guard.index_quote("^VIX")
        if rq and rq["source"] == "Robinhood index":
            vix_last = rq["price"]
    except Exception:
        pass
    if vix_last is None:
        vix_last, _ = _chg("^VIX")
    _, btc_chg = _chg("BTC-USD")

    # ── classify ──
    vix = vix_last if vix_last is not None else 17.0
    sc = spy_chg if spy_chg is not None else 0.0
    sl = spy_slope if spy_slope is not None else 0.0

    score = 0
    score += 1 if vix < 16 else (-1 if vix > 22 else 0)
    score += 1 if sc > 0.2 else (-1 if sc < -0.8 else 0)
    score += 1 if sl > 0.5 else (-1 if sl < -1.5 else 0)

    if score >= 2:
        state, emoji, label = "RISK-ON", "🟢", "RISK-ON"
    elif score <= -2:
        state, emoji, label = "RISK-OFF", "🔴", "RISK-OFF"
    else:
        state, emoji, label = "NEUTRAL", "🟡", "NEUTRAL"

    bits = []
    if spy_last is not None:
        bits.append(f"SPY {spy_last:,.0f} ({sc:+.1f}%)")
    if vix_last is not None:
        bits.append(f"VIX {vix_last:.1f}")
    if btc_chg is not None:
        bits.append(f"BTC {btc_chg:+.1f}%")
    line = f"{label} · " + " · ".join(bits) if bits else f"{label}"

    return {"state": state, "emoji": emoji, "label": label,
            "vix": round(vix_last, 1) if vix_last is not None else None,
            "spy_chg": round(sc, 2), "spy_slope": round(sl, 2),
            "btc_chg": round(btc_chg, 2) if btc_chg is not None else None,
            "line": line}


def regime(force: bool = False) -> dict:
    if not force:
        try:
            c = json.loads(CACHE.read_text())
            if time.time() - c.get("_ts", 0) < TTL:
                return c["data"]
        except Exception:
            pass
    try:
        data = _compute()
    except Exception:
        data = _stub()
    try:
        CACHE.write_text(json.dumps({"_ts": time.time(), "data": data}))
    except Exception:
        pass
    return data


if __name__ == "__main__":
    print(json.dumps(regime(force=True), indent=2))
