"""aime_discord_bot._grade_ticker: the live price is Robinhood quote.v1 first; Yahoo only as a labelled fallback. No network."""
import sys, types
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _rh_load import load, pin  # noqa: E402
pin()


def _load():
    try:
        return load("aime_discord_bot")
    except Exception as e:  # discord import / token at import time
        import pytest
        pytest.skip(f"aime_discord_bot not importable here: {type(e).__name__}")


def test_last_price_robinhood_then_labelled_yahoo(monkeypatch):
    m = _load()
    import pandas as pd
    price_guard = load("price_guard")
    calls = []
    yf = types.ModuleType("yfinance")
    yf.Ticker = lambda s: types.SimpleNamespace(history=lambda **k: (calls.append(1), pd.DataFrame({"Close": [7.0]}))[1])
    monkeypatch.setitem(sys.modules, "yfinance", yf)
    monkeypatch.setattr(price_guard, "fresh", lambda syms, now=None: {"AAA": {"ok": True, "provider": "robinhood", "price": 12.5}})
    assert m._last_price("AAA") == 12.5 and not calls and m._PX_SRC["AAA"] == "Robinhood"
    monkeypatch.setattr(price_guard, "fresh", lambda syms, now=None: {"AAA": {"ok": False}})
    assert m._last_price("AAA") == 7.0 and calls and m._PX_SRC["AAA"] == "Yahoo, not Robinhood"
