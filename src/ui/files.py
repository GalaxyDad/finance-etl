"""Guided CSV intake router, live Polars data inventory, and clipboard export utility."""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path

import polars as pl

from src.etl import (
    CIBCParser,
    RogersParser,
    SimpliiParser,
    WSActivitiesParser,
    WSCreditParser,
)
from src.ui.security import SafePathPolicy

logger = logging.getLogger(__name__)
_RAW_INTAKE_LOCK = threading.Lock()
_REFERENCE_BACKUP_LOCK = threading.Lock()

AMAZON_REFERENCE_CSVS: frozenset[str] = frozenset(
    {
        "Order History.csv",
        "Refund Details.csv",
    }
)
AMAZON_BACKUP_KEEP_LAST = 3

EXPECTED_LEDGER_COLUMNS: list[str] = [
    "Year Month",
    "Date",
    "Transaction Details",
    "Amount",
    "Category",
    "Account",
    "Note",
    "Reporting Category",
    "Categorization Explanation",
    "LLM Categorization Flag",
    "Suggested Filter",
    "Filter Reason",
    "Additional Row Notes",
]

ORDERED_REFERENCE_CSVS: tuple[str, ...] = (
    "Jenn Mike Finance Tracker - Categories.csv",
    "Jenn Mike Finance Tracker - Mike Transaction Register.csv",
    "Order History.csv",
    "Refund Details.csv",
)

_HEADERED_BANK_PARSERS = (
    (RogersParser(), "Rogers Credit Card", "rogers_cc"),
    (SimpliiParser(), "Simplii Financial", "simplii"),
    (WSActivitiesParser(), "Wealthsimple Chequing", "wealthsimple_activities"),
    (WSCreditParser(), "Wealthsimple Credit Card", "wealthsimple_credit"),
)

_ACCOUNT_TO_PARSER = {
    "rogers_cc": RogersParser(),
    "simplii": SimpliiParser(),
    "cibc": CIBCParser(),
    "wealthsimple_activities": WSActivitiesParser(),
    "wealthsimple_credit": WSCreditParser(),
}


class IntakeValidationError(ValueError):
    """Raised when an uploaded file fails CSV format or schema validation (HTTP 422)."""


class FileOverwriteConflictError(Exception):
    """Raised when an upload targets an existing file without allow_overwrite=True (HTTP 409)."""

    def __init__(self, conflict_info: dict) -> None:
        super().__init__(conflict_info.get("error", "File already exists"))
        self.conflict_info = conflict_info


def _iso_mtime(mtime: float) -> str:
    return datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()


def _parse_date_str(value: str) -> bool:
    text = value.strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y/%m/%d"):
        try:
            datetime.strptime(text, fmt)
            return True
        except ValueError:
            continue
    return False


def _parse_currency_float(value: str) -> bool:
    cleaned = value.strip().replace("$", "").replace(",", "")
    if not cleaned:
        return False
    try:
        float(cleaned)
        return True
    except ValueError:
        return False


def _sanitize_raw_filename(base_name: str) -> str:
    sanitized = re.sub(r"[^A-Za-z0-9._ ()-]", "_", base_name)
    sanitized = re.sub(r"\s+", " ", sanitized).strip()
    if not sanitized or sanitized.startswith(".") or not sanitized.lower().endswith(".csv"):
        raise IntakeValidationError("Sanitized filename is invalid.")
    return sanitized


def _is_headerless_cibc_row(row: list[str], sanitized_name: str) -> bool:
    if len(row) < 5:
        return False
    col0 = row[0].strip()
    col2 = row[2].strip()
    col3 = row[3].strip()
    col4 = row[4].strip()
    if not _parse_date_str(col0):
        return False
    if not (_parse_currency_float(col2) or _parse_currency_float(col3)):
        return False
    if sanitized_name.lower().startswith("cibc"):
        return True
    return "*" in col4 or any(ch.isdigit() for ch in col4)


