# Prompt 04 — Frictionless macOS `.app` Launcher & `ui.sh` Lifecycle Wrapper

## Role & Execution Mode
You are an autonomous software engineer implementing **Phase 4 of 5** of the Personal Finance ETL Visual Interface on the `feat/visual-interface` Git branch. Execute this entire prompt end-to-end without asking for human input, strictly following Test-Driven Development (TDD) and every project rule in `.agents/AGENTS.md`.

---

## 1. Context & Scope

### Files to Read First
1. `.agents/AGENTS.md` (mandatory rules — especially Rule 1 TDD, Rule 7 Git branching, Rule 10 `logging` only in `src/`, Rule 13 `PYTHONPATH=.`, Rule 15 real-data dry-run)
2. `docs/interface-plan/ARCHITECTURE.md` (Section 6: macOS Launch & Lifecycle Design)
3. `run.sh` (verify how CLI wrapper works — must remain **100% untouched**)
4. `src/ui/server.py` and `src/ui/security.py`

### Files to Create or Modify in This Step
- **Create**: `ui.sh` (executable `chmod 755` lifecycle launcher)
- **Create**: `scripts/macos_app.sh` (executable `chmod 755` installer/uninstaller for `Finance ETL.app`)
- **Modify** *(only if needed for clean CLI flag/signal handling)*: `src/ui/server.py`
- **Create**: `tests/test_macos_launcher.py`

### Strictly Out of Scope for This Step
- Do **NOT** touch the `main` branch.
- Do **NOT** modify `run.sh`, `src/main.py`, `src/etl.py`, `src/amazon.py`, or `requirements.txt`.
- During automated tests, do **NOT** install into or delete from the user's real `~/Applications` directory or stop a user's unrelated processes — always pass `--dest <tmp_path>` and isolated `--runtime-dir` / workspace paths in tests!

---

## 2. Technical Requirements

### A. Server Runtime Directory Configurability (`src/ui/server.py`)
Ensure `python -m src.ui.server` accepts:
- `--repo-root <path>` (optional, defaults to repository root)
- `--port <int>` (optional, defaults to `0` ephemeral port)
- `--idle-timeout <float>` (optional, defaults to `900` seconds = 15 minutes)
Verify `SIGINT` and `SIGTERM` trigger graceful shutdown (`server.shutdown()` + `server.server_close()`) so `.runtime/ui_server.json` is reliably removed on `--stop`.

### B. Zero-Friction CLI & Background Lifecycle Wrapper (`ui.sh`)
Create `ui.sh` (`#!/usr/bin/env bash`, `set -euo pipefail`, `chmod +x`):

1. **Supported Flags**:
   - `./ui.sh` (default): starts background UI server if not already live (or reuses existing live instance) and opens `http://127.0.0.1:<port>/launch?token=<bootstrap_token>` via `/usr/bin/open`.
   - `--no-open`: starts/reuses the server and outputs status without calling `/usr/bin/open` (essential for headless tests and health checks).
   - `--status`: checks `.runtime/ui_server.json` + PID liveness + `/healthz` (`Host: 127.0.0.1:<port>`); exits `0` with running URL/PID info if live, or exits `1` stating server is stopped.
   - `--stop`: reads `.runtime/ui_server.json`, verifies PID belongs to a live server responding on `/healthz` (or `kill -0`), sends `SIGTERM`, waits up to 3 seconds for process termination, removes any leftover `.runtime/ui_server.json`, and exits `0` (idempotent if already stopped).
   - `--port <int>` and `--idle-timeout <seconds>` and `--repo-root <dir>` (for isolated testing).

