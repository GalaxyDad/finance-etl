# Prompt 03 — Rule & Hint Editor, Pipeline Progress Hooks & Live SSE Execution

## Role & Execution Mode
You are an autonomous software engineer implementing **Phase 3 of 5** of the Personal Finance ETL Visual Interface on the `feat/visual-interface` Git branch. Execute this entire prompt end-to-end without asking for human input, strictly following Test-Driven Development (TDD) and every project rule in `.agents/AGENTS.md`.

---

## 1. Context & Scope

### Files to Read First
1. `.agents/AGENTS.md` (mandatory rules — especially Rule 1 TDD, Rule 4/9 Gemini API config preservation, Rule 10 `logging` only / NO `print()`, Rule 11 chunking, Rule 13 `PYTHONPATH=.`, Rule 15 real-data dry-run)
2. `docs/interface-plan/ARCHITECTURE.md` (sections 2, 3, 4, and 5)
3. `src/main.py` and `src/etl.py` (inspect `_load_text_config`, `check_and_update_keywords_hash`, `call_gemini_categorization`, `setup_logger`, and all 10 CLI flags)
4. `src/ui/security.py`, `src/ui/files.py`, `src/ui/server.py`, and `src/ui/static/{index.html,styles.css,app.js}`

### Files to Create or Modify in This Step
- **Create**: `src/ui/rules.py`
- **Create**: `src/ui/runner.py`
- **Modify**: `src/main.py` (idempotent `setup_logger()` + opt-in `FINANCE_ETL_PROGRESS_FD` `ProgressEmitter` hooks — zero CLI output changes!)
- **Modify**: `src/etl.py` (optional `progress_callback=None` parameter on `call_gemini_categorization()` for 50-item batch progress — do **NOT** touch Gemini model names, prompts, or `config`!)
- **Modify**: `src/ui/server.py` (wire rules, pipeline/test runner, job status, and SSE `/api/jobs/stream`)
- **Modify**: `src/ui/static/index.html`, `src/ui/static/styles.css`, `src/ui/static/app.js` (wire presets, all 10 flags, live stage tracker, SSE log viewer, `Run Test Suite`, and 3-file Rule & Hint editor)
- **Create**: `tests/test_ui_rules_and_runner.py`

### Strictly Out of Scope for This Step
- Do **NOT** touch the `main` branch.
- Do **NOT** modify `src/amazon.py`, `run.sh`, or `requirements.txt`.
- Do **NOT** alter Gemini model names (`gemini-3.6-flash` fallback chain), prompt wording, or sampling parameters in `src/etl.py` (`.agents/AGENTS.md` Rules 4, 5, 9).

---

## 2. Technical Requirements

### A. In-App Rule & Hint Management (`src/ui/rules.py`)
Manage the 3 text configuration files in `data/reference/` via `SafePathPolicy.resolve_rule_file(rule_id)`:
- `category_hints` -> `category_hints.txt`
- `personal_keywords` -> `personal_soft_filter_keywords.txt`
- `personal_exclusions` -> `personal_soft_filter_exclusions.txt`

1. **Template Initialization & Parsing**:
   - If a rule file does not exist yet on read, auto-create it atomically with the exact default `#` comment header lines used in `src/main.py`.
   - Active entries are parsed identically to `_load_text_config` in `src/main.py`: `[line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]`.
2. **`list_rules(policy)` & `get_rule(policy, rule_id)`**:
   - Return metadata (`rule_id`, `filename`, `title`, `description`, `content`, `active_count`, `modified_at`) plus `cached_merchants_count` (count of keys in `data/reference/merchant_cache.json` via `load_merchant_cache`, or `0` if absent).
