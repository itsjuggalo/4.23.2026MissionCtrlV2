"""ainvest_cache.assemble: a row keeps the time it was really read, and a run that read nothing does not re-date the file.

Before 2026-12-12 every run stamped asOf = now, so rows carried forward from an earlier run (a used-up daily limit leaves
0 of 16 answered) read as fresh. No network here. Run: python3 -m pytest test_ainvest_cache_time.py -q
"""
import ainvest_cache as ac

T1 = "2026-12-11T13:05:00+00:00"
T2 = "2026-12-11T18:05:00+00:00"
ROW = {"count": 71, "buy": 55, "hold": 14, "sell": 2, "average_rating": "Buy", "target": {"count": 60, "high": 300, "average": 217.0, "low": 150}}
TRADE = [{"name": "A Member", "trade_type": "buy", "trade_date": "2026-11-20"}]


def test_a_refreshed_row_gets_this_runs_time():
    out = ac.assemble({}, ["NVDA"], {"NVDA": {"analyst": ROW, "congress": TRADE}}, T1)
    assert out["analystAt"] == {"NVDA": T1} and out["congressAt"] == {"NVDA": T1}
    assert out["asOf"] == T1 and out["checkedAt"] == T1
    assert out["stats"] == {"analyst_ok": 1, "congress_ok": 1, "tickers": 1}


def test_a_carried_row_keeps_the_time_it_was_read():
    first = ac.assemble({}, ["NVDA", "TSLA"], {"NVDA": {"analyst": ROW, "congress": TRADE}, "TSLA": {"analyst": ROW, "congress": []}}, T1)
    second = ac.assemble(first, ["NVDA", "TSLA"], {"NVDA": {"analyst": None, "congress": None}, "TSLA": {"analyst": ROW, "congress": None}}, T2)
    assert second["analyst"]["NVDA"] == ROW and second["analystAt"]["NVDA"] == T1      # carried, with its own time
    assert second["analystAt"]["TSLA"] == T2
    assert second["congressAt"] == {"NVDA": T1, "TSLA": T1}
    assert second["errors"] == {"NVDA": "analyst;congress;", "TSLA": "congress;"}


def test_a_run_that_read_nothing_does_not_re_date_the_file():
    first = ac.assemble({}, ["NVDA"], {"NVDA": {"analyst": ROW, "congress": TRADE}}, T1)
    second = ac.assemble(first, ["NVDA"], {"NVDA": {"analyst": None, "congress": None}}, T2)
    assert second["asOf"] == T1 and second["generatedMs"] == first["generatedMs"]
    assert second["checkedAt"] == T2 and second["stats"]["analyst_ok"] == 0
    assert second["analyst"]["NVDA"] == ROW


def test_an_old_file_without_row_times_gives_its_rows_no_time():
    old = {"asOf": T1, "generatedMs": 1, "analyst": {"NVDA": ROW}, "congress": {"NVDA": TRADE}}
    out = ac.assemble(old, ["NVDA"], {"NVDA": {"analyst": None, "congress": None}}, T2)
    assert out["analyst"]["NVDA"] == ROW and "NVDA" not in out["analystAt"] and "NVDA" not in out["congressAt"]
    assert out["asOf"] == T1


def test_an_empty_trade_list_is_a_real_answer():
    out = ac.assemble({"congress": {"JPM": TRADE}, "congressAt": {"JPM": T1}}, ["JPM"], {"JPM": {"analyst": None, "congress": []}}, T2)
    assert out["congress"]["JPM"] == [] and out["congressAt"]["JPM"] == T2 and out["asOf"] == T2


def test_a_ticker_the_run_never_reached_is_carried_untouched():
    first = ac.assemble({}, ["NVDA", "TSLA"], {"NVDA": {"analyst": ROW, "congress": TRADE}, "TSLA": {"analyst": ROW, "congress": TRADE}}, T1)
    second = ac.assemble(first, ["NVDA", "TSLA"], {"NVDA": {"analyst": ROW, "congress": TRADE}}, T2)   # runtime cap before TSLA
    assert second["analystAt"] == {"NVDA": T2, "TSLA": T1} and "TSLA" not in second["errors"]


def test_a_row_not_asked_this_run_is_carried_with_no_error():
    first = ac.assemble({}, ["NVDA"], {"NVDA": {"analyst": ROW, "congress": TRADE}}, T1)
    second = ac.assemble(first, ["NVDA"], {"NVDA": {"congress": []}}, T2)      # analyst still fresh: not asked
    assert second["analystAt"]["NVDA"] == T1 and second["congressAt"]["NVDA"] == T2 and second["errors"] == {}
    assert second["stats"]["analyst_ok"] == 0 and second["stats"]["congress_ok"] == 1


