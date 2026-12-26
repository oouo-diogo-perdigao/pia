"""Optional OTLP/HTTP telemetry. Off by default and never in the way of the app.

Callers only enqueue in memory. One daemon thread sends the batches with short
timeouts; when the collector is slow or down, data is dropped and the app goes on.
Nothing said, typed, generated or stored by the user leaves the machine: strings
in log records are replaced unless they look like a plain identifier.
"""

import contextvars
import functools
import json
import logging
import platform
import queue
import re
import secrets
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
QUEUE_LIMIT = 2000
BATCH_LIMIT = 500
SEND_INTERVAL = 5
SEND_TIMEOUT = 3
METRICS_INTERVAL = 60
MAX_BACKOFF = 300
SEVERITY = {"DEBUG": 5, "INFO": 9, "WARNING": 13, "ERROR": 17, "CRITICAL": 21}
# Their records carry speech, prompts and answers. Spans cover these operations.
PRIVATE_LOGGERS = ("logger_stt", "logger_tts", "logger_llm", "llm_trace")
POLLING = re.compile(r"/(counts|state|progress|status|read|session)(/|$)")

_exporter = None
_current = contextvars.ContextVar("pia_span", default=None)


# ---------------------------------------------------------------- redaction


def safe_text(value):
    """Keep identifiers such as a model or an error class; hide everything else."""
    text = str(value)
    if re.fullmatch(r"[A-Z][A-Za-z]{2,40}(Error|Exception|Timeout|Unavailable)", text):
        return text
    if (
        re.fullmatch(r"[a-z0-9][a-z0-9._-]*(/[a-z0-9._-]+)?", text[:49])
        and not (len(text) > 48)
        and not any(
            len(run) >= 16 and re.search(r"\d", run)
            for run in re.findall(r"[a-z0-9]+", text)
        )
    ):
        return text
    return "…"


def describe_log(record):
    """Template with numbers and safe identifiers; never the free text."""
    message = str(record.msg)
    if not record.args:
        # May be an f-string that already carries user content.
        tag = re.match(r"\[[A-Z][A-Z0-9 _]{1,30}\]", message)
        return (tag[0] + " " if tag else "") + f"{record.filename}:{record.lineno}"
    allow = record.levelno >= logging.WARNING

    def clean(value):
        if isinstance(value, (bool, int, float)):
            return value
        if isinstance(value, BaseException):
            return type(value).__name__
        return safe_text(value) if allow else "…"

    args = record.args
    args = (
        {key: clean(value) for key, value in args.items()}
        if isinstance(args, dict)
        else tuple(clean(value) for value in args)
    )
    try:
        return message % args
    except (TypeError, ValueError, KeyError):
        return message


def describe_exception(kind, trace):
    frames = []
    while trace is not None:
        code = trace.tb_frame.f_code
        try:
            name = Path(code.co_filename).resolve().relative_to(ROOT).as_posix()
        except (OSError, ValueError):
            name = Path(code.co_filename).name
        frames.append(f"{name}:{trace.tb_lineno} {code.co_name}")
        trace = trace.tb_next
    return {
        "exception.type": kind.__name__,
        "exception.stacktrace": "\n".join(frames[-15:]),
    }


def route(path):
    """Low-cardinality route: no query, identifiers or file names."""
    parts = []
    for part in urlsplit(path).path.split("/")[1:7]:
        if not part:
            continue
        if re.fullmatch(r"[a-z][a-z_-]{0,30}|v1", part):
            parts.append(part)
        else:
            parts.append("{file}" if "." in part else "{id}")
    return "/" + "/".join(parts)


# -------------------------------------------------------------------- spans


