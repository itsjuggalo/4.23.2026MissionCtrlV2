"""watchlist_signals.swing_signals: daily frame from Robinhood bars; Yahoo only as a labelled fallback. No network."""
import sys, types
from datetime import datetime, timedelta
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _rh_load import load, pin  # noqa: E402
pin()
m = load("watchlist_signals")


def _bars(n=84):
    d0 = datetime(2026, 8, 1)
    return [{"t": (d0 + timedelta(days=i)).strftime("%Y-%m-%dT05:00:00Z"), "o": 100.0 + i, "h": 101.5 + i, "l": 99.5 + i,
             "c": 100.8 + i, "v": 1e6} for i in range(n)]


def test_rh_daily_df_shape():
    df = m._rh_daily_df("AAA", _fetch=lambda s, days, workers=1: ({"AAA": _bars()}, {"AAA": "robinhood(marketdata/historicals)"}))
    assert list(df.columns) == ["Open", "High", "Low", "Close", "Volume"] and len(df) == 84
    assert m._indicators(df)["last"] > 0     # the unchanged indicator code runs on it


def test_non_robinhood_loader_answer_is_not_used():
    assert m._rh_daily_df("AAA", _fetch=lambda s, days, workers=1: ({"AAA": _bars()}, {"AAA": "yfinance"})) is None


def test_swing_rows_carry_source(monkeypatch):
    monkeypatch.setattr(m, "_with_partial", lambda df, tk, **k: (df, None))   # no network
    monkeypatch.setattr(m, "_expected_session", lambda now=None: __import__("datetime").date(2026, 1, 1))   # no calendar/network
    orig = m._rh_daily_df
    monkeypatch.setattr(m, "_rh_daily_df", lambda t, days=84, _fetch=None: orig(t, _fetch=lambda s, days, workers=1: ({t: _bars()}, {t: "robinhood(x)"})))
    out = m.swing_signals(["AAA"])
    assert out and out[0]["src"].startswith("Robinhood daily, last bar")


def test_partial_today_bar_only_in_session_and_trading_day(monkeypatch):
    monkeypatch.setattr(m, "_fundamentals", lambda t: None)   # rule 22: no Robinhood GET in tests
    from datetime import datetime
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    df = m._rh_daily_df("AAA", _fetch=lambda s, days, workers=1: ({"AAA": _bars()}, {"AAA": "robinhood(x)"}))
    last = df.index[-1]
    now = datetime(last.year, last.month, last.day, 11, 0, tzinfo=et).replace(day=last.day) + __import__("datetime").timedelta(days=1)
    q = lambda t: (999.0, now.isoformat())
    out, lab = m._with_partial(df, "AAA", now=now, _quote=q, _is_open=lambda n: True)
    assert len(out) == len(df) + 1 and out["Close"].iloc[-1] == 999.0 and "partial" in lab
    assert m._with_partial(df, "AAA", now=now, _quote=q, _is_open=lambda n: False)[1] is None      # after 16:00 / holiday: nothing appended
    stale = lambda t: (999.0, "2020-01-02T10:00:00-05:00")
    assert m._with_partial(df, "AAA", now=now, _quote=stale, _is_open=lambda n: True)[1] is None   # quote not from today


def test_partial_bar_takes_ohlv_from_fundamentals_and_flat_fallback_is_labelled():
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    df = m._rh_daily_df("AAA", _fetch=lambda s, days, workers=1: ({"AAA": _bars()}, {"AAA": "robinhood(x)"}))
    now = datetime(df.index[-1].year, df.index[-1].month, df.index[-1].day, 11, 0, tzinfo=et) + timedelta(days=1)
    q = lambda t: (720.6, now.isoformat())
    fund = lambda t: {"market_date": now.date().isoformat(), "open": 724.81, "high": 725.64, "low": 718.92, "volume": 5e7}
    out, lab = m._with_partial(df, "AAA", now=now, _quote=q, _is_open=lambda n: True, _fund=fund)
    r = out.iloc[-1]
    assert (r.Open, r.High, r.Low, r.Close, r.Volume) == (724.81, 725.64, 718.92, 720.6, 5e7) and "fundamentals" in lab
    out, lab = m._with_partial(df, "AAA", now=now, _quote=q, _is_open=lambda n: True, _fund=lambda t: None)
    r = out.iloc[-1]
    assert r.High == r.Low == 720.6 and "FLAT" in lab
    stale = lambda t: {"market_date": "2020-01-02", "open": 1, "high": 2, "low": 0.5, "volume": 1}
    assert "FLAT" in m._with_partial(df, "AAA", now=now, _quote=q, _is_open=lambda n: True, _fund=stale)[1]


def test_post_close_run_uses_yahoo_when_robinhood_lacks_the_session(monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    assert m._expected_session(datetime(2026, 12, 7, 16, 5, tzinfo=et)).isoformat() == "2026-12-07"
    assert m._expected_session(datetime(2026, 12, 7, 15, 0, tzinfo=et)).isoformat() == "2026-12-04"
    assert m._expected_session(datetime(2026, 12, 5, 16, 5, tzinfo=et)).isoformat() == "2026-12-04"   # Saturday


def test_expected_session_uses_calendar_close_on_early_close_day():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    assert m._expected_session(datetime(2026, 12, 24, 13, 5, tzinfo=et)).isoformat() == "2026-12-24"   # closed at 13:00
    assert m._expected_session(datetime(2026, 12, 24, 12, 0, tzinfo=et)).isoformat() == "2026-12-23"
