# Personal Finance ETL — Visual Interface Architecture

## 1. Executive Summary & Architectural Choice

### Chosen Stack
The visual interface uses a **Zero-Dependency Python Standard-Library Loopback Server + Unbundled Vanilla Web UI + On-Demand macOS Native `.app` Launcher**:

1. **Backend (`src/ui/`)**: Built exclusively on Python 3's standard library (`http.server.ThreadingHTTPServer`, `secrets`, `hmac`, `json`, `os`, `subprocess`, `threading`, `queue`, `pathlib`, `tempfile`, `urllib.parse`) alongside the repository's existing `polars` dependency. **Zero third-party web frameworks or UI packages** are added to `requirements.txt`.
2. **Frontend (`src/ui/static/`)**: Pure, unbundled HTML5 (`index.html`), native CSS (`styles.css` with CSS custom properties, Grid/Flexbox, and `<dialog>`), and modular ES2022 JavaScript (`app.js`). **Zero Node.js, `npm`, bundlers, transpilers, or external CDN assets.**
3. **Pipeline Telemetry (`FINANCE_ETL_PROGRESS_FD`)**: A lightweight, opt-in kernel pipe (`os.pipe()`) passed only when the UI spawns `src/main.py`. Standard CLI execution (`./run.sh` or `PYTHONPATH=. python src/main.py`) leaves console `stdout` and `pipeline.log` 100% untouched.
4. **macOS Launch & Lifecycle (`Finance ETL.app` + `ui.sh`)**: A standard macOS application bundle installed into `~/Applications/Finance ETL.app` (with `LSUIElement=true` so Terminal.app never opens), single-instance background server discovery via `.runtime/ui_server.json` (`0600`), and automatic 15-minute idle shutdown once all UI tabs close and no jobs are active.

### Why This Architecture Wins Across Every Constraint

| Requirement | Chosen Architecture (Stdlib HTTP + Vanilla HTML/CSS/JS + `.app` Bundle) | Why Alternatives Were Rejected |
| :--- | :--- | :--- |
| **Built to Last Decades** | `http.server` and HTML5/CSS/ES6+ have multi-decade backward compatibility guarantees across Python and macOS releases. Zero `pip` or `npm` UI dependency churn. | **Streamlit / Gradio / NiceGUI**: Massive transitive dependency trees and frequent breaking API changes.<br>**React / Vite / Electron / Tauri**: Heavy build toolchains (`node_modules`, Rust/Xcode toolchains) that rot quickly. |
| **Native Drag-and-Drop & Rich UX** | HTML5 File & Drag-and-Drop APIs, native `<dialog>`, live Server-Sent Events (`EventSource`), and smooth CSS layout work out of the box in Safari/Chrome/Arc/Firefox. | **Tkinter / PyQt / wxPython**: `_tkinter` frequently breaks across macOS Python builds and lacks native file drag-and-drop without C extensions (`tkinterdnd2`); PyQt ships 100MB+ C++ wheels.<br>**Textual (TUI)**: Requires an open terminal window and lacks native Finder drag-and-drop. |
| **LLM Ergonomics & Scalability** | Every backend and frontend file is ~150–400 lines of plain Python or JS with zero magic decorators or build steps. Adding future tabs (e.g., an interactive Polars pre-paste review table, cache inspector, or CSV diff viewer) requires one JSON route and one `<section>`. | Reactive dashboard DSLs obscure state transitions and control flow; compiled frontends force future LLMs to regenerate build artifacts. |
| **Frictionless macOS Lifecycle** | Opens from Spotlight, Dock, or Finder in <200ms with zero stray Terminal windows, reuses a single live instance, and reclaims 100% of memory automatically after 15 minutes of inactivity. | **Always-on `launchd` agent**: Wastes background memory 24/7 for a periodic workflow and keeps a loopback port open indefinitely. |
| **Local-Only Security** | Loopback-only socket (`127.0.0.1:0`), strict `Host` allowlist, one-time `/launch?token=` bootstrap into an `HttpOnly; SameSite=Strict` cookie, per-boot `X-CSRF-Token`, strict CSP, closed-enum `shell=False` execution, and canonical path confinement. | Generic third-party dashboard servers often bind `0.0.0.0` or lack strict DNS-rebinding and cross-tab CSRF protections. |