def classify_csv_bytes(filename: str, content: bytes) -> dict:
    """Inspect filename and CSV bytes to classify and route into raw or reference storage."""
    if not isinstance(filename, str) or not filename.strip():
        raise IntakeValidationError("Filename is required.")
    if ".." in filename or "/" in filename or "\\" in filename or "\x00" in filename:
        raise IntakeValidationError("Invalid filename: path separators or traversal segments are forbidden.")

    base_name = os.path.basename(filename).strip()
    if not base_name or base_name.startswith("."):
        raise IntakeValidationError("Dotfiles and empty filenames are not allowed.")

    lower_name = base_name.lower()
    if lower_name.endswith(".zip"):
        raise IntakeValidationError(
            "ZIP archives cannot be uploaded directly. Please unzip your Amazon export first "
            "and upload 'Order History.csv' and 'Refund Details.csv'."
        )
    if not lower_name.endswith(".csv"):
        raise IntakeValidationError("Only .csv files are supported.")

    if not content:
        raise IntakeValidationError("Uploaded CSV file is empty (0 bytes).")
    if b"\x00" in content:
        raise IntakeValidationError("Uploaded file contains binary NUL bytes and is not a valid CSV.")

    try:
        decoded = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise IntakeValidationError("Uploaded file must be valid UTF-8 encoded CSV text.") from exc

    reader = csv.reader(io.StringIO(decoded))
    first_row: list[str] | None = None
    for row in reader:
        if any(cell.strip() for cell in row):
            first_row = row
            break

    if first_row is None:
        raise IntakeValidationError("Uploaded CSV file contains no readable rows.")

    headers = {col.strip().lstrip("\ufeff").lower() for col in first_row if col and col.strip()}

    # 1. Canonical Reference CSV Detection
    if {"order id", "ship date", "total amount", "product name"}.issubset(headers):
        return {
            "category": "reference",
            "target_filename": "Order History.csv",
            "detected_source": "Amazon Order History",
            "account": None,
        }
    if {"order id", "refund date", "refund amount"}.issubset(headers):
        return {
            "category": "reference",
            "target_filename": "Refund Details.csv",
            "detected_source": "Amazon Refund Details",
            "account": None,
        }
    if {"category", "jenn mike category"}.issubset(headers) and len(first_row) >= 3:
        return {
            "category": "reference",
            "target_filename": "Jenn Mike Finance Tracker - Categories.csv",
            "detected_source": "Allowed Categories Taxonomy",
            "account": None,
        }
    if {"year month", "date", "transaction details", "amount", "category", "account"}.issubset(headers):
        return {
            "category": "reference",
            "target_filename": "Jenn Mike Finance Tracker - Mike Transaction Register.csv",
            "detected_source": "Historical Transaction Register",
            "account": None,
        }

    # 2. Raw Bank Statement CSV Detection
    sanitized_name = _sanitize_raw_filename(base_name)
    for parser, source_label, account in _HEADERED_BANK_PARSERS:
        if parser.can_parse_headers(headers):
            return {
                "category": "raw",
                "target_filename": sanitized_name,
                "detected_source": source_label,
                "account": account,
            }

    if _is_headerless_cibc_row(first_row, sanitized_name):
        target_name = (
            sanitized_name
            if sanitized_name.lower().startswith("cibc")
            else f"cibc_{sanitized_name}"
        )
        return {
            "category": "raw",
            "target_filename": target_name,
            "detected_source": "CIBC Bank",
            "account": "cibc",
        }

    raise IntakeValidationError(
        "Unrecognized CSV schema. Supported formats: Rogers Credit Card, Simplii Financial, "
        "CIBC Bank (headerless 5-column), Wealthsimple Custom Activity Statements (Chequing / Credit Card), "
        "Categories, Transaction Register, Amazon Order History, and Amazon Refund Details."
    )


def _build_timestamped_filename(target_filename: str, timestamp: str, counter: int = 0) -> str:
    """Append a YYYYMMDD_HHMMSS timestamp (and optional counter) before the .csv extension."""
    path = Path(target_filename)
    suffix = path.suffix
    stem = path.stem
    if counter <= 0:
        return f"{stem}_{timestamp}{suffix}"
    return f"{stem}_{timestamp}_{counter}{suffix}"