3. **`save_rule(policy, rule_id: str, content: str) -> dict`**:
   - Validate `rule_id` via `policy.resolve_rule_file(rule_id)` (raises `KeyError` -> `404` if unknown).
   - Validate `isinstance(content, str)`, `\x00` not in `content`, and `len(content.encode("utf-8")) <= 256 * 1024` (`ValueError` -> `400` otherwise).
   - Normalize `\r\n` / `\r` -> `\n` and ensure trailing `\n` when non-empty.
   - Snapshot sorted active lines across all 3 rule files **before** saving vs **after** saving.
   - Atomically write updated file via `policy.atomic_write_text(target_path, normalized_content)`.
   - **Cache Invalidation Guarantee**: If the combined sorted active rule sets changed OR if `check_and_update_keywords_hash(str(reference_dir), personal_keywords, exclusion_keywords, category_hints)` reports a hash change:
     - Delete `data/reference/merchant_cache.json` if it exists AND ensure `check_and_update_keywords_hash(...)` writes the new `.keywords_hash` so both immediate `--dry-run` previews and full runs see the invalidated cache!
     - Conversely, if only `#` comments, blank lines, or rule ordering changed (sorted active sets identical and `.keywords_hash` matches), preserve `merchant_cache.json` (`cache_invalidated = False`).
   - Return `{"ok": True, "rule_id": rule_id, "filename": ..., "active_count": ..., "cache_invalidated": bool, "cached_merchants_count": ..., "modified_at": ...}`.

### B. Opt-In Pipeline Progress Hooks (`src/main.py` & `src/etl.py`)
1. **Idempotent `setup_logger()` (`src/main.py`)**:
   - Guard handler attachment (`if not logger.handlers:`) so `FileHandler('pipeline.log')` and `StreamHandler(sys.stdout)` are never duplicated.
2. **`ProgressEmitter` (`src/main.py`)**:
   - Reads `os.environ.get("FINANCE_ETL_PROGRESS_FD")`. When unset or empty, `emit(...)` does nothing (`return`) — CLI output to `stdout` and `pipeline.log` remains **100% unchanged**.
   - When set to a valid integer FD, writes UTF-8 JSON lines (`os.write(fd, (json.dumps(event) + "\n").encode("utf-8"))`) wrapped in `try/except OSError: pass`.
   - Emit structured events (`{"event": "stage", "stage": <name>, "status": <state>, "detail": <str>, ...}`) across the 5 stages:
     1. `extract`: `running` -> `completed` (include row count & `max_reg_date`; if `len(raw_df) == 0` after extraction or date filtering, mark `extract` `completed` with 0 rows and mark remaining stages `skipped` before returning).
     2. `amazon`: `running` -> `completed` (include post-expansion row count & personal profile count).
     3. `categorize`:
        - On `--dry-run`: emit `categorize`, `validate`, and `export` with `status="skipped"` (include `uncached_count` API calls needed on `categorize`) before returning.
        - On full run: emit `categorize` `running`; inside `call_gemini_categorization(..., progress_callback=None)` in `src/etl.py`, invoke `progress_callback(batch_current=idx + 1, batch_total=total_batches, batch_size=len(chunk))` at the start of each 50-merchant chunk so `ProgressEmitter` emits `{"event": "stage", "stage": "categorize", "status": "running", "batch_current": k, "batch_total": n, "detail": f"Batch {k} of {n} ({len(chunk)} merchants)"}`, followed by `status="completed"` when `call_gemini_categorization` returns!
     4. `validate`: `running` -> `completed` (if `is_valid`) or `warning` / `failed` (if `not is_valid` — `failed` when `--abort-on-validation-failure` is set).
     5. `export`: if `--abort-on-validation-failure and not is_valid`, emit `status="aborted"` before `sys.exit(1)`; otherwise emit `running` -> `completed` once CSVs, clipboard, manifest, cleanup, and optional `--archive-raw` finish.

### C. Single-Flight `JobRunner` & Strict Input Validator (`src/ui/runner.py`)
1. **`validate_pipeline_options(payload: dict) -> tuple[list[str], str]`**:
   - Must be a `dict`; reject any key outside `{"dry_run", "no_cache", "keep_last", "date_from", "date_to", "since_last_register", "lookback_days", "no_clipboard", "archive_raw", "abort_on_validation_failure"}` with `ValueError`.
   - Validate boolean fields with strict `isinstance(val, bool)`.
   - Validate `keep_last` (`not isinstance(v, bool) and isinstance(v, int) and 1 <= v <= 100`, default `3`) and `lookback_days` (`not isinstance(v, bool) and isinstance(v, int) and 0 <= v <= 365`, default `0`).
   - Validate `date_from` and `date_to` (if non-empty/non-null: exact `YYYY-MM-DD` matching `^\d{4}-\d{2}-\d{2}$` and valid calendar date via `datetime.strptime`; if both present, enforce `date_from <= date_to`).
   - Build exact `cli_args: list[str]` and equivalent preview string `"./run.sh" + (" " + " ".join(cli_args) if cli_args else "")`.
