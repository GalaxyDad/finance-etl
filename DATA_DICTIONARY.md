# Data Dictionary

This document defines the expected schema for all input (raw and reference) and output (processed) files in the `finance-etl` pipeline. 

> [!IMPORTANT]  
> **Evergreen Policy**: This Data Dictionary must be kept evergreen. Any changes to file formats, new bank parsers, or modifications to the final output schema must be updated in this document to reflect the current state of the system.

## 1. Input Data (`data/raw/`)

These are the raw bank statements parsed by the ETL. Files are matched first by filename pattern (`file_pattern`) and secondarily by CSV header-signature auto-detection (except headerless CIBC files). Duplicate raw CSV imports through the UI are automatically date-and-time stamped (`<stem>_YYYYMMDD_HHMMSS.csv`) while preserving filename prefixes so existing raw files are never overwritten.

### 1.1 Rogers Credit Card (`rogers_transactions*.csv`)
* **Format**: CSV
* **Key Columns**:
  * `Date`: Date of transaction (YYYY-MM-DD, MM/DD/YYYY, or YYYY/MM/DD).
  * `Activity Status`: Transaction status (rows with `PENDING` or `DECLINED` are automatically filtered out).
  * `Transaction Details` (or `Merchant Name`): Description of the transaction.
  * `Amount`: Transaction amount (negative for purchases, positive for payments).
  * `Reference Number`: Unique transaction ID (used for deduplication).

### 1.2 Simplii Bank (`simplii*.csv`)
* **Format**: CSV
* **Key Columns**:
  * `Date`: Date of transaction.
  * `Transaction Details`: Description of the transaction.
  * `Funds Out`: Amount withdrawn/spent (float).
  * `Funds In`: Amount deposited (float).

### 1.3 CIBC Bank (`cibc*.csv`)
* **Format**: CSV, no header
* **Key Columns** (mapped internally):
  * `Column 1` -> `Date`: Date of transaction.
  * `Column 2` -> `Transaction Details`: Description.
  * `Column 3` -> `Debit`: Amount withdrawn/spent.
  * `Column 4` -> `Credit`: Amount deposited.
  * `Column 5` -> `Card`: Masked card number.

### 1.4 Wealthsimple Activities (`chequing-activities*.csv`)
* **Format**: CSV (Custom activity statement export from Wealthsimple)
* **Key Columns**:
  * `transaction_date`: Date of transaction (YYYY-MM-DD, MM/DD/YYYY, or YYYY/MM/DD).
  * `transaction_type`: Activity type (e.g., `Deposit`, `Withdrawal`, `Interest`, `Internal Transfer`, `Credit Card Payment`, `Spend`, `Reimbursement`, `Promotion`).
  * `transaction_sub_type`: Activity sub-type (e.g., `Aft`, `Bill Pay`, `E Transfer`, `Source`, `Prepaid`, `Atm`, `Cashback`, `Cheque`, `Incentive Bonus`).
  * `status`: Activity status (rows with `pending`, `declined`, or `cancelled` are automatically filtered out).
  * `payee`: Counterparty / merchant name (used as `Transaction Details` when present; otherwise falls back to `transaction_type - transaction_sub_type` or `transaction_type`).
  * `amount`: Transaction amount (negative for withdrawals/spend, positive for deposits/interest/reimbursements).

### 1.5 Wealthsimple Credit (`credit-card-activities*.csv`)
* **Format**: CSV (Custom activity statement export from Wealthsimple)
* **Key Columns**:
  * `transaction_date`: Date of transaction (YYYY-MM-DD, MM/DD/YYYY, or YYYY/MM/DD).
  * `transaction_type`: Type of transaction (e.g., `Purchase`, `Payment`, `Refund`).
  * `status`: Transaction status (rows with `pending`, `declined`, or `cancelled` are automatically filtered out).
  * `merchant`: Merchant name (used as `Transaction Details` when present; otherwise falls back to `transaction_type`).
  * `amount`: Transaction amount (negative for purchases, positive for payments/refunds).

## 2. Reference Data (`data/reference/`)

These files provide taxonomy, historical context, and rules for LLM categorization.

### 2.1 Allowed Categories (`Jenn Mike Finance Tracker - Categories.csv`)
* **Format**: CSV
* **Description**: Master list of allowed categories for LLM mapping.
* **Key Columns**: Contains categories in the 3rd column (index 2, skipping 1 row of headers).

### 2.2 Historical Register (`Jenn Mike Finance Tracker - Mike Transaction Register.csv`)
* **Format**: CSV
* **Description**: Past categorized transactions. Used for normalized, token-similarity-ranked (`seed=42` tie-broken, `AMZN Mktp` noise-filtered) few-shot prompting, register-aware boundary/lookback anti-join deduplication (`--since-last-register`), and personal item profile building (bounded by `max_register_date`).
* **Key Columns**:
  * `Date`: Date of the transaction.
  * `Transaction Details`: Merchant name or expanded item description.
  * `Category`: Assigned category.
  * `Amount`: Transaction amount.
  * `Note`: Optional vendor/context note (e.g., `"Amazon"` for expanded Amazon product rows).

