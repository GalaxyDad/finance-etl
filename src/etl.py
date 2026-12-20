import os
import csv
import glob
import polars as pl
from google import genai
import json
import random
import logging
import re
import time
import hashlib
import tempfile
from datetime import datetime, timedelta, timezone
from dotenv import load_dotenv
from src.amazon import AmazonProcessor

load_dotenv()

logger = logging.getLogger(__name__)

EXPECTED_ACCOUNTS: tuple[str, ...] = (
    "rogers_cc",
    "simplii",
    "cibc",
    "wealthsimple_activities",
    "wealthsimple_credit",
)

_CACHE_KEY_SEP = "||"
_VALID_DIRECTIONS = frozenset({"expense", "credit"})
_DETERMINISTIC_RULE_RE = re.compile(r"^(EXACT|CONTAINS)\s*:\s*(.+?)\s*=>\s*(.+)$", re.IGNORECASE)


def _atomic_write_json(path: str, payload: dict) -> None:
    """Atomically write JSON to disk using a same-directory temp file and os.replace."""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp_name = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=parent, prefix=".tmp_", delete=False
        ) as tmp_file:
            tmp_name = tmp_file.name
            json.dump(payload, tmp_file, indent=4)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_name, path)
        tmp_name = None
    finally:
        if tmp_name is not None and os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def make_merchant_cache_key(normalized_merchant: str, direction: str) -> str:
    """Build a direction-aware cache key ('MERCHANT||expense' or 'MERCHANT||credit')."""
    if direction not in _VALID_DIRECTIONS:
        raise ValueError(f"Invalid direction {direction!r}; expected 'expense' or 'credit'.")
    return f"{normalized_merchant}{_CACHE_KEY_SEP}{direction}"


def split_merchant_cache_key(key: str) -> tuple[str, str | None]:
    """Split a cache key into (merchant, direction_or_none)."""
    if not isinstance(key, str):
        return "", None
    if _CACHE_KEY_SEP in key:
        merchant_part, suffix = key.rsplit(_CACHE_KEY_SEP, 1)
        if suffix in _VALID_DIRECTIONS:
            return merchant_part, suffix
    return key, None


def lookup_merchant_cache(cache: dict, normalized_merchant: str, direction: str | None = None) -> dict | None:
    """Look up a direction-aware cache entry first, falling back to legacy merchant-only key."""
    if not isinstance(cache, dict) or not normalized_merchant:
        return None
    if direction in _VALID_DIRECTIONS:
        composite = make_merchant_cache_key(normalized_merchant, direction)
        if composite in cache:
            return cache[composite]
    if normalized_merchant in cache:
        return cache[normalized_merchant]
    return None


def _parse_deterministic_line(line: str) -> tuple[dict | None, str | None]:
    """Parse a single EXACT:/CONTAINS: line. Returns (rule_dict, error_message)."""
    stripped = (line or "").strip()
    match = _DETERMINISTIC_RULE_RE.match(stripped)
    if not match:
        return None, None

    kind = match.group(1).upper()
    pattern = match.group(2).strip()
    rhs = match.group(3).strip()
    if not pattern:
        return None, f"Deterministic rule pattern cannot be empty: {stripped}"

    parts = [p.strip() for p in rhs.split("|")]
    category = parts[0].strip() if parts else ""
    if not category:
        return None, f"Deterministic rule category cannot be empty: {stripped}"

    sign_filter = None
    filter_reason = ""
    for modifier in parts[1:]:
        if not modifier:
            continue
        if ":" not in modifier:
            return None, f"Invalid deterministic rule modifier '{modifier}' in: {stripped}"
        mod_key, mod_val = modifier.split(":", 1)
        mod_key_upper = mod_key.strip().upper()
        mod_val_clean = mod_val.strip()
        if mod_key_upper == "SIGN":
            sig = mod_val_clean.lower()
            if sig not in _VALID_DIRECTIONS:
                return None, f"Invalid SIGN modifier '{mod_val_clean}' (expected 'expense' or 'credit') in: {stripped}"
            sign_filter = sig
        elif mod_key_upper == "FILTER":
            if not mod_val_clean:
                return None, f"FILTER modifier requires a reason in: {stripped}"
            filter_reason = mod_val_clean
        else:
            return None, f"Unknown modifier '{mod_key.strip()}' in: {stripped}"

    return (
        {
            "kind": kind,
            "pattern": pattern,
            "pattern_upper": pattern.upper(),
            "category": category,
            "sign": sign_filter,
            "filter_reason": filter_reason,
            "raw": stripped,
        },
        None,
    )


def validate_deterministic_rules(category_hints: list[str] | None, allowed_categories: list[str] | None = None) -> list[str]:
    """Validate deterministic EXACT:/CONTAINS: lines and return a list of error strings."""
    errors: list[str] = []
    allowed_set = set(allowed_categories) if allowed_categories else set()
    for line in (category_hints or []):
        rule, err = _parse_deterministic_line(line)
        if err:
            errors.append(err)
            continue
        if rule is None:
            continue
        if allowed_set and rule["category"] not in allowed_set:
            errors.append(
                f"Deterministic rule references unknown category '{rule['category']}' (not in Categories.csv): {rule['raw']}"
            )
    return errors


def parse_deterministic_rules(
    category_hints: list[str] | None,
    allowed_categories: list[str] | None = None,
) -> tuple[list[dict], list[str]]:
    """Split category hints into (deterministic_rules, remaining_llm_hints)."""
    det_rules: list[dict] = []
    llm_hints: list[str] = []
    allowed_set = set(allowed_categories) if allowed_categories else set()

    for line in (category_hints or []):
        rule, err = _parse_deterministic_line(line)
        if err:
            logger.warning(f"Skipping invalid deterministic rule: {err}")
            continue
        if rule is None:
            llm_hints.append(line)
            continue
        if allowed_set and rule["category"] not in allowed_set:
            logger.warning(
                f"Skipping deterministic rule with unknown category '{rule['category']}': {rule['raw']}"
            )
            continue
        det_rules.append(rule)
    return det_rules, llm_hints


def match_deterministic_rule(merchant: str, direction: str | None, rules: list[dict]) -> dict | None:
    """Match a merchant and optional direction against parsed deterministic fast-path rules."""
    if not rules or not isinstance(merchant, str) or not merchant.strip():
        return None
    raw_upper = merchant.strip().upper()
    norm_upper = normalize_merchant_name(merchant)
    for rule in rules:
        req_sign = rule.get("sign")
        if req_sign and direction in _VALID_DIRECTIONS and direction != req_sign:
            continue
        if req_sign and direction is None:
            continue
        pat = rule["pattern_upper"]
        matched = False
        if rule["kind"] == "EXACT":
            matched = (raw_upper == pat) or (norm_upper == pat)
        else:
            matched = (pat in raw_upper) or (pat in norm_upper)
        if matched:
            filter_reason = rule.get("filter_reason") or ""
            return {
                "category": rule["category"],
                "categorization_explanation": f"Rule {rule['kind']}: {rule['pattern']}"[:60],
                "flag": "",
                "suggested_filter": "Yes" if filter_reason else "No",
                "filter_reason": filter_reason,
                "source": "deterministic",
            }
    return None


def compute_account_coverage(
    raw_df: pl.DataFrame | None,
    max_reg_date: str | None = None,
    stale_days: int = 14,
) -> dict:
    """Evaluate row counts, date ranges, and missing/stale alerts across all EXPECTED_ACCOUNTS."""
    per_account: dict[str, dict] = {}
    cohort_max_dt = None

    if raw_df is not None and len(raw_df) > 0 and {"Account", "Date"}.issubset(set(raw_df.columns)):
        grouped = raw_df.group_by("Account").agg([
            pl.len().alias("count"),
            pl.col("Date").min().alias("min_date"),
            pl.col("Date").max().alias("max_date"),
        ])
        for row in grouped.iter_rows(named=True):
            acc = row["Account"]
            min_dt = row["min_date"]
            max_dt = row["max_date"]
            if max_dt is not None and (cohort_max_dt is None or max_dt > cohort_max_dt):
                cohort_max_dt = max_dt
            per_account[acc] = {
                "count": int(row["count"]),
                "min_date": str(min_dt) if min_dt is not None else None,
                "max_date": str(max_dt) if max_dt is not None else None,
                "max_date_obj": max_dt,
            }

    ref_dt = cohort_max_dt
    if ref_dt is None and max_reg_date:
        try:
            ref_dt = datetime.strptime(max_reg_date, "%Y-%m-%d").date()
        except ValueError:
            ref_dt = None

    accounts_report: list[dict] = []
    missing_accounts: list[str] = []
    stale_accounts: list[str] = []

    all_accounts = list(EXPECTED_ACCOUNTS) + sorted(a for a in per_account if a not in EXPECTED_ACCOUNTS)
    for acc in all_accounts:
        info = per_account.get(acc)
        if not info or info["count"] == 0:
            missing_accounts.append(acc)
            accounts_report.append({
                "account": acc,
                "count": 0,
                "min_date": None,
                "max_date": None,
                "lag_days": None,
                "status": "missing",
                "note": "No staged rows for this account",
            })
            continue

        max_dt_obj = info["max_date_obj"]
        lag_days = (ref_dt - max_dt_obj).days if (ref_dt is not None and max_dt_obj is not None) else 0
        if lag_days > stale_days:
            status = "stale"
            stale_accounts.append(acc)
            note = f"Latest row is {lag_days} days behind {ref_dt}"
        else:
            status = "ok"
            note = f"{info['min_date']} to {info['max_date']}"

        accounts_report.append({
            "account": acc,
            "count": info["count"],
            "min_date": info["min_date"],
            "max_date": info["max_date"],
            "lag_days": max(0, lag_days) if lag_days is not None else None,
            "status": status,
            "note": note,
        })

    return {
        "reference_date": str(ref_dt) if ref_dt is not None else None,
        "stale_days": stale_days,
        "accounts": accounts_report,
        "missing_accounts": missing_accounts,
        "stale_accounts": stale_accounts,
    }

