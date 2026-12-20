import os
import sys
import logging
import polars as pl
from datetime import datetime
import argparse
import uuid
import glob
import subprocess
import shutil
from src.etl import (
    process_bank_data,
    call_gemini_categorization,
    format_output,
    validate_pipeline,
    normalize_merchant_name,
    load_merchant_cache,
    load_allowed_categories,
    filter_since_last_register,
    get_last_parse_report,
    compute_account_coverage,
    parse_deterministic_rules,
    match_deterministic_rule,
    lookup_merchant_cache,
    make_merchant_cache_key,
    sync_cache_from_register,
    _ci_glob
)
from src.amazon import AmazonProcessor
import json

def setup_logger():
    logger = logging.getLogger()
    logger.setLevel(logging.INFO)

    if not logger.handlers:
        # Create handlers
        file_handler = logging.FileHandler('pipeline.log')
        console_handler = logging.StreamHandler(sys.stdout)

        # Create formatters and add it to handlers
        log_format = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
        file_handler.setFormatter(log_format)
        console_handler.setFormatter(log_format)

        # Add handlers to the logger
        logger.addHandler(file_handler)
        logger.addHandler(console_handler)

    return logger


class ProgressEmitter:
    """Opt-in JSONL progress emitter writing to FINANCE_ETL_PROGRESS_FD when set."""

    def __init__(self, fd: int | None = None) -> None:
        if fd is None:
            raw = os.environ.get("FINANCE_ETL_PROGRESS_FD", "").strip()
            if raw:
                try:
                    fd = int(raw)
                except ValueError:
                    fd = None
        self._fd: int | None = fd

    def emit(self, event: dict) -> None:
        if self._fd is None:
            return
        try:
            payload = (json.dumps(event) + "\n").encode("utf-8")
            os.write(self._fd, payload)
        except OSError:
            pass

    def stage(self, stage: str, status: str, detail: str = "", **extra) -> None:
        event = {"event": "stage", "stage": stage, "status": status, "detail": detail}
        event.update(extra)
        self.emit(event)

def _load_text_config(reference_dir: str, filename: str, header_lines: list[str], logger: logging.Logger) -> list[str]:
    """Load a line-per-entry config file, auto-generating a template if missing."""
    items = []
    filepath = os.path.join(reference_dir, filename)
    if os.path.exists(filepath):
        with open(filepath, 'r') as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith('#'):
                    items.append(line)
    else:
        logger.info(f"{filename} not found. Creating a template.")
        try:
            with open(filepath, 'w') as f:
                for h in header_lines:
                    f.write(h + "\n")
        except Exception as e:
            logger.warning(f"Failed to create {filename}: {e}")
    return items

def run_preflight_checks(raw_dir: str, reference_dir: str, raw_df: pl.DataFrame, logger: logging.Logger) -> str | None:
    logger.info("=== PRE-FLIGHT ACCOUNT COVERAGE ===")
    if len(raw_df) > 0:
        coverage = raw_df.group_by("Account").agg([
            pl.len().alias("count"),
            pl.col("Date").min().alias("min_date"),
            pl.col("Date").max().alias("max_date")
        ]).sort("Account")
        for row in coverage.iter_rows(named=True):
            logger.info(f"  {row['Account']}: {row['count']} rows ({row['min_date']} to {row['max_date']})")
    logger.info("===================================")

    reg_path = os.path.join(reference_dir, "Jenn Mike Finance Tracker - Mike Transaction Register.csv")
    max_reg_date = None
    if os.path.exists(reg_path):
        try:
            reg_df = pl.read_csv(reg_path, null_values=[""], infer_schema_length=0)
            reg_df = reg_df.rename({col: col.strip().lstrip('\ufeff') for col in reg_df.columns})
            if "Date" in reg_df.columns:
                parsed_dates = reg_df.select(
                    pl.coalesce([
                        pl.col("Date").str.strptime(pl.Date, "%Y-%m-%d", strict=False),
                        pl.col("Date").str.strptime(pl.Date, "%m/%d/%Y", strict=False),
                        pl.col("Date").str.strptime(pl.Date, "%Y/%m/%d", strict=False)
                    ]).alias("Date")
                ).drop_nulls(subset=["Date"])
                if len(parsed_dates) > 0:
                    max_reg_date = parsed_dates["Date"].max()
        except Exception as e:
            logger.warning(f"Failed to inspect register dates in {reg_path}: {e}")

    if max_reg_date is not None:
        logger.info(f"[PRE-FLIGHT] Last reconciled date in Mike Transaction Register: {max_reg_date}")

    cov_report = compute_account_coverage(raw_df, max_reg_date=str(max_reg_date) if max_reg_date is not None else None)
    if cov_report["missing_accounts"]:
        logger.warning(
            f"[PRE-FLIGHT] [!] Account coverage alert — missing account(s): {', '.join(cov_report['missing_accounts'])}"
        )
    for acc_info in cov_report["accounts"]:
        if acc_info["status"] == "stale":
            logger.warning(
                f"[PRE-FLIGHT] [!] Account coverage alert — {acc_info['account']} is stale: {acc_info['note']}"
            )
    if max_reg_date is not None:
        return str(max_reg_date)
    return None

