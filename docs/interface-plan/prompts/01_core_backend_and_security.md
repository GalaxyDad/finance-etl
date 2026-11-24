# Prompt 01 — Core Loopback Server, Security Middleware & Path Confinement

## Role & Execution Mode
You are an autonomous software engineer implementing **Phase 1 of 5** of the Personal Finance ETL Visual Interface on the `feat/visual-interface` Git branch. Execute this entire prompt end-to-end without asking for human input, strictly following Test-Driven Development (TDD) and every project rule in `.agents/AGENTS.md`.

---

## 1. Context & Scope

### Files to Read First
1. `.agents/AGENTS.md` (mandatory project rules — pay special attention to Rule 1 TDD, Rule 6/16 docs, Rule 7 Git branching, Rule 10 `logging` only / NO `print()`, Rule 13 `PYTHONPATH=.`, and Rule 15 E2E dry-run check)
2. `docs/interface-plan/ARCHITECTURE.md` (authoritative architecture, security model, and API contracts)
3. `.gitignore`
4. `src/main.py` (inspect `setup_logger()` conventions)

### Files to Create or Modify in This Step
- **Modify**: `.gitignore` (ignore `.runtime/` and `*.app/`)
- **Create**: `src/ui/__init__.py`
- **Create**: `src/ui/security.py`
- **Create**: `src/ui/server.py`
- **Create**: `src/ui/static/index.html` (minimal valid HTML5 shell with `<meta name="csrf-token" content="{{CSRF_TOKEN}}">` placeholder — expanded in Prompt 02)
- **Create**: `tests/test_ui_security.py`

### Strictly Out of Scope for This Step
- Do **NOT** touch the `main` branch. Confirm you are on `feat/visual-interface`.
- Do **NOT** modify `src/main.py`, `src/etl.py`, `src/amazon.py`, `run.sh`, or `requirements.txt`.
- Do **NOT** implement CSV classification/intake, rule editing, subprocess job execution, or `macos_app.sh` yet (those belong to Prompts 02–04).
- Never use `print()` anywhere in `src/` (`.agents/AGENTS.md` Rule 10).

---

## 2. Technical Requirements

### A. `.gitignore`
Append entries for UI runtime state and local macOS bundles:
```gitignore
# Visual Interface Runtime & Local App Bundles
.runtime/
*.app/
```

### B. Security & Path Confinement (`src/ui/security.py`)
Implement the local-only security primitives using **only** the Python 3 standard library:

1. **Constants & Exceptions**:
   - `MAX_UPLOAD_BYTES = 25 * 1024 * 1024` (`25 MB`)
   - `COOKIE_NAME = "finance_etl_session"`
   - `ALLOWED_REFERENCE_CSVS = frozenset({"Order History.csv", "Refund Details.csv", "Jenn Mike Finance Tracker - Categories.csv", "Jenn Mike Finance Tracker - Mike Transaction Register.csv"})`
   - `RULE_FILES = {"category_hints": "category_hints.txt", "personal_keywords": "personal_soft_filter_keywords.txt", "personal_exclusions": "personal_soft_filter_exclusions.txt"}`
   - `ALLOWED_STATIC_ASSETS = {"styles.css": "text/css; charset=utf-8", "app.js": "application/javascript; charset=utf-8"}`
   - Custom exception `SecurityViolationError(ValueError)` for path/security rejections.

2. **`SessionManager`**:
   - Generates three independent 256-bit tokens at initialization via `secrets.token_urlsafe(32)`: `bootstrap_token`, `session_id`, and `csrf_token`.
   - `verify_bootstrap(token: str | None) -> bool`, `verify_session_cookie(cookie_header: str | None) -> bool` (parse via `http.cookies.SimpleCookie`), and `verify_csrf(token: str | None) -> bool`, all using `hmac.compare_digest`.
   - `build_set_cookie_header() -> str` returning `f"{COOKIE_NAME}={self.session_id}; HttpOnly; SameSite=Strict; Path=/"`.

