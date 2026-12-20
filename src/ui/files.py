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
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import polars as pl

from src.etl import (
    CIBCParser,
    RogersParser,
    SimpliiParser,
    WSActivitiesParser,
    WSCreditParser,
    compute_account_coverage,
    load_allowed_categories,
    make_merchant_cache_key,
    normalize_merchant_name,
    sync_cache_from_register,
)
from src.ui.security import MAX_UPLOAD_BYTES, SafePathPolicy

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
    response = {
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
    if original_target == "Jenn Mike Finance Tracker - Mike Transaction Register.csv":
        drift = sync_cache_from_register(str(policy.reference_dir), apply=False)
        response["register_drift_count"] = drift["drift_count"]
        response["register_diffs"] = drift["diffs"][:20]
    return response


_MAX_ZIP_ENTRIES = 500
_MAX_ZIP_UNCOMPRESSED_BYTES = MAX_UPLOAD_BYTES * 2  # 50 MB
_AMAZON_ZIP_BASENAMES = {
    "order history.csv": "Order History.csv",
    "refund details.csv": "Refund Details.csv",
}


def extract_amazon_zip(content: bytes) -> list[tuple[str, bytes]]:
    """Safely extract Order History.csv and Refund Details.csv from an Amazon.ca privacy .zip archive."""
    if not content:
        raise IntakeValidationError(
            "ZIP archive is empty. Please upload a valid Amazon.ca privacy .zip archive or unzip and upload 'Order History.csv' and 'Refund Details.csv'."
        )
    try:
        zf = zipfile.ZipFile(io.BytesIO(content), mode="r")
    except (zipfile.BadZipFile, zipfile.LargeZipFile, ValueError) as exc:
        raise IntakeValidationError(
            "Invalid or corrupt ZIP archive. Please upload a valid Amazon.ca privacy .zip archive or unzip and upload 'Order History.csv' and 'Refund Details.csv'."
        ) from exc

    extracted: dict[str, bytes] = {}
    total_uncompressed = 0
    with zf:
        infos = zf.infolist()
        if len(infos) > _MAX_ZIP_ENTRIES:
            raise IntakeValidationError(
                f"ZIP archive contains too many entries ({len(infos)} > {_MAX_ZIP_ENTRIES}). Please unzip and upload the CSV files directly."
            )
        for info in infos:
            member_name = info.filename
            # Security checks: reject path traversal, absolute paths, encrypted entries, and symlinks
            if member_name.startswith("/") or member_name.startswith("\\") or ".." in Path(member_name).parts:
                raise IntakeValidationError(
                    "ZIP archive contains unsafe path segments. Please unzip and inspect the archive before uploading."
                )
            if info.flag_bits & 0x1:
                raise IntakeValidationError(
                    "Encrypted ZIP archives are not supported. Please unzip and upload the CSV files directly."
                )
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise IntakeValidationError(
                    "ZIP archive contains symbolic links and was rejected for security. Please unzip and upload the CSV files directly."
                )
            if info.is_dir():
                continue
            if "__MACOSX" in Path(member_name).parts:
                continue
            total_uncompressed += max(0, info.file_size)
            if total_uncompressed > _MAX_ZIP_UNCOMPRESSED_BYTES:
                raise IntakeValidationError(
                    "ZIP archive uncompressed size exceeds 50 MB limit. Please unzip and upload 'Order History.csv' and 'Refund Details.csv' directly."
                )
            base_lower = os.path.basename(member_name).lower()
            canonical = _AMAZON_ZIP_BASENAMES.get(base_lower)
            if canonical is None:
                continue
            if canonical in extracted:
                continue
            with zf.open(info, "r") as handle:
                data = handle.read(MAX_UPLOAD_BYTES + 1)
            if len(data) > MAX_UPLOAD_BYTES:
                raise IntakeValidationError(
                    f"Extracted file '{canonical}' exceeds the 25 MB limit."
                )
            extracted[canonical] = data

    if not extracted:
        raise IntakeValidationError(
            "No Amazon 'Order History.csv' or 'Refund Details.csv' found in ZIP archive. "
            "Please unzip your Amazon export and upload the CSV files from Retail.OrderHistory.1."
        )
    return [(name, extracted[name]) for name in ("Order History.csv", "Refund Details.csv") if name in extracted]


def save_intake_upload(
    policy: SafePathPolicy,
    filename: str,
    content: bytes,
    allow_overwrite: bool = False,
) -> dict:
    """Route either a single CSV upload or an Amazon.ca privacy .zip archive."""
    base_name = os.path.basename(filename or "").strip()
    if base_name.lower().endswith(".zip"):
        if ".." in (filename or "") or "/" in (filename or "") or "\\" in (filename or "") or "\x00" in (filename or ""):
            raise IntakeValidationError("Invalid filename: path separators or traversal segments are forbidden.")
        if base_name.startswith("."):
            raise IntakeValidationError("Dotfiles and empty filenames are not allowed.")

        extracted_files = extract_amazon_zip(content)
        # Validate every extracted CSV before writing or checking conflicts
        for inner_name, inner_bytes in extracted_files:
            classified = classify_csv_bytes(inner_name, inner_bytes)
            if classified["target_filename"] not in AMAZON_REFERENCE_CSVS:
                raise IntakeValidationError(
                    f"Extracted file '{inner_name}' does not match an Amazon reference CSV schema."
                )

        if not allow_overwrite:
            existing_conflicts = []
            max_mtime = 0.0
            total_existing_size = 0
            for inner_name, _ in extracted_files:
                target_path = policy.resolve_reference_csv(inner_name)
                if target_path.exists():
                    st = target_path.stat()
                    existing_conflicts.append(inner_name)
                    total_existing_size += st.st_size
                    max_mtime = max(max_mtime, st.st_mtime)
            if existing_conflicts:
                raise FileOverwriteConflictError(
                    {
                        "error": f"Archive would replace existing file(s): {', '.join(existing_conflicts)}",
                        "category": "reference",
                        "target_filename": ", ".join(existing_conflicts),
                        "existing_files": existing_conflicts,
                        "detected_source": "Amazon Privacy Archive (.zip)",
                        "existing_size_bytes": total_existing_size,
                        "existing_modified_at": _iso_mtime(max_mtime),
                    }
                )

        saved_items = []
        for inner_name, inner_bytes in extracted_files:
            saved_items.append(
                save_intake_csv(policy, filename=inner_name, content=inner_bytes, allow_overwrite=allow_overwrite)
            )
        return {
            "ok": True,
            "is_zip": True,
            "category": "reference",
            "detected_source": "Amazon Privacy Archive (.zip)",
            "target_filename": ", ".join(item["target_filename"] for item in saved_items),
            "size_bytes": sum(item["size_bytes"] for item in saved_items),
            "extracted_files": saved_items,
            "overwritten": any(item["overwritten"] for item in saved_items),
            "renamed": False,
        }

    return save_intake_csv(policy, filename=filename, content=content, allow_overwrite=allow_overwrite)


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
    parsed_frames: list[pl.DataFrame] = []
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
                        if row_count > 0:
                            parsed_frames.append(parsed_df.select(["Date", "Account"]))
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

    # Compute account coverage health across all 5 expected bank accounts
    combined_dates_df = pl.concat(parsed_frames) if parsed_frames else pl.DataFrame(
        schema={"Date": pl.Date, "Account": pl.Utf8}
    )
    max_reg_date = None
    reg_ref = next((r for r in reference_files if r["filename"] == "Jenn Mike Finance Tracker - Mike Transaction Register.csv"), None)
    if reg_ref and reg_ref.get("coverage_note") and " to " in reg_ref["coverage_note"]:
        max_reg_date = reg_ref["coverage_note"].split(" to ", 1)[1].strip()
    account_coverage = compute_account_coverage(combined_dates_df, max_reg_date=max_reg_date)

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
        "account_coverage": account_coverage,
    }


