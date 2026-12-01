"""lot_engine: round-trips across a stock split are put on one share basis (forward, reverse, two splits, none).
Offline: a throwaway SQLite file per test, a fake split source. Nothing touches ~/portfolio/mike.sqlite."""
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from real_coach.fills import db, lot_engine as L  # noqa: E402

SRC = L.SPLIT_SOURCE
MS = lambda iso: __import__("datetime").datetime.fromisoformat(iso + "+00:00").timestamp() * 1000  # noqa: E731


def make_db(path: Path, fills):
    con = sqlite3.connect(str(path))
    con.executescript(db.SCHEMA)
    for i, (sym, side, qty, px, at) in enumerate(fills):
        con.execute("INSERT INTO fills(broker,asset_class,broker_order_id,symbol,side,qty,price,amount_usd,filled_at)"
                    " VALUES('robinhood','stock',?,?,?,?,?,?,?)", (f"o{i}", sym, side, qty, px, -qty * px, at))
    con.commit()
    return con


def splits(table):
    """fake loader: {symbol: [(iso_date, num, den)]}; a symbol mapped to Exception raises."""
    def f(sym):
        v = table.get(sym, [])
        if isinstance(v, Exception):
            raise v
        return [(MS(d + "T14:30:00"), n, den, d) for d, n, den in v]
    return f


def trips_of(con, splits_for):
    return L.compute_trips(L._fills(con), splits_for)[0]


def test_forward_split_ten_for_one_is_put_on_one_basis(tmp_path):
    con = make_db(tmp_path / "m.sqlite", [("AAA", "buy", 1.0, 500.0, "2024-01-02T15:00:00Z"),
                                          ("AAA", "sell", 10.0, 40.0, "2024-12-02T15:00:00Z")])
    [t] = trips_of(con, splits({"AAA": [("2024-06-03", 10, 1)]}))
    assert t["pnl_pct"] == pytest.approx((40.0 / 50.0 - 1) * 100, abs=0.005)       # -20.00, not -92
    assert t["pnl_usd"] == pytest.approx((40.0 - 50.0) * 10.0)                       # -100.00
    assert t["qty"] == pytest.approx(1.0) and t["entry_px"] == 500.0                 # entry basis kept
    assert t["split_ratio"] == 10.0 and t["split_dates"] == "2024-06-03" and t["split_source"] == SRC
    [old] = trips_of(con, None)
    assert old["pnl_pct"] == -92.0 and old["split_ratio"] is None


def test_reverse_split_one_for_ten(tmp_path):
    con = make_db(tmp_path / "m.sqlite", [("BBB", "buy", 100.0, 0.5, "2024-01-02T15:00:00Z"),
                                          ("BBB", "sell", 4.0, 8.0, "2024-12-02T15:00:00Z")])
    [t] = trips_of(con, splits({"BBB": [("2024-06-03", 1, 10)]}))
    assert t["pnl_pct"] == pytest.approx((8.0 / 5.0 - 1) * 100, abs=0.005)           # +60.00, not +1500
    assert t["qty"] == pytest.approx(40.0)                                          # 4 post-split shares = 40 entry-basis shares
    assert t["pnl_usd"] == pytest.approx((8.0 - 5.0) * 4.0)
    assert t["split_ratio"] == pytest.approx(0.1)


def test_two_splits_multiply(tmp_path):
    con = make_db(tmp_path / "m.sqlite", [("CCC", "buy", 90.0, 1.0, "2024-01-02T15:00:00Z"),
                                          ("CCC", "sell", 1.0, 20.0, "2026-01-02T15:00:00Z")])
    [t] = trips_of(con, splits({"CCC": [("2024-05-01", 1, 9), ("2025-05-01", 1, 10)]}))
    assert t["split_ratio"] == pytest.approx(1 / 90) and t["split_dates"] == "2024-05-01,2025-05-01"
    assert t["pnl_pct"] == pytest.approx((20.0 / 90.0 - 1) * 100, abs=0.005)
    assert t["qty"] == pytest.approx(90.0)