def _backup_amazon_reference_file(
    policy: SafePathPolicy,
    target_path: Path,
    canonical_name: str,
    keep_last: int = AMAZON_BACKUP_KEEP_LAST,
) -> str:
    """Save a timestamped backup of an existing Amazon reference CSV and retain the last N backups."""
    existing_bytes = target_path.read_bytes()
    stem = Path(canonical_name).stem
    backup_pattern = re.compile(rf"^{re.escape(stem)}_(\d{{8}}_\d{{6}})(?:_(\d+))?\.csv$")

    with _REFERENCE_BACKUP_LOCK:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        counter = 0
        while True:
            backup_name = _build_timestamped_filename(canonical_name, timestamp, counter)
            backup_path = policy.resolve_reference_archive_csv(backup_name)
            if not backup_path.exists():
                try:
                    policy.atomic_write_new_bytes(backup_path, existing_bytes)
                    break
                except FileExistsError:
                    pass
            counter += 1

        archive_dir = backup_path.parent
        matched_backups: list[tuple[tuple[str, int], Path]] = []
        for entry in archive_dir.iterdir():
            if not entry.is_file() or entry.is_symlink():
                continue
            m = backup_pattern.match(entry.name)
            if m:
                sort_key = (m.group(1), int(m.group(2) or 0))
                matched_backups.append((sort_key, entry))

        matched_backups.sort(key=lambda item: item[0])
        if len(matched_backups) > keep_last:
            to_remove = matched_backups[:-keep_last]
            for _, old_path in to_remove:
                try:
                    old_path.unlink()
                except OSError as exc:
                    logger.warning("Failed to prune old Amazon backup %s: %s", old_path.name, exc)
            logger.info(
                "Pruned %d older backup(s) for %s in data/reference/archive/ (keeping last %d).",
                len(to_remove),
                canonical_name,
                keep_last,
            )

    logger.info("Backed up previous %s to data/reference/archive/%s", canonical_name, backup_name)
    return backup_name


def save_intake_csv(
    policy: SafePathPolicy,
    filename: str,
    content: bytes,
    allow_overwrite: bool = False,
) -> dict:
    """Validate, route, auto-timestamp duplicate raw files, check reference overwrite protection, and atomically save."""
    classified = classify_csv_bytes(filename, content)
    original_target = classified["target_filename"]

    if classified["category"] == "raw":
        with _RAW_INTAKE_LOCK:
            candidate_name = original_target
            renamed = False
            timestamp: str | None = None
            counter = 0

            while True:
                target_path = policy.resolve_raw_csv(candidate_name)
                if not target_path.exists():
                    try:
                        policy.atomic_write_new_bytes(target_path, content)
                        break
                    except FileExistsError:
                        pass

                if timestamp is None:
                    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                    counter = 0
                else:
                    counter += 1
                candidate_name = _build_timestamped_filename(original_target, timestamp, counter)
                renamed = True

            st = target_path.stat()

        if renamed:
            logger.info(
                "Saved raw intake file %s (auto-timestamped from %s; %s, %d bytes)",
                candidate_name,
                original_target,
                classified["detected_source"],
                st.st_size,
            )
        else:
            logger.info(
                "Saved raw intake file %s (%s, %d bytes)",
                candidate_name,
                classified["detected_source"],
                st.st_size,
            )

        return {
            "ok": True,
            "category": "raw",
            "target_filename": candidate_name,
            "original_target_filename": original_target,
            "renamed": renamed,
            "detected_source": classified["detected_source"],
            "account": classified.get("account"),
            "size_bytes": st.st_size,
            "modified_at": _iso_mtime(st.st_mtime),
            "overwritten": False,
        }

    target_path = policy.resolve_reference_csv(original_target)
    existed = target_path.exists()
    if existed and not allow_overwrite:
        st = target_path.stat()
        raise FileOverwriteConflictError(
            {
                "error": f"File already exists: {original_target}",
                "category": classified["category"],
                "target_filename": original_target,
                "detected_source": classified["detected_source"],
                "existing_size_bytes": st.st_size,
                "existing_modified_at": _iso_mtime(st.st_mtime),
            }
        )

    backup_filename: str | None = None
    if existed and original_target in AMAZON_REFERENCE_CSVS:
        backup_filename = _backup_amazon_reference_file(policy, target_path, original_target)

    policy.atomic_write_bytes(target_path, content)
    st = target_path.stat()
    logger.info(
        "Saved %s intake file %s (%s, %d bytes, overwritten=%s, backup=%s)",
        classified["category"],
        original_target,
        classified["detected_source"],
        st.st_size,
        existed,
        backup_filename,
    )
    return {
        "ok": True,
        "category": classified["category"],
        "target_filename": original_target,
        "original_target_filename": original_target,
        "renamed": False,
        "detected_source": classified["detected_source"],
        "account": classified.get("account"),
        "size_bytes": st.st_size,
        "modified_at": _iso_mtime(st.st_mtime),
        "overwritten": existed,
        "backup_filename": backup_filename,
    }


