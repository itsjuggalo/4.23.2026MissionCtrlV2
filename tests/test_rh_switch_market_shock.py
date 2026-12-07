"""market_shock.quote: SPY comes from quote.v1 (Robinhood) first; yfinance only when Robinhood has no fresh answer."""
import sys
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import market_shock as m  # noqa: E402
import price_guard  # noqa: E402


class _YF:
    called = 0

    class Ticker:
        def __init__(self, s):
            _YF.called += 1
            self.fast_info = type("F", (), {"last_price": 1.0, "previous_close": 1.0})()


def test_spy_from_robinhood_no_yahoo():
    _YF.called = 0
    fresh = {"SPY": {"ok": True, "price": 728.08, "provider": "robinhood", "change_pct": -1.2}}
    with mock.patch.object(price_guard, "fresh", lambda syms, now=None: fresh), mock.patch.object(m, "yf", _YF):
        assert m.quote("SPY") == (728.08, -1.2)
    assert _YF.called == 0


def test_spy_yahoo_fallback_when_robinhood_fails():
    _YF.called = 0
    with mock.patch.object(price_guard, "fresh", lambda syms, now=None: {"SPY": {"ok": False, "provider": None}}), \
            mock.patch.object(m, "yf", _YF):
        m.quote("SPY")
    assert _YF.called == 1
