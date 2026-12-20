"""Security primitives, authentication, HTTP guards, and path confinement for the local UI."""

from __future__ import annotations

import hmac
import http.cookies
import os
import secrets
import tempfile
from collections.abc import Mapping
from pathlib import Path

MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB
COOKIE_NAME = "finance_etl_session"

ALLOWED_REFERENCE_CSVS: frozenset[str] = frozenset(
    {
        "Order History.csv",
        "Refund Details.csv",
        "Jenn Mike Finance Tracker - Categories.csv",
        "Jenn Mike Finance Tracker - Mike Transaction Register.csv",
    }
)

RULE_FILES: dict[str, str] = {
    "category_hints": "category_hints.txt",
    "personal_keywords": "personal_soft_filter_keywords.txt",
    "personal_exclusions": "personal_soft_filter_exclusions.txt",
}

ALLOWED_STATIC_ASSETS: dict[str, str] = {
    "styles.css": "text/css; charset=utf-8",
    "app.js": "application/javascript; charset=utf-8",
}

SECURITY_HEADERS: dict[str, str] = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; connect-src 'self'; font-src 'self'; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


class SecurityViolationError(ValueError):
    """Raised when a path or security policy check fails."""


class SessionManager:
    """Manages per-boot bootstrap, session cookie, and CSRF tokens."""

    def __init__(self) -> None:
        self.bootstrap_token: str = secrets.token_urlsafe(32)
        self.session_id: str = secrets.token_urlsafe(32)
        self.csrf_token: str = secrets.token_urlsafe(32)

    def verify_bootstrap(self, token: str | None) -> bool:
        if not token or not isinstance(token, str):
            return False
        return hmac.compare_digest(token, self.bootstrap_token)

    def verify_session_cookie(self, cookie_header: str | None) -> bool:
        if not cookie_header or not isinstance(cookie_header, str):
            return False
        cookie = http.cookies.SimpleCookie()
        try:
            cookie.load(cookie_header)
        except http.cookies.CookieError:
            return False
        morsel = cookie.get(COOKIE_NAME)
        if morsel is None or not morsel.value:
            return False
        return hmac.compare_digest(morsel.value, self.session_id)

    def verify_csrf(self, token: str | None) -> bool:
        if not token or not isinstance(token, str):
            return False
        return hmac.compare_digest(token, self.csrf_token)

    def build_set_cookie_header(self) -> str:
        return f"{COOKIE_NAME}={self.session_id}; HttpOnly; SameSite=Strict; Path=/"


def _get_header_ci(headers: Mapping[str, str], name: str) -> str | None:
    """Case-insensitive header lookup supporting both HTTPMessage and plain dicts."""
    if hasattr(headers, "get_all"):
        return headers.get(name)
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return None


def is_loopback_client(client_ip: str) -> bool:
    """Return True strictly for IPv4 loopback clients."""
    return client_ip == "127.0.0.1"


def is_valid_host_header(host_header: str | None, server_port: int) -> bool:
    """Return True only when Host exactly matches 127.0.0.1:<server_port>."""
    return host_header == f"127.0.0.1:{server_port}"


def validate_mutating_headers(
    headers: Mapping[str, str],
    server_port: int,
    session: SessionManager,
) -> tuple[bool, int, str]:
    """Validate cookie, Origin, Sec-Fetch-Site, CSRF token, and Content-Length."""
    cookie_header = _get_header_ci(headers, "Cookie")
    if not session.verify_session_cookie(cookie_header):
        return False, 401, "Authentication required."

    origin = _get_header_ci(headers, "Origin")
    if origin is not None:
        if origin != f"http://127.0.0.1:{server_port}":
            return False, 403, "Invalid Origin header."

    sec_fetch_site = _get_header_ci(headers, "Sec-Fetch-Site")
    if sec_fetch_site is not None:
        if sec_fetch_site.strip().lower() not in {"same-origin", "none"}:
            return False, 403, "Cross-site request blocked."

    csrf_token = _get_header_ci(headers, "X-CSRF-Token")
    if not session.verify_csrf(csrf_token):
        return False, 403, "Invalid or missing CSRF token."

    raw_content_length = _get_header_ci(headers, "Content-Length")
    if raw_content_length is not None:
        try:
            content_length = int(raw_content_length.strip())
        except ValueError:
            return False, 400, "Malformed Content-Length header."
        if content_length < 0:
            return False, 400, "Negative Content-Length header."
        if content_length > MAX_UPLOAD_BYTES:
            return False, 413, "Payload exceeds maximum upload size."

    return True, 200, "OK"


