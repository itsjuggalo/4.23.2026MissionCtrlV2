#!/usr/bin/env python3
"""Watchlist Signals — capytrade-style systematic engine.

You bring the tickers (data/watchlist-tickers.json, editable from the page).
The engine scores each across 6 indicators (EMA20/50, RSI14, MACD, ATR14, ADX14)
into SWING signals (daily bars, ⭐ hi-conviction; no stops/targets, R5) and
DAY signals (1-min momentum, confidence + edge). Writes data/watchlist-signals.json
which the MissionCtrl "Watchlist Signals" page reads.

Read-only / recommendation surface. Auto-execution is a SEPARATE env-gated path
(watchlist_exec.py, OFF by default) — this engine never places orders.

Usage:  watchlist_signals.py [swing|day|all]   (default all)
"""
import json, sys, time
from pathlib import Path

REPO = Path("/AIWorkWSL/web/missionctrl")
WL_FILE = REPO / "data" / "watchlist-tickers.json"
OUT = REPO / "data" / "watchlist-signals.json"
DEFAULT_WL = ["SPY", "QQQ", "NVDA", "TSLA", "AAPL", "AMD", "PLTR", "COIN", "MSTR", "META", "MSFT", "AMZN"]

# capytrade spec
HICONV_SCORE = 8.0        # >= this (of 10) flags ⭐ hi-conviction (their "score >= 60")
MAX_SWING = 25            # cap rows


def load_watchlist():
    for p in (WL_FILE, OUT):
        try:
            j = json.load(open(p))
            wl = j.get("tickers") or j.get("watchlist")
            if wl:
                return [t.upper() for t in wl]
        except Exception:
            pass
    return DEFAULT_WL


