"""Nightly collection-stats snapshot for the Data Catalog (P1).

The catalog UI does not need real-time counts. This job refreshes a display-only
snapshot once per night (02:30 Asia/Shanghai), outside trading hours:

* ``collStats`` gives count/size/index metadata without scanning documents;
* the latest date uses the declared ``date_field`` only when it has a usable
  index (small collections may sort without one);
* a small recent sample gives top-level field types and declared-field presence;
* declared indexes / TTL indexes are compared with the catalog.

Every run appends one document per collection to
``finance.data_catalog_snapshots``. The collection has a 180-day TTL; the API
reads the newest document per key.
"""

from __future__ import annotations

import argparse
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional

from pymongo import ASCENDING, DESCENDING

from stock_data_access.collections_catalog import load_collections_catalog

log = logging.getLogger(__name__)

SNAPSHOT_COLLECTION = "data_catalog_snapshots"
SNAPSHOT_TTL_SECONDS = 180 * 86400
MAX_SAMPLE_DOCS = 30
SMALL_COLLECTION_LIMIT = 10_000
DATE_INDEX_MISSING = "missing_date_index"

try:
    from zoneinfo import ZoneInfo

    SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
except Exception:  # pragma: no cover - very old runtimes
    SHANGHAI_TZ = timezone(timedelta(hours=8))


def _default_databases() -> Dict[str, Any]:
    from db import data_db, ml_db, realtime_db

    return {
        "quant_data": data_db,
        "quant_realtime": realtime_db,
        "quant_ml": ml_db,
    }


def _default_snapshots_collection():
    from db import db as finance_db

    return finance_db[SNAPSHOT_COLLECTION]


def ensure_snapshot_indexes(snapshots: Any) -> None:
    """Create the lookup + TTL indexes (idempotent)."""
    create_index = getattr(snapshots, "create_index", None)
    if create_index is None:  # pragma: no cover - custom test double
        return
    try:
        create_index([("key", ASCENDING), ("captured_at", DESCENDING)])
        create_index(
            [("captured_at", ASCENDING)],
            expireAfterSeconds=SNAPSHOT_TTL_SECONDS,
            name="captured_at_ttl",
        )
    except Exception as exc:  # noqa: BLE001 - index setup must not block data
        log.warning("data_catalog_snapshots index setup failed: %s", exc)


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, datetime):
        return "date"
    if isinstance(value, list):
        return "array"
    if isinstance(value, Mapping):
        return "object"
    return type(value).__name__


def _sample_fields(docs: List[Mapping[str, Any]]) -> Dict[str, Any]:
    """Return top-level field presence + inferred type from sampled docs."""
    if not docs:
        return {"sampled_docs": 0, "field_presence": {}, "sample_fields": {}}
    presence: Dict[str, int] = {}
    types: Dict[str, str] = {}
    for doc in docs:
        for field, value in doc.items():
            if field == "_id":
                continue
            presence[field] = presence.get(field, 0) + 1
            inferred = _type_name(value)
            if inferred == "null":
                types.setdefault(field, "null")
                continue
            previous = types.get(field)
            if previous and previous not in {"null", inferred}:
                types[field] = "mixed"
            else:
                types[field] = inferred
    count = len(docs)
    return {
        "sampled_docs": count,
        "field_presence": {field: round(hits / count, 3) for field, hits in presence.items()},
        "sample_fields": types,
    }


def _sample_docs(
    handle: Any,
    collection: str,
    *,
    date_field: Optional[str],
    has_date_index: bool,
    avg_obj_size: Optional[float],
) -> tuple[List[Dict[str, Any]], str]:
    """Read a small recent sample; size is bounded by average document size."""
    if avg_obj_size is None:
        sample_size = MAX_SAMPLE_DOCS
    elif avg_obj_size <= 2048:
        sample_size = MAX_SAMPLE_DOCS
    elif avg_obj_size <= 10240:
        sample_size = 10
    else:
        sample_size = 3

    sort_field = date_field if date_field and has_date_index else "_id"
    strategy = "recent_by_date_index" if sort_field != "_id" else "recent_by_id"
    try:
        docs = list(
            handle[collection]
            .find({}, limit=sample_size)
            .sort([(sort_field, DESCENDING)])
        )
    except Exception as exc:  # noqa: BLE001 - sampling must not fail the run
        log.debug("sample failed for %s: %s", collection, exc)
        return [], "sample_failed"
    return docs, strategy