---

## 2. Grounded Codebase Catalog

Every interface control, file router rule, and cache behavior maps directly to the existing codebase:

### 2.1 CLI Flags in `src/main.py` (All 10 Flags)
| CLI Flag | Type & Default | Behavior in `src/main.py` | UI Control & Validation |
| :--- | :--- | :--- | :--- |
| `--dry-run` | `bool` (`False`) | Runs extraction, pre-flight checks, register/date filtering, Amazon expansion, rule loading, and merchant cache hit/miss breakdown; returns before `--no-cache` deletion, Gemini calls, or CSV export. | Toggle + **Incremental Dry-Run Preview** preset |
| `--since-last-register` | `bool` (`False`) | Filters via `filter_since_last_register()` using `max_reg_date` from `Mike Transaction Register.csv` (note: bypassed in `src/main.py` if `--date-from` is also set). | Toggle (UI disables/clarifies override when `Date From` is populated) |
| `--lookback-days` | `int` (`0`) | Anti-joins `[max_reg_date - lookback_days, max_reg_date]` against the register to recover late-settling `PENDING -> POSTED` rows. | Integer input (`0..365`, default `0`) |
| `--date-from` | `str \| None` | Inclusive start date (`YYYY-MM-DD`). | Date picker (`YYYY-MM-DD` validated) |
| `--date-to` | `str \| None` | Inclusive end date (`YYYY-MM-DD`, validated `>= date_from` if both set). | Date picker (`YYYY-MM-DD` validated) |
| `--no-cache` | `bool` (`False`) | Deletes `data/reference/merchant_cache.json` prior to Gemini categorization (only on non-dry runs). | Toggle with cache-reset warning badge |
| `--no-clipboard` | `bool` (`False`) | Skips copying headerless TSV rows to macOS clipboard via `pbcopy`. | Toggle |
| `--archive-raw` | `bool` (`False`) | Moves `get_last_parse_report()["parsed_files"]` into `data/raw/archive/<timestamp>/` if `is_valid` and `failed_files` is empty. | Toggle |
| `--abort-on-validation-failure` | `bool` (`False`) | Exits with code `1` before writing CSVs/manifest/clipboard if `validate_pipeline()` returns `is_valid == False`. | Toggle |
| `--keep-last` | `int` (`3`) | Retains the `N` newest `consolidated_ledger_20*.csv` files in `data/processed/` while always keeping `consolidated_ledger_latest.csv`. | Integer input (`1..100`, default `3`) |

### 2.2 Input, Reference & Rule Files
1. **Raw Bank Statements (`data/raw/`)**:
   - **Rogers CC (`RogersParser`)**: `rogers_transactions*.csv` OR header signature `{"date", "amount"}` + `("merchant name" | "details")` + `("activity status" | "reference number")` -> Account `rogers_cc`.
   - **Simplii (`SimpliiParser`)**: `simplii*.csv` OR header signature `{"date", "transaction details", "funds out", "funds in"}` -> Account `simplii`.
   - **CIBC (`CIBCParser`)**: `cibc*.csv` (headerless 5-column CSV: `Date, Description, Debit, Credit, Masked Card`). *Note*: Because `CIBCParser.can_parse_headers()` returns `False`, any headerless 5-column CIBC CSV uploaded with a generic filename (e.g., `transactions.csv`) is validated by row shape (valid date in col 1, numeric debit/credit in col 3/4, card mask/blank in col 5) and automatically prefixed as `cibc_<filename>` in `data/raw/` so `process_bank_data()` always matches it.
   - **Wealthsimple Chequing (`WSActivitiesParser`)**: `chequing-activities*.csv` OR header signature `{"transaction_date", "transaction_type", "transaction_sub_type", "payee", "amount"}` -> Account `wealthsimple_activities`.
   - **Wealthsimple Credit (`WSCreditParser`)**: `credit-card-activities*.csv` OR header signature `{"transaction_date", "transaction_type", "merchant", "amount"}` (without `"payee"`) -> Account `wealthsimple_credit`.
