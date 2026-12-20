import http.client
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.etl import call_gemini_categorization
from src.ui.runner import JobBusyError, JobRunner, validate_pipeline_options
from src.ui.server import create_ui_server


def _start_server(tmp_path: Path):
    server = create_ui_server(
        repo_root=tmp_path,
        host="127.0.0.1",
        port=0,
        idle_timeout_seconds=900.0,
    )
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return server, thread


def _stop_server(server, thread: threading.Thread):
    server.shutdown()
    thread.join(timeout=2.0)
    server.server_close()


def _raw_request(
    port: int,
    method: str,
    path: str,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, http.client.HTTPMessage, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10.0)
    try:
        req_headers = dict(headers or {})
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", f"127.0.0.1:{port}")
        for key, value in req_headers.items():
            conn.putheader(key, value)
        if body is not None and not any(k.lower() == "content-length" for k in req_headers):
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        resp = conn.getresponse()
        return resp.status, resp.headers, resp.read()
    finally:
        conn.close()


def _bootstrap_session(server) -> tuple[str, str]:
    status, headers, _ = _raw_request(
        server.server_port,
        "GET",
        f"/launch?token={server.session.bootstrap_token}",
    )
    assert status == 302
    cookie_pair = headers.get("Set-Cookie").split(";", 1)[0]
    status, _, body = _raw_request(
        server.server_port,
        "GET",
        "/api/session",
        headers={"Cookie": cookie_pair},
    )
    assert status == 200
    csrf_token = json.loads(body.decode("utf-8"))["csrf_token"]
    return cookie_pair, csrf_token


def _seed_minimal_workspace(root: Path) -> None:
    raw_dir = root / "data" / "raw"
    ref_dir = root / "data" / "reference"
    proc_dir = root / "data" / "processed"
    raw_dir.mkdir(parents=True, exist_ok=True)
    ref_dir.mkdir(parents=True, exist_ok=True)
    proc_dir.mkdir(parents=True, exist_ok=True)

    (raw_dir / "rogers_transactions.csv").write_text(
        "Date,Activity Status,Merchant Name,Amount,Reference Number\n"
        "2026-10-01,Posted,WALMART SUPERCENTER,45.67,REF1\n",
        encoding="utf-8",
    )
    (ref_dir / "Jenn Mike Finance Tracker - Categories.csv").write_text(
        "Category,Jenn Mike Category,Full Category\n"
        "Groceries,Food & Dining,Food & Dining: Groceries\n",
        encoding="utf-8",
    )
    (ref_dir / "Jenn Mike Finance Tracker - Mike Transaction Register.csv").write_text(
        "Year Month,Date,Transaction Details,Amount,Category,Account,Note,Reporting Category\n"
        "2026-09,2026-09-15,WALMART SUPERCENTER,30.00,Food & Dining: Groceries,rogers_cc,,Food & Dining\n",
        encoding="utf-8",
    )