def _index_key_fields(spec: Mapping[str, Any]) -> List[str]:
    """Return index key fields for both pymongo list and SON/dict forms."""
    key = spec.get("key")
    if isinstance(key, Mapping):
        return [str(field) for field in key.keys()]
    if isinstance(key, (list, tuple)):
        fields: List[str] = []
        for item in key:
            if isinstance(item, (list, tuple)) and item:
                fields.append(str(item[0]))
            elif isinstance(item, str):
                fields.append(item)
        return fields
    return []


def _has_date_index(index_info: Mapping[str, Any], date_field: Optional[str]) -> bool:
    if not date_field:
        return False
    return any(
        _index_key_fields(spec)[:1] == [date_field]
        for spec in index_info.values()
    )


def _index_drift(
    entry: Mapping[str, Any],
    index_info: Mapping[str, Any],
) -> Dict[str, Any]:
    """Compare declared index key orders and TTL indexes with the catalog."""
    actual_keys = []
    ttl_indexes = []
    for name, spec in index_info.items():
        fields = _index_key_fields(spec)
        if fields:
            actual_keys.append(tuple(fields))
        expire = spec.get("expireAfterSeconds")
        if expire is not None:
            ttl_indexes.append({"name": name, "expire_after_seconds": expire})

    missing = []
    for declared in entry.get("indexes") or []:
        fields = declared.get("fields") if isinstance(declared, Mapping) else None
        if not fields:
            continue
        declared_tuple = tuple(str(field) for field in fields)
        if declared_tuple not in actual_keys:
            missing.append(list(declared_tuple))

    retention = entry.get("retention") or {}
    retention_kind = str(retention.get("kind") or "")
    conflict = False
    if ttl_indexes and retention_kind not in {"ttl", "rolling", "undecided"}:
        conflict = True
    if retention_kind == "ttl" and not ttl_indexes:
        conflict = True

    return {
        "actual_index_keys": [list(keys) for keys in actual_keys],
        "missing_declared_indexes": missing,
        "ttl_indexes": ttl_indexes,
        "retention_conflict": conflict,
    }


def _parse_date_value(value: Any) -> Optional[datetime]:
    """Parse a catalog date value to an aware UTC datetime (best effort)."""
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    text = str(value or "").strip()
    if not text:
        return None
    if text.isdigit():
        # Choose by length: strptime's %Y%m%d%H%M will happily eat a plain
        # YYYYMMDD string as 2026-01-02 01:01, so never try it for 8 digits.
        fmt = {
            8: "%Y%m%d",
            12: "%Y%m%d%H%M",
            14: "%Y%m%d%H%M%S",
        }.get(len(text))
        if fmt is None:
            return None
        try:
            parsed = datetime.strptime(text, fmt).replace(tzinfo=SHANGHAI_TZ)
            return parsed.astimezone(timezone.utc)
        except ValueError:
            return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _latest_value(
    handle: Any,
    collection: str,
    *,
    date_field: Optional[str],
    has_date_index: bool,
    doc_count: int,
) -> tuple[Any, bool, Optional[float]]:
    """Return (latest value, missing_index, age_hours)."""
    if not date_field:
        return None, False, None  # type: ignore[return-value]
    if not has_date_index and doc_count > SMALL_COLLECTION_LIMIT:
        return None, True, None  # type: ignore[return-value]
    try:
        doc = handle[collection].find_one({}, {date_field: 1}, sort=[(date_field, DESCENDING)])
    except Exception as exc:  # noqa: BLE001
        log.debug("latest date query failed for %s: %s", collection, exc)
        return None, not has_date_index, None  # type: ignore[return-value]
    if not doc:
        return None, not has_date_index, None  # type: ignore[return-value]
    value = doc.get(date_field)
    parsed = _parse_date_value(value)
    age_hours = None
    if parsed is not None:
        age_hours = round((datetime.now(timezone.utc) - parsed).total_seconds() / 3600, 1)
    return value, not has_date_index, age_hours