def _date_coverage_note(df: pl.DataFrame, column_name: str) -> str:
    if column_name not in df.columns or len(df) == 0:
        return f"{len(df)} rows"
    parsed = df.select(
        pl.coalesce(
            [
                pl.col(column_name).str.strip_chars().str.strptime(pl.Date, "%Y-%m-%d", strict=False),
                pl.col(column_name).str.strip_chars().str.strptime(pl.Date, "%m/%d/%Y", strict=False),
                pl.col(column_name).str.strip_chars().str.strptime(pl.Date, "%Y/%m/%d", strict=False),
                pl.col(column_name)
                .str.strip_chars()
                .str.slice(0, 10)
                .str.strptime(pl.Date, "%Y-%m-%d", strict=False),
            ]
        ).alias("_dt")
    ).drop_nulls(subset=["_dt"])
    if len(parsed) == 0:
        return f"{len(df)} rows"
    min_dt = parsed["_dt"].min()
    max_dt = parsed["_dt"].max()
    return f"{min_dt} to {max_dt}"


def _inspect_reference_file(policy: SafePathPolicy, canonical_name: str) -> dict:
    path = policy.resolve_reference_csv(canonical_name)
    if not path.is_file():
        return {
            "filename": canonical_name,
            "present": False,
            "size_bytes": 0,
            "modified_at": None,
            "row_count": 0,
            "coverage_note": "Missing",
        }

    st = path.stat()
    row_count = 0
    coverage_note = ""
    try:
        df = pl.read_csv(path, infer_schema_length=0, null_values=[""])
        df = df.rename({col: col.strip().lstrip("\ufeff") for col in df.columns})
        row_count = len(df)
        if canonical_name == "Jenn Mike Finance Tracker - Categories.csv":
            if len(df.columns) >= 3:
                col2 = df.columns[2]
                cat_count = (
                    df.select(pl.col(col2).str.strip_chars().alias("_cat"))
                    .filter(pl.col("_cat").is_not_null() & (pl.col("_cat") != ""))
                    .height
                )
            else:
                cat_count = 0
            coverage_note = f"{cat_count} allowed categories"
        elif canonical_name == "Jenn Mike Finance Tracker - Mike Transaction Register.csv":
            coverage_note = _date_coverage_note(df, "Date")
        elif canonical_name == "Order History.csv":
            coverage_note = _date_coverage_note(df, "Ship Date")
        elif canonical_name == "Refund Details.csv":
            coverage_note = _date_coverage_note(df, "Refund Date")
    except Exception as exc:
        logger.warning("Failed to inspect reference CSV %s: %s", canonical_name, exc)
        coverage_note = "Unreadable CSV"

    return {
        "filename": canonical_name,
        "present": True,
        "size_bytes": st.st_size,
        "modified_at": _iso_mtime(st.st_mtime),
        "row_count": row_count,
        "coverage_note": coverage_note,
    }


def _read_last_manifest(policy: SafePathPolicy) -> dict | None:
    manifest_path = policy.resolve_processed_readonly("run_manifest.jsonl")
    if not manifest_path.is_file():
        return None
    try:
        lines = manifest_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    return None


