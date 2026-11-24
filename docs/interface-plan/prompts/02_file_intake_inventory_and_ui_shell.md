# Prompt 02 — Guided File Intake, Live Inventory, Clipboard Utility & Visual Workspace UI

## Role & Execution Mode
You are an autonomous software engineer implementing **Phase 2 of 5** of the Personal Finance ETL Visual Interface on the `feat/visual-interface` Git branch. Execute this entire prompt end-to-end without asking for human input, strictly following Test-Driven Development (TDD) and every project rule in `.agents/AGENTS.md`.

---

## 1. Context & Scope

### Files to Read First
1. `.agents/AGENTS.md` (mandatory rules — especially Rule 1 TDD, Rule 2 Polars, Rule 3 13-column schema, Rule 8 defensive CSV parsing, Rule 10 `logging` only / NO `print()`, Rule 13 `PYTHONPATH=.`, Rule 15 real-data dry-run)
2. `docs/interface-plan/ARCHITECTURE.md` (sections 2, 3, 4, and 5)
3. `DATA_DICTIONARY.md` (exact input/reference/output file schemas)
4. `src/etl.py` (inspect `BANK_PARSERS`, `_detect_parser_by_headers`, `_ci_glob`) and `src/main.py` (inspect `copy_to_macos_clipboard`)
5. `src/ui/security.py` and `src/ui/server.py` (built in Phase 1)
6. `tests/conftest.py`

### Files to Create or Modify in This Step
- **Create**: `src/ui/files.py`
- **Modify**: `src/ui/server.py` (mount `/api/files/inventory`, `/api/files/upload`, `/api/actions/clipboard`)
- **Modify**: `src/ui/static/index.html`
- **Create**: `src/ui/static/styles.css`
- **Create**: `src/ui/static/app.js`
- **Create**: `tests/test_ui_files.py`

### Strictly Out of Scope for This Step
- Do **NOT** touch the `main` branch.
- Do **NOT** modify `src/main.py`, `src/etl.py`, `src/amazon.py`, `run.sh`, or `requirements.txt`.
- Do **NOT** use Python's removed `cgi` module (this environment runs Python 3.13!).
- Do **NOT** implement rule editing (`rules.py`) or subprocess execution (`runner.py`) yet (those belong to Prompt 03; build clean UI containers/controls in `index.html`/`app.js` so Prompt 03 wires their endpoints seamlessly).

---

## 2. Technical Requirements

### A. Guided File Intake, Inventory & Clipboard Service (`src/ui/files.py`)
Use `polars` and defensive CSV parsing (`.agents/AGENTS.md` Rules 2 & 8), standard `logging` (Rule 10 — zero `print()`), and `SafePathPolicy` from `src/ui/security.py`:

1. **Exceptions**:
   - `IntakeValidationError(ValueError)` -> maps to HTTP `422 Unprocessable Entity`.
   - `FileOverwriteConflictError(Exception)` -> maps to HTTP `409 Conflict` (stores `conflict_info: dict`).