2. **Environment & Single-Instance Discovery**:
   - Automatically `cd` to repository root (or `--repo-root`), locate `./venv/bin/python` (if missing, allow override via `FINANCE_ETL_PYTHON` env var for tests, otherwise exit non-zero with clear setup instructions).
   - Use an inline `"$PYTHON_BIN" -c ...` helper (no `jq` or `curl` shell quirks!) to read `.runtime/ui_server.json`, probe `http://127.0.0.1:<port>/healthz` with `Host: 127.0.0.1:<port>`, and print the `/launch?token=...` URL.
   - **Cold Start**: Spawn `"$PYTHON_BIN" -m src.ui.server --repo-root "$TARGET_ROOT" --port "$PORT" --idle-timeout "$IDLE_TIMEOUT"` in a detached session (`start_new_session=True` or backgrounded `nohup ... >/dev/null 2>&1 &`) so **zero terminal windows remain attached**, then poll up to 4 seconds (every 50ms) until `.runtime/ui_server.json` exists and `/healthz` returns `200`.

### C. Native macOS Application Bundle Manager (`scripts/macos_app.sh`)
Create `scripts/macos_app.sh` (`#!/usr/bin/env bash`, `set -euo pipefail`, `chmod +x`):

1. **Subcommands**:
   - `./scripts/macos_app.sh install [--dest <dir>]` (default `<dir>` is `"$HOME/Applications"`):
     - Creates `<dest>/Finance ETL.app/Contents/MacOS` and `<dest>/Finance ETL.app/Contents/Resources`.
     - Writes valid XML `<dest>/Finance ETL.app/Contents/Info.plist`:
       - `CFBundleName` / `CFBundleDisplayName`: `Finance ETL`
       - `CFBundleIdentifier`: `local.finance-etl.ui`
       - `CFBundleVersion` / `CFBundleShortVersionString`: `1.0.0`
       - `CFBundlePackageType`: `APPL`
       - `CFBundleExecutable`: `finance-etl-launcher`
       - `LSUIElement`: `<true/>` (runs launcher silently without Terminal.app or a bouncing unresponsive Dock icon)
       - `NSHighResolutionCapable`: `<true/>`
     - Writes executable (`chmod 755`) `<dest>/Finance ETL.app/Contents/MacOS/finance-etl-launcher`:
       - Sets standard macOS `PATH="/usr/bin:/bin:/usr/sbin:/sbin"`.
       - Invokes `"<canonical_repo_root>/ui.sh"` (passing through `FINANCE_ETL_NO_OPEN=1` -> `--no-open` if set during tests!).
       - Captures errors and displays a native macOS alert dialog via `/usr/bin/osascript` if startup fails (unless `FINANCE_ETL_HEADLESS=1` is set in tests).
   - `./scripts/macos_app.sh uninstall [--dest <dir>]`:
     - Calls `"<repo_root>/ui.sh" --stop` (ignoring if already stopped).
     - Verifies target bundle path ends strictly with `/Finance ETL.app` and is not a symlink outside `<dest>`, then removes `<dest>/Finance ETL.app`.
   - `./scripts/macos_app.sh status [--dest <dir>]`:
     - Reports whether `<dest>/Finance ETL.app` is installed and delegates server status check to `ui.sh --status || true`.

---

## 3. TDD First & Mandatory Security / Edge-Case Assertions

Create `tests/test_macos_launcher.py` **first**, using `tmp_path` so every test is 100% isolated:

1. **Cold Start, `.runtime` Permissions & Readiness (`ui.sh --no-open`)**:
   - Running `./ui.sh --repo-root <tmp_repo> --no-open --idle-timeout 30` starts the detached background server in `<2s`, creates `0600` `.runtime/ui_server.json`, and responds `200` on `/healthz` and `302` on `/launch?token=<bootstrap_token>`.
2. **Single-Instance Reuse (No Duplicate Processes)**:
   - Running `./ui.sh --repo-root <tmp_repo> --no-open` a second time while live reuses the **exact same `pid` and `port`** without spawning a duplicate Python process.
3. **Status & Clean Idempotent Stop (`ui.sh --status` & `ui.sh --stop`)**:
   - `--status` exits `0` when running and `1` after `--stop`.
   - `--stop` terminates the PID cleanly, deletes `.runtime/ui_server.json`, and running `--stop` again when already stopped still exits `0`.
