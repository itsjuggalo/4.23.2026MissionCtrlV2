"""ainvest_themes_local: returns come from Robinhood daily bars; Yahoo only for tickers Robinhood cannot serve (labelled)."""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _rh_load import load, pin  # noqa: E402
pin()
m = load("ainvest_themes_local")


def _rows(n=64, start=100.0, step=1.0):
    today = datetime.now(timezone.utc)
    return [((today - timedelta(days=n - i)).strftime("%Y-%m-%d"), start + step * i) for i in range(n)]


def test_rh_returns_batch_reader_and_missing():
    calls = []
    def fake(syms):
        calls.append(list(syms))
        return {"AAA": _rows()}          # BBB not answered by Robinhood
    rets, src = m.rh_returns(["AAA", "BBB"], _fetch=fake)
    assert len(calls) == 1 and calls[0] == ["AAA", "BBB"]      # ONE batched read, not one per symbol
    assert src == {"AAA": "robinhood"} and "BBB" not in rets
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