2. **`classify_csv_bytes(filename: str, content: bytes) -> dict`**:
   - Validate `filename`: strip any directory prefix client browsers might send (`os.path.basename(filename)`), reject empty names or dotfiles, and enforce `.csv` extension (case-insensitive). If `.zip` is uploaded, raise `IntakeValidationError` instructing the user to unzip Amazon's archive first and upload `Order History.csv` / `Refund Details.csv`.
   - Reject empty `content` (`0` bytes), null bytes (`b"\x00" in content`), or invalid UTF-8 (`content.decode("utf-8-sig")` fails) with `IntakeValidationError`.
   - Inspect the first non-empty CSV row via `csv.reader`. Normalize header set: `{col.strip().lstrip("\ufeff").lower() for col in first_row if col and col.strip()}`.
   - **Reference CSV Detection -> `category="reference"`** (always routes to exact canonical filename in `data/reference/`, even if uploaded as e.g. `Order History (1).csv`):
     - `{"order id", "ship date", "total amount", "product name"}.issubset(headers)` -> `target_filename="Order History.csv"`, `detected_source="Amazon Order History"`
     - `{"order id", "refund date", "refund amount"}.issubset(headers)` -> `target_filename="Refund Details.csv"`, `detected_source="Amazon Refund Details"`
     - `{"category", "jenn mike category"}.issubset(headers)` and `len(first_row) >= 3` -> `target_filename="Jenn Mike Finance Tracker - Categories.csv"`, `detected_source="Allowed Categories Taxonomy"`
     - `{"year month", "date", "transaction details", "amount", "category", "account"}.issubset(headers)` -> `target_filename="Jenn Mike Finance Tracker - Mike Transaction Register.csv"`, `detected_source="Historical Transaction Register"`
   - **Raw Bank CSV Detection -> `category="raw"`**:
     - Sanitize `filename` (keep `[A-Za-z0-9._ ()-]`, collapse spaces, reject leading `.`).
     - Check headered `BANK_PARSERS` (`RogersParser`, `SimpliiParser`, `WSActivitiesParser`, `WSCreditParser` from `src/etl.py`) via `parser.can_parse_headers(headers)`:
       - `RogersParser` -> `detected_source="Rogers Credit Card"`, `account="rogers_cc"`
       - `SimpliiParser` -> `detected_source="Simplii Financial"`, `account="simplii"`
       - `WSActivitiesParser` -> `detected_source="Wealthsimple Chequing"`, `account="wealthsimple_activities"`
       - `WSCreditParser` -> `detected_source="Wealthsimple Credit Card"`, `account="wealthsimple_credit"`
     - Check headerless 5-column CIBC format (`len(first_row) >= 5`):
       - Col 0 parses as `%Y-%m-%d`, `%m/%d/%Y`, or `%Y/%m/%d`; Col 2 or Col 3 (after stripping `$` and `,`) parses as `float`; and either filename matches `cibc*.csv` (case-insensitive) OR Col 4 contains `*` or digits (masked card number like `5223********3915`).
       - If matched and sanitized filename does not start with `cibc` (case-insensitive), set `target_filename = f"cibc_{sanitized_name}"` so `CIBCParser` (`file_pattern = 'cibc*.csv'`) in `src/etl.py` always discovers it! Set `detected_source="CIBC Bank"`, `account="cibc"`.
   - If none match, raise `IntakeValidationError` explaining supported formats (Rogers, Simplii, CIBC, Wealthsimple Custom Activity Statement CSVs, Categories, Transaction Register, Order History, Refund Details).

3. **`save_intake_csv(policy: SafePathPolicy, filename: str, content: bytes, allow_overwrite: bool = False) -> dict`**:
   - Calls `classify_csv_bytes(filename, content)`.
   - Resolves target path via `policy.resolve_raw_csv(target_filename)` or `policy.resolve_reference_csv(target_filename)`.
   - If `target_path.exists()` and not `allow_overwrite`: raise `FileOverwriteConflictError` with `{"error": "File already exists", "category": ..., "target_filename": ..., "detected_source": ..., "existing_size_bytes": stat.st_size, "existing_modified_at": iso_mtime}`.
   - Calls `policy.atomic_write_bytes(target_path, content)` and returns `{ok: True, category, target_filename, detected_source, size_bytes, modified_at, overwritten: bool}`.

4. **`get_data_inventory(policy: SafePathPolicy) -> dict`**:
   - Uses defensive `polars` parsing (`infer_schema_length=0`, stripped column names, `pl.coalesce` date parsing) to return:
     - `raw_files`: sorted list of `.csv` files directly in `data/raw/` (ignoring `.gitkeep` and subdirectories), each with `filename`, `size_bytes`, `modified_at` (ISO-8601), `detected_source`, `recognized: bool`, and `row_count: int` (if recognized by a `BankParser` or `classify_csv_bytes`, else `recognized=False`, `detected_source="Unrecognized CSV (Skipped)"`).
     - `archived_batches_count`: number of subdirectories under `data/raw/archive/` (`0` if absent).
     - `reference_files`: ordered list of the 4 canonical reference CSVs, each with `filename`, `present: bool`, `size_bytes`, `modified_at`, `row_count: int`, and `coverage_note: str` (for `Categories.csv`: `f"{count} allowed categories"`; for Register / Order History / Refund Details: `f"{min_date} to {max_date}"` when dates exist).
     - `latest_output`: metadata for `data/processed/consolidated_ledger_latest.csv` (`present`, `filename`, `size_bytes`, `modified_at`, `row_count`) plus `last_manifest` (last valid JSON line in `data/processed/run_manifest.jsonl`, or `None`).

