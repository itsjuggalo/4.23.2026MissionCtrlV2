"""market_shock.quote: SPY comes from quote.v1 (Robinhood) first; yfinance only when Robinhood has no fresh answer."""
import sys
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _rh_load import load, pin  # noqa: E402
pin()
m = load("market_shock")
price_guard = load("price_guard")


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


def test_alert_names_source(monkeypatch):
    posts = []
    monkeypatch.setattr(m, "quote", lambda s: {"^VIX": (30.0, 12.0), "SPY": (700.0, -2.0)}[s])
    m.SRC.clear(); m.SRC.update({"^VIX": "Robinhood", "SPY": "Yahoo, not Robinhood"})
    monkeypatch.setattr(m.sd, "resolve_channel", lambda n: "c")
    monkeypatch.setattr(m.sd, "post", lambda cid, msg: posts.append(msg))
    monkeypatch.setattr(m, "STATE", m.Path("/nonexistent/x.json"))
    monkeypatch.setattr(m, "save", lambda *a: None)
    m.main()
    assert "Robinhood," in posts[0] and "Yahoo, not Robinhood," in posts[0]


def _shock_env(monkeypatch, tmp_path, asof_vix="2026-12-10T20:41:00+00:00"):
    """Channel list with `risk` and NO `risk-alerts` (the live server since the June reorg); VIX + SPY both trip."""
    posts = []
    monkeypatch.setattr(m.sd, "_api", lambda path: [{"name": "general-x", "id": "1"}, {"name": "risk", "id": "777"}])
    monkeypatch.setattr(m.sd, "post", lambda cid, msg: posts.append((cid, msg)))
    monkeypatch.setattr(m, "STATE", tmp_path / "seen.json")

    def q(s):
        m.SRC[s] = "Robinhood"
        m.ASOF[s] = asof_vix if s == "^VIX" else None
        return {"^VIX": (30.0, 5.0), "SPY": (700.0, -2.0)}[s]   # level trigger + SPY move; no VIX-jump
    monkeypatch.setattr(m, "quote", q)
    m.SRC.clear(); m.ASOF.clear()
    return posts


def test_posts_once_to_risk_channel_and_dedupes(monkeypatch, tmp_path):
    posts = _shock_env(monkeypatch, tmp_path)
    m.main()
    assert [cid for cid, _ in posts] == ["777"]           # exactly one post, to the id of #risk
    assert m.STATE.exists()                               # dedupe state written
    m.main()
    assert len(posts) == 1                                # same day, same triggers: nothing more


def test_message_has_data_time_and_no_sizing_words(monkeypatch, tmp_path):
    posts = _shock_env(monkeypatch, tmp_path)
    m.main()
    msg = posts[0][1]
    assert "as of 3:41 PM ET" in msg                      # the quote's time, ET (20:41 UTC), not the send time
    assert "as-of unknown" in msg                         # SPY quote had no data time: said so, not invented
    assert "cut size" not in msg and "tighten stops, favor defined-risk" in msg
