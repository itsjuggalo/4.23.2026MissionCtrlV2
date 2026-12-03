"""AIME flow desk: the session self-renew runs at most hourly and the dead-session alert goes out once per day.

Run: ~/.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_aime_remint.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import aime_flow_desk as A  # noqa: E402


def test_remint_is_hourly_and_the_alert_is_daily(tmp_path, monkeypatch):
    runs, alerts = [], []
    monkeypatch.setattr(A, "REMINT_STATE", tmp_path / "aime_remint.json")
    monkeypatch.setattr(A.aime_client, "is_healthy", lambda: (False, "HTTP 401"))
    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda cmd, **k: runs.append(cmd))
    monkeypatch.setattr(A, "_alert", lambda msg: alerts.append(msg))
    assert A.ensure_aime_alive() is False and A.ensure_aime_alive() is False
    assert len(runs) == 1 and runs[0][1:] == [str(A.CDP_REFRESH), "--refresh"]      # second run inside the hour: no browser
    assert len(alerts) == 1 and "ainvest-view-launch" in alerts[0] and "HTTP 401" in alerts[0]
    assert A._attempt_remint(now=A.time.time() + A.REMINT_EVERY_S + 1) is False and len(runs) == 2


def test_healthy_session_touches_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(A, "REMINT_STATE", tmp_path / "aime_remint.json")
    monkeypatch.setattr(A.aime_client, "is_healthy", lambda: (True, "ok"))
    assert A.ensure_aime_alive() is True and not (tmp_path / "aime_remint.json").exists()