def get_data_inventory(policy: SafePathPolicy) -> dict:
    """Return live Polars-inspected inventory of raw, archived, reference, and processed datasets."""
    raw_files: list[dict] = []
    if policy.raw_dir.is_dir():
        for entry in sorted(policy.raw_dir.iterdir(), key=lambda p: p.name.lower()):
            if entry.name.startswith(".") or not entry.is_file() or entry.is_symlink():
                continue
            if not entry.name.lower().endswith(".csv"):
                continue
            st = entry.stat()
            recognized = False
            detected_source = "Unrecognized CSV (Skipped)"
            account = None
            row_count = 0
            try:
                classified = classify_csv_bytes(entry.name, entry.read_bytes())
                if classified["category"] == "raw":
                    recognized = True
                    detected_source = classified["detected_source"]
                    account = classified.get("account")
                    parser = _ACCOUNT_TO_PARSER.get(account or "")
                    if parser is not None:
                        parsed_df = parser.parse(str(entry))
                        row_count = len(parsed_df)
            except Exception:
                recognized = False
                detected_source = "Unrecognized CSV (Skipped)"
                account = None
                row_count = 0

            raw_files.append(
                {
                    "filename": entry.name,
                    "size_bytes": st.st_size,
                    "modified_at": _iso_mtime(st.st_mtime),
                    "detected_source": detected_source,
                    "account": account,
                    "recognized": recognized,
                    "row_count": row_count,
                }
            )

    archive_dir = policy.raw_dir / "archive"
    archived_batches_count = 0
    if archive_dir.is_dir() and not archive_dir.is_symlink():
        archived_batches_count = sum(
            1 for child in archive_dir.iterdir() if child.is_dir() and not child.is_symlink()
        )

    reference_files = [_inspect_reference_file(policy, name) for name in ORDERED_REFERENCE_CSVS]

    latest_path = policy.resolve_processed_readonly("consolidated_ledger_latest.csv")
    if latest_path.is_file():
        st = latest_path.stat()
        try:
            latest_df = pl.read_csv(latest_path, infer_schema_length=0, null_values=[""])
            latest_rows = len(latest_df)
        except Exception as exc:
            logger.warning("Failed to inspect latest output CSV: %s", exc)
            latest_rows = 0
        latest_output = {
            "present": True,
            "filename": "consolidated_ledger_latest.csv",
            "size_bytes": st.st_size,
            "modified_at": _iso_mtime(st.st_mtime),
            "row_count": latest_rows,
            "last_manifest": _read_last_manifest(policy),
        }
    else:
        latest_output = {
            "present": False,
            "filename": "consolidated_ledger_latest.csv",
            "size_bytes": 0,
            "modified_at": None,
            "row_count": 0,
            "last_manifest": _read_last_manifest(policy),
        }

    return {
        "raw_files": raw_files,
        "archived_batches_count": archived_batches_count,
        "reference_files": reference_files,
        "latest_output": latest_output,
    }


def recopy_latest_to_clipboard(policy: SafePathPolicy) -> dict:
    """Read consolidated_ledger_latest.csv via Polars, validate 13-col schema, and pipe TSV to pbcopy."""
    latest_path = policy.resolve_processed_readonly("consolidated_ledger_latest.csv")
    if not latest_path.is_file():
        raise FileNotFoundError("consolidated_ledger_latest.csv does not exist yet.")

    df = pl.read_csv(latest_path, infer_schema_length=0, null_values=[])
    df = df.rename({col: col.strip().lstrip("\ufeff") for col in df.columns})
    if list(df.columns) != EXPECTED_LEDGER_COLUMNS:
        raise IntakeValidationError(
            "Output CSV does not match the strict 13-column consolidated ledger schema."
        )

    tsv_bytes = df.write_csv(include_header=True, separator="\t").encode("utf-8")
    subprocess.run(["pbcopy"], input=tsv_bytes, check=True, timeout=5)
    st = latest_path.stat()
    logger.info("Copied %d rows (with header row) from consolidated_ledger_latest.csv to macOS clipboard.", len(df))
    return {
        "ok": True,
        "copied_rows": len(df),
        "include_header": True,
        "filename": "consolidated_ledger_latest.csv",
        "modified_at": _iso_mtime(st.st_mtime),
    }
