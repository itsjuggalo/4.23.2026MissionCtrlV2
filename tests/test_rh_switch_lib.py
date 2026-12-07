"""Robinhood-first switch (Mike 2026-12-07) for lib/ + trade_charts/ + real_coach/: each switched reader must answer from
Robinhood without touching Yahoo, label a Yahoo fallback, and keep Yahoo where Robinhood has no data. Mocked, no network."""
import datetime as dt
import sys
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT, ROOT / "trade_charts", ROOT / "real_coach"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))
from lib import rh_daily, rh_options  # noqa: E402

ET = "America/New_York"


def bars(n=60, end="2026-12-04", start_px=100.0):
    idx = pd.bdate_range(end=end, periods=n).tz_localize(ET)
    c = [start_px + i for i in range(n)]
    return pd.DataFrame({"Open": c, "High": [x + 1 for x in c], "Low": [x - 1 for x in c], "Close": c,
                         "Volume": [1e6] * n}, index=idx)


def no_yahoo(monkeypatch):
    """Any yfinance use fails the test."""
    import yfinance
    def boom(*a, **k):
        raise AssertionError("Yahoo was called")
    monkeypatch.setattr(yfinance, "Ticker", boom)
    monkeypatch.setattr(yfinance, "download", boom)


# ── chartlib / chart_renderer ───────────────────────────────────────────────────────────────────────────────────
def test_chartlib_daily_is_robinhood_and_intraday_stays_yahoo(monkeypatch):
    import chartlib
    no_yahoo(monkeypatch)
    monkeypatch.setattr(rh_daily, "daily", lambda t, p, **k: (bars(), "Robinhood daily bars (last bar 12-04)"))
    df, src = chartlib.fetch_labeled("NVDA", "6mo", "1d")
    assert src.startswith("Robinhood") and list(df.columns) == ["Open", "High", "Low", "Close", "Volume"]
    with pytest.raises(AssertionError, match="Yahoo was called"):   # 5m bars still ask Yahoo (volume rule / history)
        chartlib.fetch("NVDA", "5d", "5m")


def test_chart_renderer_daily_robinhood_and_last_price_quote_v1(monkeypatch):
    from lib import chart_renderer as cr
    no_yahoo(monkeypatch)
    cr._OHLC_CACHE.clear()
    monkeypatch.setattr(rh_daily, "daily", lambda t, p, **k: (bars(), "Robinhood daily bars (last bar 12-04)"))
    df = cr.ohlc("NVDA", days=45)
    assert df is not None and df.attrs["source"].startswith("Robinhood")
    import price_guard
    monkeypatch.setattr(price_guard, "QC", SimpleNamespace(get_canonical_quotes=lambda s: [{"price": 129.6}]))
    assert cr.last_price("NVDA") == 129.6


# ── regime / market_boards / breadth ────────────────────────────────────────────────────────────────────────────
def test_regime_spy_from_quote_and_robinhood_bars(monkeypatch):
    from lib import regime
    import price_guard
    monkeypatch.setattr(price_guard, "QC", SimpleNamespace(get_canonical_quotes=lambda s: [
        {"price": 700.0, "change": {"pct": -1.1}, "source": {"provider": "robinhood"}}]))
    monkeypatch.setattr(rh_daily, "daily", lambda t, p, **k: (bars(12, end="2026-12-04", start_px=690.0), "RH"))
    assert regime._rh_quote("SPY") == (700.0, -1.1, "robinhood")
    slope = regime._spy_slope(700.0)       # newest 9 closes + today's quote = the last 10 points
    assert slope == pytest.approx((700.0 - 693.0) / 693.0 * 100)


def test_vix_term_no_yahoo_vix_when_robinhood_answers(monkeypatch):
    import market_boards as mb
    monkeypatch.setattr(mb, "_rh_vix", lambda: 23.8)
    asked = []
    vals, src = mb.vix_term_values(yahoo_last=lambda t: (asked.append(t), 20.0)[1])
    assert vals["VIX"] == 23.8 and src == "Robinhood index" and "^VIX" not in asked
    assert set(asked) == {"^VIX9D", "^VIX3M", "^VIX6M"}            # not on Robinhood: stay Yahoo
    monkeypatch.setattr(mb, "_rh_vix", lambda: None)
    vals, src = mb.vix_term_values(yahoo_last=lambda t: 19.0)
    assert vals["VIX"] == 19.0 and src.startswith("Yahoo (not Robinhood")


def test_breadth_uses_robinhood_batch_and_reports_source():
    import breadth
    def fake(basket, period):
        frames = {t: bars(230, start_px=50.0 + i) for i, t in enumerate(basket)}
        return frames, {t: "Robinhood daily bars (last bar 12-04)" for t in basket}
    r = breadth.compute(_daily_many=fake)
    assert r["counted"] == len(breadth.BASKET) and r["pct"] == 100 and r["source"].startswith("Robinhood daily bars")
    assert r["last_bar"] == "12-04" and "last bar 12-04" in breadth.caption(r)