class Span:
    def __init__(self, name, kind=1, attributes=None, parent=None):
        self.name, self.kind = name, kind
        self.attributes = dict(attributes or {})
        self.trace = parent.trace if parent else secrets.token_hex(16)
        self.parent = parent.id if parent else None
        self.id = secrets.token_hex(8)
        self.start = time.time_ns()
        self.failed = False
        self._ended = False

    def fail(self, error=None):
        self.failed = True
        if error is not None:
            self.attributes["error.type"] = (
                type(error).__name__ if isinstance(error, BaseException) else error
            )

    def end(self):
        if self._ended:
            return
        self._ended = True
        _put(
            "spans",
            {
                "traceId": self.trace,
                "spanId": self.id,
                **({"parentSpanId": self.parent} if self.parent else {}),
                "name": self.name,
                "kind": self.kind,
                "startTimeUnixNano": str(self.start),
                "endTimeUnixNano": str(time.time_ns()),
                "attributes": _attributes(self.attributes),
                "status": {"code": 2} if self.failed else {},
            },
        )

    def __enter__(self):
        self._token = _current.set(self)
        return self

    def __exit__(self, kind, error, trace):
        _current.reset(self._token)
        if error is not None and not isinstance(error, GeneratorExit):
            self.fail(error)
        self.end()
        return False


def span(name, kind=1, **attributes):
    """Child of the current span in this thread. Also usable without `with`."""
    return Span(name, kind, attributes, _current.get())


def traced(name, describe=None):
    """Time a function. describe(args, result) may return attributes and `failed`."""

    def decorate(function):
        @functools.wraps(function)
        def wrapper(*args, **kwargs):
            if _exporter is None:
                return function(*args, **kwargs)
            with span(name) as current:
                result = function(*args, **kwargs)
                if describe:
                    try:
                        details = describe(args, result)
                        if details.pop("failed", False):
                            current.fail()
                        current.attributes.update(details)
                    except Exception:
                        pass
                return result

        return wrapper

    return decorate


def traced_http(function):
    """Server span for a do_* handler method."""

    @functools.wraps(function)
    def wrapper(handler):
        if _exporter is None:
            return function(handler)
        path = route(handler.path)
        current = Span(
            f"{handler.command} {path}",
            2,
            {"http.request.method": handler.command, "http.route": path},
        )
        handler.telemetry_status = None
        token = _current.set(current)
        try:
            return function(handler)
        except BaseException as error:
            current.fail(error)
            raise
        finally:
            _current.reset(token)
            status = handler.telemetry_status
            if status:
                current.attributes["http.response.status_code"] = status
                if status >= 500:
                    current.fail()
            quick = time.time_ns() - current.start < 1_000_000_000
            if current.failed or not (quick and POLLING.search(path)):
                current.end()

    return wrapper


def event(name, level="INFO", **attributes):
    """Operational event. Pass only identifiers, never user content."""
    _log(name, level, attributes)


# ----------------------------------------------------------------- delivery


def _attributes(values):
    result = []
    for key, value in values.items():
        if value is None:
            continue
        if isinstance(value, bool):
            data = {"boolValue": value}
        elif isinstance(value, int):
            data = {"intValue": str(value)}
        elif isinstance(value, float):
            data = {"doubleValue": value}
        else:
            data = {"stringValue": str(value)[:4000]}
        result.append({"key": key, "value": data})
    return result


def _put(kind, item):
    exporter = _exporter
    if exporter is None:
        return
    try:
        exporter.queue.put_nowait((kind, item))
    except queue.Full:
        exporter.dropped += 1


def _log(body, level, attributes):
    current = _current.get()
    now = str(time.time_ns())
    _put(
        "logs",
        {
            "timeUnixNano": now,
            "observedTimeUnixNano": now,
            "severityText": level,
            "severityNumber": SEVERITY.get(level, 9),
            "body": {"stringValue": body[:4000]},
            "attributes": _attributes(attributes),
            **({"traceId": current.trace, "spanId": current.id} if current else {}),
        },
    )


class LogHandler(logging.Handler):
    def emit(self, record):
        try:
            if record.name in PRIVATE_LOGGERS or record.funcName == "log_message":
                return  # HTTP requests are already spans.
            details = {
                "logger": record.name,
                "code": f"{record.filename}:{record.lineno}",
            }
            if record.exc_info and record.exc_info[0]:
                details.update(
                    describe_exception(record.exc_info[0], record.exc_info[2])
                )
            _log(describe_log(record), record.levelname, details)
        except Exception:
            pass  # Never logging.raiseExceptions: telemetry must stay silent.