NOW = "2026-12-11T20:05:00+00:00"
RECENT, OLD = "2026-12-11T18:05:00+00:00", "2026-12-10T13:05:00+00:00"       # 2 h and 31 h before NOW


def test_plan_asks_only_rows_older_than_the_minimum_age():
    prior = {"analyst": {"NVDA": ROW, "TSLA": ROW}, "analystAt": {"NVDA": RECENT, "TSLA": OLD},
             "congress": {"NVDA": TRADE}, "congressAt": {"NVDA": RECENT}}
    assert ac.plan(prior, ["NVDA", "TSLA", "AMD"], NOW) == [("TSLA", True, True), ("AMD", True, True)]


def test_plan_asks_one_half_when_only_that_half_is_old():
    prior = {"analyst": {"NVDA": ROW}, "analystAt": {"NVDA": RECENT}, "congress": {"NVDA": TRADE}, "congressAt": {"NVDA": OLD}}
    assert ac.plan(prior, ["NVDA"], NOW) == [("NVDA", False, True)]


def test_plan_asks_a_row_whose_time_is_there_but_the_row_is_not():
    assert ac.plan({"analystAt": {"NVDA": RECENT}, "congressAt": {"NVDA": RECENT}, "congress": {"NVDA": []}}, ["NVDA"], NOW) == [("NVDA", True, False)]


def test_ticker_list_adds_the_days_flow_names_after_the_defaults(tmp_path):
    f = tmp_path / "enrich.json"
    f.write_text('{"tickers": {"MRNA": {}, "NVDA": {}, "bad ticker!": {}, "GEV": {}}}')
    assert ac.ticker_list(["SPY", "NVDA"], f, cap=10) == ["SPY", "NVDA", "MRNA", "GEV"]
    assert ac.ticker_list(["SPY", "NVDA"], f, cap=3) == ["SPY", "NVDA", "MRNA"]
    assert ac.ticker_list(["SPY", "NVDA"], tmp_path / "missing.json", cap=10) == ["SPY", "NVDA"]


class FakeBudget:
    def __init__(self, stop_after=None):
        self.calls, self.stop_after = 0, stop_after

    def acquire(self):
        if self.stop_after is not None and self.calls >= self.stop_after:
            raise ac.BudgetExceeded("per day limit 300 calls reached")
        self.calls += 1


def _client(monkeypatch, budget, payload):
    c = ac.McpClient("https://example.invalid", "TEST-KEY-NOT-REAL", budget=budget)
    import json as _json
    body = _json.dumps({"result": {"content": [{"text": _json.dumps(payload)}]}})
    posts = []
    monkeypatch.setattr(c, "_post", lambda m, p: (posts.append(p.get("name")), (200, {}, body))[1])
    return c, posts


def test_every_gateway_call_takes_its_turn_in_the_shared_budget(monkeypatch):
    b = FakeBudget()
    c, posts = _client(monkeypatch, b, {"status_code": 0, "data": {"analysts_ratings": {"count": 1, "buy": 1}, "target_price": {}}})
    assert ac.fetch_analyst(c, "NVDA")["buy"] == 1
    assert b.calls == 1 and posts == ["get-analyst-ratings"]


def test_collect_stops_at_our_own_cap_and_keeps_what_it_read(monkeypatch):
    b = FakeBudget(stop_after=3)
    c, posts = _client(monkeypatch, b, {"status_code": 0, "data": {"analysts_ratings": {"count": 1, "buy": 1}, "target_price": {}, "data": []}})
    out = ac.collect(c, [("NVDA", True, True), ("TSLA", True, True), ("AMD", True, True)], sleep=lambda s: None)
    assert list(out) == ["NVDA", "TSLA"]
    assert set(out["NVDA"]) - {"at"} == {"analyst", "congress"} and set(out["TSLA"]) - {"at"} == {"analyst"}     # TSLA's second half was cut
    assert len(posts) == 3


def test_collect_asks_only_the_planned_half(monkeypatch):
    c, posts = _client(monkeypatch, FakeBudget(), {"status_code": 0, "data": {"data": []}})
    out = ac.collect(c, [("NVDA", False, True)], sleep=lambda s: None)
    assert out["NVDA"]["congress"] == [] and "analyst" not in out["NVDA"] and posts == ["get-ownership-congress"]


