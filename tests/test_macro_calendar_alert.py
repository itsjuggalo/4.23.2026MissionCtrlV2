"""08:00 / 17:00 macro radar: CPI, PPI, jobs and PCE dates come from MissionCtrl's official-source chain.
Renders in dry-run only; nothing is sent."""
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import macro_calendar_alert as m

TODAY = date(2026, 12, 9)
END = date(2026, 12, 19)


def doc(**over):
    kinds = {
        "cpi": {"name": "CPI", "status": "OK", "source": "BLS pages", "dates": [{"date": "2026-12-10", "time": "08:30 ET"}],
                "tried": [{"source": "BLS release schedule (bls.ics)", "ok": False, "error": "HTTP 403"},
                          {"source": "BLS pages", "ok": True}]},
        "ppi": {"name": "PPI", "status": "OK", "source": "BLS pages", "dates": [{"date": "2026-12-15", "time": "08:30 ET"}],
                "tried": [{"source": "BLS pages", "ok": True}]},
        "jobs": {"name": "Jobs report", "status": "NONE_IN_WINDOW", "source": "BLS pages", "dates": [],
                 "next": {"date": "2027-01-08", "time": "08:30 ET"}, "tried": [{"source": "BLS pages", "ok": True}]},
        "pce": {"name": "PCE", "status": "OK", "source": "BEA", "dates": [{"date": "2026-12-23", "time": "08:30 ET"}],
                "tried": [{"source": "BEA", "ok": True}]},
        "fomc": {"name": "FOMC decision", "status": "OK", "source": "fed", "dates": [{"date": "2026-12-09", "time": None}]},
    }
    kinds.update(over)
    ev = [{"kind": k, "name": v["name"], "date": d["date"], "time": d.get("time"), "source": v.get("source"),
           "source_short": {"BLS pages": "BLS schedule page", "BEA": "BEA schedule"}.get(v.get("source"), v.get("source"))}
          for k, v in kinds.items() for d in v["dates"]]
    return {"as_of": "2026-12-09 07:59 ET", "kinds": kinds, "events": ev}


def test_cpi_and_ppi_are_listed_with_time_and_source_inside_the_window():
    events, missing, answered = m.official_macro(TODAY, END, get=lambda: doc())
    by = {e["date"]: e for e in events}
    assert by[date(2026, 12, 10)]["event"] == "CPI 08:30 ET (BLS schedule page)"
    assert by[date(2026, 12, 15)]["event"] == "PPI 08:30 ET (BLS schedule page)"
    assert all(e["impact"] == "high" for e in events)
    assert date(2026, 12, 23) not in by            # PCE is outside the 10-day window
    assert not any("FOMC" in e["event"] for e in events)   # FOMC stays with the built-in list
    assert missing == [] and answered == {"cpi", "ppi", "jobs", "pce"}


def test_a_kind_no_source_can_date_is_named_with_every_source_tried():
    bad = {"name": "CPI", "status": "UNAVAILABLE", "dates": [],
           "tried": [{"source": "BLS release schedule (bls.ics)", "ok": False, "error": "HTTP 403"},
                     {"source": "FRED release calendar API", "ok": False, "error": "HTTP 500"}]}
    events, missing, answered = m.official_macro(TODAY, END, get=lambda: doc(cpi=bad))
    assert not any(e["event"].startswith("CPI") for e in events)
    assert missing == ["CPI date UNAVAILABLE. Tried: BLS release schedule (bls.ics) (HTTP 403); FRED release calendar API (HTTP 500)"]
    assert "cpi" not in answered


def test_a_crashed_lookup_reports_all_four_and_names_the_error_without_guessing():
    def boom():
        raise RuntimeError("x")
    events, missing, answered = m.official_macro(TODAY, END, get=boom)
    assert events == [] and answered == set()
    assert missing == ["CPI, PPI, jobs report and PCE dates UNAVAILABLE: the MissionCtrl release-date lookup failed (RuntimeError)"]


def test_the_official_jobs_date_replaces_the_first_friday_guess(monkeypatch):
    # January 2027: the first Friday is Jan 1 (a holiday); BLS lists Jan 8.
    jobs = {"name": "Jobs report", "status": "OK", "source": "BLS pages", "dates": [{"date": "2027-01-08", "time": "08:30 ET"}],
            "tried": [{"source": "BLS pages", "ok": True}]}
    empty = {"status": "NONE_IN_WINDOW", "dates": [], "tried": []}
    monkeypatch.setattr(m, "et_today", lambda: date(2026, 12, 30))
    monkeypatch.setattr(m, "finnhub_key", lambda: None)
    monkeypatch.setattr(m, "_official_get", lambda: doc(jobs=jobs, cpi={"name": "CPI", **empty}, ppi={"name": "PPI", **empty},
                                                        pce={"name": "PCE", **empty}))
    _today, events, missing = m.build(10)
    jobs_rows = [e for e in events if "obs" in e["event"]]
    assert [(e["date"], e["event"]) for e in jobs_rows] == [(date(2027, 1, 8), "Jobs report 08:30 ET (BLS schedule page)")]
    assert missing == []


def test_the_first_friday_floor_stays_when_the_official_source_is_down(monkeypatch):
    def boom():
        raise RuntimeError("x")
    monkeypatch.setattr(m, "et_today", lambda: date(2026, 12, 30))
    monkeypatch.setattr(m, "finnhub_key", lambda: None)
    monkeypatch.setattr(m, "_official_get", boom)
    _today, events, missing = m.build(10)
    assert [e["date"] for e in events if "Non-Farm" in e["event"]] == [date(2027, 1, 1)]
    assert len(missing) == 1


def test_dry_render_shows_cpi_tomorrow_and_the_missing_line():
    events, _, _ = m.official_macro(TODAY, END, get=lambda: doc())
    msg, loud = m.render(TODAY, events, False, ["PCE date UNAVAILABLE. Tried: BEA (HTTP 500)"])
    assert "<b>TOMORROW</b> — CPI 08:30 ET (BLS schedule page)" in msg
    assert "⚠️ PCE date UNAVAILABLE. Tried: BEA (HTTP 500)" in msg
    assert loud is True