def test_split_outside_the_holding_window_changes_nothing(tmp_path):
    con = make_db(tmp_path / "m.sqlite", [("DDD", "buy", 5.0, 100.0, "2024-07-01T15:00:00Z"),
                                          ("DDD", "sell", 5.0, 130.0, "2024-12-02T15:00:00Z")])
    same = trips_of(con, splits({"DDD": [("2024-06-03", 10, 1), ("2025-03-03", 2, 1)]}))     # before entry, after exit
    assert same == trips_of(con, None)


def test_no_split_is_unchanged_to_the_cent(tmp_path):
    fills = [("EEE", "buy", 3.0, 101.37, "2024-01-02T15:00:00Z"), ("EEE", "buy", 2.5, 99.11, "2024-02-02T15:00:00Z"),
             ("EEE", "sell", 4.0, 120.49, "2024-12-02T15:00:00Z"), ("EEE", "sell", 1.5, 90.01, "2025-01-02T15:00:00Z")]
    con = make_db(tmp_path / "m.sqlite", fills)
    assert trips_of(con, splits({})) == trips_of(con, None)      # a symbol with no split events: byte-identical rows


def test_unreadable_split_data_is_marked_not_trusted(tmp_path):
    con = make_db(tmp_path / "m.sqlite", [("FFF", "buy", 1.0, 10.0, "2024-01-02T15:00:00Z"),
                                          ("FFF", "sell", 1.0, 12.0, "2024-12-02T15:00:00Z")])
    trips, _, _, unchecked = L.compute_trips(L._fills(con), splits({"FFF": RuntimeError("HTTP Error 404")}))
    assert "FFF" in unchecked and trips[0]["split_source"].startswith("UNCHECKED: split data unreadable")
    assert trips[0]["pnl_pct"] == 20.0                           # stored as before, but labelled


def test_dry_run_is_read_only_and_lists_the_changed_row(tmp_path):
    p = tmp_path / "m.sqlite"
    con = make_db(p, [("AAA", "buy", 1.0, 500.0, "2024-01-02T15:00:00Z"), ("AAA", "sell", 10.0, 40.0, "2024-12-02T15:00:00Z"),
                      ("ZZZ", "buy", 1.0, 10.0, "2024-01-02T15:00:00Z"), ("ZZZ", "sell", 1.0, 12.0, "2024-12-02T15:00:00Z")])
    L.rebuild(con, splits_for=None)                              # the stored table as the legacy engine wrote it
    before = p.read_bytes()
    ro = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    plan = L.plan_split_fix(ro, splits({"AAA": [("2024-06-03", 10, 1)]}))
    assert [(c["symbol"], c["old_pct"], c["new_pct"]) for c in plan["changes"]] == [("AAA", -92.0, -20.0)]
    assert plan["replay_match"] == plan["stored_rows"] == 2 and plan["review"] == []
    assert "1 stored round-trip(s) would change" in L.format_plan(plan)
    ro.close()
    assert p.read_bytes() == before


def test_apply_backs_up_changes_only_planned_rows_and_keeps_old_values(tmp_path):
    p = tmp_path / "m.sqlite"
    con = make_db(p, [("AAA", "buy", 1.0, 500.0, "2024-01-02T15:00:00Z"), ("AAA", "sell", 10.0, 40.0, "2024-12-02T15:00:00Z"),
                      ("ZZZ", "buy", 1.0, 10.0, "2024-01-02T15:00:00Z"), ("ZZZ", "sell", 1.0, 12.0, "2024-12-02T15:00:00Z")])
    L.rebuild(con, splits_for=None)
    con.execute("UPDATE round_trips SET fwd_ret_30d=7.5 WHERE symbol='AAA'")
    con.commit()
    zzz_before = con.execute("SELECT * FROM round_trips WHERE symbol='ZZZ'").fetchall()
    plan = L.plan_split_fix(con, splits({"AAA": [("2024-06-03", 10, 1)]}))
    out = L.apply_split_fix(con, p, plan)
    assert out["rows_changed"] == 1 and Path(out["backup"]).exists()
    bak = sqlite3.connect(out["backup"])
    assert bak.execute("SELECT pnl_pct FROM round_trips WHERE symbol='AAA'").fetchone()[0] == -92.0     # backup = before
    r = con.execute("SELECT pnl_pct, pnl_usd, pnl_pct_presplit, pnl_usd_presplit, qty_presplit, split_ratio, split_dates,"
                    " split_source, fwd_ret_30d FROM round_trips WHERE symbol='AAA'").fetchone()
    assert r[0] == -20.0 and r[2] == -92.0 and r[5] == 10.0 and r[6] == "2024-06-03" and r[7] == SRC and r[8] == 7.5
    assert con.execute("SELECT * FROM round_trips WHERE symbol='ZZZ'").fetchall()[0][:15] == zzz_before[0][:15]


