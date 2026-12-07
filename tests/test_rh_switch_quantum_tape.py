"""quantum_tg._close_tape: SPY/QQQ/IWM from Robinhood quote.v1 (today's regular close); Yahoo only for what Robinhood missed. No network."""
import sys
from datetime import datetime
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _rh_load import load, pin  # noqa: E402
pin()
price_guard = load("price_guard")
quantum_tg = load("quantum_tg")


class QC:
    def __init__(self, today_syms):
        self.today = today_syms

    def get_canonical_quotes(self, syms):
        s = syms[0]
        now = datetime.now(quantum_tg.__dict__.get("ET") or __import__("zoneinfo").ZoneInfo("America/New_York")).isoformat()
        if s == "^VIX":
            return [{"price": 17.2, "as_of": now, "change": {"pct": -2.0}, "source": {"provider": "robinhood"}}]
        if s in self.today:
            return [{"price": 700.0, "as_of": now, "change": {"pct": -1.1}, "source": {"provider": "robinhood"}}]
        return [{"price": None}]


def _no_yahoo(monkeypatch):
    import yfinance
    def boom(*a, **k): raise AssertionError("Yahoo must not be called when Robinhood answered everything")
    monkeypatch.setattr(yfinance, "download", boom)


def test_all_robinhood_no_yahoo_call(monkeypatch):
    _no_yahoo(monkeypatch)
    monkeypatch.setattr(price_guard, "QC", QC({"SPY", "QQQ", "IWM"}))
    t = quantum_tg._close_tape()
    assert "SPY 700 (-1.1%)" in t and "SPY/QQQ/IWM: Robinhood quote.v1 regular close" in t and "VIX: Robinhood index" in t
    assert "Yahoo" not in t


def test_missing_etf_falls_back_labelled(monkeypatch):
    import pandas as pd, yfinance
    idx = pd.to_datetime(["2026-12-03", "2026-12-04"])
    monkeypatch.setattr(yfinance, "download", lambda *a, **k: pd.concat({"Close": pd.DataFrame({"IWM": [100.0, 101.0]}, index=idx)}, axis=1))
    monkeypatch.setattr(price_guard, "QC", QC({"SPY", "QQQ"}))
    t = quantum_tg._close_tape()
    assert "SPY/QQQ: Robinhood quote.v1" in t and "IWM: Yahoo daily close (not Robinhood), session 12-04" in t


def test_after_close_uses_official_close_only_once_posted():
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    class Q2(QC):
        def get_canonical_quotes(self, syms):
            r = super().get_canonical_quotes(syms)
            r[0]["as_of"] = datetime(2026, 12, 7, 16, 8, tzinfo=et).isoformat()
            r[0]["change"] = {"pct": -1.1, "basis_value": 728.08, "basis_date": "2026-12-04"}
            return r
    price_guard.QC = Q2({"SPY"})
    now = datetime(2026, 12, 7, 16, 8, tzinfo=et)
    assert quantum_tg._rh_close("SPY", _now=now, _official=lambda s, d: None) is None     # not posted: Yahoo daily close, labelled
    got = quantum_tg._rh_close("SPY", _now=now, _official=lambda s, d: 720.0)               # posted at any hour, no 20:00 clock
    assert got[0] == 720.0 and round(got[1], 2) == round((720 / 728.08 - 1) * 100, 2)
    late = datetime(2026, 12, 7, 23, 0, tzinfo=et)
    assert quantum_tg._rh_close("SPY", _now=late, _official=lambda s, d: None) is None      # still not posted at 23:00: still no pre-auction print
