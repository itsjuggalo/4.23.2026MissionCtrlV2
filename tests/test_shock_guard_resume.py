"""Shock guard resume (Mike 2026-12-10 05:0x ET: "Clear it + fix text"). The RESUME reply handler (dm_responder) no
longer exists, so the 11-05 crisis flag could never clear and the stress flag (which only clears outside CRISIS) stuck
with it. `resume()` clears the crisis flag and sets the state back to CALM; the crisis texts no longer claim that
decipher refuses buys (decipher stopped reading the flag 2026-09-15). No send, no live files touched."""
import importlib.util
import json
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "shock_guard.py"


def _load():
    spec = importlib.util.spec_from_file_location("shock_guard_under_test", SRC)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_resume_clears_flag_and_sets_calm(tmp_path):
    g = _load()
    halt, state = tmp_path / "decipher_HALT", tmp_path / "shock_guard_state.json"
    halt.write_text("shock_guard 2026-11-05T11:04: VIX 25.6\n")
    state.write_text(json.dumps({"level": "CRISIS", "trigger_runs": 0, "calm_since": 1.0, "calm_notes": 2,
                                 "last_news_poll": 5.0, "news_since": "x"}))
    events = []
    g.log_event = lambda kind, data: events.append(kind)
    out = g.resume(halt_path=halt, state_path=state)
    assert not halt.exists()
    st = json.loads(state.read_text())
    assert st["level"] == "CALM" and st["calm_since"] is None and st["calm_notes"] == 0 and st["trigger_runs"] == 0
    assert st["last_news_poll"] == 5.0 and st["news_since"] == "x"      # other fields kept
    assert events == ["resume"] and "CRISIS" in out


def test_resume_when_nothing_set_is_harmless(tmp_path):
    g = _load()
    g.log_event = lambda *a: None
    out = g.resume(halt_path=tmp_path / "none", state_path=tmp_path / "none.json")
    assert "no crisis flag" in out


def test_texts_are_truthful():
    """Corrected 2026-12-10 05:1x ET: the RESUME reply handler still runs (option-scraper telegram_dm_responder.py,
    cron every minute) and BEST-3 reads the flag (research picks only, no paper entries). Decipher does not."""
    src = SRC.read_text(encoding="utf-8")
    for stale in ("decipher refuses new buys", "New buys HALTED", "reply handler is gone", "replaces the gone",
                  "ask Claude to run the shock-guard resume"):
        assert stale not in src, stale
    assert "reply <b>RESUME</b>" in src and "BEST-3" in src
