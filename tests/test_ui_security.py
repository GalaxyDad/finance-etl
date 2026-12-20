import http.client
import json
import os
import stat
import threading
import time
from pathlib import Path

import pytest

from src.ui.security import (
    ALLOWED_REFERENCE_CSVS,
    MAX_UPLOAD_BYTES,
    RULE_FILES,
    SECURITY_HEADERS,
    SafePathPolicy,
    SecurityViolationError,
)
from src.ui.server import create_ui_server


def _start_server(tmp_path: Path, idle_timeout_seconds: float = 900.0):
    server = create_ui_server(
        repo_root=tmp_path,
        host="127.0.0.1",
        port=0,
        idle_timeout_seconds=idle_timeout_seconds,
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
    host_header: str | None = None,
) -> tuple[int, http.client.HTTPMessage, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        req_headers = dict(headers or {})
        effective_host = host_header if host_header is not None else f"127.0.0.1:{port}"
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", effective_host)
        for key, value in req_headers.items():
            conn.putheader(key, value)
        if body is not None and not any(k.lower() == "content-length" for k in req_headers):
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, resp.headers, data
    finally:
        conn.close()


def _bootstrap_session(server) -> tuple[str, str]:
    status, headers, _ = _raw_request(
        server.server_port,
        "GET",
        f"/launch?token={server.session.bootstrap_token}",
    )
    assert status == 302
    set_cookie = headers.get("Set-Cookie")
    assert set_cookie is not None
    cookie_pair = set_cookie.split(";", 1)[0]

    status, _, body = _raw_request(
        server.server_port,
        "GET",
        "/api/session",
        headers={"Cookie": cookie_pair},
    )
    assert status == 200
    payload = json.loads(body.decode("utf-8"))
    return cookie_pair, payload["csrf_token"]


def _assert_security_headers(headers: http.client.HTTPMessage) -> None:
    for name, expected in SECURITY_HEADERS.items():
        assert headers.get(name) == expected, f"Header {name} mismatch: {headers.get(name)!r}"
    for key in headers.keys():
        assert not key.lower().startswith("access-control-allow-"), f"Unexpected CORS header: {key}"


# 1. Bind Restriction
def test_bind_restriction_rejects_non_loopback(tmp_path: Path):
    with pytest.raises(ValueError, match="127.0.0.1"):
        create_ui_server(tmp_path, host="0.0.0.0")
    with pytest.raises(ValueError, match="127.0.0.1"):
        create_ui_server(tmp_path, host="localhost")


# 2. Runtime State Permissions & Cleanup
def test_runtime_state_permissions_and_cleanup(tmp_path: Path):
    server, thread = _start_server(tmp_path)
    runtime_dir = tmp_path / ".runtime"
    runtime_file = runtime_dir / "ui_server.json"
    try:
        assert runtime_dir.is_dir()
        assert runtime_file.is_file()
        assert stat.S_IMODE(os.stat(runtime_dir).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(runtime_file).st_mode) == 0o600

        state = json.loads(runtime_file.read_text(encoding="utf-8"))
        assert state["pid"] == os.getpid()
        assert state["host"] == "127.0.0.1"
        assert state["port"] == server.server_port
        assert state["bootstrap_token"] == server.session.bootstrap_token
    finally:
        _stop_server(server, thread)

    assert not runtime_file.exists()


# 3. DNS Rebinding Defense
@pytest.mark.parametrize("path", ["/healthz", "/", "/launch"])
@pytest.mark.parametrize("bad_host_template", ["evil.example", "localhost:{port}"])
def test_dns_rebinding_defense_rejects_invalid_host(tmp_path: Path, path: str, bad_host_template: str):
    server, thread = _start_server(tmp_path)
    try:
        bad_host = bad_host_template.format(port=server.server_port)
        status, headers, _ = _raw_request(server.server_port, "GET", path, host_header=bad_host)
        assert status == 403
        _assert_security_headers(headers)
    finally:
        _stop_server(server, thread)


# 4. Bootstrap & Cookie Exchange
def test_bootstrap_and_cookie_exchange(tmp_path: Path):
    server, thread = _start_server(tmp_path)
    try:
        # Missing token
        status, headers, _ = _raw_request(server.server_port, "GET", "/launch")
        assert status == 403
        assert headers.get("Set-Cookie") is None
        _assert_security_headers(headers)

        # Wrong token
        status, headers, _ = _raw_request(server.server_port, "GET", "/launch?token=wrong-token")
        assert status == 403
        assert headers.get("Set-Cookie") is None
        _assert_security_headers(headers)

        # Valid token
        status, headers, _ = _raw_request(
            server.server_port,
            "GET",
            f"/launch?token={server.session.bootstrap_token}",
        )
        assert status == 302
        assert headers.get("Location") == "/"
        set_cookie = headers.get("Set-Cookie")
        assert set_cookie is not None
        assert "HttpOnly" in set_cookie
        assert "SameSite=Strict" in set_cookie
        assert "Path=/" in set_cookie
        _assert_security_headers(headers)
    finally:
        _stop_server(server, thread)


# 5. Authentication & CSP
def test_authentication_and_csp(tmp_path: Path):
    server, thread = _start_server(tmp_path)
    try:
        # Unauthenticated requests return 401
        for path in ("/", "/api/session"):
            status, headers, _ = _raw_request(server.server_port, "GET", path)
            assert status == 401
            _assert_security_headers(headers)

        # Healthz works without cookie
        status, headers, body = _raw_request(server.server_port, "GET", "/healthz")
        assert status == 200
        assert json.loads(body.decode("utf-8")) == {"ok": True, "pid": os.getpid()}
        _assert_security_headers(headers)

        # Authenticated GET / injects CSRF token and security headers
        cookie_pair, csrf_token = _bootstrap_session(server)
        status, headers, body = _raw_request(
            server.server_port,
            "GET",
            "/",
            headers={"Cookie": cookie_pair},
        )
        assert status == 200
        html = body.decode("utf-8")
        assert f'<meta name="csrf-token" content="{csrf_token}">' in html
        assert "{{CSRF_TOKEN}}" not in html
        _assert_security_headers(headers)
        assert headers.get("Access-Control-Allow-Origin") is None
    finally:
        _stop_server(server, thread)


# 6. CSRF, Origin & Fetch-Metadata Enforcement
def test_csrf_origin_fetch_metadata_and_size_limits(tmp_path: Path):
    server, thread = _start_server(tmp_path)
    try:
        cookie_pair, csrf_token = _bootstrap_session(server)
        origin = f"http://127.0.0.1:{server.server_port}"

        # Missing X-CSRF-Token -> 403
        status, headers, _ = _raw_request(
            server.server_port,
            "POST",
            "/api/heartbeat",
            headers={"Cookie": cookie_pair, "Origin": origin},
        )
        assert status == 403
        _assert_security_headers(headers)

        # Wrong X-CSRF-Token -> 403
        status, headers, _ = _raw_request(
            server.server_port,
            "POST",
            "/api/heartbeat",
            headers={"Cookie": cookie_pair, "Origin": origin, "X-CSRF-Token": "invalid"},
        )
        assert status == 403
        _assert_security_headers(headers)

        # Bad Origin -> 403
        status, headers, _ = _raw_request(
            server.server_port,
            "POST",
            "/api/heartbeat",
            headers={
                "Cookie": cookie_pair,
                "Origin": "http://evil.example",
                "X-CSRF-Token": csrf_token,
            },
        )
        assert status == 403
        _assert_security_headers(headers)

        # Cross-site Sec-Fetch-Site -> 403
        status, headers, _ = _raw_request(
            server.server_port,
            "POST",
            "/api/heartbeat",
            headers={
                "Cookie": cookie_pair,
                "Origin": origin,
                "Sec-Fetch-Site": "cross-site",
                "X-CSRF-Token": csrf_token,
            },
        )
        assert status == 403
        _assert_security_headers(headers)

        # Oversized Content-Length -> 413
        status, headers, _ = _raw_request(
            server.server_port,
            "POST",
            "/api/heartbeat",
            headers={
                "Cookie": cookie_pair,
                "Origin": origin,
                "X-CSRF-Token": csrf_token,
                "Content-Length": str(MAX_UPLOAD_BYTES + 1),
            },
        )
        assert status == 413
        _assert_security_headers(headers)

        # Valid request -> 200
        status, headers, body = _raw_request(
            server.server_port,
            "POST",
            "/api/heartbeat",
            headers={
                "Cookie": cookie_pair,
                "Origin": origin,
                "Sec-Fetch-Site": "same-origin",
                "X-CSRF-Token": csrf_token,
            },
        )
        assert status == 200
        assert json.loads(body.decode("utf-8")) == {"ok": True}
        _assert_security_headers(headers)
    finally:
        _stop_server(server, thread)


# 7. SafePathPolicy Path Traversal, Dotfile & Symlink Escape
def test_safe_path_policy_confinement_and_atomic_writes(tmp_path: Path):
    (tmp_path / "data" / "raw").mkdir(parents=True)
    (tmp_path / "data" / "reference").mkdir(parents=True)
    (tmp_path / "data" / "processed").mkdir(parents=True)
    policy = SafePathPolicy(tmp_path)

    # Valid raw CSV
    raw_target = policy.resolve_raw_csv("rogers_transactions_2026.csv")
    assert raw_target == (tmp_path / "data" / "raw" / "rogers_transactions_2026.csv").resolve()

    # Invalid raw CSV filenames
    for bad_name in (
        "../.env",
        "../../etc/passwd",
        "sub/file.csv",
        "file\x00.csv",
        ".env",
        ".keywords_hash",
        "rogers.txt",
        "",
        "   ",
        ".",
        "..",
    ):
        with pytest.raises(SecurityViolationError):
            policy.resolve_raw_csv(bad_name)

    # Reference CSVs: only exact 4 canonical names allowed
    for allowed in ALLOWED_REFERENCE_CSVS:
        resolved = policy.resolve_reference_csv(allowed)
        assert resolved == (tmp_path / "data" / "reference" / allowed).resolve()

    for bad_ref in ("merchant_cache.json", "Order_History.csv", "../.env"):
        with pytest.raises(SecurityViolationError):
            policy.resolve_reference_csv(bad_ref)

    # Reference archive backups: confined to data/reference/archive/*.csv
    archive_target = policy.resolve_reference_archive_csv("Order History_20261214_212700.csv")
    assert archive_target == (tmp_path / "data" / "reference" / "archive" / "Order History_20261214_212700.csv").resolve()
    for bad_archive in ("../Order History.csv", "sub/backup.csv", ".hidden.csv", "backup.txt"):
        with pytest.raises(SecurityViolationError):
            policy.resolve_reference_archive_csv(bad_archive)

    # Rule files: only allowlisted rule IDs
    for rule_id, filename in RULE_FILES.items():
        assert policy.resolve_rule_file(rule_id) == (tmp_path / "data" / "reference" / filename).resolve()

    for bad_rule in ("../.env", "merchant_cache", ""):
        with pytest.raises(SecurityViolationError):
            policy.resolve_rule_file(bad_rule)

    # Symlinked file inside data/raw -> rejected
    evil_link = tmp_path / "data" / "raw" / "evil.csv"
    os.symlink("/etc/hosts", evil_link)
    with pytest.raises(SecurityViolationError):
        policy.resolve_raw_csv("evil.csv")
    evil_link.unlink()

    # Symlinked data/raw directory -> rejected
    raw_dir = tmp_path / "data" / "raw"
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    raw_dir.rmdir()
    os.symlink(outside_dir, raw_dir)
    with pytest.raises(SecurityViolationError):
        policy.resolve_raw_csv("legit.csv")
    raw_dir.unlink()
    raw_dir.mkdir()

    # Reject atomic_write_bytes targeting data/processed
    processed_target = policy.resolve_processed_readonly("consolidated_ledger_latest.csv")
    with pytest.raises(SecurityViolationError):
        policy.atomic_write_bytes(processed_target, b"a,b\n1,2\n")

    # Verify atomic_write_text writes UTF-8 cleanly and leaves zero .tmp_* files
    hint_path = policy.resolve_rule_file("category_hints")
    policy.atomic_write_text(hint_path, "# Hints\nCafé -> Coffee\n")
    assert hint_path.read_text(encoding="utf-8") == "# Hints\nCafé -> Coffee\n"
    leftover_tmps = list(hint_path.parent.glob(".tmp_*"))
    assert leftover_tmps == []

    # Verify atomic_write_new_bytes creates new files without clobbering existing files
    new_raw = policy.resolve_raw_csv("new_upload.csv")
    policy.atomic_write_new_bytes(new_raw, b"Date,Amount\n2026-10-01,10.00\n")
    assert new_raw.read_bytes() == b"Date,Amount\n2026-10-01,10.00\n"
    with pytest.raises(FileExistsError):
        policy.atomic_write_new_bytes(new_raw, b"Date,Amount\n2026-10-02,99.99\n")
    assert new_raw.read_bytes() == b"Date,Amount\n2026-10-01,10.00\n"
    assert list(new_raw.parent.glob(".tmp_*")) == []
    # Verify atomic_write_new_bytes rejects processed target
    with pytest.raises(SecurityViolationError):
        policy.atomic_write_new_bytes(processed_target, b"a,b\n1,2\n")

    # Verify narrowly scoped atomic_write_latest_ledger succeeds strictly on consolidated_ledger_latest.csv
    latest_written = policy.atomic_write_latest_ledger(b"a,b\n1,2\n")
    assert latest_written == processed_target
    assert latest_written.read_bytes() == b"a,b\n1,2\n"
    assert list(latest_written.parent.glob(".tmp_*")) == []

    # Verify archive_raw_csv moves file safely and rejects traversal/invalid batch names
    archived_dest = policy.archive_raw_csv("new_upload.csv", "manual_20261219_120000")
    assert archived_dest == (tmp_path / "data" / "raw" / "archive" / "manual_20261219_120000" / "new_upload.csv").resolve()
    assert archived_dest.is_file()
    assert not new_raw.exists()
    with pytest.raises(SecurityViolationError):
        policy.archive_raw_csv("../.env", "manual_test")
    with pytest.raises(SecurityViolationError):
        policy.archive_raw_csv("missing.csv", "../escape")


# 8. Shutdown & Idle Reaper
def test_shutdown_endpoint_respects_running_job(tmp_path: Path):
    server, thread = _start_server(tmp_path)
    try:
        cookie_pair, csrf_token = _bootstrap_session(server)
        origin = f"http://127.0.0.1:{server.server_port}"
        auth_headers = {
            "Cookie": cookie_pair,
            "Origin": origin,
            "X-CSRF-Token": csrf_token,
        }

        server.job_running_check = lambda: True
        status, headers, body = _raw_request(
            server.server_port,
            "POST",
            "/api/shutdown",
            headers=auth_headers,
        )
        assert status == 409
        assert "running" in json.loads(body.decode("utf-8"))["error"].lower()
        _assert_security_headers(headers)

        server.job_running_check = lambda: False
        status, headers, body = _raw_request(
            server.server_port,
            "POST",
            "/api/shutdown",
            headers=auth_headers,
        )
        assert status == 200
        assert json.loads(body.decode("utf-8")) == {"ok": True, "shutting_down": True}
        _assert_security_headers(headers)

        thread.join(timeout=2.0)
        assert not thread.is_alive()
    finally:
        if thread.is_alive():
            server.shutdown()
            thread.join(timeout=2.0)
        server.server_close()


def test_idle_reaper_stops_server_unless_sse_active(tmp_path: Path):
    # Case A: Idle server shuts down automatically within 1.5s
    server, thread = _start_server(tmp_path, idle_timeout_seconds=0.15)
    try:
        thread.join(timeout=1.5)
        assert not thread.is_alive(), "Idle server did not shut down within 1.5s"
    finally:
        if thread.is_alive():
            server.shutdown()
            thread.join(timeout=2.0)
        server.server_close()

    # Case B: active_sse_clients = 1 prevents shutdown until decremented back to 0
    server2, thread2 = _start_server(tmp_path, idle_timeout_seconds=0.15)
    try:
        server2.active_sse_clients = 1
        time.sleep(0.35)
        assert thread2.is_alive(), "Server shut down despite active SSE client"

        server2.active_sse_clients = 0
        thread2.join(timeout=1.5)
        assert not thread2.is_alive(), "Server did not shut down after SSE client disconnected"
    finally:
        if thread2.is_alive():
            server2.shutdown()
            thread2.join(timeout=2.0)
        server2.server_close()