T1B = "2026-12-11T13:05:20+00:00"
T1C = "2026-12-11T13:05:40+00:00"


def test_a_row_keeps_the_minute_it_was_read_not_the_end_of_the_run():
    # A 42-row run takes about 14 minutes at 3 requests a minute; the first row must not carry the last row's time.
    results = {"NVDA": {"analyst": ROW, "congress": TRADE, "at": {"analyst": T1, "congress": T1B}},
               "TSLA": {"analyst": ROW, "at": {"analyst": T1C}}}
    out = ac.assemble({}, ["NVDA", "TSLA"], results, T2)
    assert out["analystAt"] == {"NVDA": T1, "TSLA": T1C} and out["congressAt"] == {"NVDA": T1B}
    assert out["asOf"] == T2 and out["checkedAt"] == T2          # the file's time is the end of the run


def test_collect_stamps_each_half_with_the_clock_at_its_read(monkeypatch):
    c, _ = _client(monkeypatch, FakeBudget(), {"status_code": 0, "data": {"analysts_ratings": {"count": 1, "buy": 1}, "target_price": {}, "data": []}})
    ticks = iter([T1, T1B, T1C])
    out = ac.collect(c, [("NVDA", True, True), ("TSLA", True, False)], sleep=lambda s: None, wall=lambda: next(ticks))
    assert out["NVDA"]["at"] == {"analyst": T1, "congress": T1B} and out["TSLA"]["at"] == {"analyst": T1C}


# -- "AInvest answered: no analyst covers this" is an answer, not a failed request (index ETFs: SPY, QQQ, IWM) --------------

def test_an_answer_with_no_ratings_is_no_coverage_and_an_error_answer_is_a_failure(monkeypatch):
    c, _ = _client(monkeypatch, FakeBudget(), {"status_code": 0, "data": {}})
    assert ac.fetch_analyst(c, "SPY") == ac.NO_COVERAGE
    c, _ = _client(monkeypatch, FakeBudget(), {"status_code": 5000, "status_msg": "Request info error"})
    assert ac.fetch_analyst(c, "SPY") is None


def test_no_coverage_is_stored_with_its_time_and_is_not_an_error():
    out = ac.assemble({}, ["SPY", "NVDA"], {"SPY": {"analyst": ac.NO_COVERAGE, "congress": TRADE, "at": {"analyst": T1, "congress": T1B}},
                                           "NVDA": {"analyst": ROW, "congress": TRADE}}, T2)
    assert out["analystNone"] == {"SPY": T1} and "SPY" not in out["analyst"] and "SPY" not in out["analystAt"]
    assert out["errors"] == {} and out["stats"] == {"analyst_ok": 1, "congress_ok": 2, "tickers": 2, "analyst_none": 1}


def test_a_stored_row_survives_a_later_no_coverage_answer():
    first = ac.assemble({}, ["NVDA"], {"NVDA": {"analyst": ROW, "congress": TRADE}}, T1)
    second = ac.assemble(first, ["NVDA"], {"NVDA": {"analyst": ac.NO_COVERAGE}}, T2)
    assert second["analyst"]["NVDA"] == ROW and second["analystAt"]["NVDA"] == T1 and second["analystNone"] == {"NVDA": T2}


def test_plan_does_not_ask_again_while_a_no_coverage_answer_is_fresh():
    prior = {"analyst": {}, "congress": {"SPY": TRADE}, "congressAt": {"SPY": "2026-12-11T13:05:00+00:00"}, "analystNone": {"SPY": "2026-12-11T13:05:00+00:00"}}
    assert ac.plan(prior, ["SPY"], NOW) == []                                         # 7 h old: nothing due
    assert ac.plan(prior, ["SPY"], "2026-12-12T13:05:00+00:00") == [("SPY", True, True)]   # 24 h old: ask again


def test_a_run_that_only_heard_no_coverage_did_not_fail():
    out = ac.assemble({}, ["SPY"], {"SPY": {"analyst": ac.NO_COVERAGE}}, T1)
    assert ac.run_failed(out["stats"], asked=1) is False
    assert ac.run_failed({"analyst_ok": 0, "congress_ok": 0, "tickers": 1, "analyst_none": 0}, asked=2) is True
    assert ac.run_failed({"analyst_ok": 0, "congress_ok": 0, "tickers": 1, "analyst_none": 0}, asked=0) is False