3. **HTTP Request & Response Guards**:
   - `is_loopback_client(client_ip: str) -> bool`: returns `client_ip == "127.0.0.1"`.
   - `is_valid_host_header(host_header: str | None, server_port: int) -> bool`: returns `host_header == f"127.0.0.1:{server_port}"` (blocks DNS rebinding).
   - `validate_mutating_headers(headers, server_port: int, session: SessionManager) -> tuple[bool, int, str]`:
     - Verifies session cookie (`401` if invalid/missing).
     - If `Origin` header is present, it must equal `f"http://127.0.0.1:{server_port}"` (`403` otherwise).
     - If `Sec-Fetch-Site` header is present, it must be in `{"same-origin", "none"}` (`403` otherwise).
     - Verifies `X-CSRF-Token` via `session.verify_csrf` (`403` if missing/invalid).
     - Parses `Content-Length` (`0` if absent; `400` if negative/malformed; `413` if `> MAX_UPLOAD_BYTES`).
   - `SECURITY_HEADERS`:
     - `Content-Security-Policy`: `"default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; font-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"`
     - `X-Frame-Options`: `"DENY"`
     - `X-Content-Type-Options`: `"nosniff"`
     - `Referrer-Policy`: `"no-referrer"`
     - `Cache-Control`: `"no-store"`
     - Emit **zero** `Access-Control-Allow-*` CORS headers.

