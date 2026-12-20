"""Loopback-only HTTP server and lifecycle manager for the Personal Finance ETL UI."""

from __future__ import annotations

import argparse
import json
import logging
import os
import queue
import select
import signal
import socket
import sys
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from src.ui.files import (
    FileOverwriteConflictError,
    IntakeValidationError,
    archive_raw_files,
    diff_latest_ledgers,
    get_data_inventory,
    get_latest_ledger,
    get_run_history,
    recopy_latest_to_clipboard,
    save_intake_upload,
    update_latest_ledger,
)
from src.ui.rules import (
    delete_cache_entry,
    get_rule,
    list_cache_entries,
    list_rules,
    save_rule,
    sync_cache_entries_from_register,
    update_cache_entry,
)
from src.ui.runner import JobBusyError, JobRunner
from src.ui.security import (
    ALLOWED_STATIC_ASSETS,
    SECURITY_HEADERS,
    SafePathPolicy,
    SecurityViolationError,
    SessionManager,
    is_loopback_client,
    is_valid_host_header,
    validate_mutating_headers,
)

logger = logging.getLogger(__name__)


def ensure_ui_logger() -> logging.Logger:
    """Ensure root logger writes to pipeline.log and sys.stdout without duplicating handlers."""
    root_logger = logging.getLogger()
    if not root_logger.handlers:
        root_logger.setLevel(logging.INFO)
        log_format = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")

        file_handler = logging.FileHandler("pipeline.log")
        file_handler.setFormatter(log_format)

        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setFormatter(log_format)

        root_logger.addHandler(file_handler)
        root_logger.addHandler(console_handler)
    return logging.getLogger(__name__)


class FinanceETLRequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler enforcing loopback, Host, cookie, CSRF, and CSP security."""

    server: "FinanceETLHTTPServer"

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        logger.debug("%s - %s", self.address_string(), format % args)

    def _apply_security_headers(self) -> None:
        for header_name, header_value in SECURITY_HEADERS.items():
            self.send_header(header_name, header_value)

    def _send_bytes(
        self,
        status_code: int,
        content_type: str,
        body: bytes,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status_code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self._apply_security_headers()
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_json(
        self,
        status_code: int,
        payload: dict,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload).encode("utf-8")
        self._send_bytes(
            status_code=status_code,
            content_type="application/json; charset=utf-8",
            body=body,
            extra_headers=extra_headers,
        )

    def _check_connection_guards(self) -> bool:
        client_ip = self.client_address[0] if self.client_address else ""
        host_header = self.headers.get("Host")
        if not is_loopback_client(client_ip) or not is_valid_host_header(
            host_header, self.server.server_port
        ):
            self._send_json(403, {"error": "Forbidden: invalid client or Host header."})
            return False
        return True

    def _require_session_cookie(self) -> bool:
        if not self.server.session.verify_session_cookie(self.headers.get("Cookie")):
            self._send_json(401, {"error": "Authentication required."})
            return False
        return True

    def _read_request_body(self) -> bytes:
        raw_cl = self.headers.get("Content-Length")
        if not raw_cl:
            return b""
        length = int(raw_cl.strip())
        if length <= 0:
            return b""
        return self.rfile.read(length)

    def do_GET(self) -> None:  # noqa: N802
        if not self._check_connection_guards():
            return

        parsed = urlsplit(self.path)
        path = parsed.path

        if path == "/healthz":
            self._send_json(200, {"ok": True, "pid": os.getpid()})
            return

        if path == "/launch":
            query = parse_qs(parsed.query, keep_blank_values=True)
            token = query.get("token", [None])[0]
            if not self.server.session.verify_bootstrap(token):
                self._send_json(403, {"error": "Invalid or missing bootstrap token."})
                return
            self.server.touch_activity()
            self.send_response(302)
            self.send_header("Location", "/")
            self.send_header("Set-Cookie", self.server.session.build_set_cookie_header())
            self.send_header("Content-Length", "0")
            self._apply_security_headers()
            self.end_headers()
            return

        if not self._require_session_cookie():
            return

        if path == "/":
            self.server.touch_activity()
            index_path = self.server.static_dir / "index.html"
            if not index_path.is_file():
                self._send_json(404, {"error": "UI index not found."})
                return
            html = index_path.read_text(encoding="utf-8").replace(
                "{{CSRF_TOKEN}}", self.server.session.csrf_token
            )
            self._send_bytes(200, "text/html; charset=utf-8", html.encode("utf-8"))
            return

        if path.startswith("/static/"):
            asset_name = path[len("/static/") :]
            content_type = ALLOWED_STATIC_ASSETS.get(asset_name)
            if content_type is None:
                self._send_json(404, {"error": "Static asset not found."})
                return
            asset_path = self.server.static_dir / asset_name
            if not asset_path.is_file():
                self._send_json(404, {"error": "Static asset not found."})
                return
            self.server.touch_activity()
            self._send_bytes(200, content_type, asset_path.read_bytes())
            return

        if path == "/api/session":
            self.server.touch_activity()
            self._send_json(
                200,
                {
                    "authenticated": True,
                    "csrf_token": self.server.session.csrf_token,
                    "idle_timeout_seconds": self.server.idle_timeout_seconds,
                },
            )
            return

        if path == "/api/files/inventory":
            self.server.touch_activity()
            self._send_json(200, get_data_inventory(self.server.path_policy))
            return

        if path == "/api/rules":
            self.server.touch_activity()
            self._send_json(200, list_rules(self.server.path_policy))
            return

        if path == "/api/cache":
            query = parse_qs(parsed.query, keep_blank_values=True)
            search_q = query.get("q", [""])[0]
            only_locked = query.get("locked", ["0"])[0].lower() in ("1", "true", "yes")
            self.server.touch_activity()
            self._send_json(200, list_cache_entries(self.server.path_policy, query=search_q, only_locked=only_locked))
            return

        if path == "/api/output/latest":
            self.server.touch_activity()
            try:
                data = get_latest_ledger(self.server.path_policy)
            except (IntakeValidationError, SecurityViolationError) as exc:
                self._send_json(422, {"error": str(exc)})
                return
            self._send_json(200, data)
            return

        if path == "/api/runs/history":
            query = parse_qs(parsed.query, keep_blank_values=True)
            raw_limit = query.get("limit", ["20"])[0]
            try:
                limit = int(raw_limit)
            except ValueError:
                limit = 20
            self.server.touch_activity()
            self._send_json(200, get_run_history(self.server.path_policy, limit=limit))
            return

        if path == "/api/runs/diff":
            self.server.touch_activity()
            self._send_json(200, diff_latest_ledgers(self.server.path_policy))
            return

        if path == "/api/cache/entry":
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"error": "Request body must be valid JSON."})
                return
            if not isinstance(payload, dict):
                self._send_json(400, {"error": "JSON body must be an object."})
                return
            try:
                result = update_cache_entry(
                    self.server.path_policy,
                    key=payload.get("key", ""),
                    category=payload.get("category", ""),
                    suggested_filter=payload.get("suggested_filter", "No"),
                    filter_reason=payload.get("filter_reason", ""),
                    locked=bool(payload.get("locked", True)),
                )
            except (ValueError, SecurityViolationError) as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self.server.touch_activity()
            self._send_json(200, result)
            return

        if path == "/api/output/latest":
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"error": "Request body must be valid JSON."})
                return
            if not isinstance(payload, dict) or "updates" not in payload:
                self._send_json(400, {"error": "JSON body must contain an 'updates' list."})
                return
            try:
                result = update_latest_ledger(
                    self.server.path_policy,
                    updates=payload["updates"],
                    pin_to_cache=bool(payload.get("pin_to_cache", False)),
                )
            except FileNotFoundError as exc:
                self._send_json(404, {"error": str(exc)})
                return
            except (ValueError, IntakeValidationError, SecurityViolationError) as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self.server.touch_activity()
            self._send_json(200, result)
            return

        if path.startswith("/api/rules/"):
            rule_id = unquote(path[len("/api/rules/") :])
            try:
                rule_data = get_rule(self.server.path_policy, rule_id)
            except (KeyError, SecurityViolationError):
                self._send_json(404, {"error": f"Unknown rule file: {rule_id}"})
                return
            self.server.touch_activity()
            self._send_json(200, rule_data)
            return

        if path == "/api/jobs/status":
            self.server.touch_activity()
            self._send_json(200, self.server.job_runner.get_status())
            return

        if path == "/api/jobs/stream":
            self._handle_sse_stream()
            return

        self._send_json(404, {"error": "Not found."})

    def _client_disconnected(self) -> bool:
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            if readable:
                peek = self.connection.recv(1, socket.MSG_PEEK)
                return peek == b""
        except (OSError, ValueError):
            return True
        return False

    def _write_sse_chunk(self, payload: bytes) -> bool:
        try:
            self.wfile.write(payload)
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            return False

    def _handle_sse_stream(self) -> None:
        self.server.touch_activity()
        self.server.increment_sse_clients()
        history, sub_q = self.server.job_runner.subscribe()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self._apply_security_headers()
            self.end_headers()

            if history:
                for event_type, data in history:
                    chunk = f"event: {event_type}\ndata: {json.dumps(data)}\n\n".encode("utf-8")
                    if not self._write_sse_chunk(chunk):
                        return
            else:
                initial_status = self.server.job_runner.get_status()
                chunk = f"event: status\ndata: {json.dumps(initial_status)}\n\n".encode("utf-8")
                if not self._write_sse_chunk(chunk):
                    return

            last_ping = time.monotonic()
            while not self.server._stop_reaper.is_set():
                if self._client_disconnected():
                    return
                try:
                    event_type, data = sub_q.get(timeout=0.2)
                    chunk = f"event: {event_type}\ndata: {json.dumps(data)}\n\n".encode("utf-8")
                    if not self._write_sse_chunk(chunk):
                        return
                    last_ping = time.monotonic()
                except queue.Empty:
                    now = time.monotonic()
                    if now - last_ping >= 15.0:
                        if not self._write_sse_chunk(b": ping\n\n"):
                            return
                        last_ping = now
        finally:
            self.server.job_runner.unsubscribe(sub_q)
            self.server.decrement_sse_clients()

    def do_POST(self) -> None:  # noqa: N802
        if not self._check_connection_guards():
            return

        ok, status_code, message = validate_mutating_headers(
            self.headers, self.server.server_port, self.server.session
        )
        if not ok:
            self._send_json(status_code, {"error": message})
            return

        body = self._read_request_body()
        path = urlsplit(self.path).path

        if path == "/api/heartbeat":
            self.server.touch_activity()
            self._send_json(200, {"ok": True})
            return

        if path == "/api/shutdown":
            if self.server.is_job_running():
                self._send_json(409, {"error": "Cannot shut down while a job is running."})
                return
            self._send_json(200, {"ok": True, "shutting_down": True})
            self.server.request_shutdown()
            return

        if path == "/api/files/upload":
            raw_filename = self.headers.get("X-Upload-Filename")
            if not raw_filename:
                self._send_json(400, {"error": "Missing X-Upload-Filename header."})
                return
            filename = unquote(raw_filename)
            allow_overwrite = (self.headers.get("X-Allow-Overwrite") or "").strip().lower() == "true"
            try:
                result = save_intake_upload(
                    self.server.path_policy,
                    filename=filename,
                    content=body,
                    allow_overwrite=allow_overwrite,
                )
            except FileOverwriteConflictError as exc:
                self._send_json(409, exc.conflict_info)
                return
            except (IntakeValidationError, SecurityViolationError) as exc:
                self._send_json(422, {"error": str(exc)})
                return
            self.server.touch_activity()
            self._send_json(200, result)
            return

        if path == "/api/files/raw/archive":
            try:
                payload = json.loads(body.decode("utf-8")) if body else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"error": "Request body must be valid JSON."})
                return
            filenames = payload.get("filenames") if isinstance(payload, dict) else None
            try:
                result = archive_raw_files(self.server.path_policy, filenames)
            except (IntakeValidationError, SecurityViolationError) as exc:
                self._send_json(422, {"error": str(exc)})
                return
            self.server.touch_activity()
            self._send_json(200, result)
            return

        if path == "/api/cache/evict":
            try:
                payload = json.loads(body.decode("utf-8")) if body else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"error": "Request body must be valid JSON."})
                return
            key = payload.get("key") if isinstance(payload, dict) else None
            try:
                result = delete_cache_entry(self.server.path_policy, key)
            except KeyError as exc:
                self._send_json(404, {"error": str(exc)})
                return
            except (ValueError, SecurityViolationError) as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self.server.touch_activity()
            self._send_json(200, result)
            return

        if path == "/api/cache/sync-register":
            try:
                result = sync_cache_entries_from_register(self.server.path_policy)
            except Exception as exc:
                logger.exception("Register cache sync failed")
                self._send_json(500, {"error": f"Failed to sync cache from register: {exc}"})
                return
            self.server.touch_activity()
            self._send_json(200, result)
            return

        if path == "/api/actions/clipboard":
            exclude_filtered = False
            if body:
                try:
                    payload = json.loads(body.decode("utf-8"))
                    if isinstance(payload, dict):
                        exclude_filtered = bool(payload.get("exclude_filtered", False))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._send_json(400, {"error": "Request body must be valid JSON."})
                    return
            try:
                result = recopy_latest_to_clipboard(self.server.path_policy, exclude_filtered=exclude_filtered)
            except FileNotFoundError as exc:
                self._send_json(404, {"error": str(exc)})
                return
            except (IntakeValidationError, SecurityViolationError) as exc:
                self._send_json(422, {"error": str(exc)})
                return
            except Exception as exc:
                logger.exception("Clipboard copy failed")
                self._send_json(500, {"error": f"Failed to copy to clipboard: {exc}"})
                return
            self.server.touch_activity()
            self._send_json(200, result)
            return

        if path == "/api/jobs/pipeline":
            try:
                payload = json.loads(body.decode("utf-8")) if body else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"error": "Request body must be valid JSON."})
                return
            try:
                result = self.server.job_runner.start_pipeline(payload)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except JobBusyError as exc:
                self._send_json(409, {"error": str(exc)})
                return
            self.server.touch_activity()
            self._send_json(202, result)
            return

        if path == "/api/jobs/tests":
            try:
                result = self.server.job_runner.start_tests()
            except JobBusyError as exc:
                self._send_json(409, {"error": str(exc)})
                return
            self.server.touch_activity()
            self._send_json(202, result)
            return

        self._send_json(404, {"error": "Not found."})

    def do_PUT(self) -> None:  # noqa: N802
        if not self._check_connection_guards():
            return

        ok, status_code, message = validate_mutating_headers(
            self.headers, self.server.server_port, self.server.session
        )
        if not ok:
            self._send_json(status_code, {"error": message})
            return

        body = self._read_request_body()
        path = urlsplit(self.path).path

        if path == "/api/cache/entry":
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"error": "Request body must be valid JSON."})
                return
            if not isinstance(payload, dict):
                self._send_json(400, {"error": "JSON body must be an object."})
                return
            try:
                result = update_cache_entry(
                    self.server.path_policy,
                    key=payload.get("key", ""),
                    category=payload.get("category", ""),
                    suggested_filter=payload.get("suggested_filter", "No"),
                    filter_reason=payload.get("filter_reason", ""),
                    locked=bool(payload.get("locked", True)),
                )
            except (ValueError, SecurityViolationError) as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self.server.touch_activity()
            self._send_json(200, result)
            return

        if path == "/api/output/latest":
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"error": "Request body must be valid JSON."})
                return
            if not isinstance(payload, dict) or "updates" not in payload:
                self._send_json(400, {"error": "JSON body must contain an 'updates' list."})
                return
            try:
                result = update_latest_ledger(
                    self.server.path_policy,
                    updates=payload["updates"],
                    pin_to_cache=bool(payload.get("pin_to_cache", False)),
                )
            except FileNotFoundError as exc:
                self._send_json(404, {"error": str(exc)})
                return
            except (ValueError, IntakeValidationError, SecurityViolationError) as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self.server.touch_activity()
            self._send_json(200, result)
            return

        if path.startswith("/api/rules/"):
            rule_id = unquote(path[len("/api/rules/") :])
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"error": "Request body must be valid JSON."})
                return
            if not isinstance(payload, dict) or "content" not in payload:
                self._send_json(400, {"error": "JSON body must contain a 'content' field."})
                return
            try:
                result = save_rule(self.server.path_policy, rule_id, payload["content"])
            except (KeyError, SecurityViolationError):
                self._send_json(404, {"error": f"Unknown rule file: {rule_id}"})
                return
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self.server.touch_activity()
            self._send_json(200, result)
            return

        self._send_json(404, {"error": "Not found."})

    def _method_not_allowed(self) -> None:
        if not self._check_connection_guards():
            return
        self._send_json(405, {"error": "Method not allowed."})

    def do_DELETE(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_PATCH(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_HEAD(self) -> None:  # noqa: N802
        self._method_not_allowed()


class FinanceETLHTTPServer(ThreadingHTTPServer):
    """Multi-threaded loopback HTTP server with runtime metadata and idle auto-shutdown."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_class: type[BaseHTTPRequestHandler],
        repo_root: Path,
        idle_timeout_seconds: float = 900.0,
    ) -> None:
        host, _ = server_address
        if host != "127.0.0.1":
            raise ValueError("Server must bind strictly to 127.0.0.1")

        self.repo_root: Path = Path(repo_root).resolve()
        self.path_policy = SafePathPolicy(self.repo_root)
        self.session = SessionManager()
        self.idle_timeout_seconds: float = float(idle_timeout_seconds)
        self.static_dir: Path = Path(__file__).resolve().parent / "static"

        self._state_lock = threading.Lock()
        self.last_activity_monotonic: float = time.monotonic()
        self._active_sse_clients: int = 0
        self.job_runner = JobRunner(self.repo_root)
        self.job_running_check: Callable[[], bool] = lambda: self.job_runner.is_running

        self._stop_reaper = threading.Event()
        self._shutdown_lock = threading.Lock()
        self._shutdown_requested = False

        self.runtime_dir: Path = self.repo_root / ".runtime"
        self.runtime_file: Path = self.runtime_dir / "ui_server.json"

        super().__init__(server_address, handler_class)

        self._write_runtime_state()
        self._reaper_thread: threading.Thread | None = None
        if self.idle_timeout_seconds > 0:
            self._reaper_thread = threading.Thread(
                target=self._idle_reaper_loop,
                name="ui-idle-reaper",
                daemon=True,
            )
            self._reaper_thread.start()

    @property
    def active_sse_clients(self) -> int:
        with self._state_lock:
            return self._active_sse_clients

    @active_sse_clients.setter
    def active_sse_clients(self, value: int) -> None:
        with self._state_lock:
            self._active_sse_clients = max(0, int(value))

    def increment_sse_clients(self) -> int:
        with self._state_lock:
            self._active_sse_clients += 1
            return self._active_sse_clients

    def decrement_sse_clients(self) -> int:
        with self._state_lock:
            self._active_sse_clients = max(0, self._active_sse_clients - 1)
            return self._active_sse_clients

    def touch_activity(self) -> None:
        with self._state_lock:
            self.last_activity_monotonic = time.monotonic()

    def is_job_running(self) -> bool:
        try:
            return bool(self.job_running_check())
        except Exception:
            logger.exception("Error while checking job_running_check")
            return False

    def request_shutdown(self) -> None:
        with self._shutdown_lock:
            if self._shutdown_requested:
                return
            self._shutdown_requested = True
        threading.Thread(target=self.shutdown, name="ui-shutdown", daemon=True).start()

    def _write_runtime_state(self) -> None:
        os.makedirs(self.runtime_dir, mode=0o700, exist_ok=True)
        os.chmod(self.runtime_dir, 0o700)
        payload = {
            "pid": os.getpid(),
            "host": "127.0.0.1",
            "port": self.server_port,
            "bootstrap_token": self.session.bootstrap_token,
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        raw = json.dumps(payload, indent=2).encode("utf-8")
        fd = os.open(self.runtime_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, raw)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(self.runtime_file, 0o600)

    def _cleanup_runtime_state(self) -> None:
        if not self.runtime_file.exists():
            return
        try:
            data = json.loads(self.runtime_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if data.get("pid") == os.getpid():
            try:
                self.runtime_file.unlink()
            except OSError:
                pass

    def _idle_reaper_loop(self) -> None:
        poll_interval = min(1.0, max(0.05, self.idle_timeout_seconds / 4.0))
        while not self._stop_reaper.wait(poll_interval):
            with self._state_lock:
                sse_count = self._active_sse_clients
                idle_elapsed = time.monotonic() - self.last_activity_monotonic
            if sse_count == 0 and not self.is_job_running() and idle_elapsed >= self.idle_timeout_seconds:
                logger.info(
                    "UI server idle for %.2fs with no active clients or jobs; shutting down.",
                    idle_elapsed,
                )
                self.request_shutdown()
                return

    def server_close(self) -> None:
        self._stop_reaper.set()
        self._cleanup_runtime_state()
        super().server_close()


def create_ui_server(
    repo_root: Path,
    host: str = "127.0.0.1",
    port: int = 0,
    idle_timeout_seconds: float = 900.0,
) -> FinanceETLHTTPServer:
    """Create a loopback-only FinanceETLHTTPServer instance."""
    if host != "127.0.0.1":
        raise ValueError("Server must bind strictly to 127.0.0.1")
    return FinanceETLHTTPServer(
        server_address=(host, port),
        handler_class=FinanceETLRequestHandler,
        repo_root=Path(repo_root),
        idle_timeout_seconds=idle_timeout_seconds,
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for launching the loopback UI server."""
    ensure_ui_logger()
    parser = argparse.ArgumentParser(description="Personal Finance ETL local visual interface server")
    parser.add_argument(
        "--repo-root",
        type=str,
        default=None,
        help="Repository or workspace root directory (defaults to project root)",
    )
    parser.add_argument("--port", type=int, default=0, help="Loopback port to bind (0 for ephemeral)")
    parser.add_argument(
        "--idle-timeout",
        type=float,
        default=900.0,
        help="Idle timeout in seconds before automatic shutdown (default: 900)",
    )
    args = parser.parse_args(argv)

    repo_root = Path(args.repo_root).resolve() if args.repo_root else Path(__file__).resolve().parents[2]
    server = create_ui_server(
        repo_root=repo_root,
        host="127.0.0.1",
        port=args.port,
        idle_timeout_seconds=args.idle_timeout,
    )

    def _handle_signal(signum: int, _frame) -> None:
        logger.info("Received signal %s; shutting down UI server.", signum)
        server.request_shutdown()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    logger.info(
        "Finance ETL UI server listening on http://127.0.0.1:%d (idle_timeout=%.1fs)",
        server.server_port,
        server.idle_timeout_seconds,
    )
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()
        logger.info("Finance ETL UI server stopped cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
