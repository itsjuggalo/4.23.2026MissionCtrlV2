"""rh_daily.py — the ONE Robinhood daily-bar reader for ~/scripts/lib and ~/scripts/trade_charts + real_coach
(Mike 2026-12-07: "Switch all sources using yahoo to robinhood").

GET api.robinhood.com/marketdata/historicals/ with the rh-session-keeper READ-ONLY token (never logged, never in
argv or URLs). Same endpoint and parsing rules as missionctrl pipeline/decision/lib/rh_bars.py:
split-adjusted, regular session, consolidated volume (= Yahoo's daily volume), interpolated filler rows dropped.
Batch form (`?symbols=A,B,..`, <= 75 per call) is called in sequence, never one call per symbol in a loop.

Frames look like yfinance's: index = session date 00:00 America/New_York (tz-aware), columns Open High Low Close
Volume (raw OHLC: split-adjusted, dividends NOT applied == yfinance auto_adjust=False).
The bar for today posts HOURS after 16:00 ET: until then the series ends at the previous session. Anything that
needs the live price reads quote.v1 / price_guard, not this module.

Yahoo stays only as a labelled fallback: every result carries a source label, "Robinhood daily bars (last bar
MM-DD)" or "Yahoo daily bars (not Robinhood: <why>)". A missing Robinhood answer never silently becomes Yahoo.
NOT served by Robinhood (callers keep Yahoo + comment): intraday history beyond ~5 sessions (5m) / 3 months (1h),
consolidated intraday volume, VIX3M/VIX9D/VVIX/SOX, yields, DXY, futures, FX, crypto, ETF holdings, dividend-adjusted closes.
"""
from __future__ import annotations

import json
import re
import sys
import urllib.request
from pathlib import Path

import pandas as pd

TOKEN = Path.home() / ".openclaw/secrets/robinhood-brokerage-token.txt"
BASE = "https://api.robinhood.com/"
BATCH = 75
_SYM = re.compile(r"^[A-Z][A-Z0-9.]{0,9}$")
MC = "/AIWorkWSL/web/missionctrl"
ET = "America/New_York"
COLS = ["Open", "High", "Low", "Close", "Volume"]


def rh_sym(sym: str) -> str:
    """Yahoo spelling (BRK-B) -> Robinhood spelling (BRK.B)."""
    return sym.upper().replace("-", ".")


