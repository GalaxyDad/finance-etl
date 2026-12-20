# Personal Finance ETL

This project is a local Python ETL (Extract, Transform, Load) pipeline designed to process raw bank statements, categorize transactions using the Gemini LLM, and output a consolidated ledger formatted specifically for the "Jenn Mike Finance Tracker" Google Sheet.

## Table of Contents
- [What It Does](#what-it-does)
- [Project Structure](#project-structure)
- [How to Use It](#how-to-use-it)
  - [1. Setup the Environment](#1-setup-the-environment)
  - [2. Configure Credentials](#2-configure-credentials)
  - [3. Provide Data](#3-provide-data)
  - [4. Verification & Execution](#4-verification--execution)
  - [5. Post-Processing & Importing the Output File](#5-post-processing--importing-the-output-file)
- [Visual Interface & macOS App](#visual-interface--macos-app)
  - [Frictionless macOS Setup & Teardown](#frictionless-macos-setup--teardown)
  - [Visual Control Panel](#visual-control-panel)
  - [Guided File Intake & Live Inventory](#guided-file-intake--live-inventory)
  - [In-App Rule & Hint Editor](#in-app-rule--hint-editor)
  - [Workflow & Guide Tab](#workflow--guide-tab)
  - [Local-Only Security Model](#local-only-security-model)
- [Amazon Data & Personal Filtering](#amazon-data--personal-filtering)
  - [How to Request Amazon Data (Amazon.ca)](#how-to-request-amazon-data-amazonca)
  - [Data Update Expectations & Workflow](#data-update-expectations--workflow)
  - [Amazon Reconciliation Process](#amazon-reconciliation-process)
  - [User Semantic Concepts & LLM Categorization Hints](#user-semantic-concepts--llm-categorization-hints)
  - [Custom Keyword & LLM Soft-Filtering Process](#custom-keyword--llm-soft-filtering-process)
- [Testing](#testing)

## What It Does
1. **Extracts**: Reads raw bank transaction CSVs (Rogers CC, Simplii, CIBC, and Wealthsimple) from `data/raw/` and detailed Amazon exports (`Order History.csv`, `Refund Details.csv`) from `data/reference/`.
2. **Transforms**: 
   - Normalizes dates to the strict `YYYY-MM-DD` format.
   - Standardizes amounts (Expenses as positive floats, Income as negative floats in final output file).
   - Reconciles generic Amazon bank transactions with detailed Amazon exports (`Order History.csv` and deduplicated `Refund Details.csv`), automatically expanding them into individual product rows with cent-exact `$0.05` tax-rounding residual absorption. Itemized product descriptions are placed into `Transaction Details` while `"Amazon"` (or `"Amazon Refund"`) is placed into the `Note` field.
   - Extracts unique merchants and queries the Gemini 3.6 Flash API to assign categories. This API call is contextualized using the allowed categories taxonomy (`Categories.csv`), token-similarity-ranked historical examples from `Mike Transaction Register.csv` (excluding raw `AMZN Mktp` hash noise), and per-merchant transaction metadata (direction, typical dollar amount, source accounts, and Amazon item status).
3. **Optimizes**: 
   - Uses defensive CSV parsing with multi-format date coalescing (`%Y-%m-%d`, `%m/%d/%Y`, `%Y/%m/%d`) and header-signature fallback detection across bank statement parsers and Amazon exports (`Order History.csv`, `Refund Details.csv`) to guarantee format resilience and prevent silent transaction drops.
   - Normalizes merchant names (stripping execution date suffixes like `(EXECUTED AT ...)`, eBay order IDs, alphanumeric order hashes containing digits while preserving `SQ *` and `GOOGLE *` names, `#` store IDs, and prefixed/trailing store numbers) and keys `merchant_cache.json` by `(normalized_merchant, direction)` (`MERCHANT||expense` / `MERCHANT||credit`, with backwards-compatible legacy string fallback) to avoid expense/credit collisions while cutting down redundant LLM categorization calls by over 70%.
   - Supports optional deterministic fast-path directives (`EXACT:` / `CONTAINS:` with optional `| SIGN:` and `| FILTER:`) inside `category_hints.txt` to resolve recurring merchants with zero Gemini calls before falling back to cache/LLM.
   - Chunks Gemini API requests into batches of 50 with incremental atomic cache saves, selective cache invalidation (preserving `locked: true` manual/register entries across rule edits), and taxonomy validation to prevent cache poisoning.
   - Implements a per-chunk automatic model fallback mechanism (from `gemini-3.6-flash` down to `gemini-3.5-flash` and `gemini-1.5-flash`) if the primary model hits API rate limits (HTTP 429 Quota Exceeded) or experiences high-demand outages (HTTP 503 Service Unavailable) after retries.
4. **Soft-Filtering & Transfer Pairing**: Automatically identifies and flags personal or non-shared transactions across ALL bank accounts using Gemini and deterministic rules. It combines a "Personal Items Profile" (derived from historical Amazon purchases excluded from the register) with custom semantic concepts and keywords from `personal_soft_filter_keywords.txt` (e.g. `"Art supplies"`) to set `Suggested Filter = "Yes"`, deterministically pairs offsetting cross-account transfers/credit card payments within a 3-day window (`Matched Transfer (<Account A> <-> <Account B>)`), and explicitly protects external income (payroll, salary, interest, bank bonuses) and cross-period shared-order refunds from being filtered.
5. **Validates**: Automatically performs strict multi-stage validation checks comparing the raw extracted data against post-expansion data and final formatted output. It verifies that raw vs. post-expansion balances match (within $0.05 to account for itemized tax rounding), that post-expansion vs. final formatted row counts and balances match, and that all assigned categories exist in the allowed categories taxonomy (`Categories.csv` or `UNCATEGORIZED`). Mismatches, invalid categories, or dropped transactions are clearly flagged and displayed to the user.
6. **Deduplicates & Filters**: Automatically filters out pending, declined, or cancelled transactions using native bank status columns (`Activity Status` in Rogers CC; `status` in Wealthsimple exports) and warns when unrecognized `.csv` files in `data/raw/` are skipped. Preserves legitimate same-day identical transactions (e.g., buying two identical coffees on the same day) using file-scoped occurrence indexing, while using unique `Reference Number` fields where available (e.g. Rogers CC) to safely eliminate duplicate records across overlapping file exports. Additionally, allows precise subset processing using date-range filters (`--date-from`, `--date-to`) or register-aware incremental filtering (`--since-last-register` with optional `--lookback-days N` to recover late-settling `PENDING` $\rightarrow$ `POSTED` transactions via anti-join against `Mike Transaction Register.csv`).
7. **Loads**: Joins the LLM categorization back to the main DataFrame, sorts the data chronologically by Date (and alphabetically by Account), reverses the sign of the `Amount` field (so expenses are positive floats and income is negative floats), and formats it into a strict 13-column output with guaranteed fallback schema defaults for unmapped items (e.g., defaulting missing mapping to "UNCATEGORIZED"). Exports both a timestamped CSV (`consolidated_ledger_<timestamp>_<id>.csv`) and a stable `consolidated_ledger_latest.csv`, automatically copies TSV rows (with a header row) to the macOS clipboard via `pbcopy` for immediate pasting into Google Sheets, optionally archives only successfully parsed raw CSVs (`--archive-raw`), and cleans up old timestamped output files while keeping the most recent runs.
8. **Logs**: Standard logs and error messages are written both to the console and to `pipeline.log` for easy troubleshooting. Before processing, a pre-flight account coverage summary displays date ranges per account, flags missing or stale (`>14` days behind) accounts across all 5 expected bank sources, and reports the latest reconciled register date; at the end of every run, a post-run summary report and a **Pre-Paste Review Digest** highlight row counts, net financial totals by account, unexpanded Amazon charges with diagnostic reasons (e.g., stale export, gift card delta, out-of-window match), uncertain LLM flags, and top soft-filtered personal expenses (`>= $25`).

## Project Structure
```text
finance-etl/
├── data/
│   ├── raw/                              # Raw bank statement CSVs (Rogers, Simplii, CIBC, Wealthsimple)
│   ├── reference/                        # Taxonomy, historical register, Amazon exports, and custom rules
│   │   ├── Jenn Mike Finance Tracker - Categories.csv
│   │   ├── Jenn Mike Finance Tracker - Mike Transaction Register.csv
│   │   ├── Order History.csv
│   │   ├── Refund Details.csv
│   │   ├── personal_soft_filter_keywords.txt
│   │   ├── personal_soft_filter_exclusions.txt
│   │   ├── category_hints.txt
│   │   └── merchant_cache.json
│   └── processed/                        # Timestamped consolidated output ledgers + consolidated_ledger_latest.csv
├── src/
│   ├── main.py                           # CLI entry point, pre-flight checks, logging, opt-in progress hooks, and pipeline orchestration
│   ├── etl.py                            # Data parsers, normalization, Gemini LLM API interface, cache management
│   ├── amazon.py                         # Amazon shipment/refund reconciliation and item expansion engine
│   └── ui/                               # Zero-dependency stdlib local web interface (loopback server, intake, rules, SSE runner)
│       ├── security.py                   # Loopback guard, Host/CSRF/cookie auth, CSP, and SafePathPolicy
│       ├── files.py                      # Guided CSV auto-router, overwrite guard, Polars inventory, and clipboard utility
│       ├── rules.py                      # Allowlisted .txt rule editor with automatic merchant cache sync
│       ├── runner.py                     # Single-flight subprocess runner with os.pipe() progress telemetry & SSE broker
│       ├── server.py                     # Multi-threaded 127.0.0.1 HTTP/SSE server with automatic idle shutdown
│       └── static/                       # Unbundled vanilla HTML5, CSS, and ES2022 frontend (zero external subresources)
├── scripts/
│   └── macos_app.sh                      # Installer/uninstaller for ~/Applications/Finance ETL.app
├── tests/                                # Pytest test suite (ETL, Amazon, UI security/intake/rules/runner/launcher/E2E)
├── run.sh                                # Zero-friction CLI wrapper (auto-activates venv and sets PYTHONPATH=.)
├── ui.sh                                 # Local UI lifecycle launcher (--no-open, --status, --stop)
├── requirements.txt                      # Core Python dependencies (polars, google-genai, pytest, python-dotenv)
├── DATA_DICTIONARY.md                    # Evergreen data dictionary detailing input/output file schemas
└── README.md                             # Project documentation
```

## How to Use It

### 1. Setup the Environment
Create a virtual environment and install dependencies:
```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### 2. Configure Credentials
Copy `.env.example` to `.env` and insert your Gemini API Key:
```text
GEMINI_API_KEY=your_actual_key_here
```

### 3. Provide Data
- Drop your raw bank statement CSVs into `data/raw/`. Supported banks are: Rogers, Simplii, CIBC, and Wealthsimple (`chequing-activities*.csv` and `credit-card-activities*.csv`).
  - *Note for Wealthsimple* (**Custom activity statement CSV**): Log in to your [Wealthsimple](https://my.wealthsimple.com/app/login) profile, then go to **Profile > Documents > Generate document > Custom activity statement**. Choose the time period and account, then select **Download CSV**. [Resource](https://help.wealthsimple.com/hc/en-ca/articles/35654428540571-Request-a-custom-statement).
- Ensure reference CSV files are placed in `data/reference/`:
  - `Jenn Mike Finance Tracker - Categories.csv` (Allowed category taxonomy)
  - `Jenn Mike Finance Tracker - Mike Transaction Register.csv` (Historical shared expense register)
  - `Order History.csv` (Amazon purchases export)
  - `Refund Details.csv` (Amazon returns export)
  - `personal_soft_filter_keywords.txt` (Optional, auto-generated if missing. List of keywords or semantic concepts, one per line, to soft-filter custom personal items)
  - `personal_soft_filter_exclusions.txt` (Optional, auto-generated if missing. List of keywords or semantic concepts, one per line, that should NEVER be soft-filtered)
  - `category_hints.txt` (Optional, auto-generated if missing. List of semantic instructions to steer LLM categorization for specific transactions)

### 4. Verification & Execution
You can run the pipeline using the `./run.sh` wrapper (which automatically activates `venv` and sets `PYTHONPATH=.`) or directly via `PYTHONPATH=. python src/main.py`.

To verify the logic safely without making API calls, run the test suite:
```bash
PYTHONPATH=. pytest tests/ -v
```

To execute the pipeline safely without making API calls or exporting data (useful to inspect pre-flight account coverage, cache hit rates, or merchant extraction):
```bash
./run.sh --dry-run
```

To automatically filter transactions to only those occurring after the latest date in `Mike Transaction Register.csv` (using a register-aware anti-join on the boundary/lookback window; optionally pass `--lookback-days N` to recover previously `PENDING` transactions up to `N` days before the last register date):
```bash
./run.sh --since-last-register --dry-run
./run.sh --since-last-register
./run.sh --since-last-register --lookback-days 5
```

To run the full pipeline, generate `data/processed/consolidated_ledger_latest.csv` (alongside a timestamped CSV), and automatically copy TSV rows (with a header row) to your macOS clipboard:
```bash
./run.sh
```

To filter transactions by a specific date range, use `--date-from` and/or `--date-to` (format `YYYY-MM-DD`):
```bash
./run.sh --date-from 2026-07-01 --date-to 2026-10-31
```

To archive processed raw bank CSVs from `data/raw/` into `data/raw/archive/<timestamp>/` after a successful run:
```bash
./run.sh --since-last-register --archive-raw
```

To skip copying the output to the system clipboard:
```bash
./run.sh --no-clipboard
```

By default, the script cleans up old timestamped output files (`consolidated_ledger_20*.csv`) and keeps the last 3 runs (while always preserving `consolidated_ledger_latest.csv`). To change this, pass `--keep-last N`:
```bash
./run.sh --keep-last 5
```

If you need to force a fresh recategorization by skipping the local cache, use:
```bash
./run.sh --no-cache
```

If you want to abort the export and prevent writing to `data/processed/` when pipeline validation checks fail, use:
```bash
./run.sh --abort-on-validation-failure
```

To sync `merchant_cache.json` from the latest categories in `Jenn Mike Finance Tracker - Mike Transaction Register.csv` as locked entries before categorization (or preview drift in `--dry-run`):
```bash
./run.sh --sync-cache-from-register --dry-run
./run.sh --sync-cache-from-register
```

### 5. Post-Processing & Importing the Output File
Once the pipeline runs, it writes both a timestamped CSV file (`consolidated_ledger_<timestamp>_<id>.csv`) and `consolidated_ledger_latest.csv` in `data/processed/`, and copies TSV rows (with a header row) directly to your macOS clipboard. Follow these steps to review and import your data:

1. **Paste Directly or Open the Output File**: Paste directly (`Cmd+V`) into a staging sheet or open `data/processed/consolidated_ledger_latest.csv`.
2. **Review Suggested Filters & Flags**:
   * Filter by `Suggested Filter` = `"Yes"` to quickly identify internal transfers, credit card payments, or **personal Amazon items**.
   * Review `LLM Categorization Flag` for any brief explanations where Gemini was uncertain about a categorization.
3. **Import into Google Sheet**: Copy and paste the 13-column ledger rows directly into your shared **Jenn Mike Finance Tracker** Google Sheet register.
4. **Update Reference Register (Optional)**: After reviewing and finalizing your transactions in the shared Google Sheet, export/copy the updated register back to `data/reference/Jenn Mike Finance Tracker - Mike Transaction Register.csv` to keep historical LLM context and the Personal Items Profile up to date.

## Visual Interface & macOS App

In addition to the `./run.sh` CLI, the project includes a zero-dependency, local-only visual workspace built strictly on Python 3's standard library (`http.server.ThreadingHTTPServer`) and unbundled vanilla HTML5/CSS/ES2022.

### Frictionless macOS Setup & Teardown
Install a native **`Finance ETL.app`** launcher into `~/Applications` (Spotlight, Dock, and Finder ready, with `LSUIElement=true` so no stray Terminal window opens):
```bash
# Install ~/Applications/Finance ETL.app (no sudo required)
./scripts/macos_app.sh install

# Check bundle installation and background server status
./scripts/macos_app.sh status

# Stop the background server and remove ~/Applications/Finance ETL.app
./scripts/macos_app.sh uninstall
```

You can also launch or manage the local UI directly from the terminal:
```bash
# Start (or reuse) the background server and open the UI in your default browser
./ui.sh

# Check running status or stop the background server manually
./ui.sh --status
./ui.sh --stop
```
The server reuses a single live instance across launches and **automatically shuts down after 15 minutes of inactivity** once all browser tabs are closed and no jobs are running.

### Visual Control Panel
- **Workflow Presets**: One-click presets for **Incremental Dry-Run Preview** (`--since-last-register --lookback-days 3 --dry-run`), **Full Incremental Run**, **Full Staged Ledger Run**, and **Custom Date Range**.
- **Full CLI Flag Parity**: Visual controls for all 11 `src/main.py` flags (including `--sync-cache-from-register`) with a live `./run.sh ...` command preview box.
- **Account Coverage Health Strip**: Shows live `ok`, `stale`, and `missing` status across all 5 expected bank accounts (`rogers_cc`, `simplii`, `cibc`, `wealthsimple_activities`, `wealthsimple_credit`).
- **Live Progress & Streaming Console**: Real-time 5-stage progress tracker (`Extract & Parse`, `Filter & Amazon`, `Categorize (Gemini)` with 50-merchant batch progress, `Validate`, and `Export & Clipboard`) paired with a color-coded, filterable Server-Sent Events (SSE) log viewer.
- **Quick Actions**: One-click **Copy Latest Output to Clipboard** (re-copies 13-column TSV with a header row from `consolidated_ledger_latest.csv` via `pbcopy`), **Run Test Suite** (`pytest tests/ -v`), and **Quit Server**.

### Guided File Intake & Live Inventory
- Drag-and-drop or multi-file browse for all 5 bank CSV formats (Rogers, Simplii, headerless CIBC — auto-prefixed with `cibc_` when uploaded under a generic filename — Wealthsimple Chequing, and Wealthsimple Credit), all 4 canonical reference CSVs (`Categories.csv`, `Mike Transaction Register.csv`, `Order History.csv`, `Refund Details.csv`), and **direct Amazon.ca privacy `.zip` archives** (safely validated and extracted in memory with zip-slip/symlink/encryption/size guards).
- **Non-Overwriting Raw Intake, Archiving & Reference Overwrite Protection**: Duplicate raw bank CSV filenames in `data/raw/` are automatically date-and-time stamped (`<stem>_YYYYMMDD_HHMMSS.csv`, with numeric suffix on same-second collisions) and saved without overwriting existing files. Staged raw files can be safely archived individually or via **Archive Unrecognized** into `data/raw/archive/manual_<timestamp>/`. Uploading over an existing canonical reference CSV in `data/reference/` pauses with a native confirmation dialog (`Replace File` vs `Skip`) before atomically replacing it; replacing Amazon's `Order History.csv` or `Refund Details.csv` automatically archives the previous version into `data/reference/archive/` (retaining the last 3 backups per file), and replacing `Mike Transaction Register.csv` automatically reports register-vs-cache drift count.
- **Live Polars Inventory**: Displays staged raw CSVs (flagging unrecognized files), archived batch counts, canonical reference dataset row counts and date/category coverage, and latest output status.

### In-App Rule & Hint Editor & Merchant Cache Inspector
- Edit `category_hints.txt`, `personal_soft_filter_keywords.txt`, and `personal_soft_filter_exclusions.txt` directly in the browser with active-rule counters, automatic template creation, and strict validation of deterministic `EXACT:` / `CONTAINS:` directives against `Categories.csv`.
- Editing active rules immediately evicts unlocked entries from `data/reference/merchant_cache.json` while **preserving `locked: true` manual/register entries**, and updates `.keywords_hash`; comment-only or whitespace-only edits preserve the entire cache.
- **Merchant Cache Inspector**: Search and filter `merchant_cache.json`, edit and lock individual `(merchant, direction)` overrides, evict single stale entries, or click **Sync from Register** to learn overrides from `Mike Transaction Register.csv`.

### Review & Diff Workbench
- **Pre-Paste Review Workbench**: Inspect and filter `consolidated_ledger_latest.csv` (`Needs Review`, `Soft-Filtered`, `Unexpanded Amazon`, `All Rows`), edit `Category` (validated against `Categories.csv`), `Suggested Filter`, and `Filter Reason` inline, optionally pin edits as locked entries in `merchant_cache.json`, and copy either **All TSV** or **Unfiltered Only** TSV to the macOS clipboard.
- **Changes vs. Previous Run & Run History**: Polars-powered diff comparing the two newest timestamped ledgers (`+added`, `-removed`, category changes, and filter changes) alongside recent `run_manifest.jsonl` history.

### Workflow & Guide Tab
- Built-in 4-step monthly reference guide covering bank statement exports (Rogers CC, Simplii, headerless CIBC, and Wealthsimple's `Profile -> Documents -> Generate document -> Custom activity statement -> Download CSV` flow), Amazon.ca privacy data requests (`amazon.ca/privacy/data-request`, verification email, `.zip` extraction from `Retail.OrderHistory.1`, and fallback behavior), staging CSVs & tuning `.txt` rules, and the dry-run -> incremental run -> 13-column TSV Google Sheets review & register sync loop.
- Includes quick-jump buttons into **File Intake & Inventory**, **Rules & Hints**, and **Control Panel** presets, plus safe `target="_blank" rel="noopener noreferrer"` portal links.

### Local-Only Security Model
- **Strict Loopback Binding**: Refuses any bind address other than `127.0.0.1` on an ephemeral port (`127.0.0.1:0`) and validates `client_address == "127.0.0.1"`.
- **DNS Rebinding Defense**: Rejects any request whose `Host` header does not exactly match `127.0.0.1:<port>` (`403 Forbidden`).
- **Session & CSRF Protection**: Uses a per-boot 256-bit `bootstrap_token` stored in `0600` `.runtime/ui_server.json` (inside `0700` `.runtime/`) exchanged at `/launch?token=...` for an `HttpOnly; SameSite=Strict` session cookie, plus mandatory `X-CSRF-Token`, `Origin`, and `Sec-Fetch-Site` validation on all mutating endpoints with zero CORS headers.
- **Strict CSP & Path Confinement**: Enforces `default-src 'none'` CSP (zero external scripts, styles, fonts, images, or API calls; external portal links in the Workflow & Guide tab open safely with `target="_blank" rel="noopener noreferrer"`), rejects path traversal, dotfiles (`.env`), and symlinks via `SafePathPolicy`, performs atomic temp-file writes, and runs all subprocesses with `shell=False`.

## Amazon Data & Personal Filtering

### How to Request Amazon Data (Amazon.ca)
Amazon phased out its instant order history generator for retail customers, so raw itemized order and refund data must be requested through Amazon's Privacy / Data Request portal:

1. **Submit Request on Amazon.ca**:
   - Log into [Amazon.ca](https://www.amazon.ca) on a desktop web browser.
   - Go to **Accounts & Lists** (top right) → **Your Account**.
   - Under the **Data and Privacy** section, click **Request your information** (or navigate directly to [amazon.ca/privacy/data-request](https://www.amazon.ca/privacy/data-request)).
   - In the category selection dropdown, select **Your Orders** and click **Submit Request**.
2. **Confirm the Security Email**:
   - Amazon will immediately send an automated confirmation email to verify your request.
   - **Crucial Step**: You must open this email and click the confirmation link/button. If you skip this step, Amazon will cancel the request.
3. **Download the Data Archive**:
   - When the export is prepared (typically within a few hours to 24 hours), Amazon will send an email with a secure download link.
   - Click the link to download the `.zip` archive.
4. **Extract and Place Reference Files**:
   - Unzip the downloaded file. Inside the `Retail.OrderHistory.1` (or `Your Orders`) folder, locate:
     - `Order History.csv` (contains shipments, item names, prices, quantities, and carrier tracking)
     - `Refund Details.csv` (contains refunded order numbers, refund dates, and amounts)
   - Copy or overwrite these two files into `data/reference/`.

### Data Update Expectations & Workflow
The pipeline processes reference files dynamically from `data/reference/`:
* **Fresh Amazon Exports**: To expand new bank charges into itemized product descriptions, follow the request steps above whenever you want to reconcile recent purchases and place/overwrite `Order History.csv` and `Refund Details.csv` in `data/reference/`.
* **Fallback Behavior**: If you do not update the Amazon export files, the pipeline will not crash or fail. Any new Amazon bank charges will simply fail to match a shipment and will **safely remain generic** (e.g., `"AMZN Mktp CA"`), falling back to standard LLM categorization without line-item expansion.
* **Updating Historical Register**: Periodically updating `Jenn Mike Finance Tracker - Mike Transaction Register.csv` allows the system to continuously learn. As new shared expenses are approved, the "Personal Items Profile" automatically updates to recognize personal vs. shared items more accurately.

### Amazon Reconciliation Process
1. **Personal Profile Construction**: Reconciles `Order History.csv` shipments against `Mike Transaction Register.csv` (matching register rows where `Transaction Details` contains `"amazon|amzn"` or `Note` contains `"amazon"`) within a `[-3, +7]` day window (`bank_date - ship_date`). Shipments are matched by either `Shipment Total` or individual item amounts/product names, and any shipment with `Ship Date` after the latest register date (`max_register_date`) is skipped so unreconciled current-quarter orders do not leak into the profile. Remaining unmatched products are tagged as **Personal Items**, sorted deterministically, and evenly stride-sampled to 50 entries across `0-9` and `A-Z` when more than 50 items exist.
2. **Transaction Expansion**: For incoming generic Amazon bank debits/credits (`data/raw/`), matches amounts within `$0.05` (absorbing any cent-level itemized tax rounding residual into the final item so balances match to the penny) to shipments/refunds within the `[-3, +7]` day window. Duplicate rows in `Refund Details.csv` (such as paired `"Customer return"` and `"Account adjustment"` entries) are automatically deduplicated. Matched bank rows are expanded into individual product rows with the itemized product title in `Transaction Details` (e.g., `3x Item B`, `Refund: Item A`, or `Partial Refund: Item C` for partial fee adjustments) and `"Amazon"` (or `"Amazon Refund"`) in the `Note` column. Full-item refunds and their corresponding purchases are flagged `Suggested Filter = "Yes"` (`"Refunded Item"`), whereas partial concessions do not falsely filter out the original purchase, and cross-period refunds for orders already reconciled in `Mike Transaction Register.csv` remain unfiltered (`Suggested Filter = "No"`) so they properly credit the shared register.

### User Semantic Concepts & Deterministic Fast-Path Rules
You can influence or lock the final category assigned to transactions in `category_hints.txt`:
1. **Deterministic Fast-Path Directives (Optional)**: Prefix lines with `EXACT:` or `CONTAINS:` to bypass Gemini completely with guaranteed taxonomy compliance:
   - `CONTAINS: BELL CANADA => Bills & Utilities: Internet`
   - `EXACT: TRANSFER OUT => Financial: Financial | SIGN: expense | FILTER: Internal Transfer`
   - Supported optional modifiers: `| SIGN: expense|credit` and `| FILTER: <reason>`.
2. **Global Prompt Context**: Natural-language hints (lines without `EXACT:`/`CONTAINS:`) are sent to Gemini as prioritized semantic instructions (e.g., `"For McDonald's related transactions, use the category for fast-food"`).
3. **Selective Cache Invalidation**: Any changes to active lines in `category_hints.txt` evict unlocked entries in `merchant_cache.json` while preserving `locked: true` manual/register entries.

### Custom Keyword & LLM Soft-Filtering Process
LLM soft-filtering operates globally across **all** bank transactions (Rogers, Simplii, CIBC, Wealthsimple, and expanded Amazon items) during Gemini categorization:
1. **Global Prompt Context**: Gemini receives both the Amazon-derived **Personal Items Profile** and any user-defined semantic concepts or terms from `personal_soft_filter_keywords.txt` and `personal_soft_filter_exclusions.txt`.
2. **Semantic Matching**: Gemini evaluates every transaction description against these contexts. If an item matches a personal Amazon purchase or semantically relates to any concept listed in `personal_soft_filter_keywords.txt` (e.g., adding `"Art supplies"` will automatically soft-filter transactions for art pens, sketchbooks, or precision erasers across any merchant without requiring exact keyword string matching), Gemini sets `Suggested Filter` to `"Yes"` and populates `Filter Reason` (e.g., `"Art supplies"` or `"Likely Personal Item"`). However, if the transaction semantically relates to any concept in `personal_soft_filter_exclusions.txt`, Gemini will NEVER set the `Suggested Filter` to `"Yes"` based on the keywords or profile.
3. **Automatic Cache Invalidation**: Whenever `personal_soft_filter_keywords.txt` or `personal_soft_filter_exclusions.txt` is updated, the pipeline automatically detects the SHA256 change and invalidates `merchant_cache.json`.

## Testing
This project strictly follows Test-Driven Development (TDD) and multi-tier verification:

1. **Unit Testing Suite**: Tests are located in the `tests/` directory (e.g., `tests/test_etl.py`, `tests/test_amazon.py`). Run `PYTHONPATH=. pytest tests/` after any changes to ensure all unit tests pass cleanly.
2. **End-to-End (E2E) Real Data Testing**: To ensure robustness in production conditions, after unit tests pass, run an E2E pipeline run with real data (`PYTHONPATH=. python src/main.py` or `--dry-run` if data is present in `data/raw/`). Inspect output ledger files in `data/processed/` to ensure schema structure, row counts, and categorizations are reasonable and correct.

