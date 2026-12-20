"""Single-flight subprocess job runner, strict CLI validator, and SSE event broker."""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

ALLOWED_PIPELINE_KEYS: frozenset[str] = frozenset(
    {
        "dry_run",
        "no_cache",
        "keep_last",
        "date_from",
        "date_to",
        "since_last_register",
        "lookback_days",
        "no_clipboard",
        "archive_raw",
        "abort_on_validation_failure",
        "sync_cache_from_register",
    }
)

_BOOL_KEYS: tuple[str, ...] = (
    "dry_run",
    "no_cache",
    "since_last_register",
    "no_clipboard",
    "archive_raw",
    "abort_on_validation_failure",
    "sync_cache_from_register",
)

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

STAGE_ORDER: tuple[str, ...] = ("extract", "amazon", "categorize", "validate", "export")
MAX_HISTORY_EVENTS = 5000


class JobBusyError(RuntimeError):
    """Raised when attempting to launch a job while another job is already running (HTTP 409)."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_iso_date(label: str, raw_value) -> str | None:
    if raw_value is None or raw_value == "":
        return None
    if not isinstance(raw_value, str):
        raise ValueError(f"{label} must be a YYYY-MM-DD string.")
    if not _DATE_RE.match(raw_value):
        raise ValueError(f"{label} must strictly match YYYY-MM-DD.")
    try:
        datetime.strptime(raw_value, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"{label} is not a valid calendar date: {raw_value!r}") from exc
    return raw_value


def validate_pipeline_options(payload: dict) -> tuple[list[str], str]:
    """Strictly validate pipeline options and build closed-enum CLI args + ./run.sh preview."""
    if not isinstance(payload, dict):
        raise ValueError("Pipeline options payload must be a JSON object.")

    unknown_keys = set(payload.keys()) - ALLOWED_PIPELINE_KEYS
    if unknown_keys:
        raise ValueError(f"Unknown pipeline option(s): {sorted(unknown_keys)}")

    for key in _BOOL_KEYS:
        if key in payload and not isinstance(payload[key], bool):
            raise ValueError(f"Option {key!r} must be a boolean.")

    keep_last = payload.get("keep_last", 3)
    if isinstance(keep_last, bool) or not isinstance(keep_last, int) or not (1 <= keep_last <= 100):
        raise ValueError("Option 'keep_last' must be an integer between 1 and 100.")

    lookback_days = payload.get("lookback_days", 0)
    if isinstance(lookback_days, bool) or not isinstance(lookback_days, int) or not (0 <= lookback_days <= 365):
        raise ValueError("Option 'lookback_days' must be an integer between 0 and 365.")

    date_from = _validate_iso_date("date_from", payload.get("date_from"))
    date_to = _validate_iso_date("date_to", payload.get("date_to"))
    if date_from and date_to and date_from > date_to:
        raise ValueError("date_from must be less than or equal to date_to.")

    cli_args: list[str] = []
    if payload.get("dry_run", False):
        cli_args.append("--dry-run")
    if payload.get("since_last_register", False):
        cli_args.append("--since-last-register")
    if lookback_days > 0:
        cli_args.extend(["--lookback-days", str(lookback_days)])
    if date_from:
        cli_args.extend(["--date-from", date_from])
    if date_to:
        cli_args.extend(["--date-to", date_to])
    if payload.get("no_cache", False):
        cli_args.append("--no-cache")
    if payload.get("no_clipboard", False):
        cli_args.append("--no-clipboard")
    if payload.get("archive_raw", False):
        cli_args.append("--archive-raw")
    if payload.get("abort_on_validation_failure", False):
        cli_args.append("--abort-on-validation-failure")
    if payload.get("sync_cache_from_register", False):
        cli_args.append("--sync-cache-from-register")
    if keep_last != 3:
        cli_args.extend(["--keep-last", str(keep_last)])

    preview = "./run.sh" + (" " + " ".join(cli_args) if cli_args else "")
    return cli_args, preview


def _initial_stages() -> dict[str, dict]:
    return {stage: {"status": "pending", "detail": ""} for stage in STAGE_ORDER}


class JobRunner:
    """Manages single-flight execution of src/main.py or pytest with SSE event fan-out."""

    def __init__(self, repo_root: Path, python_executable: str = sys.executable) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.python_executable = python_executable
        self._lock = threading.Lock()
        self._running: bool = False
        self._job_id: str | None = None
        self._job_type: str | None = None
        self._started_at: str | None = None
        self._finished_at: str | None = None
        self._exit_code: int | None = None
        self._cli_preview: str = ""
        self._stages: dict[str, dict] = _initial_stages()
        self._history: list[tuple[str, dict]] = []
        self._subscribers: set[queue.Queue] = set()

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    def _snapshot_locked(self) -> dict:
        return {
            "job_id": self._job_id,
            "job_type": self._job_type,
            "running": self._running,
            "started_at": self._started_at,
            "finished_at": self._finished_at,
            "exit_code": self._exit_code,
            "cli_preview": self._cli_preview,
            "stages": {k: dict(v) for k, v in self._stages.items()},
        }

    def get_status(self) -> dict:
        with self._lock:
            return self._snapshot_locked()

    def subscribe(self) -> tuple[list[tuple[str, dict]], queue.Queue]:
        sub_q: queue.Queue = queue.Queue(maxsize=MAX_HISTORY_EVENTS)
        with self._lock:
            history = list(self._history)
            self._subscribers.add(sub_q)
        return history, sub_q

    def unsubscribe(self, sub_q: queue.Queue) -> None:
        with self._lock:
            self._subscribers.discard(sub_q)

    def _publish(self, event_type: str, data: dict) -> None:
        with self._lock:
            if event_type == "stage":
                stage_name = data.get("stage")
                if stage_name in self._stages:
                    stage_state = {
                        "status": data.get("status", "pending"),
                        "detail": data.get("detail", ""),
                    }
                    for extra_key in ("batch_current", "batch_total", "batch_size", "rows", "uncached_count"):
                        if extra_key in data:
                            stage_state[extra_key] = data[extra_key]
                    self._stages[stage_name] = stage_state
            self._history.append((event_type, data))
            if len(self._history) > MAX_HISTORY_EVENTS:
                del self._history[: len(self._history) - MAX_HISTORY_EVENTS]
            subscribers = list(self._subscribers)

        for sub_q in subscribers:
            try:
                sub_q.put_nowait((event_type, data))
            except queue.Full:
                try:
                    sub_q.get_nowait()
                    sub_q.put_nowait((event_type, data))
                except queue.Empty:
                    pass

    def _launch_subprocess(
        self,
        job_type: str,
        cmd: list[str],
        cli_preview: str,
        use_progress_pipe: bool,
    ) -> dict:
        with self._lock:
            if self._running:
                raise JobBusyError("Another job is already running.")
            self._running = True
            self._job_id = uuid.uuid4().hex[:12]
            self._job_type = job_type
            self._started_at = _utc_now_iso()
            self._finished_at = None
            self._exit_code = None
            self._cli_preview = cli_preview
            self._stages = _initial_stages()
            self._history = []
            initial_snapshot = self._snapshot_locked()

        self._publish("status", initial_snapshot)

        env = {
            **os.environ,
            "PYTHONPATH": str(self.repo_root),
            "PYTHONUNBUFFERED": "1",
        }
        r_fd: int | None = None
        w_fd: int | None = None
        pass_fds: tuple[int, ...] = ()

        try:
            if use_progress_pipe:
                r_fd, w_fd = os.pipe()
                env["FINANCE_ETL_PROGRESS_FD"] = str(w_fd)
                pass_fds = (w_fd,)

            proc = subprocess.Popen(
                cmd,
                cwd=str(self.repo_root),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                pass_fds=pass_fds,
                shell=False,
            )
            if w_fd is not None:
                os.close(w_fd)
                w_fd = None
        except Exception as exc:
            if w_fd is not None:
                os.close(w_fd)
            if r_fd is not None:
                os.close(r_fd)
            with self._lock:
                self._running = False
                self._exit_code = -1
                self._finished_at = _utc_now_iso()
                failed_snapshot = self._snapshot_locked()
            self._publish("log", {"line": f"Failed to start job: {exc}", "timestamp": _utc_now_iso()})
            self._publish("status", failed_snapshot)
            raise

        monitor = threading.Thread(
            target=self._monitor_job,
            args=(proc, r_fd),
            name=f"job-monitor-{initial_snapshot['job_id']}",
            daemon=True,
        )
        monitor.start()
        return {"ok": True, **initial_snapshot}

    def _read_stdout(self, pipe) -> None:
        try:
            for raw_line in iter(pipe.readline, b""):
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                self._publish("log", {"line": line, "timestamp": _utc_now_iso()})
        finally:
            try:
                pipe.close()
            except OSError:
                pass

    def _read_progress_pipe(self, r_fd: int) -> None:
        with os.fdopen(r_fd, "r", encoding="utf-8", errors="replace") as reader:
            for line in reader:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    event = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, dict) and event.get("event") == "stage":
                    self._publish("stage", event)

    def _monitor_job(self, proc: subprocess.Popen, r_fd: int | None) -> None:
        stdout_thread = threading.Thread(target=self._read_stdout, args=(proc.stdout,), daemon=True)
        stdout_thread.start()

        progress_thread: threading.Thread | None = None
        if r_fd is not None:
            progress_thread = threading.Thread(
                target=self._read_progress_pipe, args=(r_fd,), daemon=True
            )
            progress_thread.start()

        exit_code = proc.wait()
        stdout_thread.join()
        if progress_thread is not None:
            progress_thread.join()

        with self._lock:
            self._running = False
            self._exit_code = exit_code
            self._finished_at = _utc_now_iso()
            final_snapshot = self._snapshot_locked()

        logger.info("Job %s (%s) exited with code %s.", final_snapshot["job_id"], final_snapshot["job_type"], exit_code)
        self._publish("status", final_snapshot)

    def start_pipeline(self, payload: dict) -> dict:
        cli_args, preview = validate_pipeline_options(payload)
        cmd = [self.python_executable, "-u", "src/main.py", *cli_args]
        return self._launch_subprocess("pipeline", cmd, preview, use_progress_pipe=True)

    def start_tests(self) -> dict:
        cmd = [self.python_executable, "-m", "pytest", "tests/", "-v"]
        preview = "PYTHONPATH=. pytest tests/ -v"
        return self._launch_subprocess("tests", cmd, preview, use_progress_pipe=False)