# ── news ────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_news_robinhood_first_and_yahoo_labelled(monkeypatch):
    from lib import news
    got = news._robinhood(["NVDA"], _get=lambda path: {"results": [
        {"title": "Nvidia up", "source": "Reuters", "published_at": "2026-12-07T19:00:00Z", "url": "https://x/y"}]})
    assert got[0]["ticker"] == "NVDA" and got[0]["source"] == "Reuters (Robinhood)" and got[0]["epoch"] > 0
    assert news._robinhood([], _get=lambda p: pytest.fail("no symbols: no call")) == []
    monkeypatch.setattr(news, "_robinhood", lambda syms: [news._norm("NVDA", "RH head", "Reuters (Robinhood)", "u", news._now())])
    monkeypatch.setattr(news, "_finnhub", lambda *a: pytest.fail("Finnhub must not run when Robinhood has news"))
    assert news.recent_headlines(["NVDA"])[0]["headline"] == "RH head"


# ── rh_options / options ───────────────────────────────────────────────────────────────────────────────────────
class FakeClient:
    """Stands in for rh_eod.RHClient: chains, instruments, quotes, option marketdata."""
    def __init__(self):
        self.calls = []

    def get(self, url, params=None):
        self.calls.append(url.split("api.robinhood.com/")[1].split("?")[0])
        if "options/chains" in url:
            return {"results": [{"id": "c1", "symbol": "NVDA", "expiration_dates": ["2026-12-04", "2027-01-08"]}]}
        if "marketdata/quotes" in url:
            return {"results": [{"last_trade_price": "129.60", "venue_last_trade_time": "2026-12-07T20:00:00Z"}]}
        if "options/instruments" in url:
            return {"results": [{"url": f"u{k}{t}", "type": t, "strike_price": str(k), "chain_symbol": "NVDA"}
                                for k in (125, 130, 135) for t in ("call", "put")], "next": None}
        if "marketdata/options" in url:
            ids = params["instruments"].split(",")
            return {"results": [{"instrument": u, "bid_price": "7.4", "ask_price": "7.5", "last_trade_price": "7.43",
                                 "volume": 5, "open_interest": 900, "implied_volatility": "0.84",
                                 "updated_at": "2026-12-07T20:06:24Z"} for u in ids]}
        raise AssertionError(url)


def test_rh_options_ticker_shapes_yfinance_frames():
    t = rh_options.Ticker("NVDA", client=FakeClient(), today=dt.date(2026, 12, 7))
    assert t.options == ("2027-01-08",) and t.spot == 129.6
    ch = t.option_chain("2027-01-08")
    assert list(ch.calls.columns) == rh_options.COLS and list(ch.calls["strike"]) == [125.0, 130.0, 135.0]
    assert ch.calls["openInterest"].iloc[0] == 900 and ch.calls["impliedVolatility"].iloc[0] == pytest.approx(0.84)
    assert str(ch.calls["lastTradeDate"].iloc[0].tz) == ET and ch.calls["contractSymbol"].iloc[0] == "NVDA270108C00125000"
    assert rh_options.chain_asof(ch.calls, ch.puts).hour == 15


def test_open_chain_falls_back_to_labelled_yahoo():
    def broken(sym):
        raise OSError("down")
    yt = SimpleNamespace(options=("2027-01-08",))
    t, spot, src = rh_options.open_chain("NVDA", _rh=broken, _yahoo=lambda s: (yt, 129.0))
    assert t is yt and spot == 129.0 and src.startswith("Yahoo option chain (not Robinhood: Robinhood failed (OSError")
    t, spot, src = rh_options.open_chain("NVDA", _rh=lambda s: rh_options.Ticker(s, client=FakeClient(), today=dt.date(2026, 12, 7)))
    assert src == rh_options.SOURCE and spot == 129.6


def test_options_autofill_uses_robinhood_chain(monkeypatch):
    from lib import options
    no_yahoo(monkeypatch)
    today = dt.date.today()
    exp = (today + dt.timedelta(days=35)).isoformat()
    Real = rh_options.Ticker
    class T(Real):
        def __init__(self, sym):
            super().__init__(sym, client=FakeClient(), today=today)
        @property
        def options(self):
            return (exp,)
        def option_chain(self, e):
            return Real.option_chain(self, "2027-01-08")
    monkeypatch.setattr(rh_options, "Ticker", T)
    spec = options.autofill("NVDA", strike=130)
    assert spec and spec["source"] == "Robinhood option chain" and spec["strike"] == 130.0 and spec["premium"] == 7.45


def test_next_earnings_picks_first_future_report():
    res = {"results": [{"report": {"date": "2026-11-17"}}, {"report": {"date": "2027-02-24"}}, {"report": {"date": "2027-05-20"}}]}
    assert rh_options.next_earnings("NVDA", today=dt.date(2026, 12, 7), _get=lambda p: res) == dt.date(2027, 2, 24)
    assert rh_options.next_earnings("NVDA", today=dt.date(2027, 6, 1), _get=lambda p: res) is None


# ── trade_charts consumers ──────────────────────────────────────────────────────────────────────────────────────
def _fake_chain(spot=129.6, oi=900):
    t = rh_options.Ticker("NVDA", client=FakeClient(), today=dt.date(2026, 12, 7))
    return t, spot, rh_options.SOURCE