2. **`JobRunner(repo_root: Path, python_executable: str = sys.executable)`**:
   - Enforces single-flight execution via `threading.Lock` (`JobBusyError` -> `409` if a job is already running).
   - Supports two closed-enum jobs (`shell=False` always, `cwd=str(repo_root)`, `env={**os.environ, "PYTHONPATH": str(repo_root), "PYTHONUNBUFFERED": "1"}`):
     - `start_pipeline(payload: dict)`: creates `r_fd, w_fd = os.pipe()`, passes `pass_fds=(w_fd,)` and `env["FINANCE_ETL_PROGRESS_FD"] = str(w_fd)` to `[python_executable, "-u", "src/main.py", *cli_args]`, closes `w_fd` in parent, and reads `stdout` (merged `stderr=subprocess.STDOUT`) and `r_fd` in daemon reader threads.
     - `start_tests()`: runs `[python_executable, "-m", "pytest", "tests/", "-v"]`.
   - Maintains current/most-recent job snapshot (`job_id`, `job_type`, `running`, `started_at`, `finished_at`, `exit_code`, `cli_preview`, `stages` map, and bounded event history up to 5,000 items) plus subscriber queues (`subscribe()` returning `(history_snapshot, live_queue)` and `unsubscribe(live_queue)`) for SSE clients.

### D. Server Routes & Frontend Integration (`src/ui/server.py`, `src/ui/static/*`)
1. **Mount Routes in `src/ui/server.py`**:
   - Connect `server.job_runner = JobRunner(...)` and `server.job_running_check = lambda: server.job_runner.is_running`.
   - `GET /api/rules`, `GET /api/rules/<rule_id>`, `PUT /api/rules/<rule_id>`
   - `POST /api/jobs/pipeline` (`202` on start, `400` on `ValueError`, `409` on `JobBusyError`)
   - `POST /api/jobs/tests` (`202` on start, `409` on `JobBusyError`)
   - `GET /api/jobs/status` (`200`)
   - `GET /api/jobs/stream`: authenticated `text/event-stream` SSE endpoint; increments `server.active_sse_clients` in `try` and decrements in `finally`; replays buffered events for the current/latest job, streams live `stage`, `log`, and `status` events (`event: <type>\ndata: <json>\n\n`), and sends `: ping\n\n` keepalives every 15s until client disconnects.
2. **Frontend Wiring (`app.js`, `index.html`, `styles.css`)**:
   - Wire workflow presets:
     - **Incremental Dry-Run Preview**: `since_last_register=true, lookback_days=3, dry_run=true`
     - **Full Incremental Run**: `since_last_register=true, lookback_days=3, dry_run=false`
     - **Full Staged Ledger Run**: all defaults (`dry_run=false, since_last_register=false`)
     - **Custom Date Range**: clears `since_last_register`, focuses `date_from`
   - Update live `./run.sh ...` preview whenever any flag changes; clarify when `date_from` overrides `since_last_register`.
   - Connect `EventSource('/api/jobs/stream')` to update the 5 stage cards + progress indicator, stream color-coded log lines (`[FLAG]` / `WARNING` / `ERROR` / `[SUCCESS]` / `[DRY-RUN]` / review digest headers) with auto-scroll and text filter, refresh inventory automatically after a job completes, wire `Run Test Suite`, and wire the 3-tab Rule & Hint editor with active rule count + cache-invalidation notification banner.

---

## 3. TDD First & Mandatory Security / Edge-Case Assertions