4. **Stale `.runtime/ui_server.json` Recovery**:
   - Pre-writing a dead/stale PID (`999999`) and closed port into `.runtime/ui_server.json` and running `./ui.sh --repo-root <tmp_repo> --no-open` automatically replaces the stale file and boots a healthy server.
5. **Automatic Idle Shutdown**:
   - Starting via `./ui.sh --repo-root <tmp_repo> --no-open --idle-timeout 0.4` automatically exits and removes `.runtime/ui_server.json` within `2.5s` of inactivity.
6. **macOS `.app` Bundle Install, `plutil` Validation, Launcher Execution & Uninstall**:
   - `./scripts/macos_app.sh install --dest <tmp_apps>` creates `<tmp_apps>/Finance ETL.app`.
   - `/usr/bin/plutil -lint "<tmp_apps>/Finance ETL.app/Contents/Info.plist"` exits `0` (`OK`).
   - Executing `<tmp_apps>/Finance ETL.app/Contents/MacOS/finance-etl-launcher` (with `FINANCE_ETL_NO_OPEN=1` and isolated repo/stop cleanup in `finally`) boots/reuses the server cleanly without opening a browser or Terminal window.
   - `./scripts/macos_app.sh uninstall --dest <tmp_apps>` stops the server and removes `<tmp_apps>/Finance ETL.app` completely.
7. **`run.sh` Backward Compatibility**:
   - Verify `git diff run.sh` is empty and `./run.sh --since-last-register --dry-run` exits `0`.

---

## 4. Autonomous Verification Gate

Run all commands from the repository root and fix any failures before finishing:

```bash
# 1. Run Phase 4 macOS launcher & lifecycle tests
PYTHONPATH=. ./venv/bin/python -m pytest tests/test_macos_launcher.py -v

# 2. Run full regression suite
PYTHONPATH=. ./venv/bin/python -m pytest tests/ -v

# 3. Enforce Rule 10: verify zero print() calls in src/
./venv/bin/python -c "import ast, pathlib; bad=[f'{p}:{n.lineno}' for p in pathlib.Path('src').rglob('*.py') for n in ast.walk(ast.parse(p.read_text())) if isinstance(n, ast.Call) and getattr(n.func, 'id', None) == 'print']; assert not bad, f'Forbidden print() found: {bad}'"

# 4. Validate shell script syntax
bash -n ui.sh && bash -n scripts/macos_app.sh && bash -n run.sh

# 5. Enforce Rule 15: non-destructive E2E real-data dry-run check
./run.sh --since-last-register --dry-run
```

Review `README.md` and `DATA_DICTIONARY.md` per `.agents/AGENTS.md` Rules 6 & 16 (full user documentation polish follows immediately in Phase 5).

---

## 5. Clean Git Checkpoint

1. Confirm branch is `feat/visual-interface`.
2. Ensure no background test servers remain running (`./ui.sh --stop` if `.runtime/ui_server.json` exists) and inspect `git status` / `git diff`.
3. Stage **only** Phase 4 files:
   ```bash
   git add ui.sh scripts/macos_app.sh src/ui/server.py tests/test_macos_launcher.py
   git diff --cached --stat
   ```
4. Commit cleanly:
   ```bash
   git commit -m "feat(ui): add macOS Finance ETL.app bundle installer and ui.sh lifecycle wrapper"
   ```

---

## 6. Handoff Summary

Output a concise markdown summary with:
- Branch name and commit hash
- Test counts and pass/fail status for `tests/test_macos_launcher.py` and full `tests/`
- Pass/fail status of `plutil`, `bash -n`, `print()` check, and `./run.sh --since-last-register --dry-run`
- Confirmation that Phase 5 (`05_e2e_verification_and_docs_polish.md`) is ready to run.