5. **`recopy_latest_to_clipboard(policy: SafePathPolicy) -> dict`**:
   - Resolves `consolidated_ledger_latest.csv` via `policy.resolve_processed_readonly("consolidated_ledger_latest.csv")`. Raises `FileNotFoundError` if missing.
   - Reads with `pl.read_csv(latest_path, infer_schema_length=0, null_values=[])`, strips column whitespace, and validates exact column order against the 13-column schema in `.agents/AGENTS.md` Rule 3 (raising `IntakeValidationError` if columns do not match).
   - Generates `tsv_bytes = df.write_csv(include_header=False, separator="\t").encode("utf-8")` and runs `subprocess.run(["pbcopy"], input=tsv_bytes, check=True, timeout=5)`.
   - Returns `{"ok": True, "copied_rows": len(df), "filename": "consolidated_ledger_latest.csv", "modified_at": iso_mtime}`.

### B. HTTP Endpoints in `src/ui/server.py`
Add authenticated routes:
- `GET /api/files/inventory` -> `200` JSON from `get_data_inventory(self.server.path_policy)`.
- `POST /api/files/upload`:
  - Validates mutating headers (`cookie`, `X-CSRF-Token`, `Origin`/`Sec-Fetch-Site`, `Content-Length`).
  - Reads `X-Upload-Filename` header (`urllib.parse.unquote`), rejects if missing (`400`), reads exact `content_length` bytes from `self.rfile`, checks `X-Allow-Overwrite: true` (case-insensitive).
  - Returns `200` on save, `409` JSON on `FileOverwriteConflictError`, `422` JSON on `IntakeValidationError` or `SecurityViolationError`.
- `POST /api/actions/clipboard`:
  - Validates mutating headers; returns `200` on success, `404` if `consolidated_ledger_latest.csv` does not exist, `422`/`500` on schema or `pbcopy` failure.

### C. Vanilla Frontend Workspace (`src/ui/static/{index.html,styles.css,app.js}`)
Build a clean, durable, native-macOS-feeling interface with **zero external URLs, fonts, or CDNs**:
1. **Header Bar**: Application title (`Personal Finance ETL`), server status pill, quick-action buttons (`Copy Latest Output to Clipboard`, `Run Test Suite`, `Quit Server`), and tab navigation:
   - Tab 1: **Control Panel** (workflow preset cards, all 10 pipeline flags from `ARCHITECTURE.md` Section 2.1, live equivalent `./run.sh ...` preview box, 5-stage progress stepper, and scrollable execution console — UI elements present now and wired to execution endpoints in Prompt 03).
   - Tab 2: **File Intake & Inventory** (**fully live in this step!**):
     - Drag-and-drop zone + multi-file `<input type="file" accept=".csv" multiple>` picker.
     - Per-file upload result list showing routed destination (`data/raw/...` vs `data/reference/...`) and detected source badge.
     - Native `<dialog>` confirmation modal when `/api/files/upload` returns `409` (`Replace existing <target_filename>? [Replace File] [Skip]`), retrying with `X-Allow-Overwrite: true` on confirm.
     - Live **Staged Raw Bank CSVs** table and **Reference Datasets** table with row counts, date/category coverage, and `Last Updated` timestamps, plus a `Refresh Inventory` button.
   - Tab 3: **Rules & Hints** (clean 3-file editor layout ready for Prompt 03 endpoint wiring).
2. **Security Hygiene in `app.js`**:
   - Read CSRF token from `<meta name="csrf-token">`, attach `X-CSRF-Token` on all `POST`/`PUT` requests, start periodic 30s `/api/heartbeat`, and construct DOM nodes safely with `textContent` (never interpolate filenames or CSV text into `innerHTML`).

---

## 3. TDD First & Mandatory Security / Edge-Case Assertions

Create `tests/test_ui_files.py` **first**, covering:
1. **Auto-Routing All 9 Supported CSV Schemas**:
   - Rogers, Simplii, Wealthsimple Chequing, Wealthsimple Credit -> routed to `data/raw/`.
   - Headerless 5-column CIBC uploaded as `cibc.csv` -> `data/raw/cibc.csv`; uploaded as generic `october_download.csv` -> auto-prefixed to `data/raw/cibc_october_download.csv` and verified parseable by `process_bank_data()`.
   - `Order History (1).csv`, `Refund Details_new.csv`, `Categories_export.csv`, and `Register_copy.csv` -> canonicalized to exact expected filenames in `data/reference/`.
