# Prompt 05 — Comprehensive E2E Verification, Policy Audit & Evergreen Documentation

## Role & Execution Mode
You are an autonomous software engineer implementing **Phase 5 of 5 (Final Phase)** of the Personal Finance ETL Visual Interface on the `feat/visual-interface` Git branch. Execute this entire prompt end-to-end without asking for human input, strictly following Test-Driven Development (TDD) and every project rule in `.agents/AGENTS.md`.

---

## 1. Context & Scope

### Files to Read First
1. `.agents/AGENTS.md` (verify compliance with **all 16 project rules**)
2. `docs/interface-plan/ARCHITECTURE.md`
3. `README.md` and `DATA_DICTIONARY.md`
4. `requirements.txt`, `run.sh`, `ui.sh`, `scripts/macos_app.sh`
5. `src/main.py`, `src/etl.py`, `src/amazon.py`, and all modules in `src/ui/`

### Files to Create or Modify in This Step
- **Create**: `tests/test_ui_e2e.py`
- **Modify**: `README.md` (comprehensive, clear documentation of the Visual Interface, macOS `.app` launcher, workflows, and security model)
- **Modify**: `DATA_DICTIONARY.md` (evergreen update documenting auxiliary reference/manifest artifacts while keeping all input/output schemas accurate)
- **Modify** *(only if E2E testing reveals any bug or polish item)*: `src/ui/*`

### Strictly Out of Scope for This Step
- Do **NOT** touch or merge into `main`.
- Do **NOT** add third-party UI dependencies to `requirements.txt`.
- Do **NOT** alter the 13-column consolidated ledger output schema (`.agents/AGENTS.md` Rule 3).

---

## 2. Technical Requirements

### A. Comprehensive End-to-End Integration & Policy Audit Suite (`tests/test_ui_e2e.py`)
Write an end-to-end integration test suite that boots a real `FinanceETLHTTPServer` against an isolated workspace copy (with `src/` available and isolated `data/raw`, `data/reference`, `data/processed`, `.runtime`) and exercises the **complete real user workflow** over loopback HTTP + SSE without external network calls:

1. **Security & Static Asset Audit**:
   - Verify unauthenticated `GET /` -> `401`, bad `Host` -> `403`, valid `GET /launch?token=<tok>` -> `302` + `SameSite=Strict; HttpOnly` cookie.
   - Fetch `/`, `/static/styles.css`, and `/static/app.js`; assert all return `200`, include strict `Content-Security-Policy`, and contain **zero** external `http://` or `https://` URLs (excluding harmless XML/SVG namespaces if any).
2. **Full Guided File Intake Journey**:
   - Upload realistic mock CSVs via `POST /api/files/upload` for Rogers CC, Simplii, headerless 5-column CIBC (with generic filename to verify `cibc_` auto-prefixing), Wealthsimple Chequing, Wealthsimple Credit, `Categories.csv`, `Mike Transaction Register.csv`, `Order History.csv` (matching an Amazon charge on Rogers CC), and `Refund Details.csv`.
   - Re-upload `Order History.csv` without `X-Allow-Overwrite` -> assert `409 Conflict`; re-upload with `X-Allow-Overwrite: true` -> assert `200`.
   - Query `GET /api/files/inventory` -> assert all 5 raw files are staged and `recognized: True`, and all 4 reference CSVs are `present: True` with accurate row/category/date summaries.
3. **In-App Rule Update & Cache Invalidation**:
   - Seed a dummy `merchant_cache.json` in `data/reference/`, then `PUT /api/rules/category_hints` and `PUT /api/rules/personal_keywords` -> assert `cache_invalidated == True` and `merchant_cache.json` was removed.
4. **Live Dry-Run Preview via `POST /api/jobs/pipeline` + SSE**:
   - Trigger `{"dry_run": True, "since_last_register": True, "lookback_days": 2}` and consume `GET /api/jobs/stream` until completion (`exit_code == 0`).
   - Assert stage progression (`extract` -> `amazon` completed; `categorize`, `validate`, `export` skipped) and verify `[DRY-RUN]` merchant cache breakdown appears in streamed logs.
5. **Full Offline Cached Pipeline Execution + 13-Column Ledger Export + `--archive-raw`**:
   - Populate `data/reference/merchant_cache.json` (with valid categories from `Categories.csv` for every normalized merchant in the workspace) and synchronize `.keywords_hash` via `check_and_update_keywords_hash` so `src/main.py` hits 100% cache and skips external Gemini network calls while executing 100% of `process_bank_data`, `AmazonProcessor`, `call_gemini_categorization`, `format_output`, `validate_pipeline`, `log_review_digest`, CSV export, `run_manifest.jsonl`, and `--archive-raw`.
   - Trigger `{"dry_run": False, "since_last_register": True, "lookback_days": 2, "no_clipboard": True, "archive_raw": True, "abort_on_validation_failure": True}` via `POST /api/jobs/pipeline` and stream SSE until `exit_code == 0`.
   - Verify:
     - All 5 stages (`extract`, `amazon`, `categorize`, `validate`, `export`) reach `status == "completed"`.
     - `data/processed/consolidated_ledger_latest.csv` exists, has exact 13 columns in exact order (`.agents/AGENTS.md` Rule 3), expands the Amazon shipment into product rows with `Note == "Amazon"`, and reverses signs properly (expenses positive, income negative).
     - `data/processed/run_manifest.jsonl` has `validation_passed: True`.
     - `data/raw/` CSVs were archived cleanly into `data/raw/archive/<timestamp>/`, reflected immediately in `GET /api/files/inventory` (`archived_batches_count == 1`).
