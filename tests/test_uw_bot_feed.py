"""uw_bot_feed: plan + payload are built from the live command definition; nothing is sent here."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import uw_bot_feed as u  # noqa: E402

CFG = {"guild_id": "G", "channel_id": "C", "uw_app_id": "A", "command": "flow_ticker",
       "side_filter": "ALL", "limit": 30, "spacing_s": 75,
       "house": {"enabled": True, "app_id": "H", "command": "flow", "ticker_option": "ticker"},
       "earnings": {"premiums": ["$100k+"], "max_names": 2, "window_cmd": ["x"], "window_cwd": ".",
                    "window_timeout_s": 5}}
HOUSE = {"id": "9", "version": "3", "name": "flow", "application_id": "H", "options": [
    {"name": "ticker", "type": 3}, {"name": "type", "type": 3}, {"name": "days", "type": 4}]}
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
    jobs = u.build_jobs(CFG, ["SOXL", "AMD"], u.premium_choices(CMD), house=False)
    txt = u.plan_text(CFG, jobs, u.premium_choices(CMD), "test")
    assert "8 command(s) for 2 ticker(s) (8 UW card(s) + 0 house /flow)" in txt and "about 9 min" in txt


def test_a_soxl_run_is_four_uw_cards_then_the_house_flow():
    jobs = u.build_jobs(CFG, ["SOXL"], u.premium_choices(CMD), house=True)
    assert [(j["kind"], j["premium"]) for j in jobs] == [("uw", "$5k+"), ("uw", "$25k+"), ("uw", "$100k+"),
                                                         ("uw", "$250k+"), ("house", "-")]
    txt = u.plan_text(CFG, jobs, u.premium_choices(CMD), "test")
    assert "5 command(s) for 1 ticker(s) (4 UW card(s) + 1 house /flow)" in txt and "about 5 min" in txt


def test_house_payload_sends_only_the_ticker_to_synth_control():
    p = u.build_house_payload(CFG, HOUSE, "SOXL", "sess", "1")
    assert p["application_id"] == "H" and p["channel_id"] == "C" and p["data"]["name"] == "flow"
    assert p["data"]["options"] == [{"type": 3, "name": "ticker", "value": "SOXL"}]
    assert "guild_id" not in p["data"]
    guild = u.build_house_payload(CFG, {**HOUSE, "guild_id": "G"}, "SOXL", "sess", "1")
    assert guild["data"]["guild_id"] == "G"                            # server-registered command names its guild
    with pytest.raises(u.Stop):
        u.build_house_payload(CFG, {**HOUSE, "options": []}, "SOXL", "sess", "1")


def test_find_command_tells_the_two_bots_apart():
    index = [CMD, HOUSE, {**HOUSE, "application_id": "A"}]            # the UW bot has its own /flow too
    assert u.find_command(CFG, "", index)["id"] == "1"
    assert u.find_command(CFG, "", index, "H", "flow")["application_id"] == "H"
    with pytest.raises(u.Stop, match="house bot"):
        u.find_command(CFG, "", [CMD], "H", "flow")


def _msg(mid, app, name, user="ME", **kw):
    return {"id": str(mid), "author": {"id": app}, "interaction": {"name": name, "user": {"id": user}}, **kw}


def test_match_reply_takes_only_our_finished_answer():
    card = _msg(10, "A", "flow_ticker", embeds=[{"title": "SOXL - All $5K+ Flow - Fri Dec 4", "image": {"url": "x"}}])
    assert u.match_reply(CFG, card, 5, "SOXL", "ME")["has_image"] is True
    assert u.match_reply(CFG, card, 5, "AMD", "ME") is None                       # another ticker's card
    assert u.match_reply(CFG, card, 10, "SOXL", "ME") is None                     # older than our command
    assert u.match_reply(CFG, {**card, "interaction": {"name": "flow_ticker", "user": {"id": "X"}}}, 5, "SOXL", "ME") is None
    assert u.match_reply(CFG, _msg(11, "H", "flow", content=""), 5, "SOXL", "ME", "house") is None   # still thinking
    text = _msg(12, "H", "flow", content="SOXL flow\nnet -$619K")
    assert u.match_reply(CFG, text, 5, "SOXL", "ME", "house")["title"] == "SOXL flow net -$619K"
    img = _msg(13, "H", "flow", content="", attachments=[{"filename": "flow_SOXL.png"}])
    assert u.match_reply(CFG, img, 5, "SOXL", "ME", "house") == {"message_id": "13", "title": "flow_SOXL.png", "has_image": True}
    assert u.match_reply(CFG, text, 5, "SOXL", "ME", "uw") is None                 # the house reply is not a UW card


class _R:
    def __init__(self, rc, out, err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


def test_earnings_names_come_from_missionctrl_and_are_capped(monkeypatch):
    monkeypatch.setattr(u, "holdings", lambda cfg: {"tickers": ["AVGO", "MU", "AMD"], "as_of": "2026-12-04"})
    doc = ('warning line\n{"window_days": 30, "names": [{"ticker": "avgo", "date": "2026-12-09", "days_away": 3},'
           '{"ticker": "MU", "date": "2026-12-17", "days_away": 11}, {"ticker": "AMD", "date": "2027-01-04"}], "skipped": []}')
    names, note = u.earnings_names(CFG, run=lambda *a, **k: _R(0, doc))
    assert [n["ticker"] for n in names] == ["AVGO", "MU"] and "AVGO 2026-12-09" in note and "within 30 days" in note
    jobs = u.build_jobs(CFG, [n["ticker"] for n in names], CFG["earnings"]["premiums"], house=True)
    assert [(j["ticker"], j["kind"]) for j in jobs] == [("AVGO", "uw"), ("AVGO", "house"), ("MU", "uw"), ("MU", "house")]


@pytest.mark.parametrize("result", [_R(1, "", "finnhub: HTTP 429"), _R(0, "not json"), _R(0, '{"nope": 1}')])
def test_earnings_lookup_failure_sends_nothing(monkeypatch, result):
    monkeypatch.setattr(u, "holdings", lambda cfg: {"tickers": [], "as_of": "x"})
    with pytest.raises(u.Stop, match="earnings window lookup"):
        u.earnings_names(CFG, run=lambda *a, **k: result)


# ─── UW chart commands (Mike 2026-12-07 "add top 4"): their own 19:52 ET run, --only extra ─────────────────────
XCFG = {**CFG, "tickers": ["SOXL"], "extras": {"commands": [
    {"name": "netflow", "options": {"type": "put & call premium"}},
    {"name": "options_activity", "options": {"limit": "15"}}]}}
NETFLOW = {"id": "7", "version": "4", "name": "netflow", "application_id": "A", "options": [
    {"name": "ticker", "type": 3},
    {"name": "type", "type": 3, "choices": [{"name": "put & call premium", "value": "premium"},
                                            {"name": "put & call volume", "value": "volume"}]}]}


def test_extras_follow_the_configured_ticker_only_and_name_each_chart():
    jobs = u.build_jobs(XCFG, ["SOXL", "AMD"], ["$5k+"], house=False, extras=True)
    assert [(j["ticker"], j["kind"], j.get("name")) for j in jobs] == [
        ("SOXL", "uw", None), ("SOXL", "extra", "netflow"), ("SOXL", "extra", "options_activity"), ("AMD", "uw", None)]
    only = [j for j in jobs if j["kind"] == "extra"]
    txt = u.plan_text(XCFG, only, ["$5k+"], "test")
    assert "2 command(s) for 1 ticker(s) (0 UW card(s) + 0 house /flow + 2 UW chart(s): /netflow, /options_activity)" in txt
    assert u.build_jobs(XCFG, ["SOXL"], ["$5k+"], house=True) == [                           # off unless asked
        {"ticker": "SOXL", "kind": "uw", "premium": "$5k+"}, {"ticker": "SOXL", "kind": "house", "premium": "-"}]


def test_extra_payload_resolves_a_choice_by_the_name_the_client_shows():
    p = u.build_extra_payload(XCFG, NETFLOW, "SOXL", {"type": "put & call premium"}, "s", "1")
    assert p["application_id"] == "A" and p["data"]["name"] == "netflow" and p["channel_id"] == "C"
    assert p["data"]["options"] == [{"type": 3, "name": "ticker", "value": "SOXL"},
                                    {"type": 3, "name": "type", "value": "premium"}]
    with pytest.raises(u.Stop, match="not a choice"):
        u.build_extra_payload(XCFG, NETFLOW, "SOXL", {"type": "net delta"}, "s", "1")
    with pytest.raises(u.Stop):
        u.build_extra_payload(XCFG, NETFLOW, "SOXL", {"days": "5"}, "s", "1")       # option the bot dropped


def test_match_reply_finds_our_chart_by_its_command_name():
    chart = {"id": "20", "author": {"id": "A"}, "interaction_metadata": {"name": "netflow", "user": {"id": "ME"}},
             "embeds": [{"title": "SOXL - Net Flow -  Net Put / Call Premium - Mon Dec 7", "image": {"url": "x"}}]}
    assert u.match_reply(XCFG, chart, 5, "SOXL", "ME", "extra", "netflow")["has_image"] is True
    assert u.match_reply(XCFG, chart, 5, "SOXL", "ME", "extra", "flow_expiry") is None        # another chart
    assert u.match_reply(XCFG, chart, 5, "SOXL", "ME") is None                                # not a /flow_ticker card
    assert u.match_reply(XCFG, chart, 5, "AMD", "ME", "extra", "netflow") is None             # another ticker


def test_a_chart_only_plan_lists_only_what_it_sends():
    only = [j for j in u.build_jobs(XCFG, ["SOXL"], ["$5k+"], house=True, extras=True) if j["kind"] == "extra"]
    txt = u.plan_text(XCFG, only, ["$5k+"], "test")
    assert "UW      :" not in txt and "house   :" not in txt and "tickers : SOXL" in txt
    full = u.plan_text(XCFG, u.build_jobs(XCFG, ["SOXL"], ["$5k+"], house=True), ["$5k+"], "test")
    assert "UW      :" in full and "house   :" in full
