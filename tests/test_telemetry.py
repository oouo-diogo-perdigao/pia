import json
import logging
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src import telemetry


@pytest.fixture
def exporter(monkeypatch):
    """Exporter without its sending thread, so tests can read the queue."""
    value = telemetry.Exporter("http://127.0.0.1:9")
    monkeypatch.setattr(telemetry, "_exporter", value)
    return value


def drain(exporter):
    items = []
    while not exporter.queue.empty():
        items.append(exporter.queue.get_nowait())
    return items


def record(message, *args, level=logging.INFO, name="root", exc_info=None):
    return logging.LogRecord(name, level, "x/src/app.py", 7, message, args, exc_info)


def test_disabled_by_default_and_with_invalid_endpoint():
    assert telemetry._exporter is None
    for value in ("", "   ", "collector:4318", "file:///tmp/x"):
        assert telemetry.start(value) is False
    assert telemetry._exporter is None
    with telemetry.span("x"):
        telemetry.event("nada")


def test_unreadable_settings_do_not_stop_the_app(monkeypatch):
    import src.settings_store

    def broken(*_args):
        raise RuntimeError("cofre indisponível")

    monkeypatch.setattr(src.settings_store, "get", broken)
    assert telemetry.start() is False


def test_callers_never_wait_for_a_silent_collector(monkeypatch):
    # Accepts connections and never answers.
    silent = socket.create_server(("127.0.0.1", 0))
    exporter = telemetry.Exporter(f"http://127.0.0.1:{silent.getsockname()[1]}")
    monkeypatch.setattr(telemetry, "_exporter", exporter)
    monkeypatch.setattr(telemetry, "SEND_INTERVAL", 0.01)
    monkeypatch.setattr(telemetry, "SEND_TIMEOUT", 0.2)
    threading.Thread(target=exporter.run, daemon=True).start()
    started = time.monotonic()
    for _ in range(telemetry.QUEUE_LIMIT * 3):
        telemetry.event("x")
    assert time.monotonic() - started < 2
    assert exporter.queue.qsize() <= telemetry.QUEUE_LIMIT
    assert exporter.dropped > 0
    silent.close()


def test_collector_down_drops_the_batch(exporter):
    exporter.endpoint = "http://127.0.0.1:1"
    assert exporter.send({"logs": [{}]}) is False
    assert exporter.dropped == 1


def test_sends_the_three_signals():
    received = {}

    class Collector(BaseHTTPRequestHandler):
        def do_POST(self):
            size = int(self.headers["Content-Length"])
            received[self.path] = json.loads(self.rfile.read(size))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Collector)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    exporter = telemetry.Exporter(f"http://127.0.0.1:{server.server_port}/")
    assert exporter.send(
        {"spans": [{"name": "a"}], "logs": [{}], "metrics": exporter.metrics()}
    )
    server.shutdown()
    assert set(received) == {"/v1/traces", "/v1/logs", "/v1/metrics"}
    scope = received["/v1/traces"]["resourceSpans"][0]["scopeSpans"][0]
    assert scope["spans"] == [{"name": "a"}]


def test_logs_leave_without_user_content(exporter):
    handler = telemetry.LogHandler()
    secret = "minha consulta é amanhã"
    for item in (
        record("[STT] ouvi: " + secret),
        record("Texto: %s em %d ms", secret, 12),
        record("Texto: %(t)s", {"t": secret}),
        record("Falha em %s", secret, level=logging.ERROR),
        record("Arquivo %s", "C:/Users/ana/diario.txt", level=logging.WARNING),
        record("Chave %s", "sk-a1b2c3d4e5f6a7b8c9d0", level=logging.WARNING),
        record("[X] oi", name="logger_llm"),
    ):
        handler.emit(item)
    logs = [item["body"]["stringValue"] for _, item in drain(exporter)]
    assert logs == [
        "[STT] app.py:7",
        "Texto: … em 12 ms",
        "Texto: …",
        "Falha em …",
        "Arquivo …",
        "Chave …",
    ]


def test_exception_text_is_not_sent(exporter):
    try:
        raise ValueError("segredo do usuário")
    except ValueError:
        item = record("Falhou", level=logging.ERROR, exc_info=sys.exc_info())
    telemetry.LogHandler().emit(item)
    data = json.dumps(drain(exporter), ensure_ascii=False)
    assert "ValueError" in data and "test_exception_text_is_not_sent" in data
    assert "segredo" not in data


def test_a_broken_record_never_raises(exporter):
    telemetry.LogHandler().emit(record("%d %d", 1))

    class Broken:
        def __str__(self):
            raise RuntimeError

    telemetry.LogHandler().emit(record("x %s", Broken(), level=logging.ERROR))


@pytest.mark.parametrize(
    "path,expected",
    [
        ("/", "/"),
        ("/v1/models?key=abc", "/v1/models"),
        ("/api/chats/42/messages", "/api/chats/{id}/messages"),
        ("/media/Minha%20foto.png", "/media/{file}"),
        ("/a/3f2b8c1d9e/x", "/a/{id}/x"),
    ],
)
def test_route(path, expected):
    assert telemetry.route(path) == expected


class Handler:
    command = "GET"

    def __init__(self, path):
        self.path = path

    def go(self, status, error=None):
        def body(handler):
            handler.telemetry_status = status
            with telemetry.span("filho"):
                pass
            if error:
                raise error

        return telemetry.traced_http(body)(self)


def test_http_span_status_and_children(exporter):
    Handler("/api/x?q=1").go(503)
    child, parent = (item for _, item in drain(exporter))
    assert parent["name"] == "GET /api/x" and parent["status"] == {"code": 2}
    assert child["parentSpanId"] == parent["spanId"]
    assert child["traceId"] == parent["traceId"]
    with pytest.raises(BrokenPipeError):
        Handler("/api/x").go(200, BrokenPipeError())
    assert telemetry._current.get() is None


def test_fast_polling_is_skipped_unless_it_fails(exporter):
    Handler("/api/notifications/counts").go(200)
    assert [item["name"] for _, item in drain(exporter)] == ["filho"]
    Handler("/api/notifications/counts").go(500)
    assert len(drain(exporter)) == 2


def test_traced_keeps_result_and_error(exporter):
    @telemetry.traced("op", lambda args, result: {"n": args[0], "failed": True})
    def double(value):
        return value * 2

    @telemetry.traced("op2", lambda args, result: result["missing"])
    def odd():
        return {}

    @telemetry.traced("op3")
    def fails():
        raise KeyError("x")

    assert double(2) == 4
    assert odd() == {}
    with pytest.raises(KeyError):
        fails()
    spans = [item for _, item in drain(exporter)]
    assert [item["status"] for item in spans] == [{"code": 2}, {}, {"code": 2}]
