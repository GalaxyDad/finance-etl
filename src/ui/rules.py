"""In-app rule & categorization hint file management with merchant cache invalidation sync."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from src.etl import check_and_update_keywords_hash, load_merchant_cache
from src.ui.security import RULE_FILES, SafePathPolicy

logger = logging.getLogger(__name__)

MAX_RULE_FILE_BYTES = 256 * 1024  # 256 KB

RULE_ORDER: tuple[str, ...] = (
    "category_hints",
    "personal_keywords",
    "personal_exclusions",
)

RULE_METADATA: dict[str, dict] = {
    "category_hints": {
        "title": "Category Hints",
        "description": "Semantic instructions prioritized by Gemini when selecting an allowed category.",
        "default_headers": [
            "# Add semantic category hints here, one per line.",
            "# The Gemini LLM will prioritize these concepts when choosing a category.",
            "# Example:",
            "# Any time there is a McDonald's related transaction then we should use the category that best approximates fast-food",
        ],
    },
    "personal_keywords": {
        "title": "Personal Soft-Filter Keywords",
        "description": "Keywords or semantic concepts that Gemini should soft-filter as personal items.",
        "default_headers": [
            "# Add personal keywords or concepts here, one per line.",
            "# The Gemini LLM will soft-filter any transactions semantically matching these concepts (e.g. 'Art supplies').",
            "# Example:",
            "# Art supplies",
        ],
    },
    "personal_exclusions": {
        "title": "Personal Soft-Filter Exclusions",
        "description": "Concepts that should NEVER be soft-filtered as personal items.",
        "default_headers": [
            "# Add semantic concepts or keywords here, one per line, that should NEVER be soft-filtered.",
            "# The Gemini LLM will NOT soft-filter transactions semantically matching these concepts, even if they match 'personal_soft_filter_keywords.txt'.",
            "# Example:",
            "# Groceries",
        ],
    },
}


def _iso_mtime(mtime: float) -> str:
    return datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()


def parse_active_rules(text: str) -> list[str]:
    """Parse active non-empty, non-comment lines identically to _load_text_config in src/main.py."""
    items: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            items.append(stripped)
    return items


def _ensure_rule_file(policy: SafePathPolicy, rule_id: str):
    if rule_id not in RULE_FILES or rule_id not in RULE_METADATA:
        raise KeyError(f"Unknown rule_id: {rule_id!r}")
    path = policy.resolve_rule_file(rule_id)
    if not path.is_file():
        template = "\n".join(RULE_METADATA[rule_id]["default_headers"]) + "\n"
        policy.atomic_write_text(path, template)
        logger.info("Auto-created missing rule template: %s", path.name)
    return path


def _cached_merchants_count(policy: SafePathPolicy) -> int:
    cache_path = policy.reference_dir / "merchant_cache.json"
    if not cache_path.is_file():
        return 0
    return len(load_merchant_cache(str(policy.reference_dir)))


def get_rule(policy: SafePathPolicy, rule_id: str) -> dict:
    """Read a single allowlisted rule file, auto-creating its template if absent."""
    path = _ensure_rule_file(policy, rule_id)
    content = path.read_text(encoding="utf-8")
    st = path.stat()
    meta = RULE_METADATA[rule_id]
    return {
        "rule_id": rule_id,
        "filename": RULE_FILES[rule_id],
        "title": meta["title"],
        "description": meta["description"],
        "content": content,
        "active_count": len(parse_active_rules(content)),
        "modified_at": _iso_mtime(st.st_mtime),
        "cached_merchants_count": _cached_merchants_count(policy),
    }


def list_rules(policy: SafePathPolicy) -> dict:
    """List metadata and contents for all 3 rule files plus current cached merchant count."""
    rules = [get_rule(policy, rid) for rid in RULE_ORDER]
    return {
        "rules": rules,
        "cached_merchants_count": _cached_merchants_count(policy),
    }


def _snapshot_all_active_rules(policy: SafePathPolicy) -> dict[str, list[str]]:
    snapshot: dict[str, list[str]] = {}
    for rid in RULE_ORDER:
        path = _ensure_rule_file(policy, rid)
        snapshot[rid] = sorted(parse_active_rules(path.read_text(encoding="utf-8")))
    return snapshot


def save_rule(policy: SafePathPolicy, rule_id: str, content: str) -> dict:
    """Atomically save a rule file and invalidate merchant_cache.json iff active rules changed."""
    if rule_id not in RULE_FILES or rule_id not in RULE_METADATA:
        raise KeyError(f"Unknown rule_id: {rule_id!r}")
    if not isinstance(content, str):
        raise ValueError("Rule content must be a string.")
    if "\x00" in content:
        raise ValueError("Rule content must not contain NUL bytes.")
    if len(content.encode("utf-8")) > MAX_RULE_FILE_BYTES:
        raise ValueError(f"Rule content exceeds maximum allowed size ({MAX_RULE_FILE_BYTES} bytes).")

    target_path = policy.resolve_rule_file(rule_id)
    before_snapshot = _snapshot_all_active_rules(policy)

    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    if normalized and not normalized.endswith("\n"):
        normalized += "\n"

    policy.atomic_write_text(target_path, normalized)
    after_snapshot = _snapshot_all_active_rules(policy)
    active_changed = before_snapshot != after_snapshot

    hash_changed = check_and_update_keywords_hash(
        str(policy.reference_dir),
        personal_keywords=after_snapshot["personal_keywords"],
        exclusion_keywords=after_snapshot["personal_exclusions"],
        category_hints=after_snapshot["category_hints"],
    )

    cache_invalidated = False
    if active_changed or hash_changed:
        cache_path = policy.reference_dir / "merchant_cache.json"
        if cache_path.exists():
            try:
                cache_path.unlink()
            except OSError as exc:
                logger.warning("Failed to remove merchant_cache.json after rule edit: %s", exc)
        cache_invalidated = True
        logger.info("Active rules changed in %s; invalidated merchant_cache.json.", RULE_FILES[rule_id])
    else:
        logger.info("Saved %s with no active rule changes; preserved merchant_cache.json.", RULE_FILES[rule_id])

    st = target_path.stat()
    return {
        "ok": True,
        "rule_id": rule_id,
        "filename": RULE_FILES[rule_id],
        "active_count": len(parse_active_rules(normalized)),
        "cache_invalidated": cache_invalidated,
        "cached_merchants_count": _cached_merchants_count(policy),
        "modified_at": _iso_mtime(st.st_mtime),
    }