_LAST_PARSE_REPORT = {
    "parsed_files": [],
    "skipped_files": [],
    "failed_files": []
}

def get_last_parse_report() -> dict:
    """Return a copy of the most recent process_bank_data file parsing report."""
    return {
        "parsed_files": list(_LAST_PARSE_REPORT["parsed_files"]),
        "skipped_files": list(_LAST_PARSE_REPORT["skipped_files"]),
        "failed_files": list(_LAST_PARSE_REPORT["failed_files"])
    }

def check_and_update_keywords_hash(reference_dir: str, personal_keywords: list[str] = None, exclusion_keywords: list[str] = None, category_hints: list[str] = None) -> bool:
    """
    Checks if personal keywords, exclusions, or category hints have changed since the last run by comparing SHA256 hashes.
    If changed, invalidates unlocked entries in merchant_cache.json (preserving locked entries; removing file if none remain).
    Returns True if cache was invalidated due to keywords change, False otherwise.
    """
    combined_data = {
        "personal_keywords": sorted(personal_keywords or []),
        "exclusion_keywords": sorted(exclusion_keywords or []),
        "category_hints": sorted(category_hints or [])
    }
    keywords_json = json.dumps(combined_data)
    current_hash = hashlib.sha256(keywords_json.encode('utf-8')).hexdigest()
    
    hash_path = os.path.join(reference_dir, '.keywords_hash')
    cache_path = os.path.join(reference_dir, 'merchant_cache.json')
    invalidated = False
    
    if os.path.exists(hash_path):
        try:
            with open(hash_path, 'r') as f:
                prev_hash = f.read().strip()
            if prev_hash != current_hash:
                if os.path.exists(cache_path):
                    preserved_locked = {}
                    try:
                        with open(cache_path, 'r', encoding='utf-8') as cf:
                            raw_cache = json.load(cf)
                        if isinstance(raw_cache, dict):
                            preserved_locked = {
                                k: v for k, v in raw_cache.items()
                                if isinstance(v, dict) and v.get("locked") is True
                            }
                    except Exception as read_err:
                        logger.warning(f"Error reading cache for selective invalidation: {read_err}")
                    if preserved_locked:
                        _atomic_write_json(cache_path, preserved_locked)
                        logger.info(
                            f"Rule files changed since last run. Evicted unlocked cache entries and preserved {len(preserved_locked)} locked entry(ies)."
                        )
                    else:
                        os.remove(cache_path)
                        logger.info("Rule files changed since last run. Invalidated merchant cache.")
                invalidated = True
        except Exception as e:
            logger.warning(f"Error checking keywords hash: {e}")
    
    try:
        with open(hash_path, 'w') as f:
            f.write(current_hash)
    except Exception as e:
        logger.warning(f"Failed to update keywords hash file: {e}")
        
    return invalidated

class BankParser:
    file_pattern: str
    
    def can_parse_headers(self, headers: set[str]) -> bool:
        return False
    
    def parse(self, filepath: str) -> pl.DataFrame:
        raise NotImplementedError

class RogersParser(BankParser):
    file_pattern = 'rogers_transactions*.csv'
    
    def can_parse_headers(self, headers: set[str]) -> bool:
        return "date" in headers and "amount" in headers and ("merchant name" in headers or "details" in headers) and ("activity status" in headers or "reference number" in headers)
    
    def parse(self, filepath: str) -> pl.DataFrame:
        df = pl.read_csv(filepath, null_values=[""], infer_schema_length=0)
        df = df.rename({col: col.strip() for col in df.columns})
        if "Activity Status" in df.columns:
            df = df.filter(
                ~pl.col("Activity Status").fill_null("").str.strip_chars().str.to_uppercase().is_in(["PENDING", "DECLINED"])
            )
        df = df.with_columns(
            pl.coalesce([
                pl.col('Date').str.strptime(pl.Date, "%Y-%m-%d", strict=False),
                pl.col('Date').str.strptime(pl.Date, "%m/%d/%Y", strict=False),
                pl.col('Date').str.strptime(pl.Date, "%Y/%m/%d", strict=False)
            ]).alias('Date'),
            (pl.col('Amount').str.replace_all(r'[\$,]', '').cast(pl.Float64, strict=False) * -1).alias('Amount'),
            pl.lit('rogers_cc').alias('Account')
        )
        df = df.drop_nulls(subset=['Date'])
        
        if "Details" in df.columns:
            df = df.rename({"Details": "Transaction Details"})
        elif "Merchant Name" in df.columns:
            df = df.rename({"Merchant Name": "Transaction Details"})
            
        df = df.with_columns(pl.col("Transaction Details").str.strip_chars().alias("Transaction Details"))
            
        if "Reference Number" in df.columns:
            df = df.with_columns(pl.col("Reference Number").str.strip_chars('"').alias("Reference Number"))
        else:
            df = df.with_columns(pl.lit(None, dtype=pl.Utf8).alias("Reference Number"))
            
        return df.select(["Date", "Transaction Details", "Amount", "Account", "Reference Number"])

class SimpliiParser(BankParser):
    file_pattern = 'simplii*.csv'
    
    def can_parse_headers(self, headers: set[str]) -> bool:
        return {"date", "transaction details", "funds out", "funds in"}.issubset(headers)
    
    def parse(self, filepath: str) -> pl.DataFrame:
        df = pl.read_csv(filepath, null_values=[""], infer_schema_length=0)
        df = df.rename({col: col.strip() for col in df.columns})
        df = df.with_columns(
            pl.coalesce([
                pl.col('Date').str.strptime(pl.Date, "%m/%d/%Y", strict=False),
                pl.col('Date').str.strptime(pl.Date, "%Y-%m-%d", strict=False),
                pl.col('Date').str.strptime(pl.Date, "%Y/%m/%d", strict=False)
            ]).alias('Date'),
            pl.col('Funds Out').str.replace_all(r'[\$,]', '').cast(pl.Float64, strict=False).fill_null(0.0),
            pl.col('Funds In').str.replace_all(r'[\$,]', '').cast(pl.Float64, strict=False).fill_null(0.0)
        )
        df = df.drop_nulls(subset=['Date'])
        df = df.with_columns(
            pl.col('Transaction Details').str.strip_chars().alias('Transaction Details'),
            (pl.col('Funds In') - pl.col('Funds Out')).alias('Amount'),
            pl.lit('simplii').alias('Account'),
            pl.lit(None, dtype=pl.Utf8).alias('Reference Number')
        )
        return df.select(["Date", "Transaction Details", "Amount", "Account", "Reference Number"])

