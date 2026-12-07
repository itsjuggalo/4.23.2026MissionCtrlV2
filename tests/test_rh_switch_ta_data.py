"""ta_engine.data.fetch_ohlcv: daily bars come from Robinhood (shared loader) first; Yahoo only as a labelled fallback.
No network: the loader and yfinance are stubbed."""
import sys, types
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _rh_load import load, pin  # noqa: E402
pin()
from ta_engine import data as d  # noqa: E402  (pin() puts this worktree first)

ROWS = [{"t": f"2026-12-0{i}T05:00:00Z", "o": 10.0 + i, "h": 11.0 + i, "l": 9.0 + i, "c": 10.5 + i, "v": 1000.0 * i} for i in range(1, 5)]


def _fake_yf():
    import pandas as pd
    m = types.ModuleType("yfinance")
    called = []

    class T:
        def __init__(self, s): pass
        def history(self, period, interval):
            called.append(1)
            return pd.DataFrame({"Open": [1.0], "High": [2.0], "Low": [0.5], "Close": [1.5], "Volume": [9.0]},
                                index=pd.to_datetime(["2026-12-01"]))
    m.Ticker = T
    return m, called


def test_robinhood_first_no_yahoo(tmp_path):
    ym, called = _fake_yf()
    with mock.patch.object(d, "CACHE_DIR", str(tmp_path)), \
            mock.patch.dict(sys.modules, {"yfinance": ym}), \
            mock.patch("lib.daily_bars.fetch_daily", lambda s, days, workers=1, _get=None: ({"AAPL": ROWS}, {"AAPL": "robinhood(marketdata/historicals)"})):
        b = d.fetch_ohlcv("AAPL", use_cache=False)
    assert not called, "yfinance must not be touched when Robinhood answers"
    assert list(b["close"]) == [11.5, 12.5, 13.5, 14.5]
    assert b["dates"][0] == "2026-12-01"
    assert "Robinhood" in str(b["source"][0])


def test_yahoo_fallback_is_labelled(tmp_path):
    ym, called = _fake_yf()
    with mock.patch.object(d, "CACHE_DIR", str(tmp_path)), \
            mock.patch.dict(sys.modules, {"yfinance": ym}), \
            mock.patch("lib.daily_bars.fetch_daily", lambda s, days, workers=1, _get=None: ({}, {})):
        b = d.fetch_ohlcv("AAPL", use_cache=False)
    assert called and "not Robinhood" in str(b["source"][0])
