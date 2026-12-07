"""ainvest_themes_local: returns come from Robinhood daily bars; Yahoo only for tickers Robinhood cannot serve (labelled)."""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ainvest_themes_local as m  # noqa: E402


def _bars(n=64, start=100.0, step=1.0):
    today = datetime.now(timezone.utc)
    return [{"t": (today - timedelta(days=n - i)).strftime("%Y-%m-%dT05:00:00Z"), "o": 1, "h": 1, "l": 1,
             "c": start + step * i, "v": 1} for i in range(n)]


def test_rh_returns_uses_rh_and_skips_non_rh():
    fake = lambda syms, days, workers=1: ({"AAA": _bars(), "BBB": _bars()}, {"AAA": "robinhood(marketdata/historicals)", "BBB": "yfinance"})
    rets, src = m.rh_returns(["AAA", "BBB"], _fetch=fake)
    assert "AAA" in rets and src["AAA"] == "robinhood"
    assert "BBB" not in rets            # a non-Robinhood loader answer falls through to the labelled Yahoo path
    assert rets["AAA"]["r3"] > 0 and rets["AAA"]["r1"] is not None


def test_main_labels_yahoo_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(m, "OUT", tmp_path / "t.json")
    monkeypatch.setattr(m, "THEMES", [("x", "X", ["AAA", "BBB"])])
    monkeypatch.setattr(m, "rh_returns", lambda syms: ({"AAA": {"r3": 5.0, "r1": 1.0}}, {"AAA": "robinhood"}))
    monkeypatch.setattr(m, "returns", lambda s: {"r3": 7.0, "r1": 2.0})
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    m.main()
    import json
    out = json.loads((tmp_path / "t.json").read_text())
    assert "not Robinhood" in out["source"] and out["baskets"][0]["ret_3mo"] == 6.0
