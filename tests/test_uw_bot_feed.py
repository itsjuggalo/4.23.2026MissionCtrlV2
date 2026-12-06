"""uw_bot_feed: plan + payload are built from the live command definition; nothing is sent here."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import uw_bot_feed as u  # noqa: E402

CFG = {"guild_id": "G", "channel_id": "C", "uw_app_id": "A", "command": "flow_ticker",
       "side_filter": "ALL", "limit": 30, "spacing_s": 75}
CMD = {"id": "1", "version": "2", "name": "flow_ticker", "application_id": "A", "options": [
    {"name": "ticker", "type": 3},
    {"name": "premium", "type": 3, "choices": [{"name": p, "value": p} for p in ("$5k+", "$25k+", "$100k+", "$250k+")]},
    {"name": "side_filter", "type": 3, "choices": [{"name": s, "value": s} for s in ("ALL", "ASK only")]},
    {"name": "limit", "type": 4, "choices": [{"name": str(n), "value": n} for n in (5, 10, 15, 20, 30)]}]}
CSV = '''Direxion Daily Semiconductor Bull 3X ETF
SOXL

"TradeDate","AccountTicker","StockTicker","SecurityDescription","Shares","Price","MarketValue","Cusip","HoldingsPercent"
"12/4/2026 12:00:00 AM","SOXL","","ICESEMI SWAP ASSET LEG","1","1","1","ICESEMGSL","52.4"
"12/4/2026 12:00:00 AM","SOXL","NVDA","NVIDIA CORP","1","1","1","67066G104","3.89"
"12/4/2026 12:00:00 AM","SOXL","AMD","ADVANCED MICRO DEVICES","1","1","1","007903107","5.95"
'''


def test_premiums_come_from_the_live_command():
    assert u.premium_choices(CMD) == ["$5k+", "$25k+", "$100k+", "$250k+"]


def test_payload_uses_all_filter_and_limit():
    p = u.build_payload(CFG, CMD, "SOXL", "$250k+", "sess", "9")
    assert [(o["name"], o["value"]) for o in p["data"]["options"]] == [
        ("ticker", "SOXL"), ("premium", "$250k+"), ("side_filter", "ALL"), ("limit", 30)]
    assert p["type"] == 2 and p["channel_id"] == "C" and p["data"]["id"] == "1"


def test_stops_when_the_bot_drops_a_choice():
    with pytest.raises(u.Stop):
        u.build_payload({**CFG, "side_filter": "EVERYTHING"}, CMD, "SOXL", "$5k+", "s", "1")
    with pytest.raises(u.Stop):
        u.premium_choices({"name": "flow_ticker", "options": [{"name": "premium", "choices": []}]})


def test_holdings_skip_swaps_and_sort_by_weight():
    h = u.parse_holdings_csv(CSV)
    assert h == {"as_of": "2026-12-04", "tickers": ["AMD", "NVDA"]}


def test_plan_states_count_and_duration():
    txt = u.plan_text(CFG, ["SOXL", "AMD"], u.premium_choices(CMD), "test")
    assert "2 ticker(s) x 4 premium choice(s) = 8 command(s)" in txt and "about 9 min" in txt