4. **`SafePathPolicy(repo_root: Path)`**:
   - Stores `self.repo_root = Path(repo_root).resolve()` (raising `SecurityViolationError` if `repo_root` itself is a symlink or does not exist).
   - Helper `_validate_clean_filename(name: str) -> str`: rejects empty strings, whitespace-only strings, `.` or `..`, leading `.` (blocks dotfiles like `.env`, `.keywords_hash`, `.DS_Store`), `/`, `\`, and `\x00`.
   - Helper `_assert_no_symlinks_and_confined(base_dir: Path, target_path: Path) -> Path`: checks `is_symlink()` on every path segment from `self.repo_root` down to `target_path` (including `target_path` itself if it exists), resolves `target_path`, and verifies `resolved.is_relative_to(base_dir.resolve())`. Raises `SecurityViolationError` on any violation.
   - Implement:
     - `resolve_raw_csv(filename: str) -> Path`: validates clean filename, enforces `.csv` suffix (case-insensitive), confines to `repo_root / "data" / "raw"`.
     - `resolve_reference_csv(canonical_name: str) -> Path`: enforces `canonical_name in ALLOWED_REFERENCE_CSVS`, confines to `repo_root / "data" / "reference"`.
     - `resolve_rule_file(rule_id: str) -> Path`: enforces `rule_id in RULE_FILES`, confines `RULE_FILES[rule_id]` to `repo_root / "data" / "reference"`.
     - `resolve_processed_readonly(filename: str) -> Path`: validates clean `.csv` or `.jsonl` filename, confines to `repo_root / "data" / "processed"`.
     - `atomic_write_bytes(target_path: Path, data: bytes) -> None` and `atomic_write_text(target_path: Path, text: str) -> None`: verifies `target_path` is strictly inside `data/raw` or `data/reference` (never `data/processed` or `repo_root`!), creates parent directory if missing, writes via `tempfile.NamedTemporaryFile(dir=target_path.parent, prefix=".tmp_", delete=False)`, flushes + `os.fsync`, atomically replaces via `os.replace(tmp_name, target_path)`, and removes temp file if any exception occurs.

### C. Core Loopback HTTP Server & Lifecycle (`src/ui/server.py`)
1. **Standard Logging Setup (`ensure_ui_logger()`)**:
   - Configure Python's `logging` module so root logger has `FileHandler('pipeline.log')` and `StreamHandler(sys.stdout)` if no handlers are attached yet.
   - Override `BaseHTTPRequestHandler.log_message` to log via `logger.debug(...)` instead of writing to `sys.stderr`.
2. **`FinanceETLHTTPServer(ThreadingHTTPServer)` & `create_ui_server(repo_root: Path, host: str = "127.0.0.1", port: int = 0, idle_timeout_seconds: float = 900.0)`**:
   - Immediately raise `ValueError("Server must bind strictly to 127.0.0.1")` if `host != "127.0.0.1"`.
   - Set `daemon_threads = True` and `allow_reuse_address = True`.
   - Manage `.runtime/ui_server.json` inside `repo_root / ".runtime"` (`os.makedirs(..., mode=0o700, exist_ok=True)` and `os.chmod(..., 0o700)`): write JSON `{"pid": os.getpid(), "host": "127.0.0.1", "port": self.server_port, "bootstrap_token": self.session.bootstrap_token, "started_at": ...}` with file mode `0o600` (`os.open` with `0o600`). Remove `.runtime/ui_server.json` cleanly in `server_close()` (only if its recorded `"pid"` matches `os.getpid()`).
   - Track `last_activity_monotonic = time.monotonic()`, thread-safe `active_sse_clients = 0`, and `job_running_check: Callable[[], bool]` (default `lambda: False`).
   - Start a daemon idle-reaper thread when `idle_timeout_seconds > 0` (polling interval `min(1.0, max(0.05, idle_timeout_seconds / 4.0))`) that calls `self.shutdown()` when `active_sse_clients == 0 and not self.is_job_running() and (time.monotonic() - self.last_activity_monotonic) >= idle_timeout_seconds`.
3. **Routes Implemented in Phase 1**:
   - Every request checks `is_loopback_client` and `is_valid_host_header` first (`403` JSON error on failure, with `SECURITY_HEADERS` applied to **all** responses).
   - `GET /healthz`: returns `200 {"ok": true, "pid": os.getpid()}` (does not require cookie, does not reset idle timer).
   - `GET /launch?token=<tok>`: verifies `session.verify_bootstrap(tok)` (`403` if invalid/missing); sets `Set-Cookie` via `session.build_set_cookie_header()`, updates `last_activity_monotonic`, returns `302 Found` with `Location: /`.
   - `GET /`: requires valid session cookie (`401` otherwise); reads `src/ui/static/index.html`, replaces `{{CSRF_TOKEN}}` with `session.csrf_token`, returns `200 text/html; charset=utf-8`.
   - `GET /static/<asset>`: requires valid session cookie (`401` otherwise); serves only `ALLOWED_STATIC_ASSETS` from `src/ui/static/` (`404` otherwise).
   - `GET /api/session`: requires valid session cookie (`401` otherwise); returns `200 {"authenticated": true, "csrf_token": session.csrf_token, "idle_timeout_seconds": server.idle_timeout_seconds}`.
   - `POST /api/heartbeat`: validates mutating headers (`cookie` + `X-CSRF-Token` + `Origin`/`Sec-Fetch-Site`), updates `last_activity_monotonic`, returns `200 {"ok": true}`.
   - `POST /api/shutdown`: validates mutating headers; if `server.is_job_running()` is `True`, returns `409 {"error": "Cannot shut down while a job is running."}`; otherwise schedules `server.shutdown()` on a background thread and returns `200 {"ok": true, "shutting_down": true}`.
   - Provide `main(argv=None)` CLI (`python -m src.ui.server --port 0 --idle-timeout 900`) handling `SIGINT`/`SIGTERM` cleanly so `server_close()` always runs.

---

## 3. TDD First & Mandatory Security / Edge-Case Assertions

Create `tests/test_ui_security.py` **first** (and iterate until green), covering every single assertion below using `tmp_path` workspaces and ephemeral ports (`port=0`):

1. **Bind Restriction**: `create_ui_server(tmp_path, host="0.0.0.0")` and `host="localhost"` raise `ValueError`.
2. **Runtime State Permissions**: `.runtime` directory mode is `0700`, `.runtime/ui_server.json` mode is `0600`, contains `pid`, `port`, and `bootstrap_token`, and is deleted when the server shuts down.
3. **DNS Rebinding Defense**: `GET /healthz`, `GET /`, and `GET /launch` with `Host: evil.example` or `Host: localhost:<port>` return `403` and include `SECURITY_HEADERS`.
4. **Bootstrap & Cookie Exchange**:
   - `GET /launch` with missing or wrong token returns `403` and no `Set-Cookie`.
   - `GET /launch?token=<valid>` returns `302` with `Location: /` and `Set-Cookie` containing `HttpOnly`, `SameSite=Strict`, and `Path=/`.
5. **Authentication & CSP**:
   - `GET /` and `GET /api/session` without cookie return `401`.
   - With valid cookie, `GET /` returns `200`, injects `<meta name="csrf-token" content="...">`, sets `Content-Security-Policy`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Cache-Control: no-store`, and sets **no** `Access-Control-Allow-Origin` header.