2. **Reference CSVs (`data/reference/` — Canonical Filenames Required)**:
   - `Jenn Mike Finance Tracker - Categories.csv`: Header signature `{"category", "jenn mike category"}` (categories extracted from column index 2 after row 1).
   - `Jenn Mike Finance Tracker - Mike Transaction Register.csv`: Header signature `{"year month", "date", "transaction details", "amount", "category", "account"}`.
   - `Order History.csv`: Header signature `{"order id", "ship date", "total amount", "product name"}`.
   - `Refund Details.csv`: Header signature `{"order id", "refund date", "refund amount"}`.
3. **Rule & Hint Files (`data/reference/`) & Cache Invalidation**:
   - `category_hints.txt`
   - `personal_soft_filter_keywords.txt`
   - `personal_soft_filter_exclusions.txt`
   - **Cache Invalidation Rule**: `check_and_update_keywords_hash()` in `src/etl.py` hashes sorted active lines (non-empty, non-`#` lines) across all three files into `data/reference/.keywords_hash` and deletes `data/reference/merchant_cache.json` on change. Because `--dry-run` in `src/main.py` inspects `merchant_cache.json` before `call_gemini_categorization()`, the UI rule-save service compares sorted active lines before/after save and immediately removes `merchant_cache.json` + updates `.keywords_hash` whenever active rules change (while preserving `merchant_cache.json` on comment-only or whitespace-only edits).
