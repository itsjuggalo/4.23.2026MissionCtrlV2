"""DISPLAY readers of VIX (DECISIONS R48): Robinhood index first, Yahoo labelled backup. No sends: the tape is a pure render.
  ~/.venv/bin/python -m pytest -q test_rh_index_display.py
"""
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import price_guard  # noqa: E402
import quantum_tg  # noqa: E402


class FakeQC:
    def __init__(self, q):
        self.q = q

    def get_canonical_quotes(self, syms):
        return [self.q]


def test_index_quote_labels_the_answering_source(monkeypatch):
    rh = {"price": 19.26, "as_of": "2026-12-01T16:15:01-05:00", "change": {"pct": -12.3}, "source": {"provider": "robinhood"}}
    monkeypatch.setattr(price_guard, "QC", FakeQC(rh))
    assert price_guard.index_quote("^VIX") == {"price": 19.26, "pct": -12.3, "as_of": "2026-12-01T16:15:01-05:00", "source": "Robinhood index"}
    monkeypatch.setattr(price_guard, "QC", FakeQC({**rh, "source": {"provider": "yahoo"}}))
    assert price_guard.index_quote("^VIX")["source"] == "Yahoo (not Robinhood)"
    monkeypatch.setattr(price_guard, "QC", FakeQC({"price": None}))
    assert price_guard.index_quote("^VIX") is None


def _yf(monkeypatch):
    import yfinance
    idx = pd.to_datetime(["2026-11-30", "2026-12-01"])
    df = pd.DataFrame({s: [100.0, 101.0] for s in ("SPY", "QQQ", "IWM", "^VIX")}, index=idx)
    monkeypatch.setattr(yfinance, "download", lambda *a, **k: pd.concat({"Close": df}, axis=1))


def test_tape_vix_from_robinhood_with_label_and_data_time(monkeypatch):
    _yf(monkeypatch)
    rh = {"price": 19.26, "as_of": "2026-12-01T16:15:01-05:00", "change": {"pct": -12.3}, "source": {"provider": "robinhood"}}
    monkeypatch.setattr(price_guard, "QC", FakeQC(rh))
    t = quantum_tg._close_tape()
    assert "VIX 19.3 (-12.3%)" in t and "VIX: Robinhood index, data time 2026-12-01 16:15 ET" in t and "SPY/QQQ/IWM: Yahoo daily close (not Robinhood)" in t


def test_tape_falls_back_to_yahoo_labelled(monkeypatch):
    _yf(monkeypatch)
    monkeypatch.setattr(price_guard, "QC", FakeQC({"price": None}))
    t = quantum_tg._close_tape()
    assert "VIX 101.0" in t and "Yahoo daily close (not Robinhood)" in t and "Robinhood index" not in t
