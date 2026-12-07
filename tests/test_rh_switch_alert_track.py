"""alert_checker._last and flow_pick_track_record._close_on: Robinhood first, Yahoo only as a labelled fallback. No network."""
import sys, types
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _rh_load import load, pin  # noqa: E402
pin()


def _yf(calls):
    import pandas as pd
    m = types.ModuleType("yfinance")

    class T:
        def __init__(self, s): pass
        def history(self, **k):
            calls.append(1)
            return pd.DataFrame({"Close": [9.0]}, index=pd.to_datetime(["2026-12-04"]))
    m.Ticker = T
    return m


def test_alert_checker_last_robinhood_first(monkeypatch):
    price_guard = load("price_guard")
    try:
        m = load("alert_checker")
    except Exception:
        import pytest; pytest.skip("alert_checker imports a Discord token at import time")
    calls = []
    monkeypatch.setitem(sys.modules, "yfinance", _yf(calls))
    monkeypatch.setattr(price_guard, "fresh", lambda syms, now=None: {"AAA": {"ok": True, "provider": "robinhood", "price": 12.5}})
    assert m._last("AAA") == 12.5 and not calls and m.PX_SRC["AAA"] == "Robinhood"
    monkeypatch.setattr(price_guard, "fresh", lambda syms, now=None: {"AAA": {"ok": False}})
    assert m._last("AAA") == 9.0 and calls and m.PX_SRC["AAA"] == "Yahoo, not Robinhood"


def test_track_record_close_robinhood_first(monkeypatch):
    m = load("flow_pick_track_record")
    calls = []
    monkeypatch.setitem(sys.modules, "yfinance", _yf(calls))
    rows = [{"t": "2026-12-03T05:00:00Z", "c": 10.0}, {"t": "2026-12-04T05:00:00Z", "c": 11.0}]
    monkeypatch.setattr("lib.daily_bars.fetch_daily", lambda s, days, workers=1, _get=None: ({"AAA": rows}, {"AAA": "robinhood(marketdata/historicals)"}))
    m.SRC_N.update({"Robinhood": 0, "Yahoo, not Robinhood": 0})
    assert m._close_on("AAA", "2026-12-04", {}) == 11.0 and not calls and m.SRC_N["Robinhood"] == 1
    monkeypatch.setattr("lib.daily_bars.fetch_daily", lambda s, days, workers=1, _get=None: ({}, {}))
    assert m._close_on("BBB", "2026-12-04", {}) == 9.0 and calls and m.SRC_N["Yahoo, not Robinhood"] == 1