4. **Processed Outputs & Logs**:
   - `data/processed/consolidated_ledger_<YYYYMMDD_HHMMSS>_<8hex>.csv` (strict 13-column schema per `.agents/AGENTS.md` Rule 3)
   - `data/processed/consolidated_ledger_latest.csv`
   - `data/processed/run_manifest.jsonl`
   - `pipeline.log` (written via Python's `logging` module alongside `StreamHandler(sys.stdout)` — never `print()`).

---

## 3. File Layout & Component Architecture

```text
finance-etl/
├── .gitignore                                # Add .runtime/ and *.app/
├── README.md                                 # Updated in Prompt 05 with full UI & macOS launcher docs
├── DATA_DICTIONARY.md                        # Evaluated after each prompt (evergreen policy)
├── run.sh                                    # UNCHANGED (zero CLI regressions)
├── ui.sh                                     # CLI/launcher entrypoint (--no-open, --status, --stop)
├── scripts/
│   └── macos_app.sh                          # install / uninstall / status for ~/Applications/Finance ETL.app
├── src/
│   ├── main.py                               # Idempotent setup_logger() + opt-in ProgressEmitter hooks
│   ├── etl.py                                # Optional progress_callback on 50-merchant Gemini chunks
│   ├── amazon.py                             # UNCHANGED
│   └── ui/
│       ├── __init__.py
│       ├── security.py                       # Loopback guard, Host/CSRF/cookie auth, CSP, SafePathPolicy
│       ├── files.py                          # CSV auto-router, overwrite check, Polars inventory, pbcopy utility
│       ├── rules.py                          # Allowlisted .txt rule CRUD + cache invalidation sync
│       ├── runner.py                         # Single-flight JobRunner, argv validator, pipe + SSE broker
│       ├── server.py                         # ThreadingHTTPServer (127.0.0.1), REST/SSE routes, idle reaper
│       └── static/
│           ├── index.html                    # Semantic HTML5 single-page workspace
│           ├── styles.css                    # Clean macOS utility stylesheet (light/dark, zero external fonts)
│           └── app.js                        # Vanilla ES2022 client (presets, SSE, drag-drop intake, rule editor)
└── tests/
    ├── test_ui_security.py                   # Prompt 01: Auth, CSRF, DNS rebinding, path/symlink confinement
    ├── test_ui_files.py                      # Prompt 02: CSV routing, 409 overwrite guard, inventory, clipboard
    ├── test_ui_rules_and_runner.py           # Prompt 03: Rule cache invalidation, ProgressEmitter, JobRunner, SSE
    ├── test_macos_launcher.py                # Prompt 04: ui.sh single-instance/idle-stop, macos_app.sh .app bundle
    └── test_ui_e2e.py                        # Prompt 05: Full HTTP/SSE E2E workflow + regression/rule audit
```

```mermaid
flowchart LR
    App["Finance ETL.app / ./ui.sh"] -->|"Reads .runtime/ui_server.json"| Browser["Local Browser (127.0.0.1:<port>)"]
    Browser -->|"Host + SameSite=Strict Cookie + X-CSRF-Token"| Server["src/ui/server.py (127.0.0.1)"]
    Server --> Security["src/ui/security.py (SafePathPolicy)"]
    Server --> Files["src/ui/files.py (Intake, Inventory, pbcopy)"]
    Server --> Rules["src/ui/rules.py (Hints/Keywords + Cache Sync)"]
    Server --> Runner["src/ui/runner.py (Single-Flight JobRunner)"]
    Runner -->|"shell=False + os.pipe() Progress FD"| Subproc["src/main.py or pytest"]
    Subproc -->|"stdout/stderr + JSONL stages"| Runner
    Runner -->|"SSE (text/event-stream)"| Browser
```

### Python 3.13 Compatibility Note (File Uploads)
Python 3.13 removed the legacy `cgi` module (`PEP 594`). To keep file uploads fast, streaming, and 100% standard-library compatible without custom multipart boundary parsers, `POST /api/files/upload` transmits raw file bytes with `Content-Type: application/octet-stream`, URL-encoded `X-Upload-Filename`, `X-CSRF-Token`, and optional `X-Allow-Overwrite: true`. Because `X-CSRF-Token` and `X-Upload-Filename` are non-CORS-safelisted headers, browsers block cross-origin uploads before a single byte is sent, and HTML `<form>` CSRF is structurally impossible.

---

## 4. Local-Only Security Threat Model & Mitigations

| Threat Vector | Exact Mitigation Mechanism |
| :--- | :--- |
| **LAN / Public Wi-Fi Exposure** | `create_ui_server()` refuses any host other than `"127.0.0.1"` (`ValueError`) and verifies `client_address[0] == "127.0.0.1"` on every request. |
| **DNS Rebinding (`evil.com` -> `127.0.0.1`)** | Strict `Host` header check on **every** route (including `/healthz`, `/launch`, `/`, `/static/*`, and `/api/*`): `Host` must exactly equal `f"127.0.0.1:{server_port}"`, otherwise `403 Forbidden` is returned immediately. |
| **Unauthorized Local Tab / Port Scanning** | Server starts on an ephemeral port (`127.0.0.1:0`) and writes a 256-bit `bootstrap_token` (`secrets.token_urlsafe(32)`) to `.runtime/ui_server.json` (`chmod 0600` inside `0700` `.runtime/`). Visiting `GET /launch?token=<bootstrap_token>` validates via `hmac.compare_digest`, sets `Set-Cookie: finance_etl_session=<secret>; HttpOnly; SameSite=Strict; Path=/`, and `302`-redirects to `/` (stripping the token from URL/history). All routes except `/healthz` and `/launch` require this session cookie (`401 Unauthorized` otherwise). |
| **Cross-Site Request Forgery (CSRF)** | Triple defense on all `POST`/`PUT`/`DELETE` requests: (1) `SameSite=Strict` session cookie, (2) mandatory `X-CSRF-Token` header verified via `hmac.compare_digest`, and (3) `Origin` must equal `http://127.0.0.1:<port>` (when present) and `Sec-Fetch-Site` must not be `cross-site`. Server emits **zero** `Access-Control-Allow-*` headers. |
| **XSS & Clickjacking** | Every response sets `Content-Security-Policy: default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; font-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, and `Cache-Control: no-store`. Frontend uses `textContent` / DOM creation APIs rather than untrusted `innerHTML`. |
| **Arbitrary Command Execution** | Zero shell execution (`shell=False` everywhere). Runnable jobs are restricted to two fixed entry points (`src/main.py` with strictly typed/validated flag builders and `pytest tests/ -v`) plus `/usr/bin/pbcopy` receiving Polars-generated TSV bytes over `stdin`. Unknown JSON keys, malformed dates, out-of-range integers, or flag injection strings are rejected with `400 Bad Request`. |
| **Path Traversal, Symlink Escape & Accidental Overwrites** | `SafePathPolicy` rejects `/`, `\`, `..`, `\x00`, dotfiles (e.g., `.env`, `.keywords_hash`), and symlinks anywhere in the target path chain (`is_symlink()` check + `Path.resolve().is_relative_to(...)`). Writes are strictly confined to `data/raw/*.csv`, the 4 canonical reference CSV filenames in `data/reference/`, the 3 rule `.txt` files in `data/reference/`, and `.runtime/ui_server.json`. Uploads default to `allow_overwrite=False`, returning `409 Conflict` with existing file metadata until confirmed with `X-Allow-Overwrite: true`. All writes use atomic temp-file + `os.replace()`. Upload size is capped at `25 MB` (`413 Payload Too Large`). |

---

## 5. HTTP & SSE API Contract

All `/api/*` endpoints require a valid `Host` header and `finance_etl_session` cookie; all `POST`/`PUT` endpoints additionally require `X-CSRF-Token`.

| Method & Path | Purpose & Payload | Success / Error Codes |
| :--- | :--- | :--- |
| `GET /healthz` | Loopback readiness check (`{"ok": true, "pid": <int>}`) | `200`, `403` (bad `Host`) |
| `GET /launch?token=<tok>` | Exchanges `bootstrap_token` for `HttpOnly; SameSite=Strict` session cookie and redirects to `/` | `302`, `403` (invalid token) |
| `GET /` & `GET /static/<file>` | Serves `index.html` (with `<meta name="csrf-token">` injected), `styles.css`, `app.js` | `200`, `401`, `404` |
| `GET /api/session` | Returns `{"authenticated": true, "csrf_token": "...", "idle_timeout_seconds": 900}` | `200`, `401` |
| `POST /api/heartbeat` | Refreshes `last_activity_monotonic` while a browser tab is open | `200`, `401`, `403` |
| `POST /api/shutdown` | Initiates clean server stop if no job is currently running | `200`, `409` (job running) |
| `GET /api/files/inventory` | Returns `raw_files`, `archived_batches_count`, `reference_files`, and `latest_output` metadata | `200` |
| `POST /api/files/upload` | Raw bytes (`application/octet-stream`) + `X-Upload-Filename` + optional `X-Allow-Overwrite: true` | `200`, `409` (exists), `413` (>25MB), `422` (unrecognized/invalid CSV) |
| `POST /api/actions/clipboard` | Reads `data/processed/consolidated_ledger_latest.csv` via Polars and pipes headerless TSV to `pbcopy` | `200`, `404` (missing latest CSV) |
| `GET /api/rules` | Lists metadata for all 3 rule files + current `cached_merchants_count` | `200` |
| `GET /api/rules/<rule_id>` | Reads `category_hints`, `personal_keywords`, or `personal_exclusions` | `200`, `404` |
| `PUT /api/rules/<rule_id>` | Saves `{"content": "..."}` atomically and invalidates `merchant_cache.json` if active rules changed | `200`, `400`, `404` |
| `POST /api/jobs/pipeline` | Starts single-flight `src/main.py` run with validated typed options + `FINANCE_ETL_PROGRESS_FD` | `202`, `400` (bad input), `409` (job busy) |
| `POST /api/jobs/tests` | Starts single-flight `PYTHONPATH=. pytest tests/ -v` run | `202`, `409` (job busy) |
| `GET /api/jobs/status` | Snapshot of current/most-recent job, stage states, CLI command preview, and exit code | `200` |
| `GET /api/jobs/stream` | `text/event-stream` SSE broadcasting replayable `stage`, `log`, `status`, and `ping` events | `200` |

---

## 6. macOS Launch & Lifecycle Design

### 6.1 Startup Flow (`Finance ETL.app` & `./ui.sh`)
1. User launches **`Finance ETL.app`** from Spotlight, Dock, or Finder (or runs `./ui.sh`).
2. `Finance ETL.app/Contents/MacOS/finance-etl-launcher` (`LSUIElement=true` in `Info.plist`) invokes `<repo_root>/ui.sh` in the background without opening `Terminal.app`.
3. `ui.sh` inspects `<repo_root>/.runtime/ui_server.json`:
   - **Warm Path (~30ms)**: If `pid` is alive (`kill -0`) and `GET http://127.0.0.1:<port>/healthz` returns `200`, `ui.sh` immediately opens `http://127.0.0.1:<port>/launch?token=<bootstrap_token>` via `/usr/bin/open`.
   - **Cold Path (~150ms)**: `ui.sh` cleans up any stale `.runtime/ui_server.json`, spawns `./venv/bin/python -m src.ui.server` in a detached session (`PYTHONPATH=.`), polls up to 3 seconds (50ms intervals) for `.runtime/ui_server.json` + `/healthz`, and opens the `/launch` URL. If `./venv` is missing or startup fails, `finance-etl-launcher` displays a native macOS alert via `/usr/bin/osascript`.

### 6.2 Clean Resource Footprint & Automatic Idle Shutdown
- While open, `app.js` maintains an SSE connection (`/api/jobs/stream`) and sends a lightweight `POST /api/heartbeat` every 30 seconds.
- A daemon reaper thread inside `src/ui/server.py` checks every 5 seconds (or `min(5.0, idle_timeout / 4)`):
  - Shutdown triggers **only** when `active_sse_clients == 0` **AND** `not job_runner.is_running` **AND** `(monotonic() - last_activity) >= idle_timeout_seconds` (default `900s` = 15 minutes).
  - On shutdown, the server removes `.runtime/ui_server.json`, closes sockets cleanly via `server.shutdown()`, and logs shutdown to `pipeline.log`.

### 6.3 Installation & Uninstallation Commands
```bash
# Install "Finance ETL.app" into ~/Applications (Spotlight & Dock ready, no sudo required)
./scripts/macos_app.sh install

# Check launcher installation and running server status
./scripts/macos_app.sh status

# Stop running background server and remove ~/Applications/Finance ETL.app
./scripts/macos_app.sh uninstall
```

---

## 7. Multi-Tier Verification Strategy

1. **Unit & Security Suite (`PYTHONPATH=. pytest tests/ -v`)**:
   - **Security tests (`test_ui_security.py`)**: Non-loopback bind rejection, DNS rebinding `Host` spoofing, missing/invalid bootstrap token, `HttpOnly; SameSite=Strict` cookie issuance, CSRF header enforcement, `Origin`/`Sec-Fetch-Site` rejection, payload size caps, path traversal (`../`), dotfile blocking (`.env`), symlink escape rejection, and idle reaper shutdown.
   - **File & clipboard tests (`test_ui_files.py`)**: Auto-classification across all 5 bank CSV formats (including generic-named headerless CIBC) and all 4 canonical reference CSVs, rejection of `.zip`/binary/unrecognized CSVs, `409` overwrite protection, defensive Polars inventory metrics, and mocked `pbcopy` TSV byte parity.
   - **Rules & runner tests (`test_ui_rules_and_runner.py`)**: Rule CRUD, cache invalidation on active rule edits vs preservation on comment-only edits, `ProgressEmitter` stage/batch events across dry-run/cached/chunked/aborted runs, strict CLI `stdout` parity when `FINANCE_ETL_PROGRESS_FD` is unset, `PipelineRunRequest` input validation, single-flight `409` lock, and SSE event streaming.
   - **macOS lifecycle tests (`test_macos_launcher.py`)**: `ui.sh --no-open` cold start, warm single-instance reuse, `ui.sh --stop`, fast `--idle-timeout` auto-exit, and sandboxed `macos_app.sh install --dest <tmp_path>` + `plutil -lint` validation + `uninstall`.
2. **End-to-End Integration Suite (`test_ui_e2e.py`)**:
   - Full loopback HTTP + SSE user workflow from `/launch` bootstrap -> CSV intake -> rule edit -> dry-run preview -> full offline cached pipeline export -> 13-column schema check -> clipboard re-copy -> graceful shutdown.
3. **Real-Data Regression & Policy Gate (Every Prompt)**:
   - Full existing + new test suite pass (`PYTHONPATH=. ./venv/bin/python -m pytest tests/ -v`).
   - Non-destructive real-data E2E dry-run (`./run.sh --since-last-register --dry-run`) against `data/raw/` and `data/reference/`.
   - Static audit confirming zero `print()` calls in `src/` (`.agents/AGENTS.md` Rule 10) and zero unintended edits to `run.sh` or output schema.
