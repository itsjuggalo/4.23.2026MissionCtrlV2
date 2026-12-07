"""eod_scorecard alert-time 5m bars: Robinhood first, Yahoo 5m labelled fallback. No network."""
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _rh_load import load, pin  # noqa: E402
pin()
E = load("eod_scorecard")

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


def test_one_batch_read_and_cache(monkeypatch):
    import io, json, urllib.request
    urls = []
    body = {"results": [{"symbol": s, "historicals": [{"begins_at": "2026-12-07T14:30:00Z", "open_price": "1", "high_price": "2",
            "low_price": "0.5", "close_price": "1.5"}]} for s in ("AAA", "BBB")]}

    class R(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=0: (urls.append(req.full_url), R(json.dumps(body).encode()))[1])
    monkeypatch.setattr(E, "_RH_TOKEN", Path(__file__))     # exists; content never leaves the stub
    E._RH5.clear()
    E._prefetch_5m(["AAA", "BBB"])
    assert len(E._rh_5m_today("AAA")) == 1 and len(E._rh_5m_today("BBB")) == 1
    assert len(urls) == 1 and "symbols=AAA,BBB" in urls[0]


def test_after_close_window_is_calendar_aware():
    et = E.ET
    assert E._after_close(datetime(2026, 12, 7, 16, 35, tzinfo=et)) is True      # Mon 16:35
    assert E._after_close(datetime(2026, 12, 7, 15, 59, tzinfo=et)) is False
    assert E._after_close(datetime(2026, 12, 7, 21, 0, tzinfo=et)) is True       # no 20:00 cut-off: the official close ends it
    assert E._after_close(datetime(2026, 12, 5, 16, 35, tzinfo=et)) is False     # Saturday
    assert E._after_close(datetime(2026, 12, 24, 13, 5, tzinfo=et)) is True      # early close 13:00


def _yf_stub(monkeypatch, close=354.0):
    import types, pandas as pd
    fake = types.ModuleType("yfinance")
    fake.Ticker = lambda s: types.SimpleNamespace(history=lambda **k: pd.DataFrame({"Close": [close]}))
    monkeypatch.setitem(sys.modules, "yfinance", fake)


def test_last_after_close_before_official_uses_yahoo(monkeypatch):
    monkeypatch.setattr(E, "_after_close", lambda now=None: True)
    monkeypatch.setattr(E, "_official_close", lambda s, d: None)
    monkeypatch.setattr(E, "_quote_v1", lambda t, now=None: (_ for _ in ()).throw(AssertionError("quote.v1 must not feed a close")))
    _yf_stub(monkeypatch)
    E.PX_SRC.clear()
    assert E._last("AAPL") == 354.0 and E.PX_SRC["AAPL"] == "Yahoo daily (not Robinhood)"


def test_last_uses_official_close_once_posted(monkeypatch):
    monkeypatch.setattr(E, "_after_close", lambda now=None: True)
    monkeypatch.setattr(E, "_official_close", lambda s, d: 354.0)
    E.PX_SRC.clear()
    assert E._last("AAPL") == 354.0 and E.PX_SRC["AAPL"] == "Robinhood official close"


def test_official_close_requires_matching_date_and_raw_field(monkeypatch):
    import io, urllib.request
    from datetime import date
    body = lambda d: json.dumps({"results": [{"previous_close": "732.92", "adjusted_previous_close": "700.0", "previous_close_date": d}]}).encode()
    class R(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr(E, "_RH_TOKEN", Path(__file__))
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=0: R(body("2026-12-07")))
    assert E._official_close("SPY", date(2026, 12, 7)) == 732.92              # raw previous_close, not the adjusted one
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=0: R(body("2026-12-04")))
    assert E._official_close("SPY", date(2026, 12, 7)) is None                # that is the prior session