class CIBCParser(BankParser):
    file_pattern = 'cibc*.csv'
    
    def parse(self, filepath: str) -> pl.DataFrame:
        df = pl.read_csv(filepath, has_header=False, null_values=[""], infer_schema_length=0)
        df = df.rename({
            "column_1": "Date", 
            "column_2": "Transaction Details", 
            "column_3": "Debit", 
            "column_4": "Credit", 
            "column_5": "Card"
        })
        df = df.with_columns(
            pl.coalesce([
                pl.col('Date').str.strptime(pl.Date, "%Y-%m-%d", strict=False),
                pl.col('Date').str.strptime(pl.Date, "%m/%d/%Y", strict=False),
                pl.col('Date').str.strptime(pl.Date, "%Y/%m/%d", strict=False)
            ]).alias('Date'),
            pl.col('Debit').str.replace_all(r'[\$,]', '').cast(pl.Float64, strict=False).fill_null(0.0),
            pl.col('Credit').str.replace_all(r'[\$,]', '').cast(pl.Float64, strict=False).fill_null(0.0)
        )
        df = df.drop_nulls(subset=['Date'])
        df = df.with_columns(
            pl.col('Transaction Details').str.strip_chars().alias('Transaction Details'),
            (pl.col('Credit') - pl.col('Debit')).alias('Amount'),
            pl.lit('cibc').alias('Account'),
            pl.lit(None, dtype=pl.Utf8).alias('Reference Number')
        )
        return df.select(["Date", "Transaction Details", "Amount", "Account", "Reference Number"])

class WSActivitiesParser(BankParser):
    file_pattern = 'chequing-activities*.csv'
    
    def can_parse_headers(self, headers: set[str]) -> bool:
        return {"transaction_date", "transaction_type", "transaction_sub_type", "payee", "amount"}.issubset(headers)
    
    def parse(self, filepath: str) -> pl.DataFrame:
        df = pl.read_csv(filepath, null_values=[""], infer_schema_length=0)
        df = df.rename({col: col.strip() for col in df.columns})
        df = df.filter(
            ~pl.col('transaction_date').str.starts_with("As of") &
            pl.col('transaction_date').str.contains(r"^\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4}")
        )
        if "status" in df.columns:
            df = df.filter(
                ~pl.col("status").fill_null("").str.strip_chars().str.to_lowercase().is_in(["pending", "declined", "cancelled"])
            )
        df = df.with_columns(
            pl.coalesce([
                pl.col('transaction_date').str.strptime(pl.Date, "%Y-%m-%d", strict=False),
                pl.col('transaction_date').str.strptime(pl.Date, "%m/%d/%Y", strict=False),
                pl.col('transaction_date').str.strptime(pl.Date, "%Y/%m/%d", strict=False)
            ]).alias('Date'),
            pl.lit('wealthsimple_activities').alias('Account'),
            pl.when(pl.col('payee').is_not_null() & (pl.col('payee') != ""))
            .then(pl.col('payee'))
            .when(pl.col('transaction_sub_type').is_not_null() & (pl.col('transaction_sub_type') != ""))
            .then(pl.col('transaction_type') + pl.lit(" - ") + pl.col('transaction_sub_type'))
            .otherwise(pl.col('transaction_type'))
            .str.strip_chars()
            .alias('Transaction Details'),
            pl.col('amount').str.replace_all(r'[\$,]', '').cast(pl.Float64, strict=False).alias('Amount'),
            pl.lit(None, dtype=pl.Utf8).alias('Reference Number')
        )
        df = df.drop_nulls(subset=['Date'])
        return df.select(["Date", "Transaction Details", "Amount", "Account", "Reference Number"])

class WSCreditParser(BankParser):
    file_pattern = 'credit-card-activities*.csv'
    
    def can_parse_headers(self, headers: set[str]) -> bool:
        return {"transaction_date", "transaction_type", "merchant", "amount"}.issubset(headers) and "payee" not in headers
    
    def parse(self, filepath: str) -> pl.DataFrame:
        df = pl.read_csv(filepath, null_values=[""], infer_schema_length=0)
        df = df.rename({col: col.strip() for col in df.columns})
        df = df.filter(
            ~pl.col('transaction_date').str.starts_with("As of") &
            pl.col('transaction_date').str.contains(r"^\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4}")
        )
        if "status" in df.columns:
            df = df.filter(
                ~pl.col("status").fill_null("").str.strip_chars().str.to_lowercase().is_in(["pending", "declined", "cancelled"])
            )
        df = df.with_columns(
            pl.coalesce([
                pl.col('transaction_date').str.strptime(pl.Date, "%Y-%m-%d", strict=False),
                pl.col('transaction_date').str.strptime(pl.Date, "%m/%d/%Y", strict=False),
                pl.col('transaction_date').str.strptime(pl.Date, "%Y/%m/%d", strict=False)
            ]).alias('Date'),
            pl.lit('wealthsimple_credit').alias('Account'),
            pl.when(pl.col('merchant').is_null() | (pl.col('merchant') == "")).then(pl.col('transaction_type')).otherwise(pl.col('merchant')).str.strip_chars().alias('Transaction Details'),
            pl.col('amount').str.replace_all(r'[\$,]', '').cast(pl.Float64, strict=False).alias('Amount'),
            pl.lit(None, dtype=pl.Utf8).alias('Reference Number')
        )
        df = df.drop_nulls(subset=['Date'])
        return df.select(["Date", "Transaction Details", "Amount", "Account", "Reference Number"])

BANK_PARSERS = [
    RogersParser(),
    SimpliiParser(),
    CIBCParser(),
    WSActivitiesParser(),
    WSCreditParser()
]


def _ci_glob(directory: str, pattern: str) -> list[str]:
    """Case-insensitive glob within a directory."""
    import fnmatch
    if not os.path.isdir(directory):
        return []
    return sorted(
        os.path.join(directory, f)
        for f in os.listdir(directory)
        if fnmatch.fnmatch(f.lower(), pattern.lower())
    )


def _detect_parser_by_headers(filepath: str) -> BankParser | None:
    """Inspect the first row of an unrecognized CSV file to auto-detect a matching BankParser."""
    try:
        with open(filepath, 'r', encoding='utf-8', errors='replace') as f:
            reader = csv.reader(f)
            first_row = next(reader, None)
        if not first_row:
            return None
        headers = {col.strip().lstrip('\ufeff').lower() for col in first_row if col}
        for parser in BANK_PARSERS:
            if parser.can_parse_headers(headers):
                return parser
    except Exception:
        pass
    return None


def process_bank_data(raw_dir):
    dfs = []
    matched_files = set()
    _LAST_PARSE_REPORT["parsed_files"] = []
    _LAST_PARSE_REPORT["skipped_files"] = []
    _LAST_PARSE_REPORT["failed_files"] = []
    
    def _parse_and_collect(filepath: str, parser: BankParser):
        try:
            df = parser.parse(filepath)
            _LAST_PARSE_REPORT["parsed_files"].append(filepath)
            if len(df) > 0:
                df = df.sort(["Date", "Transaction Details", "Amount", "Account"])
                df = df.with_columns(
                    pl.col("Date").cum_count().over(["Date", "Transaction Details", "Amount", "Account"]).alias("_occur_idx")
                )
                dfs.append(df)
        except Exception as e:
            _LAST_PARSE_REPORT["failed_files"].append(filepath)
            logger.error(f"Error parsing file {filepath} with {parser.__class__.__name__}: {e}")
    
    for parser in BANK_PARSERS:
        files = _ci_glob(raw_dir, parser.file_pattern)
        for f in files:
            matched_files.add(f)
            _parse_and_collect(f, parser)
                
    for f in _ci_glob(raw_dir, "*.csv"):
        if f not in matched_files:
            detected_parser = _detect_parser_by_headers(f)
            if detected_parser is not None:
                matched_files.add(f)
                logger.info(f"Auto-detected {detected_parser.__class__.__name__} by header signature for {os.path.basename(f)}")
                _parse_and_collect(f, detected_parser)
            else:
                _LAST_PARSE_REPORT["skipped_files"].append(f)
                logger.warning(f"Unrecognized CSV file in {raw_dir} skipped (no matching parser): {os.path.basename(f)}")
                
    if not dfs:
        return pl.DataFrame(schema={"Date": pl.Date, "Transaction Details": pl.Utf8, "Amount": pl.Float64, "Account": pl.Utf8})
        
    combined = pl.concat(dfs)
    initial_len = len(combined)
    
    has_ref_mask = pl.col("Reference Number").is_not_null() & (pl.col("Reference Number") != "")
    has_ref = combined.filter(has_ref_mask)
    no_ref = combined.filter(~has_ref_mask)
    
    deduped_parts = []
    if len(has_ref) > 0:
        deduped_has_ref = has_ref.unique(subset=["Account", "Reference Number"], keep="first")
        deduped_parts.append(deduped_has_ref)
        
    if len(no_ref) > 0:
        deduped_no_ref = no_ref.unique(subset=["Date", "Transaction Details", "Amount", "Account", "_occur_idx"], keep="first")
        deduped_parts.append(deduped_no_ref)
        
    final_df = pl.concat(deduped_parts) if deduped_parts else pl.DataFrame()
    dropped = initial_len - len(final_df)
    if dropped > 0:
        logger.info(f"Dropped {dropped} duplicate transactions across bank files.")
        
    return final_df.select(["Date", "Transaction Details", "Amount", "Account"])


