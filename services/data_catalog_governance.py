"""Cleanup-candidate heuristics for the Data Catalog governance view.

The catalog deliberately does not delete anything. This module produces an
evidence list for an administrator to review:

* empty collections (estimated count = 0);
* tiny collections (< 100 docs);
* probe/pilot/test/legacy-style names;
* catalog entries already marked ``cleanup_candidate`` / ``experiment``.

Unknown collections without any of those signals are left to the broader
"unknown collections" list; they are not auto-labelled as garbage.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional

from bson import ObjectId

SMALL_DOC_THRESHOLD = 100
# Segment-bounded: "backtest" and "latest" must not match "test".
CLEANUP_NAME_RE = re.compile(
    r"(^|_)(probe|pilot|tmp|temp|scratch|legacy|bak|old)(_|$)"
    r"|(_test|_old|_bak|_probe|_pilot|_legacy)$",
    re.IGNORECASE,
)
# Small but legitimate state/metadata collections; tiny alone is not enough.
KNOWN_TINY_OK = {"collect_state", "sw_industry_sync_meta", "cn_macro_quarterly"}


def _default_databases() -> Dict[str, Any]:
    from db import data_db, ml_db, realtime_db

    return {
        "quant_data": data_db,
        "quant_realtime": realtime_db,
        "quant_ml": ml_db,
    }


def _estimated_count(collection: Any) -> Optional[int]:
    # pymongo uses estimated_document_count(); mongosh-style test doubles may
    # expose estimatedDocumentCount. Support both rather than silently
    # reporting None for every collection.
    counter = getattr(collection, "estimated_document_count", None)
    if counter is None:
        counter = getattr(collection, "estimatedDocumentCount", None)
    if counter is None:
        return None
    try:
        return int(counter())
    except Exception:  # noqa: BLE001
        return None


def _size_bytes(collection: Any) -> Optional[int]:
    try:
        stats = collection.stats()  # mongomock / tests
    except Exception:  # noqa: BLE001
        try:
            stats = collection.database.command("collStats", collection.name)  # pymongo
        except Exception:  # noqa: BLE001
            return None
    try:
        return int(stats.get("size") or 0)
    except Exception:  # noqa: BLE001
        return None


def _last_write_time(collection: Any) -> Optional[str]:
    """Best-effort last write from the newest ObjectId _id."""
    try:
        doc = collection.find_one({}, {"_id": 1}, sort=[("_id", -1)])
    except Exception:  # noqa: BLE001
        return None
    if not doc:
        return None
    _id = doc.get("_id")
    if isinstance(_id, ObjectId):
        return _id.generation_time.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return None


def _catalog_index(entries: Iterable[Mapping[str, Any]]) -> Dict[str, Mapping[str, Any]]:
    return {str(entry["key"]): entry for entry in entries}


def build_cleanup_candidates(
    *,
    databases: Optional[Mapping[str, Any]] = None,
    catalog_entries: Optional[Iterable[Mapping[str, Any]]] = None,
    max_items: int = 100,
) -> Dict[str, Any]:
    """Return high-confidence cleanup candidates with evidence."""
    if catalog_entries is None:
        from stock_data_access.collections_catalog import load_collections_catalog

        catalog_entries = load_collections_catalog()
    entries = list(catalog_entries)
    index = _catalog_index(entries)
    dbs = dict(databases) if databases is not None else _default_databases()

    candidates: List[Dict[str, Any]] = []
    counts = {"empty": 0, "tiny": 0, "suspicious_name": 0, "catalog_status": 0}

    for database, handle in dbs.items():
        try:
            names = [
                name
                for name in handle.list_collection_names()
                if not name.startswith("system.")
            ]
        except Exception:  # noqa: BLE001
            continue

        for name in sorted(names):
            key = f"{database}.{name}"
            entry = index.get(key)
            reasons: List[str] = []
            estimated = _estimated_count(handle[name])

            if estimated == 0:
                reasons.append("empty")
                counts["empty"] += 1
            elif estimated is not None and estimated < SMALL_DOC_THRESHOLD:
                reasons.append("tiny")
                counts["tiny"] += 1

            if CLEANUP_NAME_RE.search(name):
                reasons.append("suspicious_name")
                counts["suspicious_name"] += 1

            catalog_status = entry.get("status") if entry else None
            if catalog_status in {"cleanup_candidate", "experiment"}:
                reasons.append(f"catalog_status:{catalog_status}")
                counts["catalog_status"] += 1

            # Unknown, normally-sized collections are already in the
            # unknown-collections list; they are not cleanup candidates yet.
            if not entry and not reasons:
                continue
            if reasons == ["tiny"] and name in KNOWN_TINY_OK:
                continue
            if catalog_status in {"active", "frozen"} and not reasons:
                continue

            if "empty" in reasons:
                confidence = "high"
            elif "suspicious_name" in reasons or catalog_status in {
                "cleanup_candidate",
                "experiment",
            }:
                confidence = "medium"
            else:
                confidence = "low"
            candidates.append(
                {
                    "key": key,
                    "database": database,
                    "collection": name,
                    "estimated_docs": estimated,
                    "size_bytes": _size_bytes(handle[name]),
                    "last_write_at": _last_write_time(handle[name]),
                    "catalog_status": catalog_status or ("unreviewed" if entry else "not_in_catalog"),
                    "in_catalog": entry is not None,
                    "reasons": sorted(set(reasons)),
                    "confidence": confidence,
                }
            )

    candidates.sort(
        key=lambda row: (
            0 if "empty" in row["reasons"] else 1,
            0 if "tiny" in row["reasons"] else 1,
            0 if "suspicious_name" in row["reasons"] else 1,
            row["key"],
        )
    )

    return {
        "success": True,
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "total": len(candidates),
        "counts": counts,
        "candidates": candidates[:max_items],
        "truncated": len(candidates) > max_items,
    }


__all__ = [
    "SMALL_DOC_THRESHOLD",
    "CLEANUP_NAME_RE",
    "build_cleanup_candidates",
]
