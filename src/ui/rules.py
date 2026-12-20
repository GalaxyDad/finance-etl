"""In-app rule & categorization hint file management with merchant cache invalidation sync."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from src.etl import (
    check_and_update_keywords_hash,
    load_allowed_categories,
    load_merchant_cache,
    split_merchant_cache_key,
    sync_cache_from_register,
    validate_deterministic_rules,
)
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


def _read_raw_cache_dict(policy: SafePathPolicy) -> dict:
    cache_path = policy.reference_dir / "merchant_cache.json"
    if not cache_path.is_file():
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed to read merchant_cache.json: %s", exc)
        return {}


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

    if rule_id == "category_hints":
        active_lines = parse_active_rules(content)
        allowed_cats = load_allowed_categories(str(policy.reference_dir))
        det_errors = validate_deterministic_rules(active_lines, allowed_categories=allowed_cats or None)
        if det_errors:
            raise ValueError("; ".join(det_errors))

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
    preserved_locked_count = 0
    if active_changed or hash_changed:
        cache_path = policy.reference_dir / "merchant_cache.json"
        if cache_path.exists():
            raw_cache = _read_raw_cache_dict(policy)
            preserved = {
                k: v for k, v in raw_cache.items()
                if isinstance(v, dict) and v.get("locked") is True
            }
            preserved_locked_count = len(preserved)
            if preserved:
                policy.atomic_write_text(cache_path, json.dumps(preserved, indent=4))
            else:
                try:
                    cache_path.unlink()
                except OSError as exc:
                    logger.warning("Failed to remove merchant_cache.json after rule edit: %s", exc)
        cache_invalidated = True
        if preserved_locked_count > 0:
            logger.info(
                "Active rules changed in %s; evicted unlocked cache entries and preserved %d locked entry(ies).",
                RULE_FILES[rule_id],
                preserved_locked_count,
            )
        else:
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
        "preserved_locked_count": preserved_locked_count,
        "cached_merchants_count": _cached_merchants_count(policy),
        "modified_at": _iso_mtime(st.st_mtime),
    }


def list_cache_entries(policy: SafePathPolicy, query: str = "", only_locked: bool = False) -> dict:
    """Return searchable merchant_cache.json entries sorted alphabetically with summary counts."""
    raw_cache = _read_raw_cache_dict(policy)
    allowed_categories = sorted(load_allowed_categories(str(policy.reference_dir)))
    q_lower = (query or "").strip().lower()

    entries: list[dict] = []
    total_count = 0
    locked_count = 0
    for key, val in raw_cache.items():
        if not isinstance(val, dict):
            continue
        total_count += 1
        is_locked = bool(val.get("locked") is True)
        if is_locked:
            locked_count += 1
        merchant, direction = split_merchant_cache_key(key)
        category = (val.get("category") or "").strip()
        if only_locked and not is_locked:
            continue
        if q_lower:
            haystack = f"{key} {merchant} {category} {val.get('filter_reason', '')}".lower()
            if q_lower not in haystack:
                continue
        entries.append({
            "key": key,
            "merchant": merchant,
            "direction": direction or "any",
            "category": category,
            "suggested_filter": "Yes" if val.get("suggested_filter") == "Yes" else "No",
            "filter_reason": val.get("filter_reason") or "",
            "categorization_explanation": val.get("categorization_explanation") or "",
            "locked": is_locked,
            "source": val.get("source") or "llm",
            "updated_at": val.get("updated_at") or "",
        })

    entries.sort(key=lambda item: (item["merchant"].lower(), item["direction"]))
    return {
        "entries": entries,
        "total_count": total_count,
        "locked_count": locked_count,
        "allowed_categories": allowed_categories,
    }


def update_cache_entry(
    policy: SafePathPolicy,
    key: str,
    category: str,
    suggested_filter: str = "No",
    filter_reason: str = "",
    locked: bool = True,
) -> dict:
    """Update (or create) a single merchant_cache.json entry with taxonomy validation."""
    if not isinstance(key, str) or not key.strip():
        raise ValueError("Cache key must be a non-empty string.")
    if not isinstance(category, str) or not category.strip():
        raise ValueError("Category must be a non-empty string.")
    if suggested_filter not in {"Yes", "No"}:
        raise ValueError("suggested_filter must be 'Yes' or 'No'.")

    clean_key = key.strip()
    clean_cat = category.strip()
    allowed_categories = load_allowed_categories(str(policy.reference_dir))
    if allowed_categories and clean_cat not in set(allowed_categories):
        raise ValueError(f"Category '{clean_cat}' is not in Categories.csv.")

    raw_cache = _read_raw_cache_dict(policy)
    existing = raw_cache.get(clean_key) if isinstance(raw_cache.get(clean_key), dict) else {}
    now_iso = datetime.now(timezone.utc).isoformat()
    raw_cache[clean_key] = {
        "category": clean_cat,
        "categorization_explanation": existing.get("categorization_explanation") or "Manual cache override",
        "flag": "",
        "suggested_filter": suggested_filter,
        "filter_reason": (filter_reason or "").strip() if suggested_filter == "Yes" else "",
        "locked": bool(locked),
        "source": "manual",
        "updated_at": now_iso,
    }
    cache_path = policy.reference_dir / "merchant_cache.json"
    policy.atomic_write_text(cache_path, json.dumps(raw_cache, indent=4))
    logger.info("Updated merchant cache entry '%s' -> '%s' (locked=%s).", clean_key, clean_cat, bool(locked))
    return {"ok": True, "key": clean_key, "entry": raw_cache[clean_key], "total_count": len(raw_cache)}


def delete_cache_entry(policy: SafePathPolicy, key: str) -> dict:
    """Evict a single key from merchant_cache.json."""
    if not isinstance(key, str) or not key.strip():
        raise ValueError("Cache key must be a non-empty string.")
    clean_key = key.strip()
    cache_path = policy.reference_dir / "merchant_cache.json"
    raw_cache = _read_raw_cache_dict(policy)
    if clean_key not in raw_cache:
        raise KeyError(f"Cache key not found: {clean_key}")
    del raw_cache[clean_key]
    if raw_cache:
        policy.atomic_write_text(cache_path, json.dumps(raw_cache, indent=4))
    elif cache_path.exists():
        cache_path.unlink()
    logger.info("Evicted merchant cache entry '%s'.", clean_key)
    return {"ok": True, "evicted_key": clean_key, "total_count": len(raw_cache)}


def sync_cache_entries_from_register(policy: SafePathPolicy) -> dict:
    """Sync merchant_cache.json entries from Mike Transaction Register.csv."""
    result = sync_cache_from_register(str(policy.reference_dir), apply=True)
    return {"ok": True, **result, "cached_merchants_count": _cached_merchants_count(policy)}