def archive_raw_files(policy: SafePathPolicy, filenames: list[str]) -> dict:
    """Safely move one or more staged raw CSVs into data/raw/archive/manual_<timestamp>/."""
    if not isinstance(filenames, list) or not filenames:
        raise IntakeValidationError("Provide a non-empty list of filenames to archive.")
    if any(not isinstance(name, str) or not name.strip() for name in filenames):
        raise IntakeValidationError("All filenames must be non-empty strings.")

    batch_name = f"manual_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    archived: list[str] = []
    missing: list[str] = []
    with _RAW_INTAKE_LOCK:
        for raw_name in filenames:
            clean = os.path.basename(raw_name.strip())
            if clean != raw_name.strip():
                raise IntakeValidationError(f"Invalid filename: {raw_name!r}")
            try:
                policy.archive_raw_csv(clean, batch_name)
                archived.append(clean)
            except FileNotFoundError:
                missing.append(clean)

    logger.info("Archived %d raw CSV file(s) to data/raw/archive/%s.", len(archived), batch_name)
    return {
        "ok": True,
        "batch_name": batch_name,
        "archived": archived,
        "missing": missing,
    }


def get_latest_ledger(policy: SafePathPolicy) -> dict:
    """Read consolidated_ledger_latest.csv for the Pre-Paste Review Workbench."""
    latest_path = policy.resolve_processed_readonly("consolidated_ledger_latest.csv")
    allowed_categories = sorted(load_allowed_categories(str(policy.reference_dir)))
    if not latest_path.is_file():
        return {
            "present": False,
            "filename": "consolidated_ledger_latest.csv",
            "modified_at": None,
            "rows": [],
            "allowed_categories": allowed_categories,
            "summary": {
                "total": 0,
                "flagged": 0,
                "uncategorized": 0,
                "soft_filtered": 0,
                "unexpanded_amazon": 0,
            },
        }

    df = pl.read_csv(latest_path, infer_schema_length=0, null_values=[])
    df = df.rename({col: col.strip().lstrip("\ufeff") for col in df.columns})
    if list(df.columns) != EXPECTED_LEDGER_COLUMNS:
        raise IntakeValidationError(
            "Output CSV does not match the strict 13-column consolidated ledger schema."
        )

    rows: list[dict] = []
    flagged = 0
    uncategorized = 0
    soft_filtered = 0
    unexpanded_amazon = 0
    for idx, r in enumerate(df.iter_rows(named=True)):
        row_dict = {col: ("" if r[col] is None else str(r[col])) for col in EXPECTED_LEDGER_COLUMNS}
        row_dict["_row_idx"] = idx
        details_lower = row_dict["Transaction Details"].lower()
        is_flagged = bool(row_dict["LLM Categorization Flag"].strip())
        is_uncat = row_dict["Category"].strip().upper() == "UNCATEGORIZED"
        is_filtered = row_dict["Suggested Filter"].strip() == "Yes"
        is_unexpanded_amzn = (
            ("amzn" in details_lower or "amazon" in details_lower)
            and "prime member" not in details_lower
            and "kindle" not in details_lower
        )
        if is_flagged:
            flagged += 1
        if is_uncat:
            uncategorized += 1
        if is_filtered:
            soft_filtered += 1
        if is_unexpanded_amzn:
            unexpanded_amazon += 1
        row_dict["_flags"] = {
            "flagged": is_flagged,
            "uncategorized": is_uncat,
            "soft_filtered": is_filtered,
            "unexpanded_amazon": is_unexpanded_amzn,
        }
        rows.append(row_dict)

    st = latest_path.stat()
    return {
        "present": True,
        "filename": "consolidated_ledger_latest.csv",
        "modified_at": _iso_mtime(st.st_mtime),
        "rows": rows,
        "allowed_categories": allowed_categories,
        "summary": {
            "total": len(rows),
            "flagged": flagged,
            "uncategorized": uncategorized,
            "soft_filtered": soft_filtered,
            "unexpanded_amazon": unexpanded_amazon,
        },
    }


