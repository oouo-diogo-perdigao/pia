from src.settings_store import get as setting
from .transcription import timed_result, render_subtitles
import hmac
import base64
import binascii
import json
import os
import sys
import time
import re

from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from src import telemetry
from .TTSManager import TTSManager
from .STTManager import STTManager
from .ICEManager import ICEManager, OpenAIImageRequestError, decode_data_url
from .LocalActions import LocalActions
from .state import TRIGGER_EVENT, LOCK
from .PiaOverlay import get_overlay, get_state_machine

from .utils import clean_text, parse_multipart, extension_for_content_type
from .config import (
    logging,
    HOST,
    PORT,
    OPENAI_COMPAT_API_KEY,
    OPENAI_COMPAT_MAX_UPLOAD_BYTES,
    PUBLIC_BASE_URL,
    TTS_DEFAULT_SPEED,
    logger_tts,
)

from .llm_routing import catalog, select_models, TIERS

from .ComfyUIClient import ComfyUIError

STT_MANAGER = STTManager()
TTS_MANAGER = TTSManager()
ICE_MANAGER = ICEManager()
LOCAL_ACTIONS = LocalActions(STT_MANAGER)

from .InactivityBufferManager import InactivityBufferManager

BUFFER_MANAGER = InactivityBufferManager(inactivity_timeout=3.0)

"""Simple HTTP server that exposes /trigger, /start, /stop and /status endpoints (src)."""


# ==============================================================================
# SERVIDOR HTTP COM TRATAMENTO DE CONEXÕES ENCERRADAS
# ==============================================================================
class STTThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address) -> None:
        exc_type, exc_value, _ = sys.exc_info()

        ignored_errors = (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)

        if exc_type and issubclass(exc_type, ignored_errors):
            logging.info(
                "[HTTP] Cliente desconectado: %s (%s)", client_address[0], exc_value
            )
            return

        super().handle_error(request, client_address)