class SafePathPolicy:
    """Enforces strict directory confinement, filename validation, symlink rejection, and atomic writes."""

    def __init__(self, repo_root: Path | str) -> None:
        raw_root = Path(repo_root)
        if raw_root.is_symlink():
            raise SecurityViolationError("Repository root must not be a symlink.")
        if not raw_root.exists() or not raw_root.is_dir():
            raise SecurityViolationError("Repository root does not exist.")
        self.repo_root: Path = raw_root.resolve()
        self.raw_dir: Path = self.repo_root / "data" / "raw"
        self.reference_dir: Path = self.repo_root / "data" / "reference"
        self.processed_dir: Path = self.repo_root / "data" / "processed"

    @staticmethod
    def _validate_clean_filename(name: str) -> str:
        if not isinstance(name, str) or not name or not name.strip():
            raise SecurityViolationError("Filename must be a non-empty string.")
        if name in {".", ".."} or name.startswith("."):
            raise SecurityViolationError(f"Dotfiles and relative segments are forbidden: {name!r}")
        if "/" in name or "\\" in name or "\x00" in name:
            raise SecurityViolationError(f"Path separators and NUL bytes are forbidden: {name!r}")
        return name

    def _assert_no_symlinks_and_confined(self, base_dir: Path, target_path: Path) -> Path:
        try:
            rel_parts = target_path.relative_to(self.repo_root).parts
        except ValueError as exc:
            raise SecurityViolationError("Target path is outside repository root.") from exc

        current = self.repo_root
        for part in rel_parts:
            current = current / part
            if current.is_symlink():
                raise SecurityViolationError(f"Symlink detected in path segment: {current}")

        resolved_base = base_dir.resolve()
        resolved_target = target_path.resolve()
        if resolved_target == resolved_base or not resolved_target.is_relative_to(resolved_base):
            raise SecurityViolationError(f"Path escapes confined directory: {target_path}")
        return resolved_target

    def resolve_raw_csv(self, filename: str) -> Path:
        clean = self._validate_clean_filename(filename)
        if not clean.lower().endswith(".csv"):
            raise SecurityViolationError("Raw uploads must have a .csv extension.")
        return self._assert_no_symlinks_and_confined(self.raw_dir, self.raw_dir / clean)

    def resolve_reference_csv(self, canonical_name: str) -> Path:
        if canonical_name not in ALLOWED_REFERENCE_CSVS:
            raise SecurityViolationError(f"Reference CSV not allowlisted: {canonical_name!r}")
        return self._assert_no_symlinks_and_confined(self.reference_dir, self.reference_dir / canonical_name)

    def resolve_reference_archive_csv(self, filename: str) -> Path:
        clean = self._validate_clean_filename(filename)
        if not clean.lower().endswith(".csv"):
            raise SecurityViolationError("Reference archive backups must have a .csv extension.")
        archive_dir = self.reference_dir / "archive"
        return self._assert_no_symlinks_and_confined(archive_dir, archive_dir / clean)

    def resolve_rule_file(self, rule_id: str) -> Path:
        if rule_id not in RULE_FILES:
            raise SecurityViolationError(f"Unknown rule_id: {rule_id!r}")
        filename = RULE_FILES[rule_id]
        return self._assert_no_symlinks_and_confined(self.reference_dir, self.reference_dir / filename)

    def resolve_processed_readonly(self, filename: str) -> Path:
        clean = self._validate_clean_filename(filename)
        lower = clean.lower()
        if not (lower.endswith(".csv") or lower.endswith(".jsonl")):
            raise SecurityViolationError("Processed files must have a .csv or .jsonl extension.")
        return self._assert_no_symlinks_and_confined(self.processed_dir, self.processed_dir / clean)

    def _assert_writable_target(self, target_path: Path) -> Path:
        target = Path(target_path)
        if target.is_relative_to(self.raw_dir):
            return self._assert_no_symlinks_and_confined(self.raw_dir, target)
        if target.is_relative_to(self.reference_dir):
            return self._assert_no_symlinks_and_confined(self.reference_dir, target)
        raise SecurityViolationError(f"Write forbidden outside data/raw or data/reference: {target_path}")

    def atomic_write_bytes(self, target_path: Path, data: bytes) -> None:
        resolved = self._assert_writable_target(target_path)
        resolved.parent.mkdir(parents=True, exist_ok=True)
        tmp_name: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=resolved.parent,
                prefix=".tmp_",
                delete=False,
            ) as tmp_file:
                tmp_name = tmp_file.name
                tmp_file.write(data)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.replace(tmp_name, resolved)
            tmp_name = None
        finally:
            if tmp_name is not None and os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    def atomic_write_new_bytes(self, target_path: Path, data: bytes) -> None:
        """Atomically write bytes to a new path without overwriting an existing file."""
        resolved = self._assert_writable_target(target_path)
        resolved.parent.mkdir(parents=True, exist_ok=True)
        tmp_name: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=resolved.parent,
                prefix=".tmp_",
                delete=False,
            ) as tmp_file:
                tmp_name = tmp_file.name
                tmp_file.write(data)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.link(tmp_name, resolved)
        finally:
            if tmp_name is not None and os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    def atomic_write_text(self, target_path: Path, text: str) -> None:
        self.atomic_write_bytes(target_path, text.encode("utf-8"))

    def atomic_write_latest_ledger(self, data: bytes) -> Path:
        """Atomically overwrite strictly data/processed/consolidated_ledger_latest.csv."""
        resolved = self._assert_no_symlinks_and_confined(
            self.processed_dir, self.processed_dir / "consolidated_ledger_latest.csv"
        )
        resolved.parent.mkdir(parents=True, exist_ok=True)
        tmp_name: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=resolved.parent,
                prefix=".tmp_",
                delete=False,
            ) as tmp_file:
                tmp_name = tmp_file.name
                tmp_file.write(data)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.replace(tmp_name, resolved)
            tmp_name = None
        finally:
            if tmp_name is not None and os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
        return resolved

    def archive_raw_csv(self, filename: str, batch_name: str) -> Path:
        """Safely move a raw CSV file into data/raw/archive/<batch_name>/<filename>."""
        clean_batch = self._validate_clean_filename(batch_name)
        if not all(ch.isalnum() or ch in ("_", "-") for ch in clean_batch):
            raise SecurityViolationError(f"Invalid archive batch name: {batch_name!r}")
        src_path = self.resolve_raw_csv(filename)
        if not src_path.is_file():
            raise FileNotFoundError(f"Raw CSV not found: {filename}")
        archive_dir = self.raw_dir / "archive"
        batch_dir = self._assert_no_symlinks_and_confined(archive_dir, archive_dir / clean_batch)
        dest_path = self._assert_no_symlinks_and_confined(batch_dir, batch_dir / src_path.name)
        batch_dir.mkdir(parents=True, exist_ok=True)
        os.replace(src_path, dest_path)
        return dest_path