# 1. Rule Editor & Cache Invalidation Parity
def test_rule_editor_templates_validation_and_cache_invalidation(tmp_path: Path):
    ref_dir = tmp_path / "data" / "reference"
    ref_dir.mkdir(parents=True)
    cache_file = ref_dir / "merchant_cache.json"
    cache_file.write_text(json.dumps({"WALMART": {"category": "Food & Dining: Groceries"}}), encoding="utf-8")

    server, thread = _start_server(tmp_path)
    try:
        cookie_pair, csrf_token = _bootstrap_session(server)
        auth_get = {"Cookie": cookie_pair}
        auth_put = {
            "Cookie": cookie_pair,
            "Origin": f"http://127.0.0.1:{server.server_port}",
            "X-CSRF-Token": csrf_token,
            "Content-Type": "application/json",
        }

        # Reading missing rule files auto-generates templates
        status, _, body = _raw_request(server.server_port, "GET", "/api/rules", headers=auth_get)
        assert status == 200
        payload = json.loads(body.decode("utf-8"))
        assert len(payload["rules"]) == 3
        assert payload["cached_merchants_count"] == 1
        assert (ref_dir / "category_hints.txt").is_file()
        assert (ref_dir / "personal_soft_filter_keywords.txt").is_file()
        assert (ref_dir / "personal_soft_filter_exclusions.txt").is_file()

        # Unknown rule_id -> 404
        status, _, _ = _raw_request(server.server_port, "GET", "/api/rules/invalid_id", headers=auth_get)
        assert status == 404

        # Non-JSON or NUL bytes on PUT -> 400
        status, _, _ = _raw_request(
            server.server_port, "PUT", "/api/rules/category_hints", headers=auth_put, body=b"not-json"
        )
        assert status == 400
        status, _, _ = _raw_request(
            server.server_port,
            "PUT",
            "/api/rules/category_hints",
            headers=auth_put,
            body=json.dumps({"content": "bad\x00line"}).encode("utf-8"),
        )
        assert status == 400

        # Comment-only edit preserves merchant_cache.json
        status, _, body = _raw_request(
            server.server_port,
            "PUT",
            "/api/rules/category_hints",
            headers=auth_put,
            body=json.dumps({"content": "# Comment only\n\n# Another comment\n"}).encode("utf-8"),
        )
        assert status == 200
        res = json.loads(body.decode("utf-8"))
        assert res["cache_invalidated"] is False
        assert cache_file.exists()

        # Active rule edit invalidates merchant_cache.json and updates .keywords_hash
        status, _, body = _raw_request(
            server.server_port,
            "PUT",
            "/api/rules/category_hints",
            headers=auth_put,
            body=json.dumps({"content": "# Hints\nCoffee shops -> Coffee\nFast food -> Fast Food\n"}).encode("utf-8"),
        )
        assert status == 200
        res = json.loads(body.decode("utf-8"))
        assert res["cache_invalidated"] is True
        assert res["active_count"] == 2
        assert not cache_file.exists()
        assert (ref_dir / ".keywords_hash").is_file()

        # Re-create cache and reorder existing active lines -> preserves cache
        cache_file.write_text(json.dumps({"WALMART": {"category": "Food & Dining: Groceries"}}), encoding="utf-8")
        status, _, body = _raw_request(
            server.server_port,
            "PUT",
            "/api/rules/category_hints",
            headers=auth_put,
            body=json.dumps({"content": "# Reordered\nFast food -> Fast Food\nCoffee shops -> Coffee\n"}).encode("utf-8"),
        )
        assert status == 200
        res = json.loads(body.decode("utf-8"))
        assert res["cache_invalidated"] is False
        assert cache_file.exists()

        # Editing personal_keywords active lines invalidates cache
        status, _, body = _raw_request(
            server.server_port,
            "PUT",
            "/api/rules/personal_keywords",
            headers=auth_put,
            body=json.dumps({"content": "Art supplies\n"}).encode("utf-8"),
        )
        assert status == 200
        assert json.loads(body.decode("utf-8"))["cache_invalidated"] is True
        assert not cache_file.exists()

        # Editing personal_exclusions active lines invalidates cache
        cache_file.write_text(json.dumps({"WALMART": {"category": "Food & Dining: Groceries"}}), encoding="utf-8")
        status, _, body = _raw_request(
            server.server_port,
            "PUT",
            "/api/rules/personal_exclusions",
            headers=auth_put,
            body=json.dumps({"content": "Groceries\n"}).encode("utf-8"),
        )
        assert status == 200
        assert json.loads(body.decode("utf-8"))["cache_invalidated"] is True
        assert not cache_file.exists()
    finally:
        _stop_server(server, thread)


# 2. validate_pipeline_options Input Hardening
def test_validate_pipeline_options_input_hardening():
    # Valid defaults
    args, preview = validate_pipeline_options({})
    assert args == []
    assert preview == "./run.sh"

    # Valid full option set
    args, preview = validate_pipeline_options(
        {
            "dry_run": True,
            "since_last_register": True,
            "lookback_days": 5,
            "date_from": "2026-01-01",
            "date_to": "2026-01-31",
            "no_cache": True,
            "no_clipboard": True,
            "archive_raw": True,
            "abort_on_validation_failure": True,
            "keep_last": 5,
        }
    )
    assert "--dry-run" in args
    assert "--lookback-days" in args and "5" in args
    assert "--keep-last" in args
    assert preview.startswith("./run.sh ")

    # Invalid inputs rejected with ValueError
    bad_payloads = [
        {"shell_cmd": "whoami"},
        {"date_from": "2026-01-01; rm -rf /"},
        {"date_from": "2026-02-30"},
        {"date_from": "2026-05-10", "date_to": "2026-05-01"},
        {"keep_last": True},
        {"keep_last": 0},
        {"keep_last": 101},
        {"lookback_days": -1},
        {"lookback_days": True},
        {"dry_run": "yes"},
    ]
    for bad in bad_payloads:
        with pytest.raises(ValueError):
            validate_pipeline_options(bad)


