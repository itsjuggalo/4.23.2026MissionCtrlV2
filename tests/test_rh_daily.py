"""lib/rh_daily: Robinhood daily bars first, Yahoo only as a labelled fallback. Mocked network, no real calls."""
import sys
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from lib import rh_daily as rd  # noqa: E402


def rows(n, start="2026-11-02", interp_at=None):
    days = pd.bdate_range(start, periods=n)
    out = []
    for i, d in enumerate(days):
        out.append({"begins_at": f"{d:%Y-%m-%d}T00:00:00Z", "open_price": str(10 + i), "high_price": str(12 + i),
                    "low_price": str(9 + i), "close_price": str(11 + i), "volume": 1000 + i,
                    "interpolated": i == interp_at})
    return out


def test_parse_shape_and_interpolated_dropped():
    df = rd.parse(rows(5, interp_at=2))
    assert list(df.columns) == rd.COLS and len(df) == 4
    assert str(df.index.tz) == "America/New_York" and df.index[0].hour == 0
    assert df["Close"].iloc[0] == 11.0 and df["Volume"].iloc[0] == 1000.0


def test_fetch_many_batches_sequentially_and_maps_brk():
    calls = []

    def get(path):
        calls.append(path)
        syms = path.split("symbols=")[1].split("&")[0].split(",")
        return {"results": [{"symbol": s, "historicals": rows(8)} for s in syms]}

    syms = [f"S{chr(65 + i % 26)}{chr(65 + i // 26)}" for i in range(80)] + ["BRK-B"]
    out = rd.fetch_many(syms, "3mo", _get=get)
    assert len(calls) == 2 and "BRK.B" in out and len(out) == 81 and all("span=year" in c for c in calls)


def test_daily_robinhood_first_label():
    df, src = rd.daily("NVDA", "6mo", _get=lambda p: {"results": [{"symbol": "NVDA", "historicals": rows(10)}]},
                       _yahoo=lambda s, p: pytest.fail("Yahoo must not be called when Robinhood answers"))
    assert len(df) == 10 and src.startswith("Robinhood daily bars (last bar ")


def test_daily_falls_back_to_yahoo_labelled():
    def boom(path):
        raise OSError("down")
    y = rd.parse(rows(6))
    df, src = rd.daily("NVDA", "6mo", _get=boom, _yahoo=lambda s, p: y)
    assert len(df) == 6 and src.startswith("Yahoo daily bars (not Robinhood: Robinhood returned no daily bars")


def test_daily_both_fail_raises_naming_both():
    def boom(path):
        raise OSError("down")

    def yboom(s, p):
        raise RuntimeError("y down")
    with pytest.raises(ValueError, match="Yahoo failed"):
        rd.daily("NVDA", "6mo", _get=boom, _yahoo=yboom)


def test_daily_many_one_yahoo_batch_for_missing_only():
    def get(path):
        return {"results": [{"symbol": "AAA", "historicals": rows(5)}, {"symbol": "BBB", "historicals": []}]}
    seen = []
    frames, srcs = rd.daily_many(["AAA", "BBB"], "1y", _get=get,
                                 _yahoo_many=lambda m, p: (seen.append(m), {"BBB": rd.parse(rows(4))})[1])
    assert seen == [["BBB"]] and srcs["AAA"].startswith("Robinhood") and srcs["BBB"].startswith("Yahoo daily bars (not Robinhood")


def test_period_rows():
    assert rd._rows_for("5d") == 5 and rd._rows_for("1y") == 252 and rd._span("3mo") == "year" and rd._span("2y") == "5year"