def _earliest_value(
    handle: Any,
    collection: str,
    *,
    date_field: Optional[str],
    has_date_index: bool,
    doc_count: int,
) -> tuple[Any, bool]:
    """Return (earliest value, missing_index).

    Uses the same index guard as the latest-date query: an unindexed global
    min-date sort would scan the whole collection, so only small collections
    are allowed to do it without an index.
    """
    if not date_field:
        return None, False  # type: ignore[return-value]
    if not has_date_index and doc_count > SMALL_COLLECTION_LIMIT:
        return None, True  # type: ignore[return-value]
    try:
        doc = handle[collection].find_one({}, {date_field: 1}, sort=[(date_field, ASCENDING)])
    except Exception as exc:  # noqa: BLE001
        log.debug("earliest date query failed for %s: %s", collection, exc)
        return None, not has_date_index  # type: ignore[return-value]
    if not doc:
        return None, not has_date_index  # type: ignore[return-value]
    return doc.get(date_field), not has_date_index


def _build_snapshot(
    entry: Mapping[str, Any],
    handle: Any,
    *,
    captured_at: datetime,
) -> Dict[str, Any]:
    """Build one snapshot doc for a catalog entry."""
    collection = str(entry["collection"])
    key = str(entry["key"])
    base: Dict[str, Any] = {
        "key": key,
        "database": entry["database"],
        "collection": collection,
        "captured_at": captured_at,
        "snapshot_version": 1,
        "catalog_status": entry.get("status"),
        "catalog_reviewed": entry.get("reviewed"),
    }
    try:
        stats = handle.command("collStats", collection)
    except Exception as exc:  # noqa: BLE001 - collection missing / command failed
        base.update(
            {
                "doc_count": None,
                "error": str(exc),
                "drift_status": "error",
                "missing_declared_fields": [],
                "drift_reasons": ["collStats_failed"],
            }
        )
        return base

    doc_count = int(stats.get("count") or 0)
    avg_obj_size = stats.get("avgObjSize")

    try:
        index_info = handle[collection].index_information()
    except Exception:  # noqa: BLE001
        index_info = {}

    date_field = entry.get("date_field")
    date_kind = entry.get("date_kind") or "none"
    has_date_index = _has_date_index(index_info, date_field)
    latest, missing_date_index, age_hours = _latest_value(
        handle,
        collection,
        date_field=date_field,
        has_date_index=has_date_index,
        doc_count=doc_count,
    )
    earliest, _ = _earliest_value(
        handle,
        collection,
        date_field=date_field,
        has_date_index=has_date_index,
        doc_count=doc_count,
    )

    docs, sample_strategy = _sample_docs(
        handle,
        collection,
        date_field=date_field,
        has_date_index=has_date_index,
        avg_obj_size=avg_obj_size,
    )
    sample = _sample_fields(docs)

    declared_names = {
        str(field.get("name"))
        for field in (entry.get("fields") or [])
        if isinstance(field, Mapping)
        and field.get("name")
        and not field.get("optional")
    }
    seen_names = set(sample["sample_fields"])
    missing_declared = sorted(declared_names - seen_names) if docs else []
    undeclared = sorted(seen_names - declared_names)

    index_drift = _index_drift(entry, index_info)

    drift_reasons: List[str] = []
    if missing_date_index and doc_count > SMALL_COLLECTION_LIMIT:
        # Small collections can sort without an index cheaply; only large
        # collections need the warning because a global max-date query is the
        # thing that would hurt.
        drift_reasons.append(DATE_INDEX_MISSING)
    if missing_declared:
        drift_reasons.append("declared_field_not_in_sample")
    if index_drift["missing_declared_indexes"]:
        drift_reasons.append("declared_index_missing")
    if index_drift["retention_conflict"]:
        drift_reasons.append("retention_ttl_conflict")
    if date_field and latest is None and date_kind != "none":
        drift_reasons.append("latest_date_unavailable")

    if drift_reasons:
        drift_status = "warn"
    else:
        drift_status = "ok"

    base.update(
        {
            "doc_count": doc_count,
            "avg_obj_size": avg_obj_size,
            "data_size_bytes": int(stats.get("size") or 0),
            "storage_size_bytes": int(stats.get("storageSize") or 0),
            "index_count": int(stats.get("nindexes") or 0),
            "index_size_bytes": int(stats.get("totalIndexSize") or 0),
            "earliest_date": _jsonable(earliest),
            "latest_date": _jsonable(latest),
            "latest_age_hours": age_hours,
            "date_field": date_field,
            "date_kind": date_kind,
            "missing_date_index": missing_date_index,
            "sample_strategy": sample_strategy,
            "sampled_docs": sample["sampled_docs"],
            "field_presence": sample["field_presence"],
            "sample_fields": sample["sample_fields"],
            "sample_field_count": len(sample["sample_fields"]),
            "undeclared_sample_fields": undeclared[:50],
            "missing_declared_fields": missing_declared,
            "index_drift": index_drift,
            "drift_status": drift_status,
            "drift_reasons": drift_reasons,
            "error": None,
        }
    )
    return base


