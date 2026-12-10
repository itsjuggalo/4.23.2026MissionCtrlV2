"""AInvest flow desk, API-only rebuild (Mike 2026-12-09, DECISIONS R57). Fixtures in tests/fixtures/ainvest are
REAL recorded responses (2026-12-09 22:03-22:06 ET) except the news-success shape, which is built from AInvest's
published spec (docs.ainvest.com news.yaml) because the free plan answers 5105 for news. No network, no post."""
import json
import re
import sys
from pathlib import Path
from unittest import mock

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
FX = HERE / "fixtures" / "ainvest"

import ainvest_api as api  # noqa: E402
import aime_flow_desk as desk  # noqa: E402


def fx(name):
    return json.loads((FX / name).read_text())


# ---------------------------------------------------------------- parsing (recorded responses)
def test_consensus_parse_and_no_date():
    r = api.parse_consensus(fx("consensus_MU.json")["body"])
    assert r["status"] == "ok"
    assert (r["rating"], r["buy"], r["hold"], r["sell"], r["count"]) == ("Buy", 52, 3, 0, 55)
    assert (r["tp_avg"], r["tp_low"], r["tp_high"], r["tp_count"]) == (pytest.approx(1495.33, abs=0.01), 760.0, 3000.0, 15)
    assert r["data_date"] is None            # the API gives no date for consensus: never invent one


def test_consensus_null_is_missing_with_reason():
    r = api.parse_consensus({"data": None, "status_code": 0, "status_msg": "success"})
    assert r["status"] == "missing" and "no analyst ratings" in r["reason"]


def test_insider_parse_sorted_newest_first_with_counts():
    r = api.parse_insider(fx("insider_TSLA.json")["body"])
    assert r["status"] == "ok" and r["n"] == 10
    dates = [x["trade_date"] for x in r["rows"]]
    assert dates == sorted(dates, reverse=True)
    assert r["latest_trade_date"] == dates[0] == "2026-12-07"
    assert r["buys"] + r["sells"] + r["other"] == 10
    assert r["rows"][0]["name"] == "Taneja Vaibhav" and r["rows"][0]["trade_type"] == "sell"


def test_congress_parse_sorted_by_trade_date():
    r = api.parse_congress(fx("congress_MU.json")["body"])
    dates = [x["trade_date"] for x in r["rows"]]
    assert dates == sorted(dates, reverse=True) and r["latest_trade_date"] == "2026-10-01"
    assert r["rows"][0]["size"] == "$1K-$15K" and r["rows"][0]["party"] == "Republican"


def test_not_on_plan_5105_is_missing_with_reason():
    body = {"data": None, "status_code": 5105, "status_msg": "The current user level is not allowed ..."}
    r = api.parse_news(body)
    assert r["status"] == "missing" and "not on this plan" in r["reason"] and "5105" in r["reason"]


def test_news_success_shape_from_spec():
    # spec-shaped (UNVERIFIED against a live paid response): publish_time is epoch ms
    body = {"data": {"data": [{"news_id": "1", "content_id": "c1", "publish_time": 1796860800000,
                               "title": "Micron raises guidance", "source": "Wire", "tag_list": []}]},
            "status_code": 0, "status_msg": "success"}
    r = api.parse_news(body)
    assert r["status"] == "ok" and r["rows"][0]["title"] == "Micron raises guidance"
    assert r["rows"][0]["published_et"].startswith("2026-12-09") and r["rows"][0]["published_et"].endswith("ET")


def test_empty_rows_are_missing_not_zero():
    r = api.parse_insider({"data": {"data": []}, "status_code": 0, "status_msg": "success"})
    assert r["status"] == "missing" and "no insider trades" in r["reason"]