class Exporter:
    def __init__(self, endpoint):
        self.endpoint = endpoint.rstrip("/")
        self.queue = queue.Queue(QUEUE_LIMIT)
        self.dropped = 0
        self.started = time.time_ns()
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.resource = {
            "attributes": _attributes(
                {
                    "service.name": "pia-desktop",
                    "service.version": _version(),
                    "service.instance.id": secrets.token_hex(4),
                    "os.type": platform.system().lower(),
                }
            )
        }

    def run(self):
        failures = 0
        next_metrics = 0
        while True:
            try:
                batch = self.collect()
                if time.monotonic() >= next_metrics:
                    batch["metrics"] = self.metrics()
                    next_metrics = time.monotonic() + METRICS_INTERVAL
                if self.send(batch):
                    failures = 0
                else:
                    failures += 1
                    time.sleep(min(MAX_BACKOFF, SEND_INTERVAL * 2**failures))
            except Exception:
                time.sleep(MAX_BACKOFF)

    def collect(self):
        batch = {}
        deadline = time.monotonic() + SEND_INTERVAL
        count = 0
        while count < BATCH_LIMIT:
            wait = deadline - time.monotonic()
            if wait <= 0:
                break
            try:
                kind, item = self.queue.get(timeout=wait)
            except queue.Empty:
                break
            batch.setdefault(kind, []).append(item)
            count += 1
        return batch

    def send(self, batch):
        scope = {"name": "pia"}
        payloads = {
            "traces": ("resourceSpans", "scopeSpans", "spans", batch.get("spans")),
            "logs": ("resourceLogs", "scopeLogs", "logRecords", batch.get("logs")),
            "metrics": (
                "resourceMetrics",
                "scopeMetrics",
                "metrics",
                batch.get("metrics"),
            ),
        }
        for signal, (outer, inner, field, items) in payloads.items():
            if not items:
                continue
            body = {
                outer: [
                    {"resource": self.resource, inner: [{"scope": scope, field: items}]}
                ]
            }
            request = urllib.request.Request(
                f"{self.endpoint}/v1/{signal}",
                data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json"},
            )
            try:
                with self.opener.open(request, timeout=SEND_TIMEOUT) as response:
                    response.read(1024)
            except Exception:
                self.dropped += len(items)
                return False
        return True

    def metrics(self):
        now = str(time.time_ns())

        def point(value):
            key = "asInt" if isinstance(value, int) else "asDouble"
            return {
                key: str(value) if isinstance(value, int) else value,
                "startTimeUnixNano": str(self.started),
                "timeUnixNano": now,
            }

        def gauge(name, unit, value):
            return {"name": name, "unit": unit, "gauge": {"dataPoints": [point(value)]}}

        def counter(name, unit, value):
            return {
                "name": name,
                "unit": unit,
                "sum": {
                    "aggregationTemporality": 2,
                    "isMonotonic": True,
                    "dataPoints": [point(value)],
                },
            }

        result = [
            gauge("pia.process.uptime", "s", (time.time_ns() - self.started) / 1e9),
            gauge("pia.process.threads", "", threading.active_count()),
            counter("pia.process.cpu", "s", time.process_time()),
            counter("pia.telemetry.dropped", "", self.dropped),
        ]
        try:
            import psutil

            result.append(
                gauge("pia.process.memory", "By", psutil.Process().memory_info().rss)
            )
        except Exception:
            pass  # psutil only comes with optional model packages.
        return result


def _version():
    try:
        return json.loads((ROOT / "release.json").read_text())["version"]
    except (OSError, ValueError, KeyError, TypeError):
        return "dev"


def _capture_thread_errors():
    previous = threading.excepthook

    def hook(args):
        try:
            _log(
                "Falha não tratada em segundo plano",
                "ERROR",
                describe_exception(args.exc_type, args.exc_traceback),
            )
        except Exception:
            pass
        previous(args)

    threading.excepthook = hook


def start(endpoint=None):
    """Enable export when TELEMETRY_OTLP_ENDPOINT is set. Never raises."""
    global _exporter
    try:
        if _exporter is not None:
            return True
        if endpoint is None:
            from .settings_store import get

            endpoint = get("TELEMETRY_OTLP_ENDPOINT", "")
        endpoint = str(endpoint or "").strip()
        parts = urlsplit(endpoint)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return False
        exporter = Exporter(endpoint)
        threading.Thread(target=exporter.run, daemon=True, name="pia-telemetry").start()
        _exporter = exporter
        logging.getLogger().addHandler(LogHandler(logging.INFO))
        _capture_thread_errors()
        return True
    except Exception:
        return False