### 2.3 Amazon Orders (`Order History.csv`, git-ignored)
* **Format**: CSV
* **Source**: Downloaded via Amazon.ca's "Request your information" data export (under "Your Orders"). See `README.md` for the step-by-step export process.
* **Description**: Export of Amazon order history used for line-item expansion (matched within a `-3` to `+7` day window and up to `$0.05` tax-rounding tolerance with cent-exact residual adjustment).
* **Key Columns**: 
  * `Order ID`: Amazon order identifier.
  * `Ship Date`: Shipment date (used to match bank charges within a -3 to +7 day window).
  * `Carrier Name & Tracking Number`: Shipment grouping key.
  * `Total Amount`: Total cost of the shipment.
  * `Product Name`: Name of the individual item.
  * `Original Quantity`: Number of items purchased.

### 2.4 Amazon Refunds (`Refund Details.csv`, git-ignored)
* **Format**: CSV
* **Source**: Downloaded via Amazon.ca's "Request your information" data export (under "Your Orders"). See `README.md` for the step-by-step export process.
* **Description**: Export of Amazon returns/refunds (automatically deduplicated on `Order ID`, `Refund Date`, and `Refund Amount`, and filtered for completed reversals).
* **Key Columns**:
  * `Order ID`: Amazon order identifier.
  * `Refund Date`: Date refund was issued.
  * `Refund Amount`: Amount refunded.
  * `Reversal Status` (optional): Filtered to exclude `Pending`, `Failed`, or `Cancelled` rows.

### 2.5 Text Rule Files
* `personal_soft_filter_keywords.txt`: List of custom keywords/semantic concepts to soft-filter as personal items.
* `personal_soft_filter_exclusions.txt`: List of concepts to explicitly exclude from being soft-filtered.
* `category_hints.txt`: Custom instructions to override or steer LLM categorizations. Supports both natural-language semantic hints and optional deterministic fast-path directives (`EXACT: <pattern> => <Allowed Category>` or `CONTAINS: <pattern> => <Allowed Category>`, with optional `| SIGN: expense|credit` and `| FILTER: <reason>` modifiers) validated against `Categories.csv`.

### 2.6 Auxiliary Reference Cache & State Files
* `merchant_cache.json` (git-ignored): Incremental atomic JSON cache mapping direction-aware normalized keys (`MERCHANT||expense` / `MERCHANT||credit`, with backwards-compatible legacy `MERCHANT` string fallback) to categorization objects (`category`, `categorization_explanation`, `flag`, `suggested_filter`, `filter_reason`, optional `locked`, `source` in `llm | register | manual`, and `updated_at`). Unlocked entries are invalidated when active rules change; `locked: true` entries are preserved across rule edits.
* `.keywords_hash` (git-ignored): SHA-256 digest of the sorted active lines across `personal_soft_filter_keywords.txt`, `personal_soft_filter_exclusions.txt`, and `category_hints.txt`, used to detect rule changes and trigger selective `merchant_cache.json` invalidation.
* `archive/` (git-ignored): Timestamped backups (`Order History_YYYYMMDD_HHMMSS.csv`, `Refund Details_YYYYMMDD_HHMMSS.csv`) automatically created when replacing Amazon reference CSVs via the UI (including direct Amazon `.zip` archive uploads); retains the last 3 backups per file.
* `data/raw/archive/manual_<YYYYMMDD_HHMMSS>/` (git-ignored): Safe archive destination for stale or unrecognized raw CSVs moved via the UI's File Intake & Inventory tab.

## 3. Output Data (`data/processed/`)

### 3.1 Consolidated Ledger (`consolidated_ledger_20*.csv` & `consolidated_ledger_latest.csv`)
* **Format**: CSV (plus automatic TSV copy with header row to macOS clipboard via `pbcopy` unless `--no-clipboard` is passed).
* **Description**: The final, categorized, and consolidated dataset designed for the Google Sheet register. Each run writes a uniquely timestamped file and updates `consolidated_ledger_latest.csv`.
* **Strict Schema** (Must remain in this exact order):
  1. `Year Month`: (Always Blank).
  2. `Date`: YYYY-MM-DD.
  3. `Transaction Details`: Cleaned merchant name or expanded product name.
  4. `Amount`: Float (Income is negative, Expense is positive).
  5. `Category`: LLM determined based on Categories.csv.
  6. `Account`: Source account name.
  7. `Note`: (Blank or populated with details like "Amazon").
  8. `Reporting Category`: (Always Blank).
  9. `Categorization Explanation`: Brief explanation (10 words or less) from Gemini.
  10. `LLM Categorization Flag`: Brief explanation if categorization was difficult.
  11. `Suggested Filter`: "Yes" or "No".
  12. `Filter Reason`: Context if Suggested Filter is "Yes" (e.g., `"Credit Card Payment"`, `"Matched Transfer (<Account A> <-> <Account B>)"`, `"Refunded Item"`, `"Likely Personal Item"`, or matched custom keyword).
  13. `Additional Row Notes`: (Always Blank).

### 3.2 Run Manifest (`run_manifest.jsonl`)
* **Format**: JSON Lines (`.jsonl`), one JSON object appended per non-dry-run pipeline execution.
* **Key Fields**:
  * `timestamp`: Run timestamp (`YYYYMMDD_HHMMSS`).
  * `input_files_total_rows`: Row count post-Amazon expansion.
  * `input_account_rows`: Per-account output row count map.
  * `total_output_rows`: Total rows exported to the consolidated ledger.
  * `cache_hits` / `cache_misses`: Normalized merchant cache hit/miss counts.
  * `validation_passed`: Boolean result of `validate_pipeline()`.
  * `output_filename`: Timestamped consolidated ledger filename written for the run.