def _get_json(path: str, timeout: int = 20):
    """GET one read-only marketdata path. Raises on any failure (callers label the fallback)."""
    tok = TOKEN.read_text().strip()
    req = urllib.request.Request(BASE + path, headers={"Authorization": "Bearer " + tok, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def parse(rows: list[dict]) -> pd.DataFrame:
    """Robinhood historicals rows -> Yahoo-shaped frame. Interpolated (gap-fill) rows dropped."""
    out = []
    for r in rows or []:
        if r.get("interpolated"):
            continue
        try:
            out.append({"t": pd.Timestamp(r["begins_at"][:10]).tz_localize(ET), "Open": float(r["open_price"]),
                        "High": float(r["high_price"]), "Low": float(r["low_price"]),
                        "Close": float(r["close_price"]), "Volume": float(r.get("volume") or 0)})
        except (KeyError, TypeError, ValueError):
            continue
    if not out:
        return pd.DataFrame(columns=COLS, index=pd.DatetimeIndex([], tz=ET))
    return pd.DataFrame(out).set_index("t").sort_index()[COLS]


def _rows_for(period: str) -> int:
    m = re.fullmatch(r"(\d+)(d|wk|mo|y)", (period or "1y").strip().lower())
    if period == "max" or not m:
        return 1300
    n, u = int(m.group(1)), m.group(2)
    return n * {"d": 1, "wk": 5, "mo": 21, "y": 252}[u]


def _span(period: str) -> str:
    return "year" if _rows_for(period) <= 240 else "5year"


def _trim(df: pd.DataFrame, period: str) -> pd.DataFrame:
    return df.tail(_rows_for(period))


def label(df: pd.DataFrame) -> str:
    return f"Robinhood daily bars (last bar {df.index[-1]:%m-%d})"


def fetch_many(symbols, period: str = "1y", _get=None) -> dict[str, pd.DataFrame]:
    """Robinhood daily bars for many symbols via the batch endpoint, sequential <= 75 per call. Only symbols
    Robinhood answered with >= 1 real bar are returned. Never raises: a failed batch just leaves its symbols out."""
    get = _get or _get_json
    syms = sorted({rh_sym(s) for s in symbols if _SYM.match(rh_sym(s))})
    out: dict[str, pd.DataFrame] = {}
    span = _span(period)
    for i in range(0, len(syms), BATCH):
        chunk = syms[i:i + BATCH]
        try:
            res = get(f"marketdata/historicals/?symbols={','.join(chunk)}&interval=day&span={span}&bounds=regular")
        except Exception:  # noqa: BLE001 — the caller labels the fallback
            continue
        for item in (res or {}).get("results") or []:
            df = parse((item or {}).get("historicals"))
            if len(df) and item.get("symbol"):
                out[item["symbol"]] = _trim(df, period)
    return out


def index_daily(symbol: str, period: str = "1y") -> pd.DataFrame | None:
    """Cash index (VIX, SPX, NDX, XSP, DJX) daily bars through missionctrl's cross-checked reader
    (pipeline.intel.index_xcheck: 2 of 549 RH VIX bars were wrong, the check fixes them). No volume column value (NaN)."""
    try:
        if MC not in sys.path:
            sys.path.insert(0, MC)
        from pipeline.decision.lib import rh_bars
        r = rh_bars.index_daily_bars(symbol, ET)
    except Exception:  # noqa: BLE001
        return None
    if not r:
        return None
    d = r[0]
    df = pd.DataFrame({"Open": d["o"].values, "High": d["h"].values, "Low": d["l"].values,
                       "Close": d["c"].values, "Volume": d["v"].values}, index=pd.DatetimeIndex(d["t"]))
    return _trim(df, period) if len(df) else None


def _yahoo_daily(symbol: str, period: str) -> pd.DataFrame:
    import yfinance as yf   # fallback only: labelled "Yahoo ... not Robinhood" by the caller
    df = yf.Ticker(symbol).history(period=period, interval="1d", auto_adjust=False)
    if df is None or df.empty:
        raise ValueError(f"no data for {symbol}")
    return df[COLS].dropna()


def daily(symbol: str, period: str = "1y", _get=None, _yahoo=None) -> tuple[pd.DataFrame, str]:
    """(frame, source label). Robinhood first; on any Robinhood failure the labelled Yahoo daily series.
    Raises ValueError only when BOTH fail (message names both)."""
    why = ""
    try:
        if symbol.upper().lstrip("^") in ("VIX", "SPX", "NDX", "XSP", "DJX") or symbol.startswith("^"):
            df = index_daily(symbol.lstrip("^"), period)
            if df is not None and len(df):
                return df, "Robinhood index daily bars (cross-checked), last bar " + f"{df.index[-1]:%m-%d}"
            why = "Robinhood index bars unavailable"
        else:
            got = (fetch_many([symbol], period, _get=_get) or {}).get(rh_sym(symbol))
            if got is not None and len(got):
                return got, label(got)
            why = "Robinhood returned no daily bars"
    except Exception as e:  # noqa: BLE001
        why = f"Robinhood failed ({type(e).__name__})"
    try:
        df = (_yahoo or _yahoo_daily)(symbol, period)
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"no daily bars for {symbol}: {why}; Yahoo failed ({type(e).__name__})") from e
    return df, f"Yahoo daily bars (not Robinhood: {why})"


def daily_many(symbols, period: str = "1y", _get=None, _yahoo_many=None) -> tuple[dict[str, pd.DataFrame], dict[str, str]]:
    """Batch form of daily(): one Robinhood batch pass, then ONE Yahoo batch download for the symbols Robinhood
    did not answer (each labelled). Returns ({SYM: frame}, {SYM: source label}); keys use the caller's spelling."""
    syms = list(dict.fromkeys(symbols))
    rh = fetch_many(syms, period, _get=_get)
    frames: dict[str, pd.DataFrame] = {}
    srcs: dict[str, str] = {}
    missing = []
    for s in syms:
        df = rh.get(rh_sym(s))
        if df is not None and len(df):
            frames[s], srcs[s] = df, label(df)
        else:
            missing.append(s)
    if missing:
        try:
            ydf = (_yahoo_many or _yahoo_download)(missing, period)
        except Exception:  # noqa: BLE001
            ydf = {}
        for s, df in ydf.items():
            if df is not None and len(df):
                frames[s], srcs[s] = df, "Yahoo daily bars (not Robinhood: Robinhood returned no daily bars)"
    return frames, srcs


def _yahoo_download(symbols: list[str], period: str) -> dict[str, pd.DataFrame]:
    import yfinance as yf   # fallback only
    raw = yf.download(" ".join(symbols), period=period, interval="1d", auto_adjust=False, progress=False,
                      group_by="ticker", threads=False)
    out: dict[str, pd.DataFrame] = {}
    for s in symbols:
        try:
            d = raw[s] if len(symbols) > 1 else raw
            d = d[COLS].dropna()
            if len(d):
                out[s] = d
        except Exception:  # noqa: BLE001
            continue
    return out


def quote_prices(symbols, _qc=None) -> dict[str, tuple[float, str]]:
    """{SYM: (price, provider)} from quote.v1 (price_guard.QC: Robinhood first, then its labelled fallbacks) for many
    symbols in ONE batch call. Symbols with no price are left out. `provider` is quote.v1's own label ("robinhood", ...),
    so a caller can print "not Robinhood" when it is not."""
    syms = list(dict.fromkeys(s.upper() for s in symbols))
    if not syms:
        return {}
    try:
        qc = _qc
        if qc is None:
            if str(Path(__file__).resolve().parent.parent) not in sys.path:
                sys.path.append(str(Path(__file__).resolve().parent.parent))
            import price_guard
            qc = price_guard.QC
        out = {}
        for q in qc.get_canonical_quotes(syms) or []:
            if q and q.get("price") is not None and q.get("symbol"):
                out[q["symbol"].upper()] = (float(q["price"]), str((q.get("source") or {}).get("provider") or "unknown"))
        return out
    except Exception:  # noqa: BLE001
        return {}