def copy_to_macos_clipboard(output_df: pl.DataFrame, logger: logging.Logger):
    try:
        tsv_bytes = output_df.write_csv(include_header=True, separator="\t").encode("utf-8")
        subprocess.run(["pbcopy"], input=tsv_bytes, check=True)
        logger.info("Copied TSV output with header row to system clipboard (ready to paste into Google Sheets).")
    except Exception as e:
        logger.warning(f"Could not copy output to clipboard via pbcopy: {e}")

def log_review_digest(output_df: pl.DataFrame, logger: logging.Logger, amazon_diagnostics: list[dict] | None = None):
    """Log an actionable pre-paste digest highlighting unexpanded Amazon rows, uncertain flags, and top soft-filtered expenses."""
    if len(output_df) == 0:
        return
    logger.info("=== PRE-PASTE REVIEW DIGEST ===")
    diag_lookup = {}
    for d in (amazon_diagnostics or []):
        key = (d.get("date", ""), round(abs(float(d.get("amount", 0.0))), 2), d.get("account", ""))
        diag_lookup[key] = d.get("reason", "")

    unexpanded_amzn = output_df.filter(
        pl.col("Transaction Details").fill_null("").str.to_lowercase().str.contains("amzn|amazon")
        & ~pl.col("Transaction Details").fill_null("").str.to_lowercase().str.contains("prime member|kindle")
    )
    if len(unexpanded_amzn) > 0:
        logger.warning(f"  [!] {len(unexpanded_amzn)} unexpanded Amazon charge(s) (Order History.csv may need refreshing):")
        for r in unexpanded_amzn.head(10).iter_rows(named=True):
            diag_key = (str(r["Date"]), round(abs(float(r["Amount"] or 0.0)), 2), r["Account"])
            reason = diag_lookup.get(diag_key, "")
            suffix = f" — {reason}" if reason else ""
            logger.warning(f"      {r['Date']} | ${r['Amount']:.2f} | {r['Transaction Details']} ({r['Account']}){suffix}")
    else:
        logger.info("  [OK] All non-subscription Amazon charges expanded cleanly.")

    uncertain = output_df.filter(pl.col("LLM Categorization Flag").fill_null("") != "")
    if len(uncertain) > 0:
        logger.info(f"  [?] {len(uncertain)} transaction(s) flagged by Gemini for review:")
        for r in uncertain.head(10).iter_rows(named=True):
            logger.info(f"      {r['Date']} | ${r['Amount']:.2f} | {r['Transaction Details']} -> {r['Category']} [{r['LLM Categorization Flag']}]")

    soft_filtered_items = output_df.filter(
        (pl.col("Suggested Filter") == "Yes")
        & (pl.col("Amount") >= 25.0)
        & ~pl.col("Filter Reason").fill_null("").str.to_lowercase().str.contains("payment|transfer|refunded item")
    ).sort("Amount", descending=True)
    if len(soft_filtered_items) > 0:
        logger.info(f"  [~] Top soft-filtered personal expense(s) >= $25 ({len(soft_filtered_items)} total):")
        for r in soft_filtered_items.head(10).iter_rows(named=True):
            logger.info(f"      {r['Date']} | ${r['Amount']:.2f} | {r['Transaction Details']} [{r['Filter Reason']}]")
    logger.info("===============================")