# ==============================================================================
# HANDLER HTTP
# ==============================================================================
class HTTPServer(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    # ==============================================================================
    # Request helpers
    # ==============================================================================
    def _path(self) -> str:
        return urlsplit(self.path).path.rstrip("/") or "/"

    def send_response(self, code, message=None) -> None:
        self.telemetry_status = code
        super().send_response(code, message)

    def send_cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, Authorization, X-Requested-With, X-PIA-Transcription-ID",
        )

    def _send(
        self, code: int, body: bytes, content_type: str, extra_headers: dict = None
    ) -> None:
        try:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_cors_headers()
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            logging.debug("[HTTP] Cliente desconectou antes de receber a resposta.")

    def send_json(self, code: int, payload: dict | list) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8")

    def _authorize_openai_request(self) -> bool:
        """Optional Bearer token check for /v1 compatibility routes.

        When OPENAI_COMPAT_API_KEY is empty, authentication is intentionally
        disabled. This is convenient for a local-only service and lets Open WebUI
        use any non-empty placeholder key it requires in its settings UI.
        """
        from src.app_access import authorized

        if authorized(self):
            return True
        if not OPENAI_COMPAT_API_KEY:
            return True

        auth = self.headers.get("Authorization", "")
        if not auth.lower().startswith("bearer "):
            self.send_openai_error(
                401,
                "API key ausente.",
                error_type="authentication_error",
                error_code="invalid_api_key",
            )
            return False

        supplied = auth[7:].strip()
        if not hmac.compare_digest(supplied, OPENAI_COMPAT_API_KEY):
            self.send_openai_error(
                401,
                "API key inválida.",
                error_type="authentication_error",
                error_code="invalid_api_key",
            )
            return False
        return True

    def _parse_multipart(self, body: bytes) -> tuple[dict[str, str], dict[str, dict]]:
        content_type = self.headers.get("Content-Type", "")
        if not content_type.lower().startswith("multipart/form-data"):
            raise ValueError("Content-Type must be multipart/form-data.")

        # The stdlib email parser understands MIME multipart boundaries well and,
        # unlike the deprecated cgi module, remains available on modern Python.
        mime_message = BytesParser(policy=email_policy).parsebytes(
            (f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n").encode(
                "utf-8"
            )
            + body
        )

        if not mime_message.is_multipart():
            raise ValueError("Invalid multipart/form-data body.")

        fields: dict[str, str] = {}
        files: dict[str, dict] = {}

        for part in mime_message.iter_parts():
            disposition = part.get("Content-Disposition", "")
            if "form-data" not in disposition.lower():
                continue

            name = part.get_param("name", header="content-disposition")
            if not name:
                continue

            payload = part.get_payload(decode=True) or b""
            filename = part.get_filename()

            if filename is not None:
                files[name] = {
                    "filename": filename,
                    "content_type": part.get_content_type(),
                    "data": payload,
                }
            else:
                charset = part.get_content_charset() or "utf-8"
                fields[name] = payload.decode(charset, errors="replace")

        return fields, files

    def _read_raw_body(self) -> bytes:
        """Read a raw request body without assuming JSON."""
        transfer_encoding = self.headers.get("Transfer-Encoding", "").lower()

        if "chunked" in transfer_encoding:
            chunks: list[bytes] = []
            total = 0
            while True:
                size_line = self.rfile.readline()
                if not size_line:
                    raise ValueError("Unexpected end of chunked request body.")

                size_token = size_line.split(b";", 1)[0].strip()
                if not size_token:
                    continue
                chunk_size = int(size_token, 16)

                if chunk_size == 0:
                    while True:
                        trailer = self.rfile.readline()
                        if trailer in (b"\r\n", b"\n", b""):
                            break
                    break

                total += chunk_size
                if total > OPENAI_COMPAT_MAX_UPLOAD_BYTES:
                    raise ValueError("Request body exceeds configured upload limit.")

                chunk = self.rfile.read(chunk_size)
                if len(chunk) != chunk_size:
                    raise ValueError("Incomplete HTTP chunk.")
                chunks.append(chunk)

                if self.rfile.read(2) != b"\r\n":
                    raise ValueError("Invalid HTTP chunk terminator.")

            return b"".join(chunks)

        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return b""

        content_length = int(raw_length)
        if content_length < 0:
            raise ValueError("Invalid Content-Length header.")
        if content_length > OPENAI_COMPAT_MAX_UPLOAD_BYTES:
            raise ValueError("Request body exceeds configured upload limit.")

        return self.rfile.read(content_length)

    def _read_body(self, *, raw: bool = False) -> dict | bytes | None:
        transfer_encoding = self.headers.get("Transfer-Encoding", "").lower()

        # aiohttp/Open WebUI may stream multipart file uploads using HTTP chunked
        # transfer encoding, in which case Content-Length is intentionally absent.
        if "chunked" in transfer_encoding:
            chunks: list[bytes] = []
            total = 0

            try:
                while True:
                    size_line = self.rfile.readline()
                    if not size_line:
                        raise ValueError("Unexpected end of chunked request body.")

                    size_token = size_line.split(b";", 1)[0].strip()
                    if not size_token:
                        continue
                    chunk_size = int(size_token, 16)

                    if chunk_size == 0:
                        # Consume optional trailer headers up to the terminating CRLF.
                        while True:
                            trailer = self.rfile.readline()
                            if trailer in (b"\r\n", b"\n", b""):
                                break
                        break

                    total += chunk_size
                    if total > OPENAI_COMPAT_MAX_UPLOAD_BYTES:
                        self.send_openai_error(
                            413,
                            f"Request body exceeds the configured limit of {OPENAI_COMPAT_MAX_UPLOAD_BYTES} bytes.",
                            error_type="request_too_large",
                        )
                        return None

                    chunk = self.rfile.read(chunk_size)
                    if len(chunk) != chunk_size:
                        raise ValueError("Incomplete HTTP chunk in request body.")
                    chunks.append(chunk)

                    # Every HTTP chunk is followed by CRLF.
                    terminator = self.rfile.read(2)
                    if terminator != b"\r\n":
                        raise ValueError("Invalid HTTP chunk terminator.")

                data = b"".join(chunks)
                if raw:
                    return data
                payload = json.loads(data.decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("O corpo JSON deve ser um objeto.")
                return payload

            except (ValueError, OSError) as exc:
                self.send_openai_error(400, f"Invalid chunked request body: {exc}")
                return None

        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            self.send_openai_error(411, "Content-Length header is required.")
            return None

        try:
            content_length = int(raw_length)
        except ValueError:
            self.send_openai_error(400, "Invalid Content-Length header.")
            return None

        if content_length < 0:
            self.send_openai_error(400, "Invalid Content-Length header.")
            return None

        if content_length > OPENAI_COMPAT_MAX_UPLOAD_BYTES:
            self.send_openai_error(
                413,
                f"Request body exceeds the configured limit of {OPENAI_COMPAT_MAX_UPLOAD_BYTES} bytes.",
                error_type="request_too_large",
            )
            return None

        data = self.rfile.read(content_length)
        if raw:
            return data
        payload = json.loads(data.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("O corpo JSON deve ser um objeto.")
        return payload

    def _read_json_body(self) -> dict:
        data = self._read_body()
        if not data:
            return {}
        payload = json.loads(data.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("O corpo JSON deve ser um objeto.")
        return payload

    def send_openai_error(
        self,
        code: int,
        message: str,
        *,
        error_type: str = "invalid_request_error",
        param: str | None = None,
        error_code: str | None = None,
    ) -> None:
        self.send_json(
            code,
            {
                "error": {
                    "message": message,
                    "type": error_type,
                    "param": param,
                    "code": error_code,
                }
            },
        )

    def _read_edit_or_variation(self):
        content_type = self.headers.get("Content-Type", "")
        body = self._read_body()

        if content_type.lower().startswith("multipart/form-data"):
            return parse_multipart(content_type, body)

        if content_type.lower().startswith("application/json"):
            payload = json.loads(body.decode("utf-8")) if body else {}
            if not isinstance(payload, dict):
                raise OpenAIImageRequestError("O corpo JSON deve ser um objeto.")
            fields = {
                str(k): str(v)
                for k, v in payload.items()
                if k not in {"image", "mask"} and v is not None
            }
            files = {}

            image_value = payload.get("image")
            image_values = (
                image_value
                if isinstance(image_value, list)
                else ([image_value] if image_value is not None else [])
            )
            image_files = []
            for index, value in enumerate(image_values):
                data, mime = decode_data_url(value)
                image_files.append(
                    {
                        "filename": f"image_{index}{extension_for_content_type(mime)}",
                        "content_type": mime,
                        "data": data,
                    }
                )
            if image_files:
                files["image"] = image_files

            if payload.get("mask"):
                data, mime = decode_data_url(payload["mask"])
                files["mask"] = [
                    {
                        "filename": f"mask{extension_for_content_type(mime)}",
                        "content_type": mime,
                        "data": data,
                    }
                ]
            return fields, files

        raise OpenAIImageRequestError("Use multipart/form-data ou application/json.")

    @staticmethod
    def _first_file(files: dict, field: str, *, required: bool):
        items = files.get(field) or files.get(f"{field}[]") or []
        if not items:
            if required:
                raise OpenAIImageRequestError(
                    f"O arquivo '{field}' é obrigatório.", param=field
                )
            return None
        return items[0]

    def _send_image_response(
        self, images: list[bytes], *, response_format: str = "b64_json"
    ):
        response_format = (response_format or "b64_json").strip().lower()
        if response_format not in {"b64_json", "url"}:
            self.send_openai_error(
                400,
                "response_format deve ser 'b64_json' ou 'url'.",
                param="response_format",
            )
            return

        ICE_MANAGER._cleanup_output_cache()
        data = []
        if response_format == "url":
            base_url = PUBLIC_BASE_URL
            for image_bytes in images:
                token = ICE_MANAGER._cache_image(image_bytes, ".png")
                data.append({"url": f"{base_url}/v1/images/files/{token}"})
        else:
            for image_bytes in images:
                data.append({"b64_json": base64.b64encode(image_bytes).decode("ascii")})

        self.send_json(200, {"created": int(time.time()), "data": data})

    def _handle_hud_action(self, path, delta):
        state_machine = get_state_machine()
        if path == "/ove/thinking":
            state_machine.adjust_counter("thinking", delta)
        elif path == "/ove/processing":
            state_machine.adjust_counter("processing", delta)
        elif path == "/ove/speaking":
            state_machine.adjust_counter("speaking", delta)
        elif path == "/ove/silent":
            state_machine.adjust_counter("speaking", delta)
        elif path == "/ove/listening":
            state_machine.adjust_counter("listening", delta)
        elif path == "/ove/pulse":
            state_machine.adjust_counter("pulse", delta)
        self.send_json(200, {"ok": True, "state": path})

    def do_OPTIONS(self) -> None:
        self._send(204, b"", "text/plain; charset=utf-8")

    def _route_workspace_mutation(self) -> None:
        from src.pia.http import route as workspace_route

        if not workspace_route(self):
            self.send_json(405, {"ok": False, "error": "Método não permitido."})

    @telemetry.traced_http
    def do_PUT(self) -> None:
        self._route_workspace_mutation()

    @telemetry.traced_http
    def do_PATCH(self) -> None:
        self._route_workspace_mutation()

    @telemetry.traced_http
    def do_GET(self) -> None:
        from src.interop import route as interop_route

        if interop_route(self):
            return
        from src.pia.http import route as web_route

        if web_route(self):
            return
        path = self._path()

        # ======================================================================
        # OpenAI-compatible
        # ======================================================================
        if path.startswith("/v1/"):
            # region (collapsed) Authorization
            if not self._authorize_openai_request():
                return
            # endregion
            if path.startswith("/v1/audio/transcriptions/progress/"):
                import hashlib
                from src.transcription_jobs import get

                owner = hashlib.sha256(
                    (
                        self.headers.get("Authorization", "")
                        + "|"
                        + self.headers.get("X-PIA-App-Token", "")
                    ).encode()
                ).hexdigest()
                record = get(path.rsplit("/", 1)[-1], owner)
                self.send_json(
                    200 if record else 404,
                    record
                    or {"error": "Transcrição não encontrada para este cliente."},
                )
                return
            if path == "/v1/models":
                logging.info("[IMAGE] Requisição de listagem de modelos recebida.")
                models = (
                    TTS_MANAGER.models()
                    + STT_MANAGER.models()
                    + ICE_MANAGER.models()
                    + tuple(TIERS)
                    + ("codex", "agy")
                    + tuple(dict.fromkeys(m.model for m in catalog()))
                )
                self.send_json(
                    200,
                    {
                        "object": "list",
                        "data": [
                            {
                                "id": model_id,
                                "object": "model",
                                "created": 0,
                                "owned_by": "local",
                            }
                            for model_id in models
                        ],
                    },
                )
                return

            if path == "/v1/tts/providers":
                if not self._authorize_openai_request():
                    return
                from src.tts_service import get_tts_service

                self.send_json(200, get_tts_service().catalog())
                return

            if path == "/v1/tts/voices":
                if not self._authorize_openai_request():
                    return
                from src.tts_service import TTSServiceError, get_tts_service

                qs = parse_qs(urlsplit(self.path).query)
                provider_id = (qs.get("provider") or [""])[0].strip()
                model_id = (qs.get("model") or [None])[0]
                refresh = (qs.get("refresh") or [""])[0].lower() in ("1", "true", "yes")
                try:
                    self.send_json(
                        200,
                        get_tts_service().voices(
                            provider_id, model_id=model_id, refresh=refresh
                        ),
                    )
                except TTSServiceError as exc:
                    self.send_openai_error(
                        exc.status, exc.message, param=exc.param, error_code=exc.code
                    )
                return

            if path == "/v1/tts/selection":
                if not self._authorize_openai_request():
                    return
                from src.tts_service import get_tts_service

                self.send_json(200, get_tts_service().selection())
                return

            if path.startswith("/v1/tts/jobs/"):
                if not self._authorize_openai_request():
                    return
                from src.tts_service import TTSServiceError, get_tts_service

                job_id = path.removeprefix("/v1/tts/jobs/").strip("/")
                try:
                    self.send_json(200, get_tts_service().get_job(job_id))
                except TTSServiceError as exc:
                    self.send_openai_error(exc.status, exc.message, error_code=exc.code)
                return

            if path.startswith("/v1/tts/previews/") and path.endswith("/audio"):
                if not self._authorize_openai_request():
                    return
                from src.tts_service import TTSServiceError, get_tts_service

                job_id = (
                    path.removeprefix("/v1/tts/previews/")
                    .removesuffix("/audio")
                    .strip("/")
                )
                try:
                    res = get_tts_service().get_preview_audio(job_id)
                    self._send(200, res.audio, res.mime)
                except TTSServiceError as exc:
                    self.send_openai_error(exc.status, exc.message, error_code=exc.code)
                return

            if path.startswith("/v1/images/files/"):
                logging.info("[IMAGE] Requisição de arquivo de imagem recebida.")

                token = path[len("/v1/images/files/") :]
                if not token or "/" in token or "\\" in token or ".." in token:
                    self.send_json(404, {"ok": False})
                    return

                content_type, data = ICE_MANAGER.getImage(token)

                if not data:
                    self.send_json(404, {"ok": False})
                    return

                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "private, max-age=300")
                self.send_cors_headers()
                self.end_headers()
                self.wfile.write(data)
                return

        # ======================================================================
        # Local actions
        # ======================================================================
        if path.startswith("/action/"):
            if path == "/action/text-at-cursor":
                text = LOCAL_ACTIONS.read_text_at_cursor()
                self.send_json(200, {"ok": True, "text": text})
                return

            if path == "/action/screen":
                png = LOCAL_ACTIONS.screenshot_current_monitor()
                self._send(200, png, "image/png")
                return

            if path == "/action/screen-all":
                png = LOCAL_ACTIONS.screenshot_all()
                try:
                    LOCAL_ACTIONS.play_audio(
                        path=os.path.join(
                            os.path.dirname(__file__), "sounds", "print.mp3"
                        )
                    )
                except Exception:
                    logging.exception("Não foi possível tocar o som da captura.")
                self._send(200, png, "image/png")
                return

            if path == "/action/local-record":
                self.send_json(200, LOCAL_ACTIONS.get_local_record_status())
                return

            if path == "/action/local-record/stream":
                client_queue = LOCAL_ACTIONS.add_record_stream()
                try:
                    self.send_response(200)
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "keep-alive")
                    self.send_header("X-Accel-Buffering", "no")
                    self.end_headers()
                    self.wfile.flush()

                    last_payload_signature = None
                    while True:
                        payload = STT_MANAGER.get_status_payload()
                        text_chunks = LOCAL_ACTIONS.get_record_stream_chunks(
                            client_queue
                        )
                        current_signature = (
                            payload["status"],
                            payload["is_speaking"],
                            payload["is_transcribing"],
                        )

                        if current_signature != last_payload_signature or text_chunks:
                            last_payload_signature = current_signature
                            message = (
                                f"data: {json.dumps({**payload, 'text_chunks': text_chunks}, ensure_ascii=False)}\n\n"
                            ).encode("utf-8")
                            self.wfile.write(message)
                            self.wfile.flush()

                        time.sleep(0.1)
                except (
                    ConnectionResetError,
                    ConnectionAbortedError,
                    BrokenPipeError,
                    ConnectionError,
                ):
                    logging.info(
                        "[SSE /action/local-record/stream] Cliente desconectado."
                    )
                finally:
                    LOCAL_ACTIONS.remove_record_stream(client_queue)
                return

        if path == "/tts/status":
            logging.info("[GET /tts/status] Verificando status do Worker TTS...")
            self.send_json(200, TTS_MANAGER.get_speech_status())
            return

        if path == "/tts/status/stream":
            logging.info(
                "[GET /tts/status/stream] Iniciando stream SSE para status do Worker TTS..."
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
            self.send_header(
                "Access-Control-Allow-Headers", "Content-Type, Authorization"
            )
            self.end_headers()

            last_key = None
            try:
                while True:
                    snap = TTS_MANAGER.get_speech_status()
                    cur_key = (
                        snap.get("seq"),
                        snap.get("status"),
                        snap.get("speaker_id"),
                    )
                    if cur_key != last_key:
                        payload = json.dumps(snap, ensure_ascii=False)
                        self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                        self.wfile.flush()
                        last_key = cur_key

                    time.sleep(0.05)
            except Exception:
                pass
            return

        if path == "/tts/help":
            logging.info("[GET /tts/help] Exibindo página de ajuda do TTS...")
            from .config_paths import UI_DIR

            help_file_path = str(UI_DIR / "help.html")

            if os.path.exists(help_file_path):
                with open(help_file_path, "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
                self.send_header(
                    "Access-Control-Allow-Headers", "Content-Type, Authorization"
                )
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_json(
                    404, {"ok": False, "error": "Arquivo help.html não encontrado."}
                )
            return

        if path.startswith("/ove/"):
            if path == "/ove/status":
                from . import state as _state

                with _state.LOCK:
                    active = _state.SESSION_ACTIVE
                self.send_json(200, {"ok": True, "active": active})
                return

        self.send_json(404, {"ok": False, "error": "Endpoint inexistente."})

    def _chat_completion(self, body):
        # do_POST has already read the request body. Never read rfile twice.
        from src.model_session import (
            PROVIDERS_ORDER,
            check_explicit_provider_ready,
            explicit_model_candidate,
            extract_usage_counts,
            get_active_tracker,
            infer_provider_from_selector,
            sanitize_error,
        )

        if body is None:
            return
        try:
            data = body
            if not isinstance(data, dict):
                raise ValueError("O corpo JSON deve ser um objeto.")
            messages = data.get("messages")
            if (
                not isinstance(messages, list)
                or not messages
                or any(
                    not isinstance(message, dict)
                    or not isinstance(message.get("role"), str)
                    for message in messages
                )
            ):
                raise ValueError(
                    "messages deve ser uma lista não vazia de mensagens com role."
                )
            model = data.get("model")
            if model is not None and not isinstance(model, str):
                raise ValueError("model deve ser texto.")
            eff_provider, eff_model = infer_provider_from_selector(None, model)
            if eff_provider not in ("codex", "agy"):
                try:
                    resolved_models = select_models(model)
                except ValueError:
                    resolved_models = ()
                if not resolved_models and explicit_model_candidate(model) is None:
                    raise ValueError(
                        "O seletor LLM não selecionou nenhum modelo configurado."
                    )
            stream = data.get("stream", False)
            if not isinstance(stream, bool):
                raise ValueError("stream deve ser booleano.")
            # Routing and credentials are owned by PIA, never request parameters.
            allowed = (
                "temperature",
                "top_p",
                "max_tokens",
                "max_completion_tokens",
                "stop",
                "presence_penalty",
                "frequency_penalty",
                "seed",
                "n",
                "tools",
                "tool_choice",
                "parallel_tool_calls",
                "response_format",
                "stream_options",
                "user",
                "logprobs",
                "top_logprobs",
            )
            options = {key: data[key] for key in allowed if key in data}
        except (UnicodeDecodeError, ValueError, TypeError) as exc:
            self.send_openai_error(400, str(exc))
            return

        tracker = get_active_tracker()
        if eff_provider in PROVIDERS_ORDER:
            try:
                check_explicit_provider_ready(eff_provider, tracker)
            except Exception as exc:
                self.send_openai_error(
                    503, sanitize_error(exc), error_type="server_error"
                )
                return

        if eff_provider in ("codex", "agy"):
            from Plugins.Connectors.agents import service as agents_service

            parts = []
            for msg in messages:
                role = str(msg.get("role", "user")).strip()
                content = msg.get("content", "")
                if isinstance(content, list):
                    content = " ".join(
                        str(item.get("text", ""))
                        for item in content
                        if isinstance(item, dict) and item.get("type") == "text"
                    )
                parts.append(
                    f"{role}: {content}" if len(messages) > 1 else str(content)
                )
            prompt_text = "\n\n".join(parts).strip()
            try:
                cli_res = agents_service.ask(
                    eff_provider, prompt_text, model=eff_model or None
                )
            except Exception as exc:
                self.send_openai_error(
                    503, sanitize_error(exc), error_type="server_error"
                )
                return
            answer = cli_res.get("text", "")
            p_tok, c_tok, t_tok = extract_usage_counts(cli_res)
            if tracker is not None:
                tracker.record_usage(eff_provider, p_tok, c_tok, t_tok)
            usage_payload = (
                {
                    "prompt_tokens": p_tok or 0,
                    "completion_tokens": c_tok or 0,
                    "total_tokens": t_tok
                    if t_tok is not None
                    else ((p_tok or 0) + (c_tok or 0)),
                }
                if any(x is not None for x in (p_tok, c_tok, t_tok))
                else None
            )
            model_id = f"{eff_provider}/{eff_model}" if eff_model else eff_provider
            if not stream:
                payload = {
                    "id": f"chatcmpl-{eff_provider}",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": model_id,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": answer},
                            "finish_reason": "stop",
                        }
                    ],
                }
                if usage_payload:
                    payload["usage"] = usage_payload
                self.send_json(200, payload)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            first_chunk = {
                "id": f"chatcmpl-{eff_provider}",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model_id,
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": answer},
                        "finish_reason": None,
                    }
                ],
            }
            last_chunk = {
                "id": f"chatcmpl-{eff_provider}",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model_id,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
            if usage_payload:
                last_chunk["usage"] = usage_payload
            self.wfile.write(
                f"data: {json.dumps(first_chunk, ensure_ascii=False)}\n\n".encode(
                    "utf-8"
                )
            )
            self.wfile.write(
                f"data: {json.dumps(last_chunk, ensure_ascii=False)}\n\n".encode(
                    "utf-8"
                )
            )
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return

        manager = BUFFER_MANAGER.agent_manager
        if not stream:
            try:
                response = manager.complete(messages, model=model, **options)
                if tracker is not None:
                    used_provider = (
                        eff_provider
                        if eff_provider in PROVIDERS_ORDER
                        else infer_provider_from_selector(
                            None, getattr(response, "model", None)
                        )[0]
                    )
                    if used_provider in PROVIDERS_ORDER:
                        tracker.record_usage(
                            used_provider, *extract_usage_counts(response)
                        )
                self.send_json(200, response.model_dump(exclude_none=True))
            except Exception as exc:
                logging.exception("[LLM] Todos os candidatos falharam.")
                detail = (
                    f"Nenhum modelo LLM selecionado está disponível: {sanitize_error(exc)}"
                    if eff_provider in PROVIDERS_ORDER
                    else "Nenhum modelo LLM selecionado está disponível."
                )
                self.send_openai_error(503, detail, error_type="server_error")
            return

        iterator = manager.complete_stream(messages, model=model, **options)
        started = False
        last_usage = (None, None, None)
        resolved_model_name = ""
        try:
            # Resolve fallback before committing a successful HTTP response.
            first = next(iterator)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            started = True

            def send_chunk(chunk):
                nonlocal last_usage, resolved_model_name
                u = extract_usage_counts(chunk)
                if any(x is not None for x in u):
                    last_usage = u
                if getattr(chunk, "model", None):
                    resolved_model_name = str(chunk.model)
                payload = json.dumps(
                    chunk.model_dump(exclude_none=True), ensure_ascii=False
                )
                self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                self.wfile.flush()

            send_chunk(first)
            for chunk in iterator:
                send_chunk(chunk)
            if tracker is not None:
                used_provider = (
                    eff_provider
                    if eff_provider in PROVIDERS_ORDER
                    else infer_provider_from_selector(None, resolved_model_name)[0]
                )
                if used_provider in PROVIDERS_ORDER:
                    tracker.record_usage(used_provider, *last_usage)
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            logging.exception("[LLM] Falha no stream.")
            if started:
                error = {
                    "error": {
                        "message": "Falha no modelo durante o stream.",
                        "type": "server_error",
                    }
                }
                self.wfile.write(
                    f"data: {json.dumps(error)}\n\ndata: [DONE]\n\n".encode("utf-8")
                )
                self.wfile.flush()
            else:
                self.send_openai_error(
                    503,
                    "Nenhum modelo LLM selecionado está disponível.",
                    error_type="server_error",
                )
        finally:
            iterator.close()

    @telemetry.traced_http
    def do_POST(self) -> None:
        from src.interop import route as interop_route

        if interop_route(self):
            return
        from src.pia.http import route as web_route

        if web_route(self):
            return
        try:
            path = self._path()

            # ======================================================================
            # Local actions
            # ======================================================================
            if path.startswith("/action/"):
                content_type = self.headers.get("Content-Type", "").lower()
                raw_body = self._read_raw_body()

                if path == "/action/local-record":
                    payload = {}
                    if raw_body:
                        payload = json.loads(raw_body.decode("utf-8"))
                        if not isinstance(payload, dict):
                            raise ValueError("O corpo JSON deve ser um objeto.")

                    result = LOCAL_ACTIONS.start_local_record(
                        insert_at_cursor=bool(payload.get("insert_at_cursor", False))
                    )
                    self.send_json(200, result)
                    return

                if path == "/action/text-at-cursor":
                    if content_type.startswith("application/json"):
                        payload = (
                            json.loads(raw_body.decode("utf-8")) if raw_body else {}
                        )
                        if "text" in payload:
                            LOCAL_ACTIONS.insert_text_at_cursor(str(payload["text"]))
                            self.send_json(200, {"ok": True, "kind": "text"})
                            return
                        if "image" in payload:
                            image_bytes, image_mime = decode_data_url(payload["image"])
                            LOCAL_ACTIONS.insert_image_at_cursor(image_bytes)
                            self.send_json(
                                200,
                                {
                                    "ok": True,
                                    "kind": "image",
                                    "content_type": image_mime,
                                },
                            )
                            return
                        raise ValueError("Envie 'text' ou 'image'.")

                    if content_type.startswith("multipart/form-data"):
                        fields, files = self._parse_multipart(raw_body)
                        if "text" in fields:
                            LOCAL_ACTIONS.insert_text_at_cursor(fields["text"])
                            self.send_json(200, {"ok": True, "kind": "text"})
                            return
                        file_part = files.get("image") or files.get("file")
                        if file_part:
                            LOCAL_ACTIONS.insert_image_at_cursor(file_part["data"])
                            self.send_json(200, {"ok": True, "kind": "image"})
                            return
                        raise ValueError(
                            "Multipart deve conter 'text', 'image' ou 'file'."
                        )

                    if content_type.startswith("image/"):
                        LOCAL_ACTIONS.insert_image_at_cursor(raw_body)
                        self.send_json(200, {"ok": True, "kind": "image"})
                        return

                    text = raw_body.decode("utf-8")
                    LOCAL_ACTIONS.insert_text_at_cursor(text)
                    self.send_json(200, {"ok": True, "kind": "text"})
                    return

                if path in {"/action/play-audio", "/action/play-audio-queue"}:
                    audio_bytes = raw_body
                    audio_type = content_type
                    audio_path = None

                    if content_type.startswith("application/json"):
                        payload = (
                            json.loads(raw_body.decode("utf-8")) if raw_body else {}
                        )
                        if not isinstance(payload, dict):
                            raise ValueError("O corpo JSON deve ser um objeto.")
                        audio_path = payload.get("path")
                        audio_bytes = None
                        audio_type = None
                    elif content_type.startswith("multipart/form-data"):
                        fields, files = self._parse_multipart(raw_body)
                        audio_path = fields.get("path")
                        file_part = files.get("audio") or files.get("file")
                        if file_part:
                            audio_bytes = file_part["data"]
                            audio_type = file_part.get("content_type")
                        elif not audio_path:
                            raise ValueError(
                                "Multipart deve conter 'audio', 'file' ou 'path'."
                            )

                    if path == "/action/play-audio":
                        action_id = LOCAL_ACTIONS.play_audio(
                            audio_bytes,
                            audio_type,
                            path=audio_path,
                        )
                    else:
                        action_id = LOCAL_ACTIONS.queue_audio(
                            audio_bytes,
                            audio_type,
                            path=audio_path,
                        )

                    self.send_json(202, {"ok": True, "id": action_id})
                    return

                if path == "/action/image":
                    image_bytes = raw_body
                    image_type = content_type
                    if content_type.startswith("multipart/form-data"):
                        _fields, files = self._parse_multipart(raw_body)
                        file_part = files.get("image") or files.get("file")
                        if not file_part:
                            raise ValueError("Multipart deve conter 'image' ou 'file'.")
                        image_bytes = file_part["data"]
                        image_type = file_part.get("content_type")
                    elif content_type.startswith("application/json"):
                        payload = (
                            json.loads(raw_body.decode("utf-8")) if raw_body else {}
                        )
                        image_bytes, image_type = decode_data_url(
                            payload.get("image", "")
                        )

                    saved_path = LOCAL_ACTIONS.save_and_open_image(
                        image_bytes,
                        image_type,
                    )
                    self.send_json(
                        200,
                        {"ok": True, "path": str(saved_path)},
                    )
                    return

                self.send_json(404, {"ok": False, "error": "Ação inexistente."})
                return

            raw_audio_upload = (
                path == "/v1/audio/transcriptions"
                and not self.headers.get("Content-Type", "")
                .lower()
                .startswith("application/json")
            )
            body = self._read_body(raw=raw_audio_upload)
            if body is None:
                return

            # ======================================================================
            # OpenAI-compatible
            # ======================================================================
            if path.startswith("/v1/"):
                # region (collapsed) Authorization
                if not self._authorize_openai_request():
                    return
                # endregion

                # ======================================================================
                # Audio
                # ======================================================================
                if path == "/v1/tts/select":
                    if not self._authorize_openai_request():
                        return
                    from src.tts_service import TTSServiceError, get_tts_service

                    try:
                        res = get_tts_service().select(
                            provider=body.get("provider"),
                            model=body.get("model"),
                            voice=body.get("voice"),
                            speed=body.get("speed"),
                            revision=body.get("revision"),
                        )
                        self.send_json(200, res)
                    except TTSServiceError as exc:
                        self.send_openai_error(
                            exc.status,
                            exc.message,
                            param=exc.param,
                            error_code=exc.code,
                        )
                    return

                if path == "/v1/tts/install":
                    if not self._authorize_openai_request():
                        return
                    from src.tts_service import TTSServiceError, get_tts_service

                    try:
                        res = get_tts_service().install(
                            str(body.get("provider") or ""),
                            body.get("model"),
                            request_id=body.get("request_id"),
                        )
                        self.send_json(202, res)
                    except TTSServiceError as exc:
                        self.send_openai_error(
                            exc.status,
                            exc.message,
                            param=exc.param,
                            error_code=exc.code,
                        )
                    return

                if path == "/v1/tts/uninstall":
                    if not self._authorize_openai_request():
                        return
                    from src.tts_service import TTSServiceError, get_tts_service

                    try:
                        res = get_tts_service().uninstall(
                            str(body.get("provider") or ""),
                            body.get("model"),
                            request_id=body.get("request_id"),
                        )
                        self.send_json(202, res)
                    except TTSServiceError as exc:
                        if exc.status == 409:
                            self.send_json(
                                409,
                                {
                                    "error": {
                                        "message": exc.message,
                                        "type": "conflict_error",
                                        "param": exc.param,
                                        "code": exc.code,
                                        **exc.details,
                                    }
                                },
                            )
                        else:
                            self.send_openai_error(
                                exc.status, exc.message, param=exc.param, code=exc.code
                            )
                    return

                if path.startswith("/v1/tts/jobs/") and path.endswith("/cancel"):
                    if not self._authorize_openai_request():
                        return
                    from src.tts_service import TTSServiceError, get_tts_service

                    job_id = (
                        path.removeprefix("/v1/tts/jobs/")
                        .removesuffix("/cancel")
                        .strip("/")
                    )
                    try:
                        self.send_json(202, get_tts_service().cancel_job(job_id))
                    except TTSServiceError as exc:
                        self.send_openai_error(
                            exc.status, exc.message, error_code=exc.code
                        )
                    return

                if path == "/v1/tts/preview":
                    if not self._authorize_openai_request():
                        return
                    from src.tts_service import TTSServiceError, get_tts_service

                    try:
                        res = get_tts_service().preview(
                            profile=body.get("profile"),
                            text=body.get("text"),
                        )
                        self.send_json(202, res)
                    except TTSServiceError as exc:
                        self.send_openai_error(
                            exc.status,
                            exc.message,
                            param=exc.param,
                            error_code=exc.code,
                        )
                    return

                if path == "/v1/audio/speech":
                    # region (collapsed) text (input)
                    text = body.get("input", "")
                    if not isinstance(text, str) or not text.strip():
                        self.send_openai_error(
                            400,
                            "O campo 'input' deve conter texto.",
                            param="input",
                        )
                        return

                    if len(text) > 4096:
                        self.send_openai_error(
                            400,
                            "O campo 'input' excede o limite de 4096 caracteres.",
                            param="input",
                        )
                        return
                    # endregion
                    # region (collapsed) model
                    model = body.get("model") or "tts-1"
                    if not isinstance(model, str):
                        self.send_openai_error(
                            400, "O campo 'model' deve ser texto.", param="model"
                        )
                        return
                    # endregion
                    # region (collapsed) speed
                    try:
                        speed = float(body.get("speed", 1.0))
                    except (TypeError, ValueError):
                        self.send_openai_error(
                            400, "O campo 'speed' é inválido.", param="speed"
                        )
                        return

                    if not 0.25 <= speed <= 4.0:
                        self.send_openai_error(
                            400,
                            "O campo 'speed' deve estar entre 0.25 e 4.0.",
                            param="speed",
                        )
                        return
                    # endregion
                    # region (collapsed) response_format
                    response_format = (
                        str(body.get("response_format", "mp3")).lower().strip()
                    )
                    if response_format not in TTS_MANAGER.formats():
                        self.send_openai_error(
                            400,
                            "response_format deve ser mp3, opus, aac, flac, wav ou pcm.",
                            param="response_format",
                        )
                        return
                    # endregion
                    # region (collapsed) stream_format
                    stream_format = (
                        str(body.get("stream_format", "audio")).lower().strip()
                    )
                    if stream_format not in ("audio", ""):
                        self.send_openai_error(
                            400,
                            "Este backend local suporta stream_format='audio'; SSE ainda não é suportado.",
                            param="stream_format",
                        )
                        return
                    # endregion
                    # region (collapsed) instructions / style
                    instructions = body.get("instructions")
                    style = (
                        instructions
                        if isinstance(instructions, str) and instructions.strip()
                        else None
                    )
                    if style is None:
                        # Extensão retrocompatível com seu endpoint próprio.
                        local_style = body.get("style")
                        style = (
                            local_style
                            if isinstance(local_style, str) and local_style.strip()
                            else None
                        )
                    # endregion
                    # region (collapsed) voice
                    voice = body.get("voice")
                    voice = TTS_MANAGER.resolve_voice(voice, style)
                    # endregion

                    text = clean_text(text)

                    if not text.strip():
                        self.send_openai_error(
                            400,
                            "O texto ficou vazio após a normalização.",
                            param="input",
                        )
                        return

                    logger_tts.info(text)
                    logging.info(
                        "[OPENAI TTS] model=%s voice=%s format=%s speed=%s style=%s",
                        model,
                        voice,
                        response_format,
                        speed,
                        bool(style),
                    )

                    from src.tts_service import TTSServiceError, get_tts_service

                    svc = get_tts_service()
                    base_profile = svc.resolve_profile("pia")
                    override_profile = dict(base_profile)
                    if body.get("voice") is not None:
                        override_profile["voice"] = str(voice)
                    if "speed" in body and body.get("speed") is not None:
                        override_profile["speed"] = float(speed)
                    if (
                        body.get("model")
                        and body.get("model")
                        not in ("tts-1", "tts-1-hd", "gpt-4o-mini-tts")
                        and body.get("model") in svc.registry.keys()
                    ):
                        override_profile["provider"] = str(body.get("model"))
                        override_profile["model"] = svc.registry.get(
                            override_profile["provider"]
                        ).default_model()

                    try:
                        res = svc.synthesize(
                            text,
                            profile=override_profile,
                            response_format=response_format,
                            style=style,
                        )
                    except TTSServiceError as exc:
                        self.send_openai_error(
                            exc.status, exc.message, error_code=exc.code
                        )
                        return

                    extra = {
                        "Content-Disposition": f'inline; filename="speech.{res.format}"'
                    }
                    self._send(200, res.audio, res.mime, extra_headers=extra)

                    return

                if path == "/v1/audio/transcriptions":
                    # se o objeto for vazio da return
                    if not body:
                        self.send_openai_error(400, "Corpo JSON vazio.")
                        return

                    content_type = self.headers.get("Content-Type", "").lower()

                    if content_type.startswith("application/json"):
                        # Non-standard but explicitly supported by Open WebUI's OpenAI STT
                        # connector when Request Format is set to JSON Base64.
                        try:
                            input_audio = body.get("input_audio") or {}
                            encoded_audio = input_audio.get("data")
                            if not encoded_audio:
                                raise ValueError("Missing input_audio.data.")

                            audio_bytes = base64.b64decode(encoded_audio, validate=True)
                            audio_format = str(input_audio.get("format") or "bin")
                            file_part = {
                                "filename": f"audio.{audio_format}",
                                "content_type": "application/octet-stream",
                                "data": audio_bytes,
                            }
                            fields = {
                                key: str(value)
                                for key, value in body.items()
                                if key != "input_audio" and value is not None
                            }
                        except (
                            ValueError,
                            TypeError,
                            UnicodeDecodeError,
                            json.JSONDecodeError,
                            binascii.Error,
                        ) as exc:
                            self.send_openai_error(
                                400, f"Invalid JSON audio request: {exc}"
                            )
                            return
                    else:
                        try:
                            fields, files = self._parse_multipart(body)
                        except ValueError as exc:
                            self.send_openai_error(400, str(exc))
                            return
                        except Exception:
                            logging.exception(
                                "[POST /v1/audio/transcriptions] Multipart inválido."
                            )
                            self.send_openai_error(
                                400, "Invalid multipart/form-data request body."
                            )
                            return

                        file_part = files.get("file")
                        if not file_part:
                            self.send_openai_error(
                                400,
                                "Missing required multipart field: file.",
                                param="file",
                            )
                            return

                    audio_bytes = file_part["data"]
                    if not audio_bytes:
                        self.send_openai_error(
                            400, "Uploaded audio file is empty.", param="file"
                        )
                        return

                    # The OpenAI API requires a model field. We accept it for wire
                    # compatibility but map every alias to the locally configured STT_MODEL.
                    requested_model = (fields.get("model") or "whisper-1").strip()
                    language = fields.get("language")
                    prompt = (fields.get("prompt") or "").strip() or None
                    response_format = (
                        (fields.get("response_format") or "json").strip().lower()
                    )

                    temperature = None
                    if "temperature" in fields and fields["temperature"].strip():
                        try:
                            temperature = float(fields["temperature"])
                        except ValueError:
                            self.send_openai_error(
                                400,
                                "temperature must be a number.",
                                param="temperature",
                            )
                            return

                    if response_format not in {
                        "json",
                        "text",
                        "verbose_json",
                        "srt",
                        "vtt",
                    }:
                        self.send_openai_error(
                            400,
                            "Supported response_format values: json, text, verbose_json, srt, vtt.",
                            param="response_format",
                        )
                        return

                    logging.info(
                        "[OPENAI STT] arquivo=%s tipo=%s modelo_solicitado=%s idioma=%s bytes=%d",
                        file_part.get("filename"),
                        file_part.get("content_type"),
                        requested_model,
                        language or "auto",
                        len(audio_bytes),
                    )

                    requires_timing = response_format in {"verbose_json", "srt", "vtt"}
                    local_model = None
                    if requested_model.startswith("local/"):
                        local_model = requested_model.split("/", 1)[1]
                        if local_model not in {
                            "tiny",
                            "base",
                            "small",
                            "medium",
                            "large-v2",
                            "large-v3",
                            "large-v3-turbo",
                        }:
                            self.send_openai_error(
                                400, "Modelo local não suportado.", param="model"
                            )
                            return
                    import hashlib
                    from src.transcription_jobs import create, update

                    progress_id = self.headers.get("X-PIA-Transcription-ID", "")
                    if progress_id:
                        owner = hashlib.sha256(
                            (
                                self.headers.get("Authorization", "")
                                + "|"
                                + self.headers.get("X-PIA-App-Token", "")
                            ).encode()
                        ).hexdigest()
                        try:
                            create(progress_id, owner)
                        except ValueError as exc:
                            self.send_openai_error(400, str(exc))
                            return
                    options = {}
                    if local_model:
                        options["local_model"] = local_model
                    if progress_id:
                        options["progress"] = lambda event: update(progress_id, **event)
                    options["request_timeout"] = int(
                        setting("STT_FILE_TIMEOUT_SECONDS") or "86400"
                    )
                    result = STT_MANAGER.transcribe_request(
                        audio_bytes,
                        language=language,
                        prompt=prompt,
                        temperature=temperature,
                        require_timestamps=requires_timing,
                        **options,
                    )
                    if result.get("ok") and requires_timing:
                        try:
                            result = timed_result(result)
                        except ValueError as exc:
                            result = {"ok": False, "error": str(exc)}

                    if not result.get("ok"):
                        update(progress_id, state="error", error=result.get("error"))
                        logging.error("[OPENAI STT] Falha: %s", result.get("error"))
                        self.send_openai_error(
                            500,
                            result.get("error") or "Transcription failed.",
                            error_type="server_error",
                        )
                        return

                    text = result.get("text") or ""
                    update(
                        progress_id,
                        state="completed",
                        percent=100,
                        provider=result.get("provider"),
                    )

                    if response_format in {"srt", "vtt"}:
                        self._send(
                            200,
                            render_subtitles(
                                result["segments"], response_format
                            ).encode("utf-8"),
                            "text/vtt; charset=utf-8"
                            if response_format == "vtt"
                            else "application/x-subrip; charset=utf-8",
                        )
                        return

                    if response_format == "text":
                        self._send(
                            200, text.encode("utf-8"), "text/plain; charset=utf-8"
                        )
                        return

                    if response_format == "verbose_json":
                        self.send_json(
                            200,
                            {
                                "task": "transcribe",
                                "language": result.get("language")
                                or language
                                or "auto",
                                "duration": result["duration"],
                                "text": text,
                                "segments": result["segments"],
                                **(
                                    {
                                        "timestamp_adjustments": result[
                                            "timestamp_adjustments"
                                        ]
                                    }
                                    if result.get("timestamp_adjustments")
                                    else {}
                                ),
                            },
                        )
                        return

                    # Standard OpenAI-compatible response used by Open WebUI.
                    self.send_json(200, {"text": text})
                    return

                if path == "/v1/audio/translations":
                    self.send_openai_error(
                        501,
                        "This local server does not support audio translation.",
                        error_type="not_implemented",
                    )
                    return

                # curl https://api.openai.com/v1/audio/voice_consents \
                # -X POST \
                # -H "Authorization: Bearer $OPENAI_API_KEY" \
                # -F "name=John Doe" \
                # -F "language=en-US" \
                # -F "recording=@$HOME/consent_recording.wav;type=audio/x-wav"
                # {
                #     "id": "cons_1234",
                #     "created_at": 0,
                #     "language": "language",
                #     "name": "name",
                #     "object": "audio.voice_consent"
                # }

                if path == "/v1/audio/voice_consents":
                    self.send_openai_error(
                        501,
                        "This local server does not support voice consent management.",
                        error_type="not_implemented",
                    )
                    return

                # ======================================================================
                # Image
                # ======================================================================

                if path == "/v1/images/generations":
                    try:
                        payload = self._read_json_body()
                    except (
                        UnicodeDecodeError,
                        json.JSONDecodeError,
                        ValueError,
                    ) as exc:
                        self.send_openai_error(400, f"JSON inválido: {exc}")
                        return
                    logging.info(
                        "[IMAGE] Requisição de geração de imagem recebida. payload=%s",
                        payload,
                    )
                    images = ICE_MANAGER.generate(payload)
                    self._send_image_response(
                        images,
                        response_format=payload.get("response_format", "b64_json"),
                    )
                    return

                if path == "/v1/images/edits":
                    logging.info(
                        "[IMAGE] Requisição de edição de imagem recebida. payload=%s",
                        self.headers,
                    )
                    fields, files = self._read_edit_or_variation()
                    image = self._first_file(files, "image", required=True)
                    mask = self._first_file(files, "mask", required=False)
                    images = ICE_MANAGER.edit(fields=fields, image=image, mask=mask)
                    self._send_image_response(
                        images,
                        response_format=fields.get("response_format", "b64_json"),
                    )
                    return

                if path == "/v1/images/variations":
                    logging.info("[IMAGE] Requisição de variação de imagem recebida.")
                    fields, files = self._read_edit_or_variation()
                    image = self._first_file(files, "image", required=True)
                    images = ICE_MANAGER.variation(fields=fields, image=image)
                    self._send_image_response(
                        images,
                        response_format=fields.get("response_format", "b64_json"),
                    )
                    return

                if path == "/v1/chat/completions":
                    self._chat_completion(body)
                    return

            # ======================================================================
            # Endpoints locais existentes
            # ======================================================================
            if path == "/tts/speak":
                text = body.get("text", "")
                raw_speed = body.get("speed")
                device = body.get("device", None)
                style = body.get("style", None)
                raw_voice = body.get("voice")
                speaker_id = str(body.get("speaker_id") or "pia").strip() or "pia"

                # Remove o bloco de metadados <t>...</t> quando estiver
                # no início do texto, com ou sem ** de Markdown.
                text = re.sub(
                    r"^\s*(?:\*\*\s*)?<t>.*?</t>\s*(?:\*\*)?\s*",
                    "",
                    text,
                    count=1,
                    flags=re.IGNORECASE | re.DOTALL,
                )

                if not isinstance(text, str) or not text.strip():
                    self.send_json(400, {"ok": False, "error": "Texto vazio."})
                    return

                text = clean_text(text)
                if not text.strip():
                    self.send_json(400, {"ok": False, "error": "Texto vazio."})
                    return

                from src.tts_service import TTSServiceError, get_tts_service

                try:
                    get_tts_service().speak(
                        text,
                        speaker_id=speaker_id,
                        conversation_epoch=body.get("conversation_epoch"),
                        speed=raw_speed,
                        voice=raw_voice if isinstance(raw_voice, str) else None,
                        style=style,
                        device=device,
                        bot_name=body.get("bot_name"),
                        avatar_url=body.get("avatar_url"),
                        avatar_colors=body.get("avatar_colors"),
                    )
                except TTSServiceError as exc:
                    self.send_json(
                        exc.status,
                        {"ok": False, "error": exc.message, "code": exc.code},
                    )
                    return

                logging.info(
                    "[SPEAK] Fala enfileirada via TTSService (speaker=%s).", speaker_id
                )
                self.send_json(200, {"ok": True, "status": "queued"})
                return

            # Rota personalizada para leitura de jogos de rpg escritos
            if path == "/tts/storytelling":
                # rota parecida com /tts/speak, mas textos entre " são lidas com voz diferente
                # (Qwen CustomVoice)
                # Por padrão le os textos como pm_santa e textos entre " com pm_alex
                # Se antes das " tiver identificado interlocutor como por exemplo:
                # 'Texto narrado pm_santa [NomeInterlocutor] "Fala interlocutor." outro exemplo de pm_santa'
                # Utiliza classe especial de registro e classificação de voz para interlocutores.
                # E envia cada trexo de texto para TTS_MANAGER com a voz correta do qwen.

                text = body.get("text", "")
                speed = float(body.get("speed", TTS_DEFAULT_SPEED))
                device = body.get("device", None)

                if not isinstance(text, str) or not text.strip():
                    self.send_json(
                        400,
                        {
                            "ok": False,
                            "error": "Texto vazio.",
                        },
                    )
                    return

                text = clean_text(text)
                kokoro_only = str(body.get("kokoro") or "").strip().lower() == "only"

                if not text.strip():
                    self.send_json(
                        400,
                        {
                            "ok": False,
                            "error": "Texto vazio após normalização.",
                        },
                    )
                    return

                segments = TTS_MANAGER.parse_storytelling_text(text)

                if not segments:
                    self.send_json(
                        400,
                        {
                            "ok": False,
                            "error": "Nenhum trecho válido encontrado.",
                        },
                    )
                    return

                text_cute_name = text[:30] + "..." if len(text) > 30 else text

                queued = []

                story_id = time.time_ns()

                for i, segment in enumerate(segments, start=1):
                    segment_text = segment["text"].strip()
                    voice = segment["voice"]
                    character = segment["character"]
                    segment_style = segment.get("style")

                    if kokoro_only:
                        segment_type = segment.get("type")
                        gender = str(segment.get("gender") or "unknown").lower()

                        if segment_type == "narration":
                            voice = "pm_santa"
                        elif gender == "female":
                            voice = "pf_dora"
                        else:
                            voice = "pm_alex"

                        # Kokoro não usa o estilo livre do Qwen.
                        segment_style = None

                    if not segment_text:
                        continue

                    logger_tts.info(segment_text)

                    job_name = (
                        f"Storytelling ({i} de {len(segments)}) "
                        f"{character or 'Narrador'} "
                        f"[{voice}] "
                        f"{text_cute_name}"
                    )

                    TTS_MANAGER.add_tts_job(
                        text=segment_text,
                        voice=voice,
                        speed=speed,
                        style=segment_style,
                        device=device,
                        job_name=job_name,
                        story_id=story_id,
                        story_index=i,
                        story_total=len(segments),
                    )

                    queued.append(
                        {
                            "index": i,
                            "character": character,
                            "voice": voice,
                            "style": segment_style,
                            "text": segment_text,
                        }
                    )

                logging.info(
                    "[STORYTELLING] %d trecho(s) enfileirado(s). kokoro_only=%s",
                    len(queued),
                    kokoro_only,
                )

                self.send_json(
                    200,
                    {
                        "ok": True,
                        "status": "queued",
                        "kokoro": "only" if kokoro_only else None,
                        "segments": queued,
                    },
                )
                return

            # Rota eventstream que recebe trechos do texto organiza em frases e envia para o tts reproduzir.
            # O tts le o texto com pm_santa mas os trechos entre " se antes do texto tiver um
            # identificador de interlocutor entre [], ele envia todo o contexto para a llm decidir
            # se o interlocutor é homem ou mulher, armazena o sexo dele no arquivo de selectedVoices.json.
            # interlocutores identificados como homem usam a voz pm_alex e mulher usa a voz pf_dora
            if path == "/tts/stream_text":
                chunk = body.get("text", "")
                flush = body.get(
                    "flush", False
                )  # Se True, força o processamento do resto do buffer

                if not chunk and not flush:
                    self.send_json(400, {"ok": False, "error": "Texto vazio."})
                    return

                with TTS_MANAGER.text_buffer_lock:
                    TTS_MANAGER.text_buffer += chunk

                    # Usa expressões regulares para separar por pontuações de final de frase
                    # Isso garante que só vamos mandar para o TTS quando a frase concluir
                    sentences = re.split(r"(?<=[.!?\n])\s+", TTS_MANAGER.text_buffer)

                    if flush:
                        # Processa tudo, esvazia o buffer
                        text_to_process = " ".join(sentences).strip()
                        TTS_MANAGER.text_buffer = ""
                        if text_to_process:
                            TTS_MANAGER.add_tts_job_storytelling(text_to_process)
                    else:
                        # Deixa o último item no buffer, pois pode ser uma frase incompleta
                        TTS_MANAGER.text_buffer = (
                            sentences.pop() if len(sentences) > 0 else ""
                        )

                        # Processa as frases completas
                        for sentence in sentences:
                            sentence = sentence.strip()
                            if sentence:
                                TTS_MANAGER.add_tts_job_storytelling(sentence)

                self.send_json(
                    200, {"ok": True, "status": "chunk_received_and_processed"}
                )
                return

            if path == "/tts/stop":
                TTS_MANAGER.stop_tts_queue()
                TTS_MANAGER.stop()
                logging.info("[STOP] Leitura e filas de TTS/Áudio interrompidas.")
                self.send_json(200, {"ok": True, "status": "stopped"})
                return

            if path == "/tts/generate":
                text = body.get("text", "")

                style = body.get("style", None)

                # region (collapsed) voice
                voice = body.get("voice")
                voice = TTS_MANAGER.resolve_voice(voice, style)
                # endregion

                if not isinstance(text, str) or not text.strip():
                    self.send_json(400, {"ok": False, "error": "Texto vazio."})
                    return

                text = clean_text(text)

                logger_tts.info(text)
                logging.info("[GENERATE] Gerando WAV via Worker Process...")
                wav_data = TTS_MANAGER.generate(
                    text,
                    voice,
                    speed=float(body.get("speed", TTS_DEFAULT_SPEED)),
                    style=style,
                    job_name="Personal /tts/generate",
                    output_format="wav",
                )

                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(wav_data)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
                self.send_header(
                    "Access-Control-Allow-Headers", "Content-Type, Authorization"
                )
                self.end_headers()
                self.wfile.write(wav_data)
                return

            if path.startswith("/ove/"):
                if path == "/ove/start":
                    TRIGGER_EVENT.set()
                    self.send_json(200, {"ok": True, "status": "triggered"})
                    return

                if path == "/ove/stop":
                    with LOCK:
                        from . import state as _state

                        _state.SESSION_ACTIVE = False

                    overlay = get_overlay()
                    if overlay:
                        overlay.set_thinking(False)
                        overlay.set_speaking(False)
                    self.send_json(200, {"ok": True, "status": "stopped"})
                    return

                if path in [
                    "/ove/thinking",
                    "/ove/processing",
                    "/ove/speaking",
                    "/ove/listening",
                    "/ove/pulse",
                ]:
                    self._handle_hud_action(path, 1)
                    return

                if path == "/ove/blink":
                    get_state_machine().trigger_blink()
                    self.send_json(200, {"ok": True, "state": path})
                    return

            self.send_json(404, {"ok": False, "error": "Endpoint inexistente."})

        except OpenAIImageRequestError as exc:
            self.send_openai_error(exc.status, str(exc), param=exc.param)
        except (ComfyUIError, TimeoutError) as exc:
            logging.exception("[IMAGE] Falha no ComfyUI.")
            self.send_openai_error(
                500,
                str(exc),
                error_type="server_error",
                error_code="image_generation_error",
            )
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            logging.info("[HTTP] Cliente desconectou durante a resposta.")
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            self.send_json(400, {"ok": False, "error": f"JSON inválido: {exc}"})
            return
        except Exception as exc:
            logging.exception("Erro durante requisição POST HTTP.")
            self.send_json(500, {"ok": False, "error": str(exc)})

    @telemetry.traced_http
    def do_DELETE(self):
        from src.pia.http import route as workspace_route

        if workspace_route(self):
            return
        try:
            path = self._path()

            if path == "/action/text-at-cursor":
                LOCAL_ACTIONS.delete_text_at_cursor()
                self.send_json(200, {"ok": True})
                return

            if path == "/action/local-record":
                self.send_json(200, LOCAL_ACTIONS.stop_local_record())
                return

            if path == "/action/play-audio":
                raw_body = self._read_raw_body()
                payload = {}
                if raw_body:
                    payload = json.loads(raw_body.decode("utf-8"))
                    if not isinstance(payload, dict):
                        raise ValueError("O corpo JSON deve ser um objeto.")

                action_id = payload.get("id")
                stopped = LOCAL_ACTIONS.stop_immediate_audio(action_id=action_id)
                self.send_json(
                    200,
                    {
                        "ok": True,
                        "stopped": stopped,
                        "id": action_id,
                    },
                )
                return

            if path == "/action/play-audio-queue":
                raw_body = self._read_raw_body()
                payload = {}
                if raw_body:
                    payload = json.loads(raw_body.decode("utf-8"))
                    if not isinstance(payload, dict):
                        raise ValueError("O corpo JSON deve ser um objeto.")

                result = LOCAL_ACTIONS.stop_audio_queue(
                    next_only=bool(payload.get("next", False))
                )
                self.send_json(200, {"ok": True, **result})
                return

            if path in [
                "/ove/thinking",
                "/ove/processing",
                "/ove/speaking",
                "/ove/listening",
                "/ove/pulse",
            ]:
                self._handle_hud_action(path, -1)
                return

            self.send_json(404, {"ok": False, "error": "Endpoint não encontrado."})
        except Exception as exc:
            logging.exception("Erro em DELETE")
            self.send_json(500, {"ok": False, "error": str(exc)})

    def log_message(self, fmt, *args) -> None:
        logging.info("%s - %s", self.address_string(), fmt % args)


# ==============================================================================
# INICIALIZAÇÃO DO SERVIDOR
# ==============================================================================
def run_http_server():
    logging.info("Servidor HTTP rodando em http://%s:%s", HOST, PORT)

    server = STTThreadingHTTPServer((HOST, PORT), HTTPServer)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logging.info("Encerrando servidor...")
    finally:
        try:
            TTS_MANAGER.shutdown()
        except Exception:
            logging.exception("Erro durante shutdown da aplicação. TTS")
        try:
            STT_MANAGER.shutdown()
        except Exception:
            logging.exception("Erro durante shutdown da aplicação. STT")

        try:
            server.shutdown()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass
        os._exit(0)
