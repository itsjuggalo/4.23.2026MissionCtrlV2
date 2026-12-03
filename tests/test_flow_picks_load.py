"""_load() must survive a stream file that parses to a non-dict (empty feed node = JSON string).

Run: ~/.venv/bin/python -m pytest -q -p no:anyio tests/test_flow_picks_load.py
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import flow_picks_post as F  # noqa: E402


def test_load_skips_non_dict_stream_files(tmp_path, monkeypatch):
    (tmp_path / "a.json").write_text('""')        # 2-byte empty-feed file
    (tmp_path / "b.json").write_text("[]")
    (tmp_path / "c.json").write_text(json.dumps({"k1": {"alert": {"OptionSymbol": "AAA", "totalFlowValue": 5}}}))
    monkeypatch.setattr(F, "DATA", tmp_path)
    monkeypatch.setattr(F, "FILES", ["a.json", "b.json", "c.json", "missing.json"])
    out = F._load()
    assert list(out) == ["AAA"]


def test_closed_session_sends_no_card_and_no_alert(monkeypatch, capsys):
    """2026-11-27 early close: the 15:00 run must stop before it builds, prices or alerts."""
    from datetime import datetime, timezone
    assert F.market_open_now(datetime(2026, 11, 27, 20, 1, tzinfo=timezone.utc)) is False   # 15:01 ET, closed 13:00
    assert F.market_open_now(datetime(2026, 11, 27, 16, 0, tzinfo=timezone.utc)) is True    # 11:00 ET
    assert F.market_open_now(datetime(2026, 11, 26, 16, 0, tzinfo=timezone.utc)) is False   # Thanksgiving
    monkeypatch.setattr(F, "market_open_now", lambda now=None: False)
    monkeypatch.setattr(F, "build", lambda dry_run=False: (_ for _ in ()).throw(AssertionError("must not build")))
    monkeypatch.setattr(F.sys, "argv", ["flow_picks_post.py"])
    F.main()
    assert "regular session is closed" in capsys.readouterr().out