Create `tests/test_ui_rules_and_runner.py` **first**, covering:
1. **Rule Editor & Cache Invalidation Parity**:
   - Reading missing rule files auto-generates templates; `GET /api/rules/invalid_id` returns `404`; null bytes or non-JSON payloads on `PUT` return `400`.
   - Editing active lines in `category_hints`, `personal_keywords`, or `personal_exclusions` deletes `merchant_cache.json`, updates `.keywords_hash`, and returns `cache_invalidated: True`.
   - Editing only `#` comments or reordering existing lines preserves `merchant_cache.json` and returns `cache_invalidated: False`.
2. **`validate_pipeline_options` Input Hardening**:
   - Rejects unknown keys (`{"shell_cmd": "whoami"}`), flag injection in dates (`"2026-01-01; rm -rf /"`), impossible calendar dates (`"2026-02-30"`), `date_from > date_to`, boolean passed as `keep_last=True`, `keep_last=0`, and `lookback_days=-1`.
3. **`ProgressEmitter` Lifecycle & Strict CLI Output Parity**:
   - Running `src/main.py` with `FINANCE_ETL_PROGRESS_FD` **unset** produces clean `stdout` containing zero JSON stage objects.
   - Running with `FINANCE_ETL_PROGRESS_FD` set emits ordered stage events for: (a) `--dry-run` (`extract` & `amazon` `completed`, `categorize`/`validate`/`export` `skipped`), (b) multi-chunk `call_gemini_categorization` (`batch_current=1, batch_total=2` then `2/2` with >50 mocked uncached merchants), and (c) `--abort-on-validation-failure` (`export` `aborted`, exit code `1`).
4. **`JobRunner` Concurrency & Live SSE Streaming**:
   - Starting a second job while one is active returns `409 Conflict` (`POST /api/jobs/pipeline` and `POST /api/shutdown`).
   - Triggering a dry-run via `POST /api/jobs/pipeline` and reading `GET /api/jobs/stream` delivers `stage`, `log` (including `PRE-FLIGHT ACCOUNT COVERAGE` and `[DRY-RUN]`), and terminal `status` (`running: False, exit_code: 0`) events cleanly, and `active_sse_clients` returns to `0` after disconnect.

---

## 4. Autonomous Verification Gate

Run all commands from the repository root and fix any failures before finishing:

```bash
# 1. Run Phase 3 rules, progress hooks, runner & SSE tests
PYTHONPATH=. ./venv/bin/python -m pytest tests/test_ui_rules_and_runner.py -v

# 2. Run full regression suite
PYTHONPATH=. ./venv/bin/python -m pytest tests/ -v

# 3. Enforce Rule 10: verify zero print() calls in src/
./venv/bin/python -c "import ast, pathlib; bad=[f'{p}:{n.lineno}' for p in pathlib.Path('src').rglob('*.py') for n in ast.walk(ast.parse(p.read_text())) if isinstance(n, ast.Call) and getattr(n.func, 'id', None) == 'print']; assert not bad, f'Forbidden print() found: {bad}'"

# 4. Enforce Rule 15: non-destructive E2E real-data dry-run check
./run.sh --since-last-register --dry-run
```

Review `README.md` and `DATA_DICTIONARY.md` per `.agents/AGENTS.md` Rules 6 & 16.

---

## 5. Clean Git Checkpoint

1. Confirm branch is `feat/visual-interface`.
2. Inspect `git status` and `git diff` — do **NOT** stage `data/reference/merchant_cache.json`, `.runtime/`, `pipeline.log`, `.env`, or `data/` files.
3. Stage **only** Phase 3 files:
   ```bash
   git add src/main.py src/etl.py src/ui/rules.py src/ui/runner.py src/ui/server.py src/ui/static/index.html src/ui/static/styles.css src/ui/static/app.js tests/test_ui_rules_and_runner.py
   git diff --cached --stat
   ```
4. Commit cleanly:
   ```bash
   git commit -m "feat(ui): add rule editor with cache sync, progress pipe hooks, and live SSE job runner"
   ```

---

## 6. Handoff Summary

Output a concise markdown summary with:
- Branch name and commit hash
- Test counts and pass/fail status for `tests/test_ui_rules_and_runner.py` and full `tests/`
- Pass/fail status of `print()` audit and `./run.sh --since-last-register --dry-run`
- Confirmation that Phase 4 (`04_macos_launcher_and_lifecycle.md`) is ready to run.
