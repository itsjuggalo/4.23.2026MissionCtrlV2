"""OHLCV fetch with a small on-disk TTL cache (limits yfinance rate-limit exposure).

Daily bars come from Robinhood first (shared loader lib/daily_bars -> missionctrl bars.get_bars; Mike 2026-12-07
"switch all sources using yahoo to robinhood"). Robinhood closes are split-adjusted RAW (dividends not applied); the old
yfinance history() default was dividend-adjusted. yfinance stays as the labelled fallback ("Yahoo, not Robinhood") and
for non-daily intervals / periods Robinhood does not serve. The result carries a one-item `source` array.

Daily bars by default. Returns plain numpy arrays so the cache is portable across
the laptop (pandas 3.x) and Oracle (pandas 2.x) — we never pickle a DataFrame.
"""
import os
import sys
import time
import warnings

import numpy as np

warnings.filterwarnings("ignore")

CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".cache")
TTL_SECONDS = 600  # 10 min


_SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PERIOD_BARS = {"1mo": 22, "3mo": 66, "6mo": 132, "1y": 252, "2y": 504, "5y": 1260}


def _robinhood_daily(ticker, period):
    """(arrays dict, source label) from the shared Robinhood-first daily loader, or None (caller falls back to yfinance)."""
    n = _PERIOD_BARS.get(period)
    if n is None:
        return None   # e.g. "max"/"ytd": Robinhood's 5-year window cannot answer it faithfully
    try:
        if _SCRIPTS not in sys.path:
            sys.path.insert(0, _SCRIPTS)
        from lib.daily_bars import fetch_daily
        rows, src = fetch_daily([ticker.upper()], days=n, workers=1)
    except Exception:  # noqa: BLE001 - any loader failure -> the labelled yfinance fallback
        return None
    r = rows.get(ticker.upper())
    if not r or not str(src.get(ticker.upper(), "")).lower().startswith("robinhood"):
        return None   # a non-Robinhood answer from the loader is not relabelled as Robinhood
    return {
        "open": np.array([x["o"] for x in r], dtype=float), "high": np.array([x["h"] for x in r], dtype=float),
        "low": np.array([x["l"] for x in r], dtype=float), "close": np.array([x["c"] for x in r], dtype=float),
        "volume": np.array([x["v"] for x in r], dtype=float),
        "dates": np.array([x["t"][:10] for x in r], dtype=object),
        "source": np.array(["Robinhood daily (split-adjusted, raw)"], dtype=object),
    }


def _cache_path(ticker, period, interval):
    safe = f"{ticker.upper()}_{period}_{interval}".replace("/", "_").replace("\\", "_")
    return os.path.join(CACHE_DIR, safe + ".npz")


def fetch_ohlcv(ticker, period="1y", interval="1d", use_cache=True):
    """Fetch OHLCV for `ticker`. Returns dict of numpy arrays:
    open/high/low/close/volume (float) + dates (ISO 'YYYY-MM-DD' strings).
    Raises ValueError if no data.
    """
    os.makedirs(CACHE_DIR, exist_ok=True)
    cp = _cache_path(ticker, period, interval)
    if use_cache and os.path.exists(cp) and (time.time() - os.path.getmtime(cp)) < TTL_SECONDS:
        try:
            d = np.load(cp, allow_pickle=True)
            return {k: d[k] for k in d.files}
        except Exception:
            pass  # corrupt cache → refetch

    rh = _robinhood_daily(ticker, period) if interval == "1d" else None
    if rh is not None:
        try:
            np.savez(cp, **rh)
        except Exception:
            pass
        return rh

    import yfinance as yf  # lazy: only needed on a cache miss (Robinhood failed or does not serve this period/interval)

    hist = yf.Ticker(ticker.upper()).history(period=period, interval=interval)
    if hist is None or hist.empty:
        raise ValueError(f"no OHLCV for {ticker} (period={period}, interval={interval})")

    out = {
        "open": hist["Open"].to_numpy(dtype=float),
        "high": hist["High"].to_numpy(dtype=float),
        "low": hist["Low"].to_numpy(dtype=float),
        "close": hist["Close"].to_numpy(dtype=float),
        "volume": hist["Volume"].to_numpy(dtype=float),
        "dates": np.array([str(x)[:10] for x in hist.index], dtype=object),
        "source": np.array(["Yahoo, not Robinhood: Robinhood did not serve this ticker/period/interval"], dtype=object),
    }
    try:
        np.savez(cp, **out)
    except Exception:
        pass
    return out


if __name__ == "__main__":
    import sys

    sym = sys.argv[1] if len(sys.argv) > 1 else "AAPL"
    bars = fetch_ohlcv(sym)
    print(f"{sym}: {len(bars['close'])} bars, last close {bars['close'][-1]:.2f} on {bars['dates'][-1]}")