# 3. ProgressEmitter Lifecycle & Strict CLI Output Parity
def test_progress_emitter_cli_parity_and_stages(tmp_path: Path):
    _seed_minimal_workspace(tmp_path)
    repo_root = Path(__file__).resolve().parents[1]
    env_base = {**os.environ, "PYTHONPATH": str(repo_root)}
    env_base.pop("FINANCE_ETL_PROGRESS_FD", None)

    # (a) Unset FINANCE_ETL_PROGRESS_FD -> zero JSON stage objects in stdout
    proc_plain = subprocess.run(
        [sys.executable, str(repo_root / "src" / "main.py"), "--dry-run"],
        cwd=str(tmp_path),
        env=env_base,
        capture_output=True,
        text=True,
        check=True,
    )
    assert '"event": "stage"' not in proc_plain.stdout
    assert "[DRY-RUN]" in proc_plain.stdout

    # (b) With FINANCE_ETL_PROGRESS_FD set on --dry-run
    r_fd, w_fd = os.pipe()
    env_pipe = {**env_base, "FINANCE_ETL_PROGRESS_FD": str(w_fd)}
    proc = subprocess.Popen(
        [sys.executable, str(repo_root / "src" / "main.py"), "--dry-run"],
        cwd=str(tmp_path),
        env=env_pipe,
        pass_fds=(w_fd,),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    os.close(w_fd)
    with os.fdopen(r_fd, "r", encoding="utf-8") as pipe_reader:
        raw_events = [json.loads(line) for line in pipe_reader if line.strip()]
    proc.wait(timeout=15)
    assert proc.returncode == 0

    final_by_stage = {ev["stage"]: ev["status"] for ev in raw_events if ev.get("event") == "stage"}
    assert final_by_stage["extract"] == "completed"
    assert final_by_stage["amazon"] == "completed"
    assert final_by_stage["categorize"] == "skipped"
    assert final_by_stage["validate"] == "skipped"
    assert final_by_stage["export"] == "skipped"


def test_call_gemini_categorization_progress_callback_multi_chunk(tmp_path: Path):
    ref_dir = tmp_path / "reference"
    ref_dir.mkdir()
    (ref_dir / "Jenn Mike Finance Tracker - Categories.csv").write_text(
        "Category,Jenn Mike Category,Full Category\n"
        "Groceries,Food & Dining,Food & Dining: Groceries\n",
        encoding="utf-8",
    )

    merchants = [f"MERCHANT_{i:03d}" for i in range(55)]
    progress_calls = []

    def _cb(batch_current: int, batch_total: int, batch_size: int):
        progress_calls.append((batch_current, batch_total, batch_size))

    mock_client = MagicMock()

    def _fake_generate(*, model, contents, config):
        resp = MagicMock()
        # Return valid mapping for all requested merchants
        resp.text = json.dumps(
            {
                m: {
                    "category": "Food & Dining: Groceries",
                    "categorization_explanation": "Mocked",
                    "flag": "",
                    "suggested_filter": "No",
                    "filter_reason": "",
                }
                for m in merchants
            }
        )
        return resp

    mock_client.models.generate_content.side_effect = _fake_generate

    with patch("src.etl.genai.Client", return_value=mock_client):
        call_gemini_categorization(
            unique_merchants=merchants,
            reference_dir=str(ref_dir),
            progress_callback=_cb,
        )

    assert progress_calls == [(1, 2, 50), (2, 2, 5)]


def test_progress_emitter_abort_on_validation_failure(tmp_path: Path):
    _seed_minimal_workspace(tmp_path)
    repo_root = Path(__file__).resolve().parents[1]

    # Put an invalid category in merchant_cache.json (outside Categories.csv) so validate_pipeline fails
    # without calling Gemini API (100% cached).
    cache_path = tmp_path / "data" / "reference" / "merchant_cache.json"
    cache_path.write_text(
        json.dumps(
            {
                "WALMART SUPERCENTER": {
                    "category": "INVALID_CATEGORY_XYZ",
                    "categorization_explanation": "Bad category",
                    "flag": "",
                    "suggested_filter": "No",
                    "filter_reason": "",
                }
            }
        ),
        encoding="utf-8",
    )

    r_fd, w_fd = os.pipe()
    env_pipe = {
        **os.environ,
        "PYTHONPATH": str(repo_root),
        "FINANCE_ETL_PROGRESS_FD": str(w_fd),
    }
    proc = subprocess.Popen(
        [
            sys.executable,
            str(repo_root / "src" / "main.py"),
            "--abort-on-validation-failure",
            "--no-clipboard",
        ],
        cwd=str(tmp_path),
        env=env_pipe,
        pass_fds=(w_fd,),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    os.close(w_fd)
    with os.fdopen(r_fd, "r", encoding="utf-8") as pipe_reader:
        raw_events = [json.loads(line) for line in pipe_reader if line.strip()]
    proc.wait(timeout=15)
    assert proc.returncode == 1

    final_by_stage = {ev["stage"]: ev["status"] for ev in raw_events if ev.get("event") == "stage"}
    assert final_by_stage["validate"] == "failed"
    assert final_by_stage["export"] == "aborted"


# 4. JobRunner Concurrency & Live SSE Streaming
def test_job_runner_single_flight_lock_and_sse_streaming(tmp_path: Path):
    _seed_minimal_workspace(tmp_path)
    # Symlink src/ so running src/main.py inside tmp_path works cleanly?
    # Better: JobRunner runs from repo_root, so test against a temp repo_root with src/ copied or point
    # JobRunner's main script via repo_root = real repo root for real dry-run, AND test concurrency lock.
    repo_root = Path(__file__).resolve().parents[1]
    server, thread = _start_server(tmp_path)
    # Point job_runner at actual repo_root so src/main.py runs cleanly in --dry-run (non-destructive)
    server.job_runner = JobRunner(repo_root=repo_root, python_executable=sys.executable)
    server.job_running_check = lambda: server.job_runner.is_running

    try:
        cookie_pair, csrf_token = _bootstrap_session(server)
        post_headers = {
            "Cookie": cookie_pair,
            "Origin": f"http://127.0.0.1:{server.server_port}",
            "X-CSRF-Token": csrf_token,
            "Content-Type": "application/json",
        }

        # Test single-flight 409 lock while simulated job is running
        with server.job_runner._lock:
            server.job_runner._running = True
        status, _, _ = _raw_request(
            server.server_port,
            "POST",
            "/api/jobs/pipeline",
            headers=post_headers,
            body=json.dumps({"dry_run": True}).encode("utf-8"),
        )
        assert status == 409

        status, _, _ = _raw_request(
            server.server_port,
            "POST",
            "/api/shutdown",
            headers=post_headers,
        )
        assert status == 409
        with server.job_runner._lock:
            server.job_runner._running = False

        # Trigger real --dry-run via POST /api/jobs/pipeline
        status, _, body = _raw_request(
            server.server_port,
            "POST",
            "/api/jobs/pipeline",
            headers=post_headers,
            body=json.dumps({"dry_run": True, "since_last_register": True}).encode("utf-8"),
        )
        assert status == 202
        start_resp = json.loads(body.decode("utf-8"))
        assert start_resp["ok"] is True

        # Connect to GET /api/jobs/stream and read until terminal status event
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=15.0)
        resp = None
        events = []
        try:
            conn.putrequest("GET", "/api/jobs/stream", skip_host=True, skip_accept_encoding=True)
            conn.putheader("Host", f"127.0.0.1:{server.server_port}")
            conn.putheader("Cookie", cookie_pair)
            conn.endheaders()
            resp = conn.getresponse()
            assert resp.status == 200
            assert "text/event-stream" in (resp.headers.get("Content-Type") or "")

            current_event = None
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                raw_line = resp.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if line.startswith("event: "):
                    current_event = line[len("event: ") :]
                elif line.startswith("data: "):
                    data_obj = json.loads(line[len("data: ") :])
                    events.append((current_event, data_obj))
                    if current_event == "status" and data_obj.get("running") is False:
                        break
        finally:
            if resp is not None:
                resp.close()
            conn.close()

        # Verify SSE delivered stage, log, and terminal status events
        event_types = {et for et, _ in events}
        assert "stage" in event_types
        assert "log" in event_types
        assert "status" in event_types

        log_lines = [d.get("line", "") for et, d in events if et == "log"]
        joined_logs = "\n".join(log_lines)
        assert "PRE-FLIGHT ACCOUNT COVERAGE" in joined_logs
        assert "[DRY-RUN]" in joined_logs

        terminal_statuses = [d for et, d in events if et == "status" and d.get("running") is False]
        assert terminal_statuses[-1]["exit_code"] == 0

        # Wait briefly for server handler finally block to decrement active_sse_clients back to 0
        deadline = time.monotonic() + 2.0
        while server.active_sse_clients != 0 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.active_sse_clients == 0
    finally:
        _stop_server(server, thread)


def test_cache_inspector_deterministic_validation_and_sync_flag(tmp_path: Path):
    args, preview = validate_pipeline_options({"sync_cache_from_register": True, "dry_run": True})
    assert "--sync-cache-from-register" in args
    assert "--dry-run" in args
    assert "--sync-cache-from-register" in preview

    ref_dir = tmp_path / "data" / "reference"
    ref_dir.mkdir(parents=True)
    (ref_dir / "Jenn Mike Finance Tracker - Categories.csv").write_text(
        "Category,Jenn Mike Category,Full Category\n"
        "Groceries,Food & Dining,Food & Dining: Groceries\n"
        "Internet,Bills & Utilities,Bills & Utilities: Internet\n",
        encoding="utf-8",
    )
    (ref_dir / "Jenn Mike Finance Tracker - Mike Transaction Register.csv").write_text(
        "Date,Transaction Details,Amount,Category\n"
        "2026-10-01,COSTCO WHOLESALE,80.00,Food & Dining: Groceries\n",
        encoding="utf-8",
    )

    server, thread = _start_server(tmp_path)
    try:
        cookie_pair, csrf_token = _bootstrap_session(server)
        auth_get = {"Cookie": cookie_pair}
        auth_mut = {
            "Cookie": cookie_pair,
            "Origin": f"http://127.0.0.1:{server.server_port}",
            "X-CSRF-Token": csrf_token,
            "Content-Type": "application/json",
        }

        # Invalid deterministic rule rejected with 400
        status, _, _ = _raw_request(
            server.server_port,
            "PUT",
            "/api/rules/category_hints",
            headers=auth_mut,
            body=json.dumps({"content": "CONTAINS: BELL => MadeUp: Category\n"}).encode("utf-8"),
        )
        assert status == 400

        # Valid deterministic rule accepted
        status, _, _ = _raw_request(
            server.server_port,
            "PUT",
            "/api/rules/category_hints",
            headers=auth_mut,
            body=json.dumps({"content": "CONTAINS: BELL => Bills & Utilities: Internet\n"}).encode("utf-8"),
        )
        assert status == 200

        # Sync cache from register via API
        status, _, sync_body = _raw_request(
            server.server_port, "POST", "/api/cache/sync-register", headers=auth_mut
        )
        assert status == 200
        assert json.loads(sync_body.decode("utf-8"))["updated_count"] == 1

        # Edit & lock a cache entry, verify it survives rule edit, then evict it
        status, _, put_body = _raw_request(
            server.server_port,
            "PUT",
            "/api/cache/entry",
            headers=auth_mut,
            body=json.dumps({
                "key": "BELL CANADA||expense",
                "category": "Bills & Utilities: Internet",
                "suggested_filter": "No",
                "locked": True,
            }).encode("utf-8"),
        )
        assert status == 200
        assert json.loads(put_body.decode("utf-8"))["entry"]["locked"] is True

        status, _, rule_body = _raw_request(
            server.server_port,
            "PUT",
            "/api/rules/personal_keywords",
            headers=auth_mut,
            body=json.dumps({"content": "Gaming\n"}).encode("utf-8"),
        )
        assert status == 200
        assert json.loads(rule_body.decode("utf-8"))["preserved_locked_count"] == 2

        status, _, list_body = _raw_request(
            server.server_port, "GET", "/api/cache?q=BELL&locked=1", headers=auth_get
        )
        assert status == 200
        listed = json.loads(list_body.decode("utf-8"))
        assert len(listed["entries"]) == 1
        assert listed["entries"][0]["key"] == "BELL CANADA||expense"

        status, _, evict_body = _raw_request(
            server.server_port,
            "POST",
            "/api/cache/evict",
            headers=auth_mut,
            body=json.dumps({"key": "BELL CANADA||expense"}).encode("utf-8"),
        )
        assert status == 200
        assert json.loads(evict_body.decode("utf-8"))["evicted_key"] == "BELL CANADA||expense"
    finally:
        _stop_server(server, thread)