2. **Invalid & Malicious Upload Rejection**:
   - `.zip` archive returns `422` with unzip guidance; `.env` / `../evil.csv` / `.hidden.csv` / binary `\x00` bytes / empty `0`-byte file / unrecognized legacy `Wallet-2026.csv` each return `422` (or `400`) and write **nothing** to `data/raw/` or `data/reference/`.
   - Upload named `rogers_transactions.csv` with bogus headers (`ColA,ColB`) is rejected (`422`) rather than blindly trusted by filename.
3. **Accidental Overwrite Protection (`409` -> Confirm `200`)**:
   - Uploading `Order History.csv` when one already exists returns `409` with existing metadata and leaves original file untouched; re-uploading with `X-Allow-Overwrite: true` atomically replaces it (`200`).
4. **Live Inventory Accuracy**:
   - `GET /api/files/inventory` accurately reports staged raw files, flags any pre-existing unrecognized CSV in `data/raw/` as `recognized: False`, counts `data/raw/archive/*` batches, reports all 4 reference CSVs (including missing ones as `present: False`), and summarizes `consolidated_ledger_latest.csv` + `run_manifest.jsonl`.
5. **Clipboard Re-Copy Utility**:
   - Mock `subprocess.run` in `tests/test_ui_files.py` (do not overwrite system clipboard during tests!): verify `POST /api/actions/clipboard` returns `404` when `consolidated_ledger_latest.csv` is missing, `422` if schema columns are tampered with, and `200` with exact headerless tab-separated UTF-8 bytes passed to `pbcopy` (including proper handling of commas inside `Transaction Details`).
6. **Frontend Static Delivery**:
   - Authenticated `GET /`, `GET /static/styles.css`, and `GET /static/app.js` return `200` with CSP headers and contain zero external `http://` or `https://` asset URLs.

---

## 4. Autonomous Verification Gate

Run all commands from the repository root and fix any failures before proceeding:

```bash
# 1. Run Phase 2 file intake, inventory & clipboard tests
PYTHONPATH=. ./venv/bin/python -m pytest tests/test_ui_files.py -v

# 2. Run full test suite (all existing ETL/Amazon tests + Phase 1 & Phase 2 UI tests)
PYTHONPATH=. ./venv/bin/python -m pytest tests/ -v

# 3. Enforce Rule 10: verify zero print() calls in src/
./venv/bin/python -c "import ast, pathlib; bad=[f'{p}:{n.lineno}' for p in pathlib.Path('src').rglob('*.py') for n in ast.walk(ast.parse(p.read_text())) if isinstance(n, ast.Call) and getattr(n.func, 'id', None) == 'print']; assert not bad, f'Forbidden print() found: {bad}'"

# 4. Enforce Rule 15: non-destructive E2E real-data dry-run check
./run.sh --since-last-register --dry-run
```

Review `README.md` and `DATA_DICTIONARY.md` per `.agents/AGENTS.md` Rules 6 & 16 to confirm no input/output schemas drifted.

---

## 5. Clean Git Checkpoint

1. Confirm branch is `feat/visual-interface`.
2. Check `git status` and `git diff` — never stage `data/reference/merchant_cache.json`, `.runtime/`, `pipeline.log`, `.env`, or `data/` files.
3. Stage **only** Phase 2 files:
   ```bash
   git add src/ui/files.py src/ui/server.py src/ui/static/index.html src/ui/static/styles.css src/ui/static/app.js tests/test_ui_files.py
   git diff --cached --stat
   ```
4. Commit cleanly:
   ```bash
   git commit -m "feat(ui): add guided CSV intake router, live Polars inventory, clipboard utility, and UI workspace"
   ```

---

## 6. Handoff Summary

Output a concise markdown summary with:
- Branch name and commit hash
- Test counts and pass/fail results for `tests/test_ui_files.py` and full `tests/`
- Pass/fail status of `print()` audit and `./run.sh --since-last-register --dry-run`
- Confirmation that Phase 3 (`03_rules_editor_and_live_execution.md`) is ready to run.