def test_max_pain_gex_straddle_read_robinhood_chain(monkeypatch):
    import max_pain, gex_chart, straddle_cards, spotsrc
    no_yahoo(monkeypatch)
    monkeypatch.setattr(rh_options, "open_chain", lambda sym, **k: _fake_chain())
    monkeypatch.setattr(spotsrc, "live_spot", lambda s: (129.6, "src Robinhood 15:06 ET"))
    monkeypatch.setattr(rh_options, "next_earnings", lambda s, **k: None)
    # all three need >=14 DTE expiry strings: the fake chain lists 2027-01-08 only
    monkeypatch.setattr(rh_options.Ticker, "options", property(lambda self: ("2027-01-08",)))
    s = straddle_cards.straddle("NVDA")
    assert s["leg_src"].startswith("Robinhood option chain") and s["straddle"] == pytest.approx(14.9)
    m = max_pain.compute("NVDA")
    assert m["chain_src"] == rh_options.SOURCE and m["basis"] == "OI" and "Robinhood option chain" in max_pain.caption(m)
    g = gex_chart.compute_gex("NVDA")
    assert g["spot_src"].startswith("Robinhood last trade") and "n/a" not in g["spot_src"] and "15:" in g["spot_src"]


def test_earnings_em_robinhood_date_and_bars(monkeypatch):
    import earnings_em
    no_yahoo(monkeypatch)
    monkeypatch.setattr(rh_options, "next_earnings", lambda s, **k: dt.date(2027, 2, 24))
    assert earnings_em.next_earnings(SimpleNamespace(symbol="NVDA")) == dt.date(2027, 2, 24)
    mv, det = earnings_em.historical_move(bars(300), dt.date(2026, 12, 20))
    assert mv is not None and len(det) >= 1
    assert earnings_em.historical_move(None, dt.date(2026, 12, 20)) == (None, [])


# ── real_coach ──────────────────────────────────────────────────────────────────────────────────────────────────
def test_score_decisions_stock_price_from_quote_v1(monkeypatch):
    from real_coach import score_decisions as sd
    no_yahoo(monkeypatch)
    monkeypatch.setattr(rh_daily, "quote_prices", lambda syms, **k: {"AAPL": (348.2, "robinhood")})
    assert sd.latest_price("AAPL", "stock") == 348.2
    monkeypatch.setattr(rh_daily, "quote_prices", lambda syms, **k: {})
    monkeypatch.setattr(rh_daily, "daily", lambda t, p, **k: (bars(5), "Robinhood daily bars (last bar 12-04)"))
    assert sd.latest_price("AAPL", "stock") == 104.0


def test_alerts_live_prices_quote_v1_then_yahoo_only_for_missing(monkeypatch):
    from real_coach import alerts
    monkeypatch.setattr(rh_daily, "quote_prices", lambda syms, **k: {"AAPL": (348.2, "robinhood")})
    import yfinance
    asked = []
    def dl(tickers, **k):
        asked.append(tickers)
        return pd.DataFrame({"ZZZ": [5.0]})
    monkeypatch.setattr(yfinance, "download", dl)
    px = alerts.live_prices([{"symbol": "AAPL", "asset_class": "stock"}, {"symbol": "ZZZ", "asset_class": "stock"}])
    assert px["stock:AAPL"] == 348.2 and asked == ["ZZZ"]


def test_verdict_fundamentals_from_robinhood_ratings():
    from real_coach import verdict
    def get(path):
        if path.startswith("instruments/"):
            return {"results": [{"id": "iid"}]}
        if path.startswith("midlands/ratings/"):
            return {"summary": {"num_buy_ratings": 54, "num_hold_ratings": 14, "num_sell_ratings": 2, "mean_price_target": "235.8877"}}
        return {"results": [{"report": {"date": "2999-02-24"}}]}
    out = verdict._rh_fundamentals("NVDA", _get=get)
    assert out == {"target": 235.8877, "rec": "buy (54B/14H/2S)", "earnings": "2999-02-24"}


def test_weekly_review_closes_robinhood_for_stocks_only(monkeypatch):
    from real_coach import weekly_review as wr
    import yfinance
    asked = []
    monkeypatch.setattr(yfinance, "download", lambda t, **k: (asked.append(t), pd.DataFrame())[1])
    out = wr.load_closes({("AAPL", "stock")}, _daily_many=lambda syms, per: ({"AAPL": bars(30)}, {"AAPL": "Robinhood daily bars"}))
    assert list(out) == ["AAPL"] and asked == []


def test_replay_drills_robinhood_when_window_inside_five_years(monkeypatch):
    from real_coach import replay_drills as rd
    no_yahoo(monkeypatch)
    df = bars(200, end="2026-12-04")
    ser = rd.yf_closes("AAPL", "stock", "2026-10-01", "2026-12-01", _rh=lambda s, p: (df, "Robinhood daily bars (last bar 12-04)"))
    assert ser is not None and ser.attrs["source"].startswith("Robinhood") and ser.index.min() >= pd.Timestamp("2026-10-01")
