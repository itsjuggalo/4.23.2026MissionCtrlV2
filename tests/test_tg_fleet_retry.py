"""tg_fleet: retry a send only on a CONNECTION error (2 retries, 5 s then 30 s, from tg_fleet_retry.json); a send that
got an HTTP answer or may already have been received (read timeout) is never retried, so nothing posts twice.
Everything is offline: requests.post / urlopen are fakes, nothing is sent (TG_DRY_RUN is not even needed)."""
import importlib.util
import json
import socket
import urllib.error
from pathlib import Path
from unittest import mock

import pytest
import requests

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("tg_fleet_under_test", ROOT / "tg_fleet.py")
tg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tg)


class Resp:
    def __init__(self, body): self._b = body
    def json(self): return self._b


@pytest.fixture
def env(tmp_path, monkeypatch):
    chat = tmp_path / "chat"; chat.write_text("123")
    img = tmp_path / "card.png"; img.write_bytes(b"png")
    monkeypatch.delenv("TG_DRY_RUN", raising=False)
    monkeypatch.setattr(tg, "CHAT_FILE", str(chat))
    monkeypatch.setattr(tg, "_resolve", lambda fn: ("tok", "lane"))
    monkeypatch.setattr(tg, "pinned_token", lambda fn: "tok")
    monkeypatch.setattr(tg, "_ledger", lambda *a, **k: None)
    monkeypatch.setattr(tg, "_lib", mock.Mock(side_effect=ImportError))      # digest + lint are fail-open; split needs real
    monkeypatch.setattr(tg, "_lib", lambda name: (_ for _ in ()).throw(ImportError()) if name != "tg_split" else
                        mock.Mock(chunks=lambda m: [m]))
    sleeps = []
    monkeypatch.setattr(tg.time, "sleep", lambda s: sleeps.append(s))
    return img, sleeps


def test_config_holds_the_delays():
    cfg = json.loads((ROOT / "tg_fleet_retry.json").read_text())
    assert cfg["retry_delays_s"] == [5, 30]


def test_upload_retries_connection_errors_twice_then_succeeds(env, monkeypatch):
    img, sleeps = env
    calls = []
    def post(url, **kw):
        calls.append(kw["files"]["photo"].tell())            # the file is reopened: read position starts at 0 every try
        if len(calls) < 3:
            raise requests.exceptions.ConnectionError("Connection reset by peer")
        return Resp({"ok": True})
    monkeypatch.setattr(tg.requests, "post", post)
    assert tg.send_upload("flow_digest", str(img), "cap") == 0
    assert len(calls) == 3 and sleeps == [5, 30] and calls == [0, 0, 0]


def test_upload_gives_up_after_two_retries_and_raises_as_before(env, monkeypatch):
    img, sleeps = env
    n = []
    monkeypatch.setattr(tg.requests, "post", lambda *a, **k: n.append(1) or (_ for _ in ()).throw(requests.exceptions.ConnectionError("x")))
    with pytest.raises(requests.exceptions.ConnectionError):
        tg.send_upload("flow_digest", str(img), "cap")
    assert len(n) == 3 and sleeps == [5, 30]


def test_upload_http_answer_is_never_retried(env, monkeypatch):
    img, sleeps = env
    n = []
    monkeypatch.setattr(tg.requests, "post", lambda *a, **k: n.append(1) or Resp({"ok": False, "description": "Bad Request: chat not found"}))
    assert tg.send_upload("flow_digest", str(img), "cap") == 1
    assert len(n) == 1 and sleeps == []


def test_upload_read_timeout_is_not_retried(env, monkeypatch):
    """The request was probably received: retrying could post twice."""
    img, sleeps = env
    n = []
    monkeypatch.setattr(tg.requests, "post", lambda *a, **k: n.append(1) or (_ for _ in ()).throw(requests.exceptions.ReadTimeout("slow")))
    with pytest.raises(requests.exceptions.ReadTimeout):
        tg.send_upload("flow_digest", str(img), "cap")
    assert len(n) == 1 and sleeps == []


def test_text_send_retries_connection_errors_only(env, monkeypatch, capsys):
    _, sleeps = env
    seq = [urllib.error.URLError(ConnectionResetError(104, "reset")), urllib.error.URLError(socket.gaierror("dns"))]
    n = []
    def uo(url, data=None, timeout=None):
        n.append(1)
        if seq: raise seq.pop(0)
        return __import__("io").BytesIO(b'{"ok": true}')
    monkeypatch.setattr(tg.urllib.request, "urlopen", uo)
    assert tg.send("trading_command", "hi") == 0
    assert len(n) == 3 and sleeps == [5, 30]


def test_text_send_http_error_and_timeout_are_not_retried(env, monkeypatch):
    _, sleeps = env
    n = []
    def http(url, data=None, timeout=None):
        n.append(1)
        raise urllib.error.HTTPError(url, 429, "Too Many", {}, __import__("io").BytesIO(b'{"ok": false, "description": "flood"}'))
    monkeypatch.setattr(tg.urllib.request, "urlopen", http)
    assert tg.send("trading_command", "hi") == 1 and len(n) == 1
    n.clear()
    monkeypatch.setattr(tg.urllib.request, "urlopen", lambda *a, **k: n.append(1) or (_ for _ in ()).throw(urllib.error.URLError(socket.timeout("read"))))
    assert tg.send("trading_command", "hi") == 1 and len(n) == 1 and sleeps == []


def test_missing_config_means_no_retry_not_a_crash(env, monkeypatch, tmp_path):
    img, sleeps = env
    monkeypatch.setattr(tg, "RETRY_CFG", str(tmp_path / "absent.json"))
    n = []
    monkeypatch.setattr(tg.requests, "post", lambda *a, **k: n.append(1) or (_ for _ in ()).throw(requests.exceptions.ConnectionError("x")))
    with pytest.raises(requests.exceptions.ConnectionError):
        tg.send_upload("flow_digest", str(img), "cap")
    assert len(n) == 1 and sleeps == []