def filter_since_last_register(df: pl.DataFrame, reference_dir: str, max_reg_date: str, lookback_days: int = 0) -> pl.DataFrame:
    """
    Filter transactions since the last reconciled register date while performing a register-aware
    anti-join on the boundary/lookback window [max_reg_date - lookback_days, max_reg_date] so
    late-posting transactions (previously PENDING on or before max_reg_date) are not dropped.
    """
    if len(df) == 0 or not max_reg_date:
        return df
    max_dt = datetime.strptime(max_reg_date, "%Y-%m-%d").date()
    cutoff_dt = max_dt - timedelta(days=max(0, lookback_days))
    
    after_df = df.filter(pl.col("Date") > max_dt)
    overlap_df = df.filter((pl.col("Date") >= cutoff_dt) & (pl.col("Date") <= max_dt))
    if len(overlap_df) == 0:
        return after_df
        
    reg_path = os.path.join(reference_dir, "Jenn Mike Finance Tracker - Mike Transaction Register.csv")
    if not os.path.exists(reg_path):
        return after_df
        
    try:
        reg_df = pl.read_csv(reg_path, null_values=[""], infer_schema_length=0)
        reg_df = reg_df.rename({col: col.strip().lstrip('\ufeff') for col in reg_df.columns})
        reg_df = reg_df.with_columns(
            pl.coalesce([
                pl.col("Date").str.strptime(pl.Date, "%Y-%m-%d", strict=False),
                pl.col("Date").str.strptime(pl.Date, "%m/%d/%Y", strict=False),
                pl.col("Date").str.strptime(pl.Date, "%Y/%m/%d", strict=False)
            ]).alias("Date"),
            pl.col("Amount").str.replace_all(r'[\$,]', '').cast(pl.Float64, strict=False).alias("Amount")
        ).drop_nulls(subset=["Date", "Amount"])
        
        reg_window = reg_df.filter((pl.col("Date") >= cutoff_dt) & (pl.col("Date") <= max_dt))
        if len(reg_window) == 0:
            return pl.concat([overlap_df, after_df])
            
        def _with_match_keys(frame: pl.DataFrame) -> pl.DataFrame:
            return frame.with_columns(
                pl.col("Amount").abs().round(2).alias("_key_amt"),
                pl.col("Transaction Details").fill_null("").map_elements(normalize_merchant_name, return_dtype=pl.Utf8).alias("_key_merch")
            ).with_columns(
                pl.col("Date").cum_count().over(["Date", "_key_amt", "_key_merch"]).alias("_occur_idx")
            )
            
        prep_overlap = _with_match_keys(overlap_df)
        prep_reg = _with_match_keys(reg_window)
        
        # First anti-join on exact (Date, abs(Amount), normalized_merchant, occurrence_index)
        unmatched = prep_overlap.join(
            prep_reg, on=["Date", "_key_amt", "_key_merch", "_occur_idx"], how="anti"
        )
        # Also filter out boundary rows on max_dt that match (Date, _key_amt) in the register (e.g., edited descriptions)
        reg_date_amts = prep_reg.select(["Date", "_key_amt"]).unique()
        unmatched_boundary = unmatched.filter(pl.col("Date") < max_dt)
        unmatched_on_max = unmatched.filter(pl.col("Date") == max_dt).join(
            reg_date_amts, on=["Date", "_key_amt"], how="anti"
        )
        kept_overlap = pl.concat([unmatched_boundary, unmatched_on_max]).select(df.columns)
        if len(kept_overlap) > 0:
            logger.info(f"Recovered {len(kept_overlap)} unreconciled boundary/late-posted transaction(s) on or before {max_reg_date}.")
        return pl.concat([kept_overlap, after_df])
    except Exception as e:
        logger.warning(f"Fallback to strict date filter in filter_since_last_register: {e}")
        return after_df


def normalize_merchant_name(name: str) -> str:
    """Normalize merchant name to reduce API calls by stripping unique hashes and extra spaces."""
    if not isinstance(name, str) or not name:
        return ""
    
    name = name.strip().upper()
    # Strip execution date suffixes: e.g. "(EXECUTED AT 2026-07-23)"
    name = re.sub(r'\(EXECUTED AT \d{4}-\d{2}-\d{2}\)', '', name)
    # Strip eBay order IDs: e.g. "eBay O*20-14037-34102"
    name = re.sub(r'\bO\*\d{2}-\d{5}-\d{5}\b', '', name)
    # Strip Amazon/merchant order hashes containing at least one digit: e.g. "*7U9I78QL3"
    # Preserves pure-alphabetic merchant names after asterisks like "SQ *BREATHE" or "GOOGLE *YOUTUBEPREMIUM"
    name = re.sub(r'\*(?=[A-Z0-9]*\d)[A-Z0-9]{6,15}\b', '', name)
    # Strip # store IDs with optional spaces, 1-8 alphanumeric chars, and optional register codes like Q04
    name = re.sub(r'#\s*[A-Z0-9]{1,8}(?:\s+Q\d{2})?\b', '', name)
    # Strip prefixed store codes like W1128 or T-2258 even when followed by city/province (e.g. "COSTCO WHOLESALE W1128 OSHAWA, ON")
    name = re.sub(r'\s+(?:F|W|T-)\d{3,8}(?:\s+Q\d{2})?\b', '', name)
    name = name.strip()
    # Strip trailing store numbers (3-8 digits at end, optionally prefixed with F, W, or T-, and optional Q\d{2})
    name = re.sub(r'\s+(?:F|W|T-)?\d{3,8}(?:\s+Q\d{2})?$', '', name)
    # Collapse multiple whitespace characters into a single space
    name = re.sub(r'\s+', ' ', name).strip()
    return name


def load_merchant_cache(reference_dir: str, allowed_categories: list[str] = None) -> dict:
    cache_path = os.path.join(reference_dir, 'merchant_cache.json')
    if os.path.exists(cache_path):
        try:
            with open(cache_path, 'r', encoding='utf-8') as f:
                raw_cache = json.load(f)
            if not isinstance(raw_cache, dict):
                return {}
            allowed_set = set(allowed_categories) if allowed_categories else None
            cleaned_cache = {}
            for k, v in raw_cache.items():
                if not isinstance(v, dict):
                    continue
                cat = (v.get("category") or "").strip()
                if not cat or cat.upper() == "UNCATEGORIZED":
                    continue
                if allowed_set and len(allowed_set) > 10 and cat not in allowed_set:
                    continue
                cleaned_cache[k] = v
                merch_part, dir_part = split_merchant_cache_key(k)
                norm_m = normalize_merchant_name(merch_part)
                if norm_m:
                    norm_key = make_merchant_cache_key(norm_m, dir_part) if dir_part else norm_m
                    if norm_key not in cleaned_cache:
                        cleaned_cache[norm_key] = v
            return cleaned_cache
        except Exception as e:
            logger.warning(f"Error reading cache: {e}")
    return {}