def _jsonable(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def run_snapshot(
    *,
    dry_run: bool = False,
    keys: Optional[Iterable[str]] = None,
    databases: Optional[Mapping[str, Any]] = None,
    snapshots: Any = None,
) -> Dict[str, Any]:
    """Refresh the collection snapshot (or validate it with ``dry_run``)."""
    captured_at = datetime.now(timezone.utc)
    selected = set(str(key) for key in (keys or []) if str(key).strip())
    entries = [
        entry
        for entry in load_collections_catalog()
        if entry.get("database") in {"quant_data", "quant_realtime", "quant_ml"}
    ]
    if selected:
        entries = [entry for entry in entries if entry["key"] in selected]

    dbs = dict(databases) if databases is not None else _default_databases()
    snapshots_coll = snapshots if snapshots is not None else _default_snapshots_collection()
    if not dry_run:
        ensure_snapshot_indexes(snapshots_coll)

    ok = warn = error = 0
    items: List[Dict[str, Any]] = []
    for entry in entries:
        handle = dbs.get(entry["database"])
        if handle is None:
            doc = {
                "key": entry["key"],
                "captured_at": captured_at,
                "drift_status": "error",
                "error": f"database handle not available: {entry['database']}",
                "drift_reasons": ["database_unavailable"],
            }
            status = "error"
        else:
            try:
                doc = _build_snapshot(entry, handle, captured_at=captured_at)
                status = str(doc.get("drift_status") or "warn")
            except Exception as exc:  # noqa: BLE001 - one bad collection must not stop the batch
                log.error("snapshot failed for %s: %s", entry["key"], exc, exc_info=True)
                doc = {
                    "key": entry["key"],
                    "captured_at": captured_at,
                    "drift_status": "error",
                    "error": str(exc),
                    "drift_reasons": ["snapshot_failed"],
                }
                status = "error"

        if not dry_run:
            try:
                snapshots_coll.insert_one(doc)
            except Exception as exc:  # noqa: BLE001
                log.error("snapshot insert failed for %s: %s", doc.get("key"), exc)
                status = "error"

        if status == "ok":
            ok += 1
        elif status == "warn":
            warn += 1
        else:
            error += 1

        items.append(
            {
                "key": doc.get("key"),
                "status": status,
                "doc_count": doc.get("doc_count"),
                "data_size_bytes": doc.get("data_size_bytes"),
                "earliest_date": doc.get("earliest_date"),
                "latest_date": doc.get("latest_date"),
                "drift_reasons": doc.get("drift_reasons") or [],
                "error": doc.get("error"),
            }
        )

    result = {
        "success": error == 0,
        "dry_run": bool(dry_run),
        "captured_at": captured_at.isoformat().replace("+00:00", "Z"),
        "total": len(entries),
        "ok": ok,
        "warn": warn,
        "error": error,
        "items": items,
    }
    log.info(
        "data catalog snapshot: total=%s ok=%s warn=%s error=%s dry_run=%s",
        result["total"],
        ok,
        warn,
        error,
        dry_run,
    )
    return result


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Refresh the Data Catalog snapshot")
    parser.add_argument("--dry-run", action="store_true", help="build docs without writing")
    parser.add_argument("--key", action="append", default=[], help="full key (db.collection), repeatable")
    parser.add_argument("--json", action="store_true", help="print the full result JSON")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    result = run_snapshot(dry_run=args.dry_run, keys=args.key)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        print(
            f"captured_at={result['captured_at']} total={result['total']} "
            f"ok={result['ok']} warn={result['warn']} error={result['error']} "
            f"dry_run={result['dry_run']}"
        )
    return 0 if result["success"] else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