def update_latest_ledger(policy: SafePathPolicy, updates: list[dict], pin_to_cache: bool = False) -> dict:
    """Apply validated inline Category/Filter edits to consolidated_ledger_latest.csv atomically."""
    if not isinstance(updates, list) or not updates:
        raise ValueError("Updates payload must be a non-empty list.")

    latest_path = policy.resolve_processed_readonly("consolidated_ledger_latest.csv")
    if not latest_path.is_file():
        raise FileNotFoundError("consolidated_ledger_latest.csv does not exist yet.")

    df = pl.read_csv(latest_path, infer_schema_length=0, null_values=[])
    df = df.rename({col: col.strip().lstrip("\ufeff") for col in df.columns})
    if list(df.columns) != EXPECTED_LEDGER_COLUMNS:
        raise IntakeValidationError(
            "Output CSV does not match the strict 13-column consolidated ledger schema."
        )

    allowed_categories = load_allowed_categories(str(policy.reference_dir))
    valid_cats = (set(allowed_categories) | {"UNCATEGORIZED"}) if allowed_categories else None

    rows = [dict(r) for r in df.iter_rows(named=True)]
    updated_count = 0
    pinned_entries: dict[str, dict] = {}
    now_iso = datetime.now(timezone.utc).isoformat()

    for upd in updates:
        if not isinstance(upd, dict) or "row_idx" not in upd:
            raise ValueError("Each update must be an object containing 'row_idx'.")
        row_idx = upd["row_idx"]
        if isinstance(row_idx, bool) or not isinstance(row_idx, int) or not (0 <= row_idx < len(rows)):
            raise ValueError(f"row_idx {row_idx!r} is out of bounds.")

        target = rows[row_idx]
        if "Category" in upd and upd["Category"] is not None:
            new_cat = str(upd["Category"]).strip()
            if valid_cats is not None and new_cat not in valid_cats:
                raise ValueError(f"Category '{new_cat}' is not in Categories.csv.")
            target["Category"] = new_cat

        if "Suggested Filter" in upd and upd["Suggested Filter"] is not None:
            new_filter = str(upd["Suggested Filter"]).strip()
            if new_filter not in {"Yes", "No"}:
                raise ValueError("Suggested Filter must be 'Yes' or 'No'.")
            target["Suggested Filter"] = new_filter

        if "Filter Reason" in upd and upd["Filter Reason"] is not None:
            target["Filter Reason"] = str(upd["Filter Reason"]).strip()
        if target.get("Suggested Filter") == "No":
            target["Filter Reason"] = ""

        updated_count += 1
        if pin_to_cache and target.get("Category", "").upper() != "UNCATEGORIZED":
            norm_m = normalize_merchant_name(str(target.get("Transaction Details") or ""))
            if norm_m:
                try:
                    amt_val = float(str(target.get("Amount") or "0").replace("$", "").replace(",", ""))
                except ValueError:
                    amt_val = 0.0
                # Output ledger sign convention: positive is expense, negative is credit/income
                direction = "expense" if amt_val > 0 else "credit"
                cache_key = make_merchant_cache_key(norm_m, direction)
                pinned_entries[cache_key] = {
                    "category": target["Category"],
                    "categorization_explanation": "Pinned during review workbench",
                    "flag": "",
                    "suggested_filter": target["Suggested Filter"],
                    "filter_reason": target.get("Filter Reason", ""),
                    "locked": True,
                    "source": "manual",
                    "updated_at": now_iso,
                }

    updated_df = pl.DataFrame(rows, schema={col: pl.Utf8 for col in EXPECTED_LEDGER_COLUMNS}).select(
        EXPECTED_LEDGER_COLUMNS
    )
    csv_bytes = updated_df.write_csv(include_header=True).encode("utf-8")
    policy.atomic_write_latest_ledger(csv_bytes)

    pinned_count = 0
    if pinned_entries:
        cache_path = policy.reference_dir / "merchant_cache.json"
        raw_cache: dict = {}
        if cache_path.is_file():
            try:
                loaded = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    raw_cache = loaded
            except (OSError, json.JSONDecodeError):
                raw_cache = {}
        raw_cache.update(pinned_entries)
        policy.atomic_write_text(cache_path, json.dumps(raw_cache, indent=4))
        pinned_count = len(pinned_entries)

    logger.info(
        "Updated %d row(s) in consolidated_ledger_latest.csv (pinned %d cache entry(ies)).",
        updated_count,
        pinned_count,
    )
    return {"ok": True, "updated_count": updated_count, "pinned_count": pinned_count}