def _indicators(df):
    """Return latest EMA20/50, RSI14, MACD hist, ATR14, ADX14 from an OHLCV df."""
    import pandas as pd
    close, high, low = df["Close"].astype(float), df["High"].astype(float), df["Low"].astype(float)
    ema20 = close.ewm(span=20, adjust=False).mean().iloc[-1]
    ema50 = close.ewm(span=50, adjust=False).mean().iloc[-1]
    # RSI14 Wilder
    d = close.diff()
    gain = d.clip(lower=0).ewm(alpha=1/14, adjust=False).mean().iloc[-1]
    loss = (-d.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean().iloc[-1]
    rsi = 100.0 if loss == 0 else 100 - 100 / (1 + gain / loss)
    # MACD 12/26/9 histogram
    macd = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
    hist = (macd - macd.ewm(span=9, adjust=False).mean()).iloc[-1]
    # ATR14 Wilder
    pc = close.shift(1)
    tr = pd.concat([(high - low), (high - pc).abs(), (low - pc).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1/14, adjust=False).mean().iloc[-1]
    # ADX14
    up, dn = high.diff(), -low.diff()
    plus_dm = ((up > dn) & (up > 0)) * up
    minus_dm = ((dn > up) & (dn > 0)) * dn
    atr_s = tr.ewm(alpha=1/14, adjust=False).mean()
    plus_di = 100 * plus_dm.ewm(alpha=1/14, adjust=False).mean() / atr_s
    minus_di = 100 * minus_dm.ewm(alpha=1/14, adjust=False).mean() / atr_s
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, 1e-9)
    adx = dx.ewm(alpha=1/14, adjust=False).mean().iloc[-1]
    return {"last": float(close.iloc[-1]), "ema20": float(ema20), "ema50": float(ema50),
            "rsi": float(rsi), "macd_hist": float(hist), "atr": float(atr), "adx": float(adx),
            "plus_di": float(plus_di.iloc[-1]), "minus_di": float(minus_di.iloc[-1])}


def score_swing(ind):
    """6-indicator confluence → (score 0-10, dir). Long/short by trend alignment."""
    last, e20, e50 = ind["last"], ind["ema20"], ind["ema50"]
    bull = e20 >= e50  # primary trend
    direction = "LONG" if bull else "SHORT"
    pts = 0.0
    # trend stack (EMA20 vs 50, price vs EMA20) — 3 pts
    if bull:
        pts += 1.5 if e20 > e50 else 0
        pts += 1.5 if last > e20 else 0
    else:
        pts += 1.5 if e20 < e50 else 0
        pts += 1.5 if last < e20 else 0
    # MACD histogram agrees — 2 pts
    if (ind["macd_hist"] > 0) == bull:
        pts += 2.0
    # RSI momentum in trend direction (not exhausted) — 2 pts
    rsi = ind["rsi"]
    if bull and 45 <= rsi <= 75: pts += 2.0
    elif (not bull) and 25 <= rsi <= 55: pts += 2.0
    elif (bull and rsi > 75) or ((not bull) and rsi < 25): pts += 0.5  # extended
    # ADX trend strength — 2 pts (DI must agree with direction)
    adx = ind["adx"]
    di_ok = (ind["plus_di"] > ind["minus_di"]) == bull
    if di_ok:
        pts += 2.0 if adx >= 30 else 1.2 if adx >= 20 else 0.4
    # ATR sanity (tradeable volatility) — 1 pt
    if ind["atr"] > 0 and last > 0 and (ind["atr"] / last) <= 0.12:
        pts += 1.0
    return round(min(10.0, pts), 1), direction


def _rh_daily_df(ticker, days=84, _fetch=None):
    """Last ~120 calendar days (~84 sessions) of Robinhood daily bars as a yfinance-shaped OHLCV frame (shared loader
    lib/daily_bars). None when Robinhood does not answer (caller falls back to Yahoo, labelled)."""
    import pandas as pd
    try:
        if _fetch is None:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from lib.daily_bars import fetch_daily as _fetch
        rows, src = _fetch([ticker], days=days, workers=1)
    except Exception:
        return None
    bs = rows.get(ticker)
    if not bs or not str(src.get(ticker, "")).lower().startswith("robinhood"):
        return None
    return pd.DataFrame({"Open": [b["o"] for b in bs], "High": [b["h"] for b in bs], "Low": [b["l"] for b in bs],
                         "Close": [b["c"] for b in bs], "Volume": [b["v"] for b in bs]},
                        index=pd.DatetimeIndex([pd.Timestamp(b["t"][:10]) for b in bs]))


def _fundamentals(ticker):
    """Today's open/high/low/volume + market_date from Robinhood fundamentals/<SYM>/ (read-only keeper token, never printed).
    None on any failure."""
    import urllib.request
    tok = Path.home() / ".openclaw" / "secrets" / "robinhood-brokerage-token.txt"
    try:
        req = urllib.request.Request(f"https://api.robinhood.com/fundamentals/{ticker.upper()}/",
                                     headers={"Authorization": "Bearer " + tok.read_text().strip(), "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as r:
            f = json.load(r)
        return {"market_date": f.get("market_date"), **{k: float(f[k]) for k in ("open", "high", "low", "volume")}}
    except Exception:
        return None


def _with_partial(df, ticker, now=None, _quote=None, _is_open=None, _fund=None):
    """During the regular session Robinhood's daily series ends at the PRIOR session (today's bar posts hours after 16:00),
    so score/direction/entry would use yesterday's close. Append today's PARTIAL bar from the quote.v1 price - only while the
    market calendar says the regular session is open now (holidays/early closes via pipeline/market_clock; never weekday +
    16:00), the series stops before today, and the quote's own as_of is today. After 16:00 nothing is appended: Robinhood's
    last trade is the pre-auction print, not the official close (DATA_SOURCES.md), so the series ends at the prior session.
    Returns (df, partial_label_or_None)."""
    import pandas as pd
    from datetime import datetime
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    now = now or datetime.now(et)
    try:
        if _is_open is None:
            sys.path.insert(0, "/AIWorkWSL/web/missionctrl")
            from pipeline.market_clock import clock as _mc
            _is_open = _mc.is_open
        if not _is_open(now) or df.index[-1].date() >= now.date():
            return df, None
        if _quote is None:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import price_guard
            def _quote(t):
                q = (price_guard.QC.get_canonical_quotes([t]) or [None])[0] or {}
                ok = (q.get("source") or {}).get("provider") == "robinhood" and q.get("price") is not None and q.get("as_of")
                return (float(q["price"]), str(q["as_of"])) if ok else None
        got = _quote(ticker)
        if not got or datetime.fromisoformat(got[1]).astimezone(et).date() != now.date():
            return df, None
        px, as_of = got
        f = (_fund or _fundamentals)(ticker)
        if f and f.get("market_date") == now.date().isoformat():
            o, hi, lo, v, how = f["open"], max(f["high"], px), min(f["low"], px), f["volume"], "O/H/L/V from fundamentals"
        else:   # fundamentals failed or are not today's: flat bar (understates ATR/ADX) - said in the label
            o = hi = lo = px; v = 0.0; how = "FLAT bar (fundamentals unavailable: ATR/ADX understated)"
        row = pd.DataFrame({"Open": [o], "High": [hi], "Low": [lo], "Close": [px], "Volume": [v]},
                           index=pd.DatetimeIndex([pd.Timestamp(now.date())]))
        return pd.concat([df, row]), f"partial today bar, close quote.v1 {as_of[11:16]} ET, {how}"
    except Exception:
        return df, None


def _expected_session(now=None):
    """The session whose bar a run NOW should be computed on: today from that day's session close on a trading day (13:00 on an
    early-close day, from the market calendar), else the previous trading day."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    sys.path.insert(0, "/AIWorkWSL/web/missionctrl")
    from pipeline.market_clock import clock as mc
    now = now or datetime.now(ZoneInfo("America/New_York"))
    d = now.date()
    return d if (mc.is_trading_day(d) and now >= mc.session_close(d)) else mc.previous_trading_day(d)


def swing_signals(tickers):
    import yfinance as yf
    out = []
    for t in tickers:
        try:
            df, src = _rh_daily_df(t), "Robinhood daily"
            part = None
            if df is not None:
                df, part = _with_partial(df, t)
                src = f"Robinhood daily + {part}" if part else f"Robinhood daily, last bar {df.index[-1].date()}"
            if df is not None and part is None:
                try:   # rule 24: a post-close run needs the session that just closed; Robinhood's bar posts ~hours later
                    if df.index[-1].date() < _expected_session():
                        df = None
                        src = "Yahoo daily (not Robinhood: its bar for the just-closed session has not posted)"
                except Exception:
                    pass
            if df is None:   # Robinhood did not answer: Yahoo daily, labelled "not Robinhood" on the row
                df = yf.Ticker(t).history(period="120d", interval="1d").dropna()
                src = src if src.startswith("Yahoo") else "Yahoo daily (not Robinhood)"
            if len(df) < 50:
                continue
            ind = _indicators(df)
            score, direction = score_swing(ind)
            if score < 5.0:
                continue  # only fire qualifying setups (capytrade: "math checks out")
            hiconv = score >= HICONV_SCORE
            entry = round(ind["last"], 2)
            out.append({"symbol": t, "dir": direction, "score": score, "entry": entry,
                        "hiConv": hiconv, "src": src})
        except Exception as e:
            print(f"  swing {t}: {e}", file=sys.stderr)
    out.sort(key=lambda r: r["score"], reverse=True)
    return out[:MAX_SWING]


def day_signals(tickers):
    """1-min momentum read → conf(0-100) + edge%. Status=WATCHING (no positions; auto-exec off).
    KEPT ON YAHOO (RH switch 2026-12-07): Robinhood serves no 1-minute bars (5-minute minimum), and the read below is defined
    on 1-minute bars; rows are labelled "Yahoo 1m (not Robinhood)"."""
    import yfinance as yf
    out = []
    for t in tickers:
        try:
            df = yf.Ticker(t).history(period="2d", interval="1m").dropna()
            if len(df) < 60:
                continue
            ind = _indicators(df)  # indicators on 1-min bars
            last, e20 = ind["last"], ind["ema20"]
            bull = ind["macd_hist"] > 0 and last >= e20
            direction = "LONG" if bull else "SHORT"
            rsi = ind["rsi"]
            # confidence: how many of 4 lenses align, scaled by trend strength (ADX).
            # Continuous so it spreads ~45-95 instead of saturating at 100.
            aligned = sum([
                (last >= e20) == bull,
                (ind["macd_hist"] > 0) == bull,
                (ind["plus_di"] > ind["minus_di"]) == bull,
                (bull and 45 <= rsi <= 80) or ((not bull) and 20 <= rsi <= 55),
            ])
            conf = int(min(97, round((aligned / 4) * 58 + min(38, ind["adx"]))))
            if conf < 60:
                continue
            # edge%: recent 15-min momentum magnitude
            recent = df["Close"].astype(float)
            edge = abs(round((recent.iloc[-1] / recent.iloc[-15] - 1) * 100, 2)) if len(recent) >= 15 else 0.0
            out.append({"symbol": t, "dir": direction, "conf": conf, "edge": edge,
                        "entry": round(last, 2), "status": "WATCHING", "src": "Yahoo 1m (not Robinhood: no 1-minute bars)"})
        except Exception as e:
            print(f"  day {t}: {e}", file=sys.stderr)
    out.sort(key=lambda r: r["conf"], reverse=True)
    return out


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "all"
    wl = load_watchlist()
    prev = {}
    try: prev = json.load(open(OUT))
    except Exception: pass
    swing = swing_signals(wl) if mode in ("swing", "all") else prev.get("swing", [])
    day = day_signals(wl) if mode in ("day", "all") else prev.get("day", [])
    auto = (Path.home() / ".openclaw" / "workspace" / "state" / "watchlist_exec_ARMED").exists()
    OUT.write_text(json.dumps({
        "watchlist": wl, "swing": swing, "day": day,
        "execLog": prev.get("execLog", []),
        "mode": {"swingDrop": "3:10 PM ET", "dayFlat": "3:45 PM ET", "autoExec": auto},
    }))
    print(f"WROTE {OUT} — {len(swing)} swing, {len(day)} day signals (autoExec={auto})")


if __name__ == "__main__":
    main()