# ---------------------------------------------------------------- budget
class Clock:
    def __init__(self):
        self.t = 1000.0
        self.slept = []

    def now(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


def mk_budget(tmp_path, **kw):
    cfg = {"calls_per_minute": 3, "calls_per_run": 9, "calls_per_day": 300}
    cfg.update(kw)
    c = Clock()
    return api.Budget(cfg, tmp_path / "budget.json", clock=c.now, sleep=c.sleep, today=lambda: "2026-12-09"), c


def test_budget_never_exceeds_per_minute(tmp_path):
    b, c = mk_budget(tmp_path)
    stamps = []
    for _ in range(7):
        b.acquire()
        stamps.append(c.t)
    for i, t in enumerate(stamps):          # any 3 consecutive calls... window of 60 s holds at most 3 calls
        assert sum(1 for x in stamps if t - 60 < x <= t) <= 3


def test_budget_per_run_limit_raises(tmp_path):
    b, c = mk_budget(tmp_path, calls_per_run=2)
    b.acquire(); b.acquire()
    with pytest.raises(api.BudgetExceeded) as e:
        b.acquire()
    assert "per run" in str(e.value)


def test_budget_per_day_limit_survives_new_process(tmp_path):
    b, c = mk_budget(tmp_path, calls_per_day=2)
    b.acquire(); b.acquire()
    b2, _ = mk_budget(tmp_path, calls_per_day=2)
    with pytest.raises(api.BudgetExceeded) as e:
        b2.acquire()
    assert "per day" in str(e.value)


def test_budget_minute_window_survives_new_process(tmp_path):
    b, c = mk_budget(tmp_path)
    for _ in range(3):
        b.acquire()
    b2 = api.Budget({"calls_per_minute": 3, "calls_per_run": 9, "calls_per_day": 300}, tmp_path / "budget.json",
                    clock=c.now, sleep=c.sleep, today=lambda: "2026-12-09")
    before = c.t
    b2.acquire()
    assert c.t - before >= 55               # had to wait for the first call to leave the 60 s window


# ---------------------------------------------------------------- client
def mk_client(tmp_path, responses, **bk):
    b, c = mk_budget(tmp_path, **bk)
    calls = []

    def http(url, params=None, headers=None, timeout=None):
        calls.append((url, dict(params or {})))
        assert "Bearer" in headers["Authorization"]
        m = mock.Mock()
        m.status_code = 200
        m.json.return_value = responses.pop(0)
        return m

    cl = api.Client(key="k" * 33, budget=b, http=http, cache_dir=tmp_path / "cache", clock=c.now,
                    now_et=lambda: "2026-12-09 22:03 ET")
    return cl, calls


def test_cache_means_no_second_call(tmp_path):
    cl, calls = mk_client(tmp_path, [fx("consensus_MU.json")["body"]])
    a = cl.get("analysis-ratings/consensus", {"ticker": "MU"}, ttl=3600)
    b = cl.get("analysis-ratings/consensus", {"ticker": "MU"}, ttl=3600)
    assert len(calls) == 1 and a["body"] == b["body"] and b["cached"] is True


def test_4014_raises_rate_limited_and_is_not_cached(tmp_path):
    cl, calls = mk_client(tmp_path, [{"data": None, "status_code": 4014, "status_msg": "Your request frequency is limited"}])
    with pytest.raises(api.RateLimited):
        cl.get("ownership/insider", {"ticker": "MU"}, ttl=3600)
    assert not list((tmp_path / "cache").glob("*")) if (tmp_path / "cache").exists() else True


# ---------------------------------------------------------------- card (dry-run render)
CFG = {"max_tickers": 3, "insider_rows_shown": 2, "congress_rows_shown": 2, "digest_max_age_min": 45,
       "endpoints": {"news": {"enabled": False, "reason": "not on this plan (AInvest status 5105 on 2026-12-09)"}}}


def fake_fetch(sym):
    if sym not in ("MU", "TSLA"):
        m = api.missing("no recorded response for this ticker in the test fixtures")
        return {"consensus": m, "insider": m, "congress": m, "news": m}
    return {"consensus": api.parse_consensus(fx(f"consensus_{sym}.json")["body"]) | {"fetched_et": "2026-12-09 22:05 ET"},
            "insider": api.parse_insider(fx(f"insider_{sym}.json")["body"]) | {"fetched_et": "2026-12-09 22:05 ET"},
            "congress": api.parse_congress(fx(f"congress_{sym}.json")["body"]) | {"fetched_et": "2026-12-09 22:06 ET"},
            "news": api.missing(CFG["endpoints"]["news"]["reason"])}


def test_render_card_from_recorded_responses():
    d = fx("digest.json")
    tick = [t for t in desk.top_flow_tickers(d) if t["symbol"] in ("MU", "TSLA")]
    card = desk.render(tick, d, False, fake_fetch, CFG, stale=False)
    print(card)
    assert "MU" in card and "TSLA" in card
    assert card.count("AInvest") >= 6                                   # source on every API-sourced line
    assert "2026-10-16" in card and "2026-12-07" in card                # the API's own trade dates
    assert "data date not given" in card                                # consensus has no date: stated, not invented
    assert "News headlines: missing" in card and "not on this plan" in card
    assert "Buy" in card and "52" in card and "$1,495" in card
    assert "None" not in card and not re.search(r"\bnan\b", card.lower())
    low = card.lower()
    for bad in ("score", "stop loss", "take profit", "position size", "unavailable"):
        assert bad not in low
    assert len(card) < 3800


def test_missing_value_is_named_not_zeroed():
    d = fx("digest.json")
    tick = [t for t in desk.top_flow_tickers(d) if t["symbol"] == "MU"]

    def f(sym):
        r = fake_fetch(sym)
        r["congress"] = api.missing("no Congress trades returned by AInvest")
        r["consensus"] = api.missing("analyst history: not on this plan")
        return r
    card = desk.render(tick, d, False, f, CFG, stale=False)
    assert "Congress trades: missing" in card and "no Congress trades returned" in card
    assert "analyst history: not on this plan" in card


def test_t0_tiers_match_real_labels():
    d = fx("digest.json")
    assert desk.t0_flows(d), "digest labels are T0_MEGA / T1_HUGE; the old exact match on 'T0'/'T1' never fired"


# ---------------------------------------------------------------- exit codes
def run(*argv):
    with mock.patch.object(sys, "argv", ["aime_flow_desk.py", *argv]):
        return desk.main()


def test_dry_run_exit_zero_and_no_post(tmp_path, capsys):
    with mock.patch.object(desk, "load_digest", lambda: fx("digest.json")), \
            mock.patch.object(desk, "make_fetcher", lambda cfg, run_state: fake_fetch), \
            mock.patch.object(desk, "post_discord", side_effect=AssertionError("posted")):
        assert run("--digest", "--dry") == 0
    assert "AInvest Flow Desk" in capsys.readouterr().out


def test_budget_hit_says_so_and_exits_nonzero(tmp_path, capsys):
    def boom(cfg, st):
        def f(sym):
            raise api.BudgetExceeded("per run limit 9 reached")
        return f
    with mock.patch.object(desk, "load_digest", lambda: fx("digest.json")), \
            mock.patch.object(desk, "make_fetcher", boom), \
            mock.patch.object(desk, "post_discord", lambda m: 1):
        rc = run("--digest", "--dry")
    out = capsys.readouterr().out
    assert rc == 4 and "request budget reached" in out


def test_rate_limited_exits_nonzero():
    def boom(cfg, st):
        def f(sym):
            raise api.RateLimited("4014")
        return f
    with mock.patch.object(desk, "load_digest", lambda: fx("digest.json")), mock.patch.object(desk, "make_fetcher", boom):
        assert run("--digest", "--dry") == 4


def test_stale_digest_blocks_post_fail_closed():
    with mock.patch.object(desk, "load_digest", lambda: fx("digest.json")), \
            mock.patch.object(desk, "digest_age_min", lambda d: 400.0), \
            mock.patch.object(desk, "post_discord", side_effect=AssertionError("posted")):
        assert run("--digest", "--post") == 5


def test_post_exit_codes():
    with mock.patch.object(desk, "load_digest", lambda: fx("digest.json")), \
            mock.patch.object(desk, "digest_age_min", lambda d: 1.0), \
            mock.patch.object(desk, "make_fetcher", lambda cfg, st: fake_fetch), \
            mock.patch.object(desk, "render", lambda *a, **k: "x" * 3000):
        with mock.patch.object(desk, "post_discord", lambda m: 1):
            assert run("--digest", "--post") == 1
        with mock.patch.object(desk, "post_discord", lambda m: 2):
            assert run("--digest", "--post") == 0


def test_no_cookie_or_aime_chat_left():
    src = (HERE.parent / "aime_flow_desk.py").read_text() + (HERE.parent / "ainvest_api.py").read_text()
    for bad in ("aime_client", "ainvest_cookie", "ainvest_login", "ask_aime", "cdp"):
        assert bad not in src
    assert not re.search(r"api\.telegram\.org", src)


def test_wrapper_propagates_exit_code_and_timeout_fits_budget():
    src = (HERE.parent / "run_aime_flow_desk.sh").read_text()
    assert 'RC=$?' in src and 'exit "$RC"' in src
    m = re.search(r"timeout (\d+)", src)
    assert int(m.group(1)) >= 9 * 20 + 30   # 9 calls at 3/min = 180 s of pacing + margin


def test_chunking_keeps_ticker_blocks_whole_and_under_cap():
    d = fx("digest.json")
    tick = [t for t in desk.top_flow_tickers(d) if t["symbol"] in ("MU", "TSLA")]
    card = desk.render(tick, d, False, fake_fetch, CFG, stale=False)
    parts = desk.chunk(card, 1400)
    assert len(parts) >= 2 and all(len(p) <= 1400 for p in parts)
    assert "\n\n".join(parts) == card              # nothing lost, nothing reordered
    assert sum(p.count("**MU**") for p in parts) == 1 and any(p.lstrip().startswith("**TSLA**") or "**TSLA**" in p for p in parts)


def test_insider_without_position_not_printed_as_none():
    assert "None" not in desk._insider_who({"name": "ARNOLD FRANCES", "position": None, "shares_chg": -82, "price": 291})


def test_insider_shown_trade_is_the_largest_of_the_newest_date_not_a_zero_share_row():
    # AInvest returned a 0-share "sell" first for MU on 2026-10-16; the card must not headline "+0 sh · sell".
    import ainvest_api as api
    body = {"status_code": 0, "data": {"data": [
        {"name": "A", "position": "CFO", "trade_date": "2026-10-16", "filing_date": "2026-10-20", "trade_type": "sell",
         "shares_chg": 0, "price": 902, "shares_held": 10},
        {"name": "A", "position": "CFO", "trade_date": "2026-10-16", "filing_date": "2026-10-20", "trade_type": "sell",
         "shares_chg": -5000, "price": 900, "shares_held": 10},
        {"name": "A", "position": "CFO", "trade_date": "2026-10-16", "filing_date": "2026-10-20", "trade_type": "sell",
         "shares_chg": -100, "price": 901, "shares_held": 10},
        {"name": "B", "position": "CEO", "trade_date": "2026-10-01", "filing_date": "2026-10-03", "trade_type": "sell",
         "shares_chg": -90000, "price": 800, "shares_held": 10}]}}
    r = api.parse_insider(body)
    assert r["rows"][0]["shares_chg"] == -5000
    assert r["latest_trade_date"] == "2026-10-16" and r["sells"] == 4