def sync_cache_from_register(reference_dir: str, apply: bool = True, overwrite_manual: bool = False) -> dict:
    """
    Compare latest register categories per (normalized merchant, direction) against merchant_cache.json.
    Sign convention in Mike Transaction Register.csv: Amount > 0 is 'expense', Amount <= 0 is 'credit'.
    When apply=True, updates drifting cache entries as locked/register-sourced.
    """
    reg_path = os.path.join(reference_dir, "Jenn Mike Finance Tracker - Mike Transaction Register.csv")
    cache_path = os.path.join(reference_dir, "merchant_cache.json")
    if not os.path.exists(reg_path):
        return {"drift_count": 0, "updated_count": 0, "diffs": []}

    allowed_categories = load_allowed_categories(reference_dir)
    allowed_set = set(allowed_categories) if allowed_categories else set()

    try:
        reg_df = pl.read_csv(reg_path, null_values=[""], infer_schema_length=0)
        reg_df = reg_df.rename({col: col.strip().lstrip('\ufeff') for col in reg_df.columns})
    except Exception as e:
        logger.warning(f"Failed to read register for cache sync: {e}")
        return {"drift_count": 0, "updated_count": 0, "diffs": []}

    required_cols = {"Date", "Transaction Details", "Category", "Amount"}
    if not required_cols.issubset(set(reg_df.columns)):
        return {"drift_count": 0, "updated_count": 0, "diffs": []}

    parsed_df = (
        reg_df.with_columns(
            pl.coalesce([
                pl.col("Date").str.strip_chars().str.strptime(pl.Date, "%Y-%m-%d", strict=False),
                pl.col("Date").str.strip_chars().str.strptime(pl.Date, "%m/%d/%Y", strict=False),
                pl.col("Date").str.strip_chars().str.strptime(pl.Date, "%Y/%m/%d", strict=False),
            ]).alias("_dt"),
            pl.col("Amount").str.replace_all(r'[\$,]', '').cast(pl.Float64, strict=False).alias("_amt"),
            pl.col("Transaction Details").fill_null("").str.strip_chars().alias("_details"),
            pl.col("Category").fill_null("").str.strip_chars().alias("_cat"),
        )
        .drop_nulls(subset=["_dt", "_amt"])
        .filter(
            (pl.col("_details") != "")
            & (pl.col("_cat") != "")
            & (pl.col("_cat").str.to_uppercase() != "UNCATEGORIZED")
            & (~pl.col("_details").str.to_lowercase().str.starts_with("amzn mktp"))
        )
    )
    if allowed_set:
        parsed_df = parsed_df.filter(pl.col("_cat").is_in(allowed_set))
    if len(parsed_df) == 0:
        return {"drift_count": 0, "updated_count": 0, "diffs": []}

    parsed_df = (
        parsed_df.with_columns(
            pl.col("_details").map_elements(normalize_merchant_name, return_dtype=pl.Utf8).alias("_norm"),
            pl.when(pl.col("_amt") > 0).then(pl.lit("expense")).otherwise(pl.lit("credit")).alias("_dir"),
        )
        .filter(pl.col("_norm") != "")
        .sort("_dt", descending=True)
    )

    latest_by_key = parsed_df.group_by(["_norm", "_dir"], maintain_order=True).agg([
        pl.col("_cat").first().alias("register_category"),
        pl.col("_dt").first().alias("latest_date"),
        pl.len().alias("row_count"),
    ])

    raw_cache: dict = {}
    if os.path.exists(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                raw_cache = loaded
        except Exception as e:
            logger.warning(f"Error reading cache during register sync: {e}")

    lookup_cache = load_merchant_cache(reference_dir)
    diffs: list[dict] = []
    updated_count = 0
    now_iso = datetime.now(timezone.utc).isoformat()

    for row in latest_by_key.sort(["_norm", "_dir"]).iter_rows(named=True):
        norm = row["_norm"]
        direction = row["_dir"]
        reg_cat = row["register_category"]
        cache_key = make_merchant_cache_key(norm, direction)
        existing = raw_cache.get(cache_key)
        if existing is None:
            existing = lookup_merchant_cache(lookup_cache, norm, direction)
        existing_cat = (existing.get("category") or "").strip() if isinstance(existing, dict) else ""
        existing_locked = bool(existing.get("locked")) if isinstance(existing, dict) else False
        existing_source = (existing.get("source") or "") if isinstance(existing, dict) else ""

        if existing_locked and existing_source == "manual" and not overwrite_manual:
            continue

        if existing_cat != reg_cat:
            diffs.append({
                "key": cache_key,
                "merchant": norm,
                "direction": direction,
                "cached_category": existing_cat or None,
                "register_category": reg_cat,
                "latest_date": str(row["latest_date"]),
                "row_count": int(row["row_count"]),
            })
            if apply:
                raw_cache[cache_key] = {
                    "category": reg_cat,
                    "categorization_explanation": "Learned from transaction register",
                    "flag": "",
                    "suggested_filter": existing.get("suggested_filter", "No") if isinstance(existing, dict) else "No",
                    "filter_reason": existing.get("filter_reason", "") if isinstance(existing, dict) else "",
                    "locked": True,
                    "source": "register",
                    "updated_at": now_iso,
                }
                updated_count += 1

    if apply and updated_count > 0:
        _atomic_write_json(cache_path, raw_cache)
        logger.info(f"Synced {updated_count} merchant cache entry(ies) from Mike Transaction Register.")

    return {
        "drift_count": len(diffs),
        "updated_count": updated_count,
        "diffs": diffs,
    }


def load_allowed_categories(reference_dir: str) -> list[str]:
    categories = []
    cat_path = os.path.join(reference_dir, 'Jenn Mike Finance Tracker - Categories.csv')
    if os.path.exists(cat_path):
        try:
            cat_df = pl.read_csv(cat_path, has_header=False, skip_rows=1)
            categories = cat_df.select(pl.nth(2)).drop_nulls().to_series().unique().to_list()
            categories = [c for c in categories if c.strip()]
        except Exception as e:
            logger.warning(f"Error reading categories from {cat_path}: {e}")
    return categories


def select_relevant_history(reg_df: pl.DataFrame, chunk_merchants: list[str] = None, limit: int = 100) -> list[dict]:
    """
    Build clean, deduplicated few-shot historical examples from Mike Transaction Register,
    filtering out unexpanded 'AMZN Mktp' hash noise and ranking by token similarity to chunk_merchants.
    """
    if reg_df is None or len(reg_df) == 0 or 'Transaction Details' not in reg_df.columns or 'Category' not in reg_df.columns:
        return []
    clean_df = (
        reg_df.select(['Transaction Details', 'Category'])
        .drop_nulls()
        .filter(
            ~pl.col('Transaction Details').str.strip_chars().str.to_lowercase().str.starts_with('amzn mktp')
        )
        .with_columns(
            pl.col('Transaction Details').map_elements(normalize_merchant_name, return_dtype=pl.Utf8).alias('_norm')
        )
        .filter(pl.col('_norm') != "")
        .unique(subset=['_norm', 'Category'], maintain_order=True)
    )
    if len(clean_df) == 0:
        return []
        
    records = clean_df.to_dicts()
    if len(records) > limit and not chunk_merchants:
        sampled_df = clean_df.sample(limit, seed=42)
        return [{"merchant": r["Transaction Details"], "category": r["Category"]} for r in sampled_df.iter_rows(named=True)]
        
    chunk_tokens = {
        tok for m in (chunk_merchants or [])
        for tok in re.split(r'[^A-Z0-9]+', normalize_merchant_name(m))
        if len(tok) >= 3
    }
    
    # Deterministic shuffle first (seed=42) for reproducible tie-breaking, then stable sort by token overlap
    rng = random.Random(42)
    shuffled = list(records)
    rng.shuffle(shuffled)
    
    if chunk_tokens:
        def _overlap_score(rec: dict) -> int:
            rec_tokens = {tok for tok in re.split(r'[^A-Z0-9]+', rec.get("_norm", "")) if len(tok) >= 3}
            return len(rec_tokens & chunk_tokens)
        shuffled.sort(key=_overlap_score, reverse=True)
        
    return [{"merchant": r["Transaction Details"], "category": r["Category"]} for r in shuffled[:limit]]


def _build_merchant_context_summary(transactions_df: pl.DataFrame, chunk_keys: list[str]) -> list[dict]:
    """Build aggregated transaction metadata grouped by (normalized merchant, direction) for a chunk."""
    if transactions_df is None or len(transactions_df) == 0:
        return []
    chunk_set = set(chunk_keys)
    uses_composite = any(_CACHE_KEY_SEP in k for k in chunk_keys)
    df_with_norm = transactions_df.with_columns(
        pl.col("Transaction Details").fill_null("").map_elements(normalize_merchant_name, return_dtype=pl.Utf8).alias("_norm"),
        pl.when(pl.col("Amount") < 0).then(pl.lit("expense")).otherwise(pl.lit("credit")).alias("_dir"),
        (pl.col("Note").fill_null("").str.to_lowercase().str.contains("amazon") if "Note" in transactions_df.columns else pl.lit(False)).alias("_is_amzn"),
    )
    if uses_composite:
        df_with_norm = df_with_norm.with_columns(
            (pl.col("_norm") + pl.lit(_CACHE_KEY_SEP) + pl.col("_dir")).alias("_lookup_key")
        ).filter(pl.col("_lookup_key").is_in(chunk_set))
    else:
        df_with_norm = df_with_norm.with_columns(pl.col("_norm").alias("_lookup_key")).filter(
            pl.col("_lookup_key").is_in(chunk_set)
        )

    if len(df_with_norm) == 0:
        return []

    grouped = df_with_norm.group_by(["_lookup_key", "_dir"]).agg([
        pl.col("Amount").mean().alias("avg_amt"),
        pl.col("Account").unique().sort().alias("accounts"),
        pl.col("_is_amzn").any().alias("is_amazon_item"),
    ]).sort("_lookup_key")

    summary = []
    for row in grouped.iter_rows(named=True):
        avg_amt = row["avg_amt"] or 0.0
        summary.append({
            "merchant": row["_lookup_key"],
            "direction": "expense" if row["_dir"] == "expense" else "credit_or_income",
            "typical_amount": round(abs(float(avg_amt)), 2),
            "accounts": row["accounts"],
            "is_amazon_item": bool(row["is_amazon_item"]),
        })
    return summary


def call_gemini_categorization(
    unique_merchants,
    reference_dir,
    personal_items_profile=None,
    personal_keywords=None,
    exclusion_keywords=None,
    category_hints=None,
    transactions_df: pl.DataFrame = None,
    strict_categories: bool = False,
    progress_callback=None
):
    client = genai.Client(api_key=os.environ.get("GEMINI_API_KEY"))

    # 0. Load Allowed Categories, Deterministic Rules & Cache
    categories = load_allowed_categories(reference_dir)
    allowed_set = set(categories)
    enforce_taxonomy = strict_categories or len(allowed_set) > 10

    det_rules, llm_category_hints = parse_deterministic_rules(
        category_hints,
        allowed_categories=categories if enforce_taxonomy else None,
    )

    check_and_update_keywords_hash(reference_dir, personal_keywords, exclusion_keywords, category_hints)
    cache_path = os.path.join(reference_dir, 'merchant_cache.json')
    merchant_cache = load_merchant_cache(reference_dir, allowed_categories=categories if enforce_taxonomy else None)
    # Keep raw disk cache separately so saving new LLM items doesn't drop normalized aliases unexpectedly
    raw_cache_on_disk: dict = {}
    if os.path.exists(cache_path):
        try:
            with open(cache_path, 'r', encoding='utf-8') as f:
                loaded_disk = json.load(f)
            if isinstance(loaded_disk, dict):
                raw_cache_on_disk = loaded_disk
        except Exception:
            raw_cache_on_disk = {}

    use_direction_keys = (
        transactions_df is not None
        and len(transactions_df) > 0
        and {"Transaction Details", "Amount"}.issubset(set(transactions_df.columns))
    )

    deterministic_mapping: dict = {}
    deterministic_hits = 0
    cache_hits = 0
    uncached_keys: list[str] = []
    uncached_set: set[str] = set()
    item_to_key: dict = {}

    if use_direction_keys:
        allowed_merch_set = set(unique_merchants) if unique_merchants is not None else None
        pairs_df = (
            transactions_df.with_columns(
                pl.col("Transaction Details").fill_null("").alias("_orig"),
                pl.when(pl.col("Amount") < 0).then(pl.lit("expense")).otherwise(pl.lit("credit")).alias("_dir"),
            )
            .select(["_orig", "_dir"])
            .unique()
        )
        for row in pairs_df.iter_rows(named=True):
            orig = row["_orig"]
            direction = row["_dir"]
            if allowed_merch_set is not None and orig not in allowed_merch_set:
                continue
            det_match = match_deterministic_rule(orig, direction, det_rules)
            if det_match is not None:
                deterministic_mapping[(orig, direction)] = det_match
                deterministic_hits += 1
                continue
            norm = normalize_merchant_name(orig)
            comp_key = make_merchant_cache_key(norm, direction)
            item_to_key[(orig, direction)] = (norm, direction, comp_key)
            if lookup_merchant_cache(merchant_cache, norm, direction) is not None:
                cache_hits += 1
            elif comp_key not in uncached_set:
                uncached_set.add(comp_key)
                uncached_keys.append(comp_key)
    else:
        for m in unique_merchants:
            det_match = match_deterministic_rule(m, None, det_rules)
            if det_match is not None:
                deterministic_mapping[m] = det_match
                deterministic_hits += 1
                continue
            norm = normalize_merchant_name(m)
            item_to_key[m] = (norm, None, norm)
            if norm in merchant_cache:
                cache_hits += 1
            elif norm not in uncached_set:
                uncached_set.add(norm)
                uncached_keys.append(norm)

    def _assemble_results() -> dict:
        result_mapping: dict = dict(deterministic_mapping)
        if use_direction_keys:
            for (orig, direction), (norm, _, _) in item_to_key.items():
                hit = lookup_merchant_cache(merchant_cache, norm, direction)
                if hit is not None:
                    result_mapping[(orig, direction)] = hit
        else:
            for m, (norm, _, _) in item_to_key.items():
                if norm in merchant_cache:
                    result_mapping[m] = merchant_cache[norm]
                elif m in merchant_cache:
                    result_mapping[m] = merchant_cache[m]
        return result_mapping

    if not uncached_keys:
        logger.info("All merchants resolved via deterministic rules or cache. Skipping Gemini API call.")
        result_mapping = _assemble_results()
        logger.info(
            f"Cache: {cache_hits} hits, {deterministic_hits} deterministic rule hits, 0 new lookups"
        )
        return result_mapping

    # 1. Read Historical Register DataFrame
    reg_df = None
    reg_path = os.path.join(reference_dir, 'Jenn Mike Finance Tracker - Mike Transaction Register.csv')
    if os.path.exists(reg_path):
        try:
            reg_df = pl.read_csv(reg_path, ignore_errors=True)
        except Exception as e:
            logger.warning(f"Error reading register: {e}")

    config = {
        "response_mime_type": "application/json",
    }

    models_to_try = ['gemini-3.6-flash', 'gemini-3.5-flash', 'gemini-1.5-flash']
    rate_limited_models = set()

    chunk_size = 50
    total_batches = (len(uncached_keys) + chunk_size - 1) // chunk_size
    for idx, i in enumerate(range(0, len(uncached_keys), chunk_size)):
        chunk = uncached_keys[i:i + chunk_size]
        if progress_callback is not None:
            try:
                progress_callback(batch_current=idx + 1, batch_total=total_batches, batch_size=len(chunk))
            except Exception:
                pass
        history_merchants = [split_merchant_cache_key(k)[0] for k in chunk]
        history_context = select_relevant_history(reg_df, chunk_merchants=history_merchants, limit=100)
        merchant_context = _build_merchant_context_summary(transactions_df, chunk)
        context_block = f"\n        Merchant Transaction Context (Direction, Typical Amount, Accounts):\n        {json.dumps(merchant_context)}\n" if merchant_context else ""
        direction_note = (
            "\n        Note: Keys ending in '||expense' or '||credit' encode transaction direction; return those EXACT strings as your JSON keys."
            if use_direction_keys else ""
        )

        prompt = f"""
        Categorize the following list of bank transaction merchants.
        
        Allowed Categories:
        {json.dumps(categories)}
        
        Historical Context (Examples of past mappings):
        {json.dumps(history_context)}
        
        Return a JSON object where keys are the exact merchant names provided below and values are objects containing:
        - category (string): Must be one of the Allowed Categories. Prioritize the User Semantic Concepts below to determine this category.
        - categorization_explanation (string): A brief explanation (10 words or less) of why you chose this category.
        - flag (string): If the category was difficult to determine, provide a brief 3 to 5 word explanation. Otherwise, leave blank "".
        - suggested_filter (string): "Yes" if the transaction appears to be an internal transfer, credit card payment, ATM withdrawal, or declined/pending transaction. ALSO set to "Yes" if the transaction closely matches an item in the Personal Items Profile below or semantically relates to any of the concepts or categories listed in the Personal Filtering Keywords below (e.g. if the keyword is "Art supplies", flag any transaction purchasing art supplies). If the transaction semantically relates to any of the Personal Filtering Exclusions, then DO NOT set suggested_filter to "Yes" based on the Personal Items Profile or Personal Filtering Keywords. Do NOT set suggested_filter to 'Yes' for external income such as payroll deposits, salary/paychecks, interest income, or bank promotional bonuses—those must have suggested_filter set to 'No'. Otherwise, "No".
        - filter_reason (string): If suggested_filter is "Yes", state why (e.g. "Credit Card Payment", "Likely Personal Item"). Otherwise, blank "".{direction_note}
        
        User Semantic Concepts (Category Hints - PRIORITIZE THESE):
        {json.dumps(llm_category_hints) if llm_category_hints else "[]"}
        
        Personal Items Profile (Historically excluded personal purchases):
        {json.dumps(personal_items_profile) if personal_items_profile else "[]"}
        
        Personal Filtering Keywords (Soft filter these):
        {json.dumps(personal_keywords) if personal_keywords else "[]"}

        Personal Filtering Exclusions (NEVER soft filter these):
        {json.dumps(exclusion_keywords) if exclusion_keywords else "[]"}{context_block}
        
        Merchants to categorize:
        {json.dumps(chunk)}
        """

        max_retries = 3
        backoff_times = [2, 4, 8]

        current_model_idx = next(
            (m_idx for m_idx, m in enumerate(models_to_try) if m not in rate_limited_models),
            0
        )

        # Map normalized merchant -> list of chunk keys so we can recover if Gemini drops ||direction when unambiguous
        norm_to_chunk_keys: dict[str, list[str]] = {}
        for ck in chunk:
            m_part, _ = split_merchant_cache_key(ck)
            norm_to_chunk_keys.setdefault(m_part, []).append(ck)

        chunk_success = False
        while current_model_idx < len(models_to_try) and not chunk_success:
            current_model = models_to_try[current_model_idx]
            is_429 = False
            last_error = None

            for attempt in range(max_retries):
                try:
                    response = client.models.generate_content(
                        model=current_model,
                        contents=prompt,
                        config=config
                    )
                    resp_text = response.text.strip()
                    if resp_text.startswith("```"):
                        resp_text = re.sub(r'^```(?:json)?\s*', '', resp_text)
                        resp_text = re.sub(r'\s*```$', '', resp_text)
                    parsed = json.loads(resp_text)
                    raw_mappings = {}
                    if isinstance(parsed, dict):
                        if "merchants" in parsed and isinstance(parsed["merchants"], dict):
                            raw_mappings = parsed["merchants"]
                        elif "merchants" in parsed and isinstance(parsed["merchants"], list):
                            for item in parsed["merchants"]:
                                if isinstance(item, dict):
                                    m_name = item.get("merchant") or item.get("merchant_name") or item.get("name")
                                    if m_name:
                                        raw_mappings[m_name] = item
                        else:
                            raw_mappings = parsed
                    elif isinstance(parsed, list):
                        for item in parsed:
                            if isinstance(item, dict):
                                m_name = item.get("merchant") or item.get("merchant_name") or item.get("name")
                                if m_name:
                                    raw_mappings[m_name] = item

                    new_mappings = {}
                    for k, v in raw_mappings.items():
                        if not isinstance(v, dict) or "category" not in v:
                            continue
                        cat = (v.get("category") or "").strip()
                        if not cat or cat.upper() == "UNCATEGORIZED":
                            continue
                        if enforce_taxonomy and cat not in allowed_set:
                            logger.warning(f"Rejecting invalid category '{cat}' for merchant '{k}' (not in Allowed Categories).")
                            continue
                        merch_part, dir_part = split_merchant_cache_key(k)
                        norm_m = normalize_merchant_name(merch_part)
                        entry = dict(v)
                        entry.setdefault("source", "llm")
                        entry.setdefault("locked", False)
                        if dir_part:
                            canonical_key = make_merchant_cache_key(norm_m, dir_part)
                            new_mappings[canonical_key] = entry
                        elif use_direction_keys and len(norm_to_chunk_keys.get(norm_m, [])) == 1:
                            canonical_key = norm_to_chunk_keys[norm_m][0]
                            new_mappings[canonical_key] = entry
                        else:
                            new_mappings[k] = entry
                            if norm_m:
                                new_mappings[norm_m] = entry

                    merchant_cache.update(new_mappings)
                    raw_cache_on_disk.update(new_mappings)
                    try:
                        _atomic_write_json(cache_path, raw_cache_on_disk)
                    except Exception as e:
                        logger.warning(f"Error writing cache: {e}")

                    chunk_success = True
                    break
                except Exception as e:
                    last_error = e
                    if getattr(e, "code", None) == 429 or "429" in str(e) or "ResourceExhausted" in str(e) or "Quota" in str(e):
                        is_429 = True
                        rate_limited_models.add(current_model)
                        logger.warning(f"Rate limited (429) on {current_model} for chunk {i}: {e}.")
                        break

                    if attempt < max_retries - 1:
                        logger.warning(f"Error calling Gemini for chunk {i} on {current_model}: {e}. Retrying in {backoff_times[attempt]}s...")
                        time.sleep(backoff_times[attempt])
                    else:
                        logger.error(f"Failed calling Gemini for chunk {i} on {current_model} after {max_retries} attempts: {e}")

            if not chunk_success:
                if current_model_idx < len(models_to_try) - 1:
                    reason = "rate limits (429)" if is_429 else f"failures/high demand on {current_model} ({last_error})"
                    logger.warning(f"Falling back to {models_to_try[current_model_idx + 1]} for chunk {i} due to {reason}...")
                    current_model_idx += 1
                else:
                    logger.error(f"Exhausted all fallback models for chunk {i}. Last error: {last_error}")
                    break

    result_mapping = _assemble_results()
    logger.info(
        f"Cache: {cache_hits} hits, {deterministic_hits} deterministic rule hits, {len(uncached_keys)} new lookups"
    )
    return result_mapping


def mark_paired_transfers(df: pl.DataFrame) -> pl.DataFrame:
    """
    Deterministically detect and pair opposite-sign cross-account transfers or credit card
    payments within a 3-day settlement window, setting Suggested Filter = 'Yes' on both legs.
    """
    if len(df) < 2 or not {"Date", "Amount", "Account", "Transaction Details"}.issubset(set(df.columns)):
        return df
        
    transfer_keywords = (
        "payment", "transfer", "mastercard", "rogers bank", "cibc", "e-transfer", "trfout", "obp_out"
    )
    rows = df.with_row_index("_row_id").to_dicts()
    paired_reasons = {}
    
    for idx_a, r1 in enumerate(rows):
        id1 = r1["_row_id"]
        if id1 in paired_reasons:
            continue
        amt1 = r1.get("Amount")
        dt1 = r1.get("Date")
        acc1 = r1.get("Account")
        if amt1 is None or dt1 is None or amt1 == 0:
            continue
            
        for r2 in rows[idx_a + 1:]:
            id2 = r2["_row_id"]
            if id2 in paired_reasons or r2.get("Account") == acc1:
                continue
            amt2 = r2.get("Amount")
            dt2 = r2.get("Date")
            if amt2 is None or dt2 is None:
                continue
            if abs(amt1 + amt2) < 0.01 and abs((dt1 - dt2).days) <= 3:
                d1 = (r1.get("Transaction Details") or "").lower()
                d2 = (r2.get("Transaction Details") or "").lower()
                c1 = (r1.get("Category") or "").lower()
                c2 = (r2.get("Category") or "").lower()
                if any(kw in d1 or kw in d2 or kw in c1 or kw in c2 for kw in transfer_keywords):
                    paired_reasons[id1] = f"Matched Transfer ({acc1} <-> {r2.get('Account')})"
                    paired_reasons[id2] = f"Matched Transfer ({r2.get('Account')} <-> {acc1})"
                    break
                    
    if not paired_reasons:
        return df
        
    updated_rows = []
    for r in rows:
        rid = r.pop("_row_id")
        if rid in paired_reasons:
            r["Suggested Filter"] = "Yes"
            if not r.get("Filter Reason"):
                r["Filter Reason"] = paired_reasons[rid]
        updated_rows.append(r)
    return pl.DataFrame(updated_rows, schema=df.schema)


def format_output(df, mapping):
    has_tuple_keys = any(isinstance(k, tuple) and len(k) == 2 for k in mapping.keys())

    if has_tuple_keys:
        df = df.with_columns(
            pl.when(pl.col("Amount") < 0).then(pl.lit("expense")).otherwise(pl.lit("credit")).alias("_dir")
        )
        tuple_data = {
            "Transaction Details": [],
            "_dir": [],
            "Category": [],
            "Categorization Explanation": [],
            "LLM Categorization Flag": [],
            "Suggested Filter": [],
            "Filter Reason": [],
        }
        str_data = {
            "Transaction Details": [],
            "Category": [],
            "Categorization Explanation": [],
            "LLM Categorization Flag": [],
            "Suggested Filter": [],
            "Filter Reason": [],
        }
        for key, data in mapping.items():
            if isinstance(key, tuple) and len(key) == 2:
                tuple_data["Transaction Details"].append(key[0])
                tuple_data["_dir"].append(key[1])
                tuple_data["Category"].append(data.get("category", ""))
                tuple_data["Categorization Explanation"].append(data.get("categorization_explanation", ""))
                tuple_data["LLM Categorization Flag"].append(data.get("flag", ""))
                tuple_data["Suggested Filter"].append(data.get("suggested_filter", "No"))
                tuple_data["Filter Reason"].append(data.get("filter_reason", ""))
            elif isinstance(key, str):
                str_data["Transaction Details"].append(key)
                str_data["Category"].append(data.get("category", ""))
                str_data["Categorization Explanation"].append(data.get("categorization_explanation", ""))
                str_data["LLM Categorization Flag"].append(data.get("flag", ""))
                str_data["Suggested Filter"].append(data.get("suggested_filter", "No"))
                str_data["Filter Reason"].append(data.get("filter_reason", ""))

        tuple_df = pl.DataFrame(tuple_data) if tuple_data["Transaction Details"] else pl.DataFrame({
            "Transaction Details": pl.Series(dtype=pl.Utf8),
            "_dir": pl.Series(dtype=pl.Utf8),
            "Category": pl.Series(dtype=pl.Utf8),
            "Categorization Explanation": pl.Series(dtype=pl.Utf8),
            "LLM Categorization Flag": pl.Series(dtype=pl.Utf8),
            "Suggested Filter": pl.Series(dtype=pl.Utf8),
            "Filter Reason": pl.Series(dtype=pl.Utf8),
        })
        df = df.join(tuple_df, on=["Transaction Details", "_dir"], how="left")

        if str_data["Transaction Details"]:
            str_df = pl.DataFrame(str_data)
            df = df.join(str_df, on="Transaction Details", how="left", suffix="_legacy")
            for col_name, default_val in (
                ("Category", None),
                ("Categorization Explanation", None),
                ("LLM Categorization Flag", None),
                ("Suggested Filter", "No"),
                ("Filter Reason", ""),
            ):
                leg_col = f"{col_name}_legacy"
                if leg_col in df.columns:
                    df = df.with_columns(
                        pl.when(pl.col(col_name).is_not_null() & (pl.col(col_name) != ""))
                        .then(pl.col(col_name))
                        .otherwise(pl.col(leg_col))
                        .alias(col_name)
                    ).drop(leg_col)
        df = df.drop("_dir")
    else:
        mapping_data = {
            "Transaction Details": [],
            "Category": [],
            "Categorization Explanation": [],
            "LLM Categorization Flag": [],
            "Suggested Filter": [],
            "Filter Reason": [],
        }
        for merchant, data in mapping.items():
            mapping_data["Transaction Details"].append(merchant)
            mapping_data["Category"].append(data.get("category", ""))
            mapping_data["Categorization Explanation"].append(data.get("categorization_explanation", ""))
            mapping_data["LLM Categorization Flag"].append(data.get("flag", ""))
            mapping_data["Suggested Filter"].append(data.get("suggested_filter", "No"))
            mapping_data["Filter Reason"].append(data.get("filter_reason", ""))

        if not mapping:
            mapping_df = pl.DataFrame({
                "Transaction Details": pl.Series(dtype=pl.Utf8),
                "Category": pl.Series(dtype=pl.Utf8),
                "Categorization Explanation": pl.Series(dtype=pl.Utf8),
                "LLM Categorization Flag": pl.Series(dtype=pl.Utf8),
                "Suggested Filter": pl.Series(dtype=pl.Utf8),
                "Filter Reason": pl.Series(dtype=pl.Utf8),
            })
        else:
            mapping_df = pl.DataFrame(mapping_data)

        df = df.join(mapping_df, on="Transaction Details", how="left")

    null_cat_mask = pl.col("Category").is_null()
    
    missing_count = len(df.filter(null_cat_mask))
    if missing_count > 0:
        logger.warning(f"Found {missing_count} transactions with no category mapping. Defaulting to UNCATEGORIZED.")

    # If the df already had Suggested Filter and Filter Reason (e.g., from amazon.py)
    # The left join with suffix "_llm" would rename the mapping columns to "Suggested Filter_llm", etc.
    # Wait, the join above did not specify a suffix, so the default is "_right".
    
    if "Suggested Filter_right" in df.columns:
        suggested_filter_col = pl.when(pl.col("Suggested Filter").is_not_null() & (pl.col("Suggested Filter") != "")).then(pl.col("Suggested Filter")).otherwise(pl.col("Suggested Filter_right")).fill_null("No")
        filter_reason_col = pl.when(pl.col("Filter Reason").is_not_null() & (pl.col("Filter Reason") != "")).then(pl.col("Filter Reason")).otherwise(pl.col("Filter Reason_right")).fill_null("")
        
        df = df.with_columns(
            suggested_filter_col.alias("Suggested Filter"),
            filter_reason_col.alias("Filter Reason")
        ).drop(["Suggested Filter_right", "Filter Reason_right"])
    else:
        df = df.with_columns(
            pl.col("Suggested Filter").fill_null("No"),
            pl.col("Filter Reason").fill_null("")
        )
    
    df = df.with_columns(
        pl.when(null_cat_mask).then(pl.lit("UNCATEGORIZED")).otherwise(pl.col("Category")).alias("Category"),
        pl.when(null_cat_mask).then(pl.lit("LLM Failure")).otherwise(pl.col("LLM Categorization Flag")).alias("LLM Categorization Flag")
    )
    
    # Deterministically pair offsetting cross-account transfers/payments within 3 days
    df = mark_paired_transfers(df)
    
    # Sort chronologically by Date, then alphabetically by Account
    df = df.sort(["Date", "Account"])
    
    # Add remaining columns and convert Date to YYYY-MM-DD string
    note_col = pl.col("Note").fill_null("") if "Note" in df.columns else pl.lit("")
    df = df.with_columns(
        pl.lit("").alias("Year Month"),
        pl.col("Date").dt.strftime("%Y-%m-%d"),
        note_col.alias("Note"),
        pl.lit("").alias("Reporting Category"),
        pl.lit("").alias("Additional Row Notes")
    )
    
    df = df.with_columns(
        (pl.col("Amount") * -1.0).alias("Amount")
    )
    
    expected_columns = [
        'Year Month', 'Date', 'Transaction Details', 'Amount', 'Category', 
        'Account', 'Note', 'Reporting Category', 'Categorization Explanation', 'LLM Categorization Flag', 
        'Suggested Filter', 'Filter Reason', 'Additional Row Notes'
    ]
    
    return df.select(expected_columns)


def validate_pipeline(raw_df: pl.DataFrame, post_expansion_df: pl.DataFrame, final_df: pl.DataFrame, allowed_categories: list[str] = None):
    is_valid = True
    messages = []
    
    # Pre-expansion checks
    raw_count = len(raw_df)
    raw_balance = raw_df["Amount"].fill_null(0.0).sum()
    messages.append(f"[INFO] Pre-expansion validation: {raw_count} raw rows extracted. Balance: ${raw_balance:.2f}")
    
    # Post-expansion checks
    post_count = len(post_expansion_df)
    final_count = len(final_df)
    
    post_balance = post_expansion_df["Amount"].fill_null(0.0).sum()
    final_balance = final_df["Amount"].fill_null(0.0).sum()
    
    if abs(raw_balance - post_balance) > 0.05:
        messages.append(f"[FLAG] Amazon expansion balance mismatch! Raw balance: ${raw_balance:.2f}, Post-expansion balance: ${post_balance:.2f}")
        is_valid = False
        
    uncategorized = final_df.filter(pl.col("Category") == "UNCATEGORIZED")
    if len(uncategorized) > 0:
        messages.append(f"[FLAG] {len(uncategorized)} transactions are missing LLM categorization (defaulted to UNCATEGORIZED).")
    
    if allowed_categories:
        valid_set = set(allowed_categories) | {"UNCATEGORIZED"}
        invalid_rows = final_df.filter(~pl.col("Category").fill_null("").is_in(valid_set))
        if len(invalid_rows) > 0:
            invalid_cats = sorted(invalid_rows["Category"].fill_null("").unique().to_list())
            messages.append(f"[FLAG] {len(invalid_rows)} transactions have invalid categories not in allowed list: {invalid_cats}")
            is_valid = False
    
    if post_count != final_count:
        messages.append(f"[FLAG] Row count mismatch! Expected {post_count} rows (post-expansion), but got {final_count} rows.")
        is_valid = False
        
    if abs(post_balance + final_balance) > 0.01:
        messages.append(f"[FLAG] Balance mismatch! Expected post-expansion balance (reversed): {-post_balance:.2f}, Final balance: {final_balance:.2f}")
        is_valid = False
        
    post_compare = post_expansion_df.with_columns(
        pl.col("Date").dt.strftime("%Y-%m-%d"),
        (pl.col("Amount") * -1.0).alias("Amount")
    )
    base_cols = ["Date", "Transaction Details", "Amount", "Account"]
    
    try:
        missing_rows = post_compare.join(final_df, on=base_cols, how="anti")
        if len(missing_rows) > 0:
            messages.append(f"[FLAG] The following {len(missing_rows)} transactions from the post-expansion data are missing in the final output:")
            messages.append(str(missing_rows))
            is_valid = False
    except Exception as e:
        messages.append(f"[FLAG] Could not verify missing transactions due to error: {e}")
        is_valid = False
        
    if is_valid:
        messages.append("[SUCCESS] Pipeline validation passed! Row counts and balances match.")
        
    return is_valid, messages

