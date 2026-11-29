"""Exercita histórico local e histórico da conta com o servidor simulado."""

import io
import json
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone

import pytest

from Plugins.Apps.podcast_automation import web_api
from Plugins.Connectors.pia_server import remote
from podcast_automation import processed_history as history


@pytest.fixture
def pairing(monkeypatch):
    current = ["https://pia.example.test", "dispositivo-a"]

    def device_base():
        if not current:
            raise remote.DeviceApiError("pia_server_unpaired", "Sem pareamento")
        return tuple(current)

    monkeypatch.setattr(remote, "device_base", device_base)
    return current


def session(session_id, *, day=1, title=None, **metadata):
    return {
        "id": session_id,
        "title": title or f"Sessão {session_id}",
        "publishedAt": (datetime(2026, 11, 1, tzinfo=timezone.utc) + timedelta(days=day)).isoformat(),
        **metadata,
    }


def test_local_history_is_atomic_bounded_and_reloadable(tmp_path, monkeypatch):
    path = tmp_path / "perfil" / "processed-sessions.json"
    assert history.load_local_history(path) == []
    history.record_processed_session(session("old", day=0), path)
    original_replace = history.os.replace

    def replace(source, target):
        assert source == path.with_suffix(".json.tmp") and target == path
        assert json.loads(target.read_text(encoding="utf-8"))[0]["id"] == "old"
        assert json.loads(source.read_text(encoding="utf-8"))[0]["id"] == "new"
        original_replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(history.os, "replace", replace)
        history.record_processed_session(session("new", day=2), path)
    assert not path.with_suffix(".json.tmp").exists()
    assert [item["id"] for item in history.load_local_history(path)] == ["new", "old"]

    path.write_text(json.dumps([session(str(i), day=i) for i in range(100)]), encoding="utf-8")
    history.record_processed_session(session("50", day=101, title="Título revisado"), path)
    reloaded = history.load_local_history(path)
    assert len(reloaded) == 100
    assert reloaded[0]["title"] == "Título revisado"
    assert sum(item["id"] == "50" for item in reloaded) == 1

    history.record_processed_session(session("101", day=102), path)
    reloaded = history.load_local_history(path)
    assert len(reloaded) == 100
    assert reloaded[-1]["id"] == "1"


def test_merges_publications_by_id_mp3_and_episode_with_complementary_links():
    mp3 = "https://example.test/session.mp3"
    local = [
        session("craig", title="A Taverna", campaign="Eldoria", season=1, episode=2,
                links={"MP3": mp3, "Transcrição TXT": "https://example.test/session.txt"}),
        session("old-id", title="a taverna", campaign="eldoria", season="01", episode="02",
                links={"Resumo": "javascript:alert(1)"}),
        session("other"),
    ]
    remote_items = [
        session("srv", day=8, title="A Taverna", destination="bucket/eldoria", links={"MP3": mp3}),
        session("srv", day=7, title="A Taverna", campaign="Eldoria", season=1, episode=2,
                links={"RSS": "https://example.test/rss.xml"}),
    ]
    merged = history.merge_processed_sessions(local, remote_items)
    assert [item["id"] for item in merged] == ["srv", "other"]
    assert merged[0]["source"] == "server"
    assert merged[1]["source"] == "local"
    assert merged[0]["destination"] == "bucket/eldoria"
    assert set(merged[0]["links"]) == {"MP3", "Transcrição TXT", "RSS"}
    assert merged[0]["season"] == 1 and merged[0]["episode"] == 2


@pytest.mark.parametrize("status", [None, 404, 500, 401, 403])
def test_api_keeps_local_history_if_paired_server_fails(monkeypatch, pairing, status):
    monkeypatch.setattr(web_api, "load_local_history", lambda: [session("local")])

    def fail(method, path, **options):
        assert (method, path) == ("GET", "podcast/sessions")
        raise remote.DeviceApiError("offline", "mensagem remota", status)

    monkeypatch.setattr(remote, "device_call", fail)
    result = web_api.handle("processed-sessions", {}, None)
    assert not result["server_connected"]
    assert "PIA Server" in result["server_error"]
    assert [item["id"] for item in result["sessions"]] == ["local"]
    assert result["server_retryable"] == (status in (None, 500))
    assert bool(result["server_scope"]) == (status not in (401, 403))
    assert not result["server_sessions"]