def get_run_history(policy: SafePathPolicy, limit: int = 20) -> dict:
    """Return recent run_manifest.jsonl entries newest-first."""
    manifest_path = policy.resolve_processed_readonly("run_manifest.jsonl")
    if not manifest_path.is_file():
        return {"runs": [], "total_runs": 0}
    runs: list[dict] = []
    try:
        for line in manifest_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    runs.append(parsed)
            except json.JSONDecodeError:
                continue
    except OSError as exc:
        logger.warning("Failed to read run_manifest.jsonl: %s", exc)
        return {"runs": [], "total_runs": 0}

    runs.reverse()
    return {"runs": runs[: max(1, min(int(limit), 100))], "total_runs": len(runs)}


def diff_latest_ledgers(policy: SafePathPolicy) -> dict:
    """Diff the two newest consolidated_ledger_20*.csv files using Polars."""
    if not policy.processed_dir.is_dir():
        return {"available": False, "message": "No processed directory found."}

    ledger_files = sorted(
        (
            p for p in policy.processed_dir.iterdir()
            if p.is_file() and not p.is_symlink() and p.name.startswith("consolidated_ledger_20") and p.name.endswith(".csv")
        ),
        key=lambda p: (p.stat().st_mtime, p.name),
    )
    if len(ledger_files) < 2:
        return {
            "available": False,
            "message": "Need at least two timestamped ledger runs to compute a diff.",
            "current_file": ledger_files[-1].name if ledger_files else None,
            "previous_file": None,
        }

    prev_path, curr_path = ledger_files[-2], ledger_files[-1]

    def _load_keyed(path: Path) -> pl.DataFrame:
        df = pl.read_csv(path, infer_schema_length=0, null_values=[])
        df = df.rename({col: col.strip().lstrip("\ufeff") for col in df.columns})
        key_cols = ["Date", "Account", "Amount", "Transaction Details"]
        return df.with_columns(
            pl.col("Date").cum_count().over(key_cols).alias("_occur_idx")
        ).select(key_cols + ["_occur_idx", "Category", "Suggested Filter", "Filter Reason"])

    try:
        prev_df = _load_keyed(prev_path)
        curr_df = _load_keyed(curr_path)
    except Exception as exc:
        logger.warning("Failed to diff ledgers %s and %s: %s", prev_path.name, curr_path.name, exc)
        return {"available": False, "message": f"Failed to read ledgers for diff: {exc}"}

    join_cols = ["Date", "Account", "Amount", "Transaction Details", "_occur_idx"]
    added_df = curr_df.join(prev_df, on=join_cols, how="anti")
    removed_df = prev_df.join(curr_df, on=join_cols, how="anti")
    common_df = curr_df.join(prev_df, on=join_cols, how="inner", suffix="_prev")

    category_changes: list[dict] = []
    filter_changes: list[dict] = []
    for row in common_df.iter_rows(named=True):
        if row["Category"] != row["Category_prev"]:
            category_changes.append({
                "date": row["Date"],
                "account": row["Account"],
                "amount": row["Amount"],
                "merchant": row["Transaction Details"],
                "previous": row["Category_prev"],
                "current": row["Category"],
            })
        if row["Suggested Filter"] != row["Suggested Filter_prev"]:
            filter_changes.append({
                "date": row["Date"],
                "account": row["Account"],
                "amount": row["Amount"],
                "merchant": row["Transaction Details"],
                "previous": row["Suggested Filter_prev"],
                "current": row["Suggested Filter"],
                "reason": row["Filter Reason"],
            })

    return {
        "available": True,
        "current_file": curr_path.name,
        "previous_file": prev_path.name,
        "added_count": len(added_df),
        "removed_count": len(removed_df),
        "category_changes_count": len(category_changes),
        "filter_changes_count": len(filter_changes),
        "category_changes": category_changes[:100],
        "filter_changes": filter_changes[:100],
    }


def recopy_latest_to_clipboard(policy: SafePathPolicy, exclude_filtered: bool = False) -> dict:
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

    if exclude_filtered:
        df = df.filter(pl.col("Suggested Filter").fill_null("No").str.strip_chars() != "Yes")

    tsv_bytes = df.write_csv(include_header=True, separator="\t").encode("utf-8")
    subprocess.run(["pbcopy"], input=tsv_bytes, check=True, timeout=5)
    st = latest_path.stat()
    logger.info(
        "Copied %d rows (with header row, exclude_filtered=%s) from consolidated_ledger_latest.csv to macOS clipboard.",
        len(df),
        exclude_filtered,
    )
    return {
        "ok": True,
        "copied_rows": len(df),
        "include_header": True,
        "exclude_filtered": exclude_filtered,
        "filename": "consolidated_ledger_latest.csv",
        "modified_at": _iso_mtime(st.st_mtime),
    }