6. **CSRF, Origin & Fetch-Metadata Enforcement**:
   - `POST /api/heartbeat` without `X-CSRF-Token` or with wrong token returns `403`.
   - `POST /api/heartbeat` with `Origin: http://evil.example` returns `403`.
   - `POST /api/heartbeat` with `Sec-Fetch-Site: cross-site` returns `403`.
   - `POST /api/heartbeat` with `Content-Length` exceeding `MAX_UPLOAD_BYTES` returns `413`.
   - `POST /api/heartbeat` with valid cookie + `X-CSRF-Token` + matching `Origin` returns `200`.
7. **`SafePathPolicy` Path Traversal, Dotfile & Symlink Escape**:
   - Rejects `../.env`, `../../etc/passwd`, `sub/file.csv`, `file\x00.csv`, `.env`, `.keywords_hash`, and `rogers.txt` in `resolve_raw_csv`.
   - Rejects `merchant_cache.json` or `Order_History.csv` in `resolve_reference_csv` (only exact 4 canonical names allowed).
   - Rejects unknown `rule_id` (e.g., `"../.env"` or `"merchant_cache"`) in `resolve_rule_file`.
   - Rejects symlinked file in `data/raw/evil.csv -> /etc/hosts` and symlinked `data/raw` directory (`SecurityViolationError`).
   - Rejects `atomic_write_bytes` targeting `data/processed/consolidated_ledger_latest.csv`.
   - Verifies `atomic_write_text` writes UTF-8 cleanly and leaves zero `.tmp_*` files behind.
8. **Shutdown & Idle Reaper**:
   - `POST /api/shutdown` returns `409` when `server.job_running_check = lambda: True`, and shuts down cleanly (`200`) when `False`.
   - Starting a server with `idle_timeout_seconds=0.15` automatically stops `serve_forever()` within `1.5s` when idle, whereas `active_sse_clients = 1` prevents idle shutdown until decremented back to `0`.

---

## 4. Autonomous Verification Gate

Run all of the following commands from the repository root and fix any issues until every check exits `0`:

```bash
# 1. Run new security unit/integration tests
PYTHONPATH=. ./venv/bin/python -m pytest tests/test_ui_security.py -v

# 2. Run the full regression test suite
PYTHONPATH=. ./venv/bin/python -m pytest tests/ -v

# 3. Enforce Rule 10: verify zero print() calls exist anywhere in src/
./venv/bin/python -c "import ast, pathlib, sys; bad=[f'{p}:{n.lineno}' for p in pathlib.Path('src').rglob('*.py') for n in ast.walk(ast.parse(p.read_text())) if isinstance(n, ast.Call) and getattr(n.func, 'id', None) == 'print']; assert not bad, f'Forbidden print() found: {bad}'"

# 4. Enforce Rule 15: non-destructive E2E real-data dry-run check
./run.sh --since-last-register --dry-run
```

Also review `README.md` and `DATA_DICTIONARY.md` per `.agents/AGENTS.md` Rules 6 & 16 (no schema or user-facing CLI changes occurred yet in Phase 1; confirm both remain accurate).

---

## 5. Clean Git Checkpoint

1. Confirm current branch is `feat/visual-interface` (`git branch --show-current`).
2. Inspect `git status` and `git diff`. Do **NOT** stage `data/reference/merchant_cache.json`, `.runtime/`, `pipeline.log`, `.env`, or any files under `data/raw/` or `data/processed/`.
3. Stage **only** the Phase 1 files explicitly:
   ```bash
   git add .gitignore src/ui/__init__.py src/ui/security.py src/ui/server.py src/ui/static/index.html tests/test_ui_security.py
   git diff --cached --stat
   ```
4. Commit cleanly on `feat/visual-interface`:
   ```bash
   git commit -m "feat(ui): add loopback HTTP server, CSRF/Host security, and path confinement"
   ```

---

## 6. Handoff Summary

Output a concise markdown summary listing:
- Branch name and commit hash
- Pass/fail status and test count for `tests/test_ui_security.py` and the full `tests/` suite
- Pass/fail status of the `print()` check and `./run.sh --since-last-register --dry-run`
- Confirmation that Phase 2 (`02_file_intake_inventory_and_ui_shell.md`) is ready to run.