def test_api_skips_server_if_unpaired_and_merges_after_reconnect(monkeypatch, pairing):
    monkeypatch.setattr(web_api, "load_local_history", lambda: [session("same")])
    calls = []

    def fetch(method, path, **options):
        calls.append((method, path))
        return {"sessions": [session("same", day=2, destination="bucket/mesa")]}

    monkeypatch.setattr(remote, "device_call", fetch)
    connection = pairing.copy()
    pairing.clear()
    unpaired = web_api.handle("processed-sessions", {}, None)
    assert unpaired["sessions"][0]["source"] == "local"
    assert not unpaired["server_connected"] and not unpaired["server_error"]
    assert not calls
    assert not unpaired["server_scope"]

    pairing[:] = connection
    paired = web_api.handle("processed-sessions", {}, None)
    assert calls == [("GET", "podcast/sessions")]
    assert paired["server_connected"] and not paired["server_error"]
    assert len(paired["sessions"]) == 1
    assert paired["sessions"][0]["destination"] == "bucket/mesa"


def test_api_scope_changes_after_repairing_or_changing_server(monkeypatch, pairing):
    monkeypatch.setattr(web_api, "load_local_history", lambda: [])

    def fetch(*args, **options):
        if pairing[1] == "dispositivo-a":
            return {"sessions": [session("private-a")]}
        raise remote.DeviceApiError("pia_server_unreachable", "indisponível")

    monkeypatch.setattr(remote, "device_call", fetch)
    first = web_api.handle("processed-sessions", {}, None)
    assert first["server_scope"]
    assert [item["id"] for item in first["server_sessions"]] == ["private-a"]
    assert all(value not in json.dumps(first) for value in pairing)

    offline_scope = first["server_scope"]
    pairing[1] = "dispositivo-b"
    second = web_api.handle("processed-sessions", {}, None)
    assert second["server_scope"] != offline_scope
    assert not second["server_sessions"] and second["server_retryable"]

    pairing[0] = "https://outra-pia.example.test"
    third = web_api.handle("processed-sessions", {}, None)
    assert third["server_scope"] != second["server_scope"]


def test_api_discards_response_started_before_pairing_changed(monkeypatch, pairing):
    monkeypatch.setattr(web_api, "load_local_history", lambda: [session("local")])

    def fetch(*args, **options):
        pairing[1] = "dispositivo-b"
        return {"sessions": [session("private-a")]}

    monkeypatch.setattr(remote, "device_call", fetch)
    response = web_api.handle("processed-sessions", {}, None)
    assert not response["server_scope"] and not response["server_connected"]
    assert not response["server_retryable"] and not response["server_sessions"]
    assert "pareamento" in response["server_error"]
    assert [item["id"] for item in response["sessions"]] == ["local"]


def test_api_keeps_remote_history_if_local_history_cannot_be_read(monkeypatch, pairing):
    def fail():
        raise PermissionError("indisponível")

    monkeypatch.setattr(web_api, "load_local_history", fail)
    monkeypatch.setattr(remote, "device_call", lambda *a, **kw: {"sessions": [session("srv")]})
    result = web_api.handle("processed-sessions", {}, None)
    assert result["server_connected"] and result["local_error"]
    assert [item["id"] for item in result["sessions"]] == ["srv"]



def test_craig_job_still_starts_offline_and_reports_a_publication(monkeypatch, pairing):
    entry = session("local", source="local")
    message = json.dumps({"kind": "session_processed", "session": entry})
    process = SimpleNamespace(stdout=io.StringIO(f"@@CRAIG {message}\n"), wait=lambda: 0)

    def start(module, *args):
        assert module == "podcast_automation.main" and args == ("--once",)
        return process

    monkeypatch.setattr(web_api, "_tasks", {})
    monkeypatch.setattr(web_api, "_latest", None)
    monkeypatch.setattr(web_api, "load_local_history", lambda: [])

    def offline(*args, **options):
        raise OSError("servidor offline")

    monkeypatch.setattr(remote, "device_call", offline)
    context = SimpleNamespace(backend=SimpleNamespace(start_podcast_task=start), jobs={})
    assert web_api.handle("processed-sessions", {}, context)["server_error"]
    result = web_api.handle("start", {"task": "process"}, context)
    job = context.jobs[result["job"]]
    with job.changed:
        assert job.changed.wait_for(lambda: job.status != "running", timeout=2)
    assert job.status == "done"
    assert {"type": "processed-session", "session": entry} in job.events
