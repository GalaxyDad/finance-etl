# Implementation Prompts Execution Index

This directory contains a complete, sequential set of **5 self-contained agentic implementation prompts** to build, harden, test, and document the Personal Finance ETL Visual Interface on the `feat/visual-interface` branch.

Each prompt is designed to be executed autonomously from start to finish by a coding agent without human intervention, ending with an automated verification gate and a clean Git commit checkpoint.

---

## Execution Order & Scope Summary

| Order | Prompt File | Scope & Key Deliverables | Expected Duration |
| :---: | :--- | :--- | :---: |
| **1** | [`prompts/01_core_backend_and_security.md`](prompts/01_core_backend_and_security.md) | **Core Loopback Server, Security Middleware & Path Confinement**: Creates `src/ui/security.py`, `src/ui/server.py`, placeholder `src/ui/static/index.html`, `.gitignore` updates, and `tests/test_ui_security.py` (loopback guard, `Host` allowlist, `/launch` cookie bootstrap, CSRF, CSP, `SafePathPolicy`, atomic writes, idle reaper). | ~4–6 min |
| **2** | [`prompts/02_file_intake_inventory_and_ui_shell.md`](prompts/02_file_intake_inventory_and_ui_shell.md) | **Guided File Intake, Live Inventory, Clipboard Utility & Visual Workspace UI**: Creates `src/ui/files.py`, full vanilla frontend (`index.html`, `styles.css`, `app.js`), file/clipboard endpoints in `src/ui/server.py`, and `tests/test_ui_files.py` (all 9 CSV formats, `409` overwrite protection, Polars inventory, `pbcopy` TSV utility). | ~5–8 min |
| **3** | [`prompts/03_rules_editor_and_live_execution.md`](prompts/03_rules_editor_and_live_execution.md) | **Rule & Hint Editor, Pipeline Progress Hooks & Live SSE Execution**: Creates `src/ui/rules.py` and `src/ui/runner.py`, adds opt-in `FINANCE_ETL_PROGRESS_FD` hooks to `src/main.py` and `src/etl.py`, wires rules/jobs/SSE in `server.py` and `app.js`, and adds `tests/test_ui_rules_and_runner.py`. | ~6–9 min |
| **4** | [`prompts/04_macos_launcher_and_lifecycle.md`](prompts/04_macos_launcher_and_lifecycle.md) | **Frictionless macOS `.app` Bundle & `ui.sh` Lifecycle Wrapper**: Creates `ui.sh` (single-instance start/reuse, `--no-open`, `--status`, `--stop`), `scripts/macos_app.sh` (`install`, `uninstall`, `status` for `Finance ETL.app`), and `tests/test_macos_launcher.py`. | ~4–6 min |
| **5** | [`prompts/05_e2e_verification_and_docs_polish.md`](prompts/05_e2e_verification_and_docs_polish.md) | **Comprehensive E2E Suite, Security/Rule Audit & Evergreen Docs**: Creates `tests/test_ui_e2e.py` (full HTTP/SSE lifecycle from file intake through cached ledger export and clipboard copy), verifies zero `print()` calls and zero CLI regressions, and updates `README.md` and `DATA_DICTIONARY.md`. | ~4–6 min |

---

## Pre-Execution Checklist & Runner Rules

1. **Branch**: Ensure the repository starts on `feat/visual-interface` (`git branch --show-current`). Never commit to or touch `main`.
2. **Sequential Execution**: Run Prompts `01` through `05` **strictly in order**. Do not parallelize prompts, as each phase builds directly on the verified commit from the previous step.
3. **Untracked / Local Data Preservation**: Note that `data/reference/merchant_cache.json` may have local unstaged cache updates on disk from real pipeline usage. Every prompt explicitly stages only its own created/modified source, test, and doc files (`git add <explicit paths>`) so local cache data on disk is preserved without polluting feature commits.
4. **Gate Enforcement**: Only advance to prompt `N+1` when prompt `N` outputs a **PASS** handoff summary with a clean commit on `feat/visual-interface`.

---

## Final Verified End State (After Prompt 05)

Once all 5 prompts complete:
- **Visual Control Panel**: Presets (`Incremental Dry-Run Preview`, `Full Incremental Run`, `Full Complete Run`, `Custom Date Range`) + all 10 CLI flags + live CLI command preview + 5-stage progress bar (`Extraction`, `Amazon Reconciliation`, `Gemini Categorization` with live batch counts, `Validation`, `Export & Clipboard`) + live scrollable SSE execution log + one-click `Run Test Suite` and `Copy Latest Output to Clipboard`.
- **Guided File Intake**: Drag-and-drop and file-picker CSV intake auto-routing all 5 bank formats (`data/raw/`) and 4 canonical reference exports (`data/reference/`) with `409` overwrite confirmation, path/symlink confinement, and live Polars data inventory.
- **In-App Rule & Hint Management**: Direct editor for `category_hints.txt`, `personal_soft_filter_keywords.txt`, and `personal_soft_filter_exclusions.txt` with deterministic `merchant_cache.json` + `.keywords_hash` invalidation.
- **macOS Native Utility Experience**: `./scripts/macos_app.sh install` creates `~/Applications/Finance ETL.app` (launches silently with zero stray Terminal windows, reuses a single local server instance, and shuts down automatically after 15 minutes of inactivity).
- **Zero Regressions & Zero UI Bloat**: `requirements.txt` has zero added UI packages, `./run.sh` works identically, the 13-column ledger schema is untouched, all existing + new unit/security/E2E tests pass, and `README.md` + `DATA_DICTIONARY.md` are fully up to date.
