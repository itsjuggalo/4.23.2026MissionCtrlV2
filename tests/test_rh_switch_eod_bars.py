"""eod_scorecard alert-time 5m bars: Robinhood first, Yahoo 5m labelled fallback. No network."""
import sys
from datetime import datetime, timedelta
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import eod_scorecard as E  # noqa: E402

T0 = datetime(2026, 12, 7, 9, 30, tzinfo=E.ET)
BARS = [{"t": T0 + timedelta(minutes=5 * i), "o": 100.0 + i, "h": 101.0 + i, "l": 99.0 + i, "c": 100.5 + i} for i in range(10)]


def test_alert_context_reads_robinhood_bars(monkeypatch):
    monkeypatch.setattr(E, "_rh_5m_today", lambda sym: BARS)
    monkeypatch.setattr(E, "_bars_5m_today", E._bars_5m_today)
    E.BAR_SRC.clear()
    sent = (T0 + timedelta(minutes=12)).isoformat()
    px, trig = E._alert_context("AAA", "LONG", 105.0, sent, "")
    assert px == 102.0 and trig is True          # open of the last bar at/before the alert, later bar's high crossed 105
    assert E.BAR_SRC["AAA"] == "Robinhood 5m"
    assert "alert bars: Robinhood 5m" in E._src_footer()


def test_yahoo_fallback_is_labelled(monkeypatch):
    import types, pandas as pd
    monkeypatch.setattr(E, "_rh_5m_today", lambda sym: [])
    idx = pd.DatetimeIndex([T0 + timedelta(minutes=5 * i) for i in range(4)])
    fake = types.ModuleType("yfinance")
    fake.Ticker = lambda s: types.SimpleNamespace(history=lambda **k: pd.DataFrame(
        {"Open": [1.0] * 4, "High": [2.0] * 4, "Low": [0.5] * 4, "Close": [1.5] * 4}, index=idx))
    monkeypatch.setitem(sys.modules, "yfinance", fake)
    E.BAR_SRC.clear()
    assert E._plan_triggered("AAA", "LONG", 1.9, T0.isoformat(), "") is True
    assert E.BAR_SRC["AAA"] == "Yahoo 5m (not Robinhood)"