def main():
    parser = argparse.ArgumentParser(description="Finance ETL Pipeline")
    parser.add_argument("--dry-run", action="store_true", help="Run extraction without calling Gemini or exporting data")
    parser.add_argument("--no-cache", action="store_true", help="Ignore existing merchant cache and force recategorization")
    parser.add_argument("--keep-last", type=int, default=3, help="Number of recent output files to keep in processed directory")
    parser.add_argument("--date-from", type=str, help="Filter transactions starting from this date (YYYY-MM-DD)")
    parser.add_argument("--date-to", type=str, help="Filter transactions up to this date (YYYY-MM-DD)")
    parser.add_argument("--since-last-register", action="store_true", help="Automatically filter transactions after the latest date in Mike Transaction Register.csv")
    parser.add_argument("--lookback-days", type=int, default=0, help="Settlement lookback days prior to max register date when using --since-last-register (anti-joined against register)")
    parser.add_argument("--no-clipboard", action="store_true", help="Skip copying TSV output to the system clipboard")
    parser.add_argument("--archive-raw", action="store_true", help="Move processed CSVs from data/raw/ into data/raw/archive/<timestamp>/ after a successful run")
    parser.add_argument("--abort-on-validation-failure", action="store_true", help="Abort export if pipeline validation fails")
    parser.add_argument("--sync-cache-from-register", action="store_true", help="Sync merchant_cache.json with latest categories from Mike Transaction Register.csv as locked entries")
    args = parser.parse_args()

    logger = setup_logger()
    progress = ProgressEmitter()
    
    raw_dir = "data/raw"
    reference_dir = "data/reference"
    processed_dir = "data/processed"
    
    progress.stage("extract", "running", "Extracting and parsing bank CSVs")
    logger.info("Processing bank data...")
    raw_df = process_bank_data(raw_dir)
    
    if len(raw_df) == 0:
        logger.info("No raw data found.")
        progress.stage("extract", "completed", "No raw data found", rows=0)
        for skipped_stage in ("amazon", "categorize", "validate", "export"):
            progress.stage(skipped_stage, "skipped", "No raw data to process")
        return
        
    max_reg_date = run_preflight_checks(raw_dir, reference_dir, raw_df, logger)
    
    if args.since_last_register and not args.date_from and max_reg_date is not None:
        raw_df = filter_since_last_register(raw_df, reference_dir, max_reg_date, lookback_days=args.lookback_days)
        logger.info(f"Applied --since-last-register filter (register-aware cutoff: {max_reg_date}, lookback={args.lookback_days}d). Rows remaining: {len(raw_df)}")
    elif not args.date_from and not args.since_last_register and max_reg_date is not None and str(raw_df["Date"].min()) <= max_reg_date:
        logger.warning(
            f"Raw data contains transactions on or before the last register date ({max_reg_date}). "
            f"Consider passing --since-last-register or --date-from to avoid duplicate register entries."
        )
        
    if args.date_from:
        raw_df = raw_df.filter(pl.col('Date') >= pl.lit(args.date_from).str.strptime(pl.Date, "%Y-%m-%d"))
        logger.info(f"Applied date-from filter: {args.date_from}. Rows remaining: {len(raw_df)}")
    if args.date_to:
        raw_df = raw_df.filter(pl.col('Date') <= pl.lit(args.date_to).str.strptime(pl.Date, "%Y-%m-%d"))
        logger.info(f"Applied date-to filter: {args.date_to}. Rows remaining: {len(raw_df)}")
        
    if len(raw_df) == 0:
        logger.info("No data left after date filtering.")
        progress.stage("extract", "completed", "No rows left after filtering", rows=0, max_reg_date=max_reg_date)
        for skipped_stage in ("amazon", "categorize", "validate", "export"):
            progress.stage(skipped_stage, "skipped", "No rows remaining after filter")
        return

    progress.stage("extract", "completed", f"Extracted {len(raw_df)} rows", rows=len(raw_df), max_reg_date=max_reg_date)

    progress.stage("amazon", "running", "Expanding Amazon shipments and refunds")
    amazon_processor = AmazonProcessor(reference_dir)
    df = amazon_processor.process_transactions(raw_df)
    personal_items_profile = amazon_processor.get_personal_items_profile()
    progress.stage(
        "amazon",
        "completed",
        f"{len(df)} rows post-expansion ({len(personal_items_profile)} profile items)",
        rows=len(df),
        personal_profile_count=len(personal_items_profile),
    )
        
    unique_merchants = df['Transaction Details'].unique().to_list()
    
    personal_keywords = _load_text_config(
        reference_dir, 'personal_soft_filter_keywords.txt',
        [
            "# Add personal keywords or concepts here, one per line.",
            "# The Gemini LLM will soft-filter any transactions semantically matching these concepts (e.g. 'Art supplies').",
            "# Example:",
            "# Art supplies"
        ],
        logger
    )
    logger.info(f"Loaded {len(personal_keywords)} personal filtering keyword(s).")

    exclusion_keywords = _load_text_config(
        reference_dir, 'personal_soft_filter_exclusions.txt',
        [
            "# Add semantic concepts or keywords here, one per line, that should NEVER be soft-filtered.",
            "# The Gemini LLM will NOT soft-filter transactions semantically matching these concepts, even if they match 'personal_soft_filter_keywords.txt'.",
            "# Example:",
            "# Groceries"
        ],
        logger
    )
    logger.info(f"Loaded {len(exclusion_keywords)} personal filtering exclusion(s).")

    category_hints = _load_text_config(
        reference_dir, 'category_hints.txt',
        [
            "# Add semantic category hints here, one per line.",
            "# The Gemini LLM will prioritize these concepts when choosing a category.",
            "# Example:",
            "# Any time there is a McDonald's related transaction then we should use the category that best approximates fast-food"
        ],
        logger
    )
    logger.info(f"Loaded {len(category_hints)} category hint(s).")
    
    if args.sync_cache_from_register:
        sync_res = sync_cache_from_register(reference_dir, apply=not args.dry_run)
        if args.dry_run:
            logger.info(f"[DRY-RUN] Register-to-cache drift detected: {sync_res['drift_count']} merchant(s).")
        else:
            logger.info(f"Synced {sync_res['updated_count']} merchant cache entry(ies) from register ({sync_res['drift_count']} drift detected).")

    if args.dry_run:
        logger.info(f"[DRY-RUN] Found {len(unique_merchants)} unique merchants. Skipping Gemini API call and export.")
        logger.info(f"[DRY-RUN] Total rows extracted: {len(df)}")
        
        # Print breakdown by account
        account_counts = df['Account'].value_counts()
        for row in account_counts.iter_rows(named=True):
            logger.info(f"[DRY-RUN]   {row['Account']}: {row['count']} rows")
            
        # Calculate actual API calls needed (deterministic rules + direction-aware cache)
        allowed_cats = load_allowed_categories(reference_dir)
        det_rules, _ = parse_deterministic_rules(category_hints, allowed_categories=allowed_cats or None)
        merchant_cache = load_merchant_cache(reference_dir, allowed_categories=allowed_cats or None)

        pairs_df = (
            df.with_columns(
                pl.col("Transaction Details").fill_null("").alias("_orig"),
                pl.when(pl.col("Amount") < 0).then(pl.lit("expense")).otherwise(pl.lit("credit")).alias("_dir"),
            )
            .select(["_orig", "_dir"])
            .unique()
        )
        normalized_keys = set()
        det_hits = 0
        cached_count = 0
        uncached_keys = set()
        for row in pairs_df.iter_rows(named=True):
            orig = row["_orig"]
            direction = row["_dir"]
            norm = normalize_merchant_name(orig)
            comp_key = make_merchant_cache_key(norm, direction)
            normalized_keys.add(comp_key)
            if match_deterministic_rule(orig, direction, det_rules) is not None:
                det_hits += 1
            elif lookup_merchant_cache(merchant_cache, norm, direction) is not None:
                cached_count += 1
            else:
                uncached_keys.add(comp_key)

        uncached_count = len(uncached_keys)
        logger.info(f"[DRY-RUN] Merchant Cache Breakdown:")
        logger.info(f"[DRY-RUN]   Raw Unique Merchants: {len(unique_merchants)}")
        logger.info(f"[DRY-RUN]   Normalized Direction-Aware Keys: {len(normalized_keys)}")
        logger.info(f"[DRY-RUN]   Deterministic Rule Hits: {det_hits}")
        logger.info(f"[DRY-RUN]   Merchants in Cache: {cached_count}")
        logger.info(f"[DRY-RUN]   API Calls Needed: {uncached_count}")
        logger.info(f"[DRY-RUN] Configuration:")
        logger.info(f"[DRY-RUN]   Personal Keywords: {len(personal_keywords)}")
        logger.info(f"[DRY-RUN]   Exclusion Keywords: {len(exclusion_keywords)}")
        logger.info(f"[DRY-RUN]   Category Hints: {len(category_hints)} ({len(det_rules)} deterministic)")

        progress.stage(
            "categorize",
            "skipped",
            f"Dry-run: {uncached_count} API call(s) needed ({det_hits} rule hits)",
            uncached_count=uncached_count,
        )
        progress.stage("validate", "skipped", "Skipped in dry-run")
        progress.stage("export", "skipped", "Skipped in dry-run")
        return
        
    if args.no_cache:
        cache_path = os.path.join(reference_dir, 'merchant_cache.json')
        if os.path.exists(cache_path):
            os.remove(cache_path)
            logger.info("Cleared existing merchant cache (--no-cache passed).")

    logger.info(f"Found {len(unique_merchants)} unique merchants. Calling Gemini for categorization...")
    progress.stage("categorize", "running", f"Categorizing {len(unique_merchants)} unique merchants")

    def _on_categorization_batch(batch_current: int, batch_total: int, batch_size: int) -> None:
        progress.stage(
            "categorize",
            "running",
            f"Batch {batch_current} of {batch_total} ({batch_size} merchants)",
            batch_current=batch_current,
            batch_total=batch_total,
            batch_size=batch_size,
        )
    
    mapping = call_gemini_categorization(
        unique_merchants,
        reference_dir,
        personal_items_profile,
        personal_keywords,
        exclusion_keywords,
        category_hints,
        transactions_df=df,
        progress_callback=_on_categorization_batch,
    )
    progress.stage("categorize", "completed", f"Categorized {len(unique_merchants)} unique merchants")
    
    logger.info("Formatting output...")
    output_df = format_output(df, mapping)
    
    progress.stage("validate", "running", "Running multi-stage validation checks")
    logger.info("Running validation checks...")
    allowed_categories = load_allowed_categories(reference_dir)
    is_valid, messages = validate_pipeline(raw_df, df, output_df, allowed_categories=allowed_categories)
    for msg in messages:
        if "[FLAG]" in msg:
            logger.warning(msg)
        else:
            logger.info(msg)
            
    if args.abort_on_validation_failure and not is_valid:
        logger.error("Validation failed and --abort-on-validation-failure is set. Aborting export.")
        progress.stage("validate", "failed", "Validation failed")
        progress.stage("export", "aborted", "Aborted due to --abort-on-validation-failure")
        sys.exit(1)

    if is_valid:
        progress.stage("validate", "completed", "Validation passed")
    else:
        progress.stage("validate", "warning", "Validation completed with warnings")

    progress.stage("export", "running", "Writing consolidated ledger and manifest")
            
    # Calculate Cache Hit Rate (direction-aware with legacy fallback)
    merchant_cache = load_merchant_cache(reference_dir)
    post_pairs = (
        df.with_columns(
            pl.col("Transaction Details").fill_null("").map_elements(normalize_merchant_name, return_dtype=pl.Utf8).alias("_norm"),
            pl.when(pl.col("Amount") < 0).then(pl.lit("expense")).otherwise(pl.lit("credit")).alias("_dir"),
        )
        .select(["_norm", "_dir"])
        .unique()
    )
    normalized_merchants = {make_merchant_cache_key(r["_norm"], r["_dir"]) for r in post_pairs.iter_rows(named=True)}
    cached_count = sum(
        1 for r in post_pairs.iter_rows(named=True)
        if lookup_merchant_cache(merchant_cache, r["_norm"], r["_dir"]) is not None
    )
            
    # Calculate summary metrics from output_df
    # output_df['Date'] is likely string "YYYY-MM-DD" per schema, but could be Date type. 
    # To be safe, we'll stringify or just min/max directly.
    min_date = output_df['Date'].min()
    max_date = output_df['Date'].max()
    
    total_income = abs(output_df.filter(output_df['Amount'] < 0)['Amount'].sum())
    total_expense = output_df.filter(output_df['Amount'] > 0)['Amount'].sum()
    
    flagged_merchants = len(output_df.filter(output_df['Suggested Filter'] == 'Yes'))
    
    logger.info("=== POST-RUN SUMMARY ===")
    logger.info(f"Date Range: {min_date} to {max_date}")
    logger.info(f"Total Income: ${total_income:.2f}")
    logger.info(f"Total Expenses: ${total_expense:.2f}")
    logger.info(f"Cache Hit Rate: {cached_count}/{len(normalized_merchants)} merchants cached")
    logger.info(f"Flagged Merchants (Suggested Filter='Yes'): {flagged_merchants}")
    logger.info("Row Count by Account:")
    
    account_counts = output_df.group_by('Account').agg([
        pl.col('Amount').count().alias('count'),
        pl.col('Amount').sum().alias('total')
    ])
    for row in account_counts.iter_rows(named=True):
        logger.info(f"  {row['Account']}: {row['count']} rows, Net Total: ${row['total']:.2f}")
    logger.info("========================")
    
    log_review_digest(output_df, logger, amazon_diagnostics=amazon_processor.get_unmatched_diagnostics())
        
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    unique_id = uuid.uuid4().hex[:8]
    filename = f"consolidated_ledger_{timestamp}_{unique_id}.csv"
    output_path = os.path.join(processed_dir, filename)
    latest_path = os.path.join(processed_dir, "consolidated_ledger_latest.csv")
    os.makedirs(processed_dir, exist_ok=True)
    output_df.write_csv(output_path)
    output_df.write_csv(latest_path)
    logger.info(f"Success! Exported {len(output_df)} rows to {output_path} (and updated {latest_path})")

    if not args.no_clipboard:
        copy_to_macos_clipboard(output_df, logger)

    manifest = {
        "timestamp": timestamp,
        "input_files_total_rows": len(df),
        "input_account_rows": {row['Account']: row['count'] for row in account_counts.iter_rows(named=True)},
        "total_output_rows": len(output_df),
        "cache_hits": cached_count,
        "cache_misses": len(normalized_merchants) - cached_count,
        "validation_passed": is_valid,
        "output_filename": filename
    }
    
    manifest_path = os.path.join(processed_dir, 'run_manifest.jsonl')
    try:
        with open(manifest_path, 'a') as f:
            f.write(json.dumps(manifest) + '\n')
    except Exception as e:
        logger.error(f"Failed to write run manifest: {e}")

    # Cleanup old processed files
    processed_files = glob.glob(os.path.join(processed_dir, 'consolidated_ledger_20*.csv'))
    processed_files.sort(key=os.path.getmtime)
    if len(processed_files) > args.keep_last:
        files_to_delete = processed_files[:-args.keep_last]
        for f in files_to_delete:
            os.remove(f)
        logger.info(f"Cleaned up {len(files_to_delete)} old output file(s) in {processed_dir}.")

    if args.archive_raw:
        parse_report = get_last_parse_report()
        parsed_csvs = parse_report.get("parsed_files", [])
        failed_csvs = parse_report.get("failed_files", [])
        if not is_valid or failed_csvs:
            logger.warning("Skipping --archive-raw because pipeline validation or file parsing reported issues.")
        elif parsed_csvs:
            archive_dir = os.path.join(raw_dir, "archive", timestamp)
            os.makedirs(archive_dir, exist_ok=True)
            for f in parsed_csvs:
                if os.path.exists(f):
                    shutil.move(f, os.path.join(archive_dir, os.path.basename(f)))
            logger.info(f"Archived {len(parsed_csvs)} successfully processed raw CSV file(s) to {archive_dir}.")

    progress.stage("export", "completed", f"Exported {len(output_df)} rows to {filename}", rows=len(output_df))

if __name__ == "__main__":
    main()
