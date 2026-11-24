"""Guided CSV intake router, live Polars data inventory, and clipboard export utility."""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import subprocess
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


def save_intake_csv(
    policy: SafePathPolicy,
    filename: str,
    content: bytes,
    allow_overwrite: bool = False,
) -> dict:
    """Validate, route, check overwrite protection, and atomically save an uploaded CSV."""
    classified = classify_csv_bytes(filename, content)
    target_filename = classified["target_filename"]
    if classified["category"] == "raw":
        target_path = policy.resolve_raw_csv(target_filename)
    else:
        target_path = policy.resolve_reference_csv(target_filename)

    existed = target_path.exists()
    if existed and not allow_overwrite:
        st = target_path.stat()
        raise FileOverwriteConflictError(
            {
                "error": f"File already exists: {target_filename}",
                "category": classified["category"],
                "target_filename": target_filename,
                "detected_source": classified["detected_source"],
                "existing_size_bytes": st.st_size,
                "existing_modified_at": _iso_mtime(st.st_mtime),
            }
        )

    policy.atomic_write_bytes(target_path, content)
    st = target_path.stat()
    logger.info(
        "Saved %s intake file %s (%s, %d bytes, overwritten=%s)",
        classified["category"],
        target_filename,
        classified["detected_source"],
        st.st_size,
        existed,
    )
    return {
        "ok": True,
        "category": classified["category"],
        "target_filename": target_filename,
        "detected_source": classified["detected_source"],
        "account": classified.get("account"),
        "size_bytes": st.st_size,
        "modified_at": _iso_mtime(st.st_mtime),
        "overwritten": existed,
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

    tsv_bytes = df.write_csv(include_header=False, separator="\t").encode("utf-8")
    subprocess.run(["pbcopy"], input=tsv_bytes, check=True, timeout=5)
    st = latest_path.stat()
    logger.info("Copied %d rows from consolidated_ledger_latest.csv to macOS clipboard.", len(df))
    return {
        "ok": True,
        "copied_rows": len(df),
        "filename": "consolidated_ledger_latest.csv",
        "modified_at": _iso_mtime(st.st_mtime),
    }