def test_apply_is_one_transaction_a_drifted_row_writes_nothing(tmp_path):
    p = tmp_path / "m.sqlite"
    con = make_db(p, [("AAA", "buy", 1.0, 500.0, "2024-01-02T15:00:00Z"), ("AAA", "sell", 10.0, 40.0, "2024-12-02T15:00:00Z"),
                      ("BBB", "buy", 1.0, 500.0, "2024-01-02T15:00:00Z"), ("BBB", "sell", 10.0, 40.0, "2024-12-02T15:00:00Z")])
    L.rebuild(con, splits_for=None)
    plan = L.plan_split_fix(con, splits({"AAA": [("2024-06-03", 10, 1)], "BBB": [("2024-06-03", 10, 1)]}))
    second = plan["changes"][1]["id"]
    con.execute("UPDATE round_trips SET pnl_pct=1.23 WHERE id=?", (second,))      # the table moved after the plan
    con.commit()
    with pytest.raises(RuntimeError):
        L.apply_split_fix(con, p, plan)
    assert [r[0] for r in con.execute("SELECT pnl_pct FROM round_trips ORDER BY id")] == [-92.0, 1.23]    # first row not written either


def test_rebuild_applies_the_fix_and_keeps_grades_even_when_qty_changes(tmp_path):
    p = tmp_path / "m.sqlite"
    con = make_db(p, [("BBB", "buy", 100.0, 0.5, "2024-01-02T15:00:00Z"), ("BBB", "sell", 4.0, 8.0, "2024-12-02T15:00:00Z")])
    L.rebuild(con, splits_for=None)
    con.execute("UPDATE round_trips SET fwd_ret_30d=31.2, max_drawdown_pct=-12")
    con.commit()
    L.rebuild(con, splits_for=splits({"BBB": [("2024-06-03", 1, 10)]}))
    r = con.execute("SELECT qty, pnl_pct, pnl_pct_presplit, qty_presplit, fwd_ret_30d, max_drawdown_pct, split_ratio FROM round_trips").fetchone()
    assert r[0] == pytest.approx(40.0) and r[1] == 60.0 and r[2] == 1500.0 and r[3] == 4.0 and r[4:6] == (31.2, -12) and r[6] == pytest.approx(0.1)


def test_a_renamed_ticker_reads_its_splits_under_the_successor(monkeypatch):
    """CCIV has no Yahoo chart (it trades as LCID): the lookup asks for the successor, never 404s into UNCHECKED."""
    import io, json as _json
    from real_coach.fills import lot_engine as L
    asked = []

    def fake_open(req, timeout=10):
        asked.append(req.full_url)
        body = {"chart": {"result": [{"events": {"splits": {"1756819800": {"date": 1756819800, "numerator": 1, "denominator": 10}}}}]}}
        return io.BytesIO(_json.dumps(body).encode())

    monkeypatch.setattr(L.urllib.request, "urlopen", fake_open)
    L._SPLIT_CACHE.pop("CCIV", None)
    out = L.yahoo_splits("CCIV")
    assert "/chart/LCID?" in asked[0] and len(out) == 1 and out[0][1:3] == (1.0, 10.0)
    L._SPLIT_CACHE.pop("CCIV", None)
