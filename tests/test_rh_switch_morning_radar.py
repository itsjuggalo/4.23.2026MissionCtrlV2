"""morning_radar: the daily posture frame comes from Robinhood bars (yf-shaped); a non-Robinhood loader answer is left out."""
import sys
from datetime import datetime, timedelta
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _rh_load import load, pin  # noqa: E402
pin()
m = load("morning_radar")


def _bars(n=60):
    d0 = datetime(2026, 9, 1)
    return [{"t": (d0 + timedelta(days=i)).strftime("%Y-%m-%dT05:00:00Z"), "o": 10.0 + i, "h": 11.0 + i, "l": 9.0 + i,
             "c": 10.5 + i, "v": 100.0} for i in range(n)]


def test_rh_daily_frame_shape_and_served():
    fake = lambda syms, days, workers=1: ({"AAA": _bars(), "BBB": _bars()}, {"AAA": "robinhood(marketdata/historicals)", "BBB": "yfinance"})
    df, served = m.rh_daily_frame(["AAA", "BBB"], _fetch=fake)
    assert served == {"AAA"}
    assert list(df["Close"].columns) == ["AAA"] and len(df) == 60
    post = m.daily_posture(df)          # runs through the unchanged posture math
    assert "AAA" in post and post["AAA"]["close"] > 0


def test_rh_daily_frame_failure_returns_none():
    def boom(*a, **k): raise RuntimeError("down")
    assert m.rh_daily_frame(["AAA"], _fetch=boom) == (None, set())
