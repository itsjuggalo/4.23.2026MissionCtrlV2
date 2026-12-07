"""watchlist_signals.swing_signals: daily frame from Robinhood bars; Yahoo only as a labelled fallback. No network."""
import sys, types
from datetime import datetime, timedelta
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import watchlist_signals as m  # noqa: E402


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
    orig = m._rh_daily_df
    monkeypatch.setattr(m, "_rh_daily_df", lambda t, days=84, _fetch=None: orig(t, _fetch=lambda s, days, workers=1: ({t: _bars()}, {t: "robinhood(x)"})))
    out = m.swing_signals(["AAA"])
    assert out and out[0]["src"] == "Robinhood daily"