6. **One-Click Clipboard Re-Copy Verification**:
   - Prepend a temporary executable `pbcopy` stub script in `PATH` (capturing `stdin` to `tmp_path / "clipboard.tsv"`) and call `POST /api/actions/clipboard` -> assert `200`, `copied_rows > 0`, and `clipboard.tsv` has exact tab-separated 13-column rows with no header line.
7. **Automated Codebase Policy Assertions (`.agents/AGENTS.md` Rules 2, 3, 10)**:
   - AST-scan every `.py` file under `src/` to assert **zero `print(...)` calls**.
   - Assert `requirements.txt` contains only the core Python ETL/test packages (`polars`, `pytest`, `google-genai`, `python-dotenv`) and zero web/UI framework bloat.

### B. Evergreen Documentation Updates (`README.md` & `DATA_DICTIONARY.md`)
1. **`README.md` (`.agents/AGENTS.md` Rule 6)**:
   - Update **Table of Contents** and **Project Structure** tree to include `src/ui/`, `ui.sh`, and `scripts/macos_app.sh`.
   - Add a clear, well-structured **Visual Interface & macOS App** section explaining:
     - **Frictionless macOS Setup & Teardown**: `./scripts/macos_app.sh install` (Spotlight/Dock/Finder launch with zero Terminal windows), automatic 15-minute idle shutdown, `./scripts/macos_app.sh status`, `./scripts/macos_app.sh uninstall`, and CLI launcher `./ui.sh` (`--status`, `--stop`).
     - **Visual Control Panel**: One-click presets (`Incremental Dry-Run Preview`, `Full Incremental Run`, `Full Staged Ledger Run`, `Custom Date Range`), all 10 pipeline options, real-time 5-stage progress + Gemini batch counter, live execution console, `Run Test Suite`, and `Copy Latest Output to Clipboard`.
     - **Guided File Intake**: Drag-and-drop / file picker auto-routing for all 5 bank CSV formats and 4 canonical reference CSVs, overwrite confirmation guard, and live Polars data inventory.
     - **In-App Rule & Hint Editor**: Editing `category_hints.txt`, `personal_soft_filter_keywords.txt`, and `personal_soft_filter_exclusions.txt` with automatic merchant cache invalidation.
     - **Local-Only Security Model**: `127.0.0.1` loopback binding, DNS-rebinding `Host` guard, `SameSite=Strict; HttpOnly` bootstrap session cookie, `X-CSRF-Token`, strict CSP, and confined file/command boundaries.
   - Preserve all existing CLI (`./run.sh`) documentation so CLI and UI workflows are both clearly documented.
2. **`DATA_DICTIONARY.md` (`.agents/AGENTS.md` Rule 16)**:
   - Review every section against the codebase; document auxiliary state/manifest artifacts (`merchant_cache.json`, `.keywords_hash` in `data/reference/`, and `run_manifest.jsonl` in `data/processed/`) alongside the existing raw, reference, rule, and strict 13-column `consolidated_ledger_*.csv` definitions.

---

## 3. Autonomous Verification Gate

Run every verification command below from the repository root and fix any issues until 100% green:

```bash
# 1. Run the new comprehensive E2E & policy audit suite
PYTHONPATH=. ./venv/bin/python -m pytest tests/test_ui_e2e.py -v

# 2. Run the ENTIRE repository test suite
PYTHONPATH=. ./venv/bin/python -m pytest tests/ -v

# 3. Validate shell scripts
bash -n run.sh && bash -n ui.sh && bash -n scripts/macos_app.sh

# 4. Run real-data CLI E2E dry-run check (Rule 15)
./run.sh --since-last-register --dry-run

# 5. Smoke-test ui.sh lifecycle against the real workspace without opening a browser
./ui.sh --no-open --idle-timeout 30 && ./ui.sh --status && ./ui.sh --stop
```

---

## 4. Clean Git Checkpoint

1. Confirm branch is `feat/visual-interface` (`git branch --show-current`) and `main` was untouched (`git log -n 1 main`).
2. Ensure no background server or `.runtime/ui_server.json` remains active, and check `git status` / `git diff`. Do **NOT** stage `data/reference/merchant_cache.json`, `.runtime/`, `pipeline.log`, `.env`, or `data/raw/` / `data/processed/` files.
3. Stage **only** Phase 5 files (plus any `src/ui/*` polish files if modified):
   ```bash
   git add tests/test_ui_e2e.py README.md DATA_DICTIONARY.md
   git diff --cached --stat
   ```
4. Commit cleanly:
   ```bash
   git commit -m "test(ui): add full HTTP/SSE E2E suite and document visual interface & macOS launcher"
   ```

---

## 5. Final Handoff Summary

Output a final completion report covering:
- Branch name (`feat/visual-interface`) and full commit log added across Phases 1–5 (`git log --oneline -n 6`)
- Total passing pytest count across the entire repository
- Results of the AST `print()` check, `requirements.txt` zero-bloat check, `./run.sh --since-last-register --dry-run`, and `./ui.sh` start/status/stop smoke check
- Quick-start command (`./scripts/macos_app.sh install` or `./ui.sh`) for the user to launch the new interface immediately.
