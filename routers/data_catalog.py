"""Read-only Data Catalog API (module: ``data-catalog``).

P0 surface: the curated collection catalog, database summaries, pipeline/metric
links, and an admin-only governance view (unknown/missing collections +
experiment registry + unscoped databases).

Runtime counts/sizes are intentionally not computed here. P1 adds a nightly
``collStats`` snapshot in ``finance.data_catalog_snapshots``; the detail
endpoint already reads it when present and returns ``runtime=None`` otherwise.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query

from auth import get_current_active_user, get_current_admin_user
from db import client, data_db, ml_db, realtime_db, db as finance_db
from services.data_catalog_governance import build_cleanup_candidates
from services.module_registry import require_module
from stock_data_access.collections_catalog import (
    COLLECTIONS_CATALOG_ENV_VAR,
    collections_catalog_index,
    load_collections_catalog,
    load_collections_registry,
    resolve_collection,
    validate_collections_catalog,
)
from stock_data_access.experiment import get_experiment_registry_collection
from stock_data_access.metrics_catalog import find_metric
from stock_data_access.pipeline_catalog import load_pipeline_catalog

router = APIRouter(prefix="/data-catalog", tags=["数据目录"])

MODULE_KEY = "data-catalog"
CATALOG_DATABASES = {
    "quant_data": data_db,
    "quant_realtime": realtime_db,
    "quant_ml": ml_db,
}
SNAPSHOT_COLLECTION = "data_catalog_snapshots"
EXPERIMENT_EXPIRING_DAYS = 7
CLEANUP_CACHE_SECONDS = 300
_cleanup_cache: Dict[str, Any] = {"expires_at": 0.0, "payload": None}


def _require_catalog_access(
    current_user: dict = Depends(get_current_active_user),
) -> dict:
    require_module(current_user, MODULE_KEY)
    return current_user


def _utc(value: Any) -> Optional[datetime]:
    if not isinstance(value, datetime):
        return None
    return (
        value.replace(tzinfo=timezone.utc)
        if value.tzinfo is None
        else value.astimezone(timezone.utc)
    )


def _iso(value: Any) -> Optional[str]:
    moment = _utc(value)
    if moment is None:
        return None
    return moment.isoformat().replace("+00:00", "Z")


def _entry_summary(entry: Dict[str, Any]) -> Dict[str, Any]:
    fields = entry.get("fields") or []
    return {
        "key": entry.get("key"),
        "database": entry.get("database"),
        "collection": entry.get("collection"),
        "title": entry.get("title"),
        "description": entry.get("description"),
        "used_for": entry.get("used_for"),
        "domain": entry.get("domain"),
        "layer": entry.get("layer"),
        "status": entry.get("status"),
        "owner": entry.get("owner"),
        "grain": entry.get("grain"),
        "date_field": entry.get("date_field"),
        "date_kind": entry.get("date_kind"),
        "retention": entry.get("retention"),
        "sensitivity": entry.get("sensitivity"),
        "producer": entry.get("producer"),
        "consumers": entry.get("consumers"),
        "links": entry.get("links"),
        "field_count": len(fields) if isinstance(fields, list) else 0,
        "reviewed": entry.get("reviewed"),
    }


def _matches(entry: Dict[str, Any], needle: str) -> bool:
    if not needle:
        return True
    fields = entry.get("fields") or []
    field_names = " ".join(
        str(field.get("name") or "") for field in fields if isinstance(field, dict)
    )
    haystack = " ".join(
        str(part or "")
        for part in (
            entry.get("key"),
            entry.get("title"),
            entry.get("description"),
            entry.get("used_for"),
            entry.get("domain"),
            entry.get("layer"),
            entry.get("status"),
            (entry.get("owner") or {}).get("repo") if isinstance(entry.get("owner"), dict) else "",
            field_names,
        )
    ).lower()
    return needle.lower() in haystack


def _filtered_entries(
    *,
    database: Optional[str] = None,
    domain: Optional[str] = None,
    layer: Optional[str] = None,
    status: Optional[str] = None,
    owner: Optional[str] = None,
    q: Optional[str] = None,
) -> List[Dict[str, Any]]:
    entries = load_collections_catalog()
    if database:
        if database not in CATALOG_DATABASES:
            raise HTTPException(status_code=400, detail=f"unknown database: {database}")
        entries = [entry for entry in entries if entry.get("database") == database]
    if domain:
        entries = [entry for entry in entries if entry.get("domain") == domain]
    if layer:
        entries = [entry for entry in entries if entry.get("layer") == layer]
    if status:
        wanted = {part.strip() for part in str(status).split(",") if part.strip()}
        entries = [entry for entry in entries if entry.get("status") in wanted]
    if owner:
        entries = [
            entry
            for entry in entries
            if str((entry.get("owner") or {}).get("repo") or "") == owner
        ]
    if q:
        entries = [entry for entry in entries if _matches(entry, str(q))]
    return entries


def _pipeline_summary(ids: List[str]) -> List[Dict[str, Any]]:
    if not ids:
        return []
    pipelines = {row["id"]: row for row in load_pipeline_catalog()}
    out = []
    for pipeline_id in ids:
        row = pipelines.get(pipeline_id)
        if row is None:
            out.append({"id": pipeline_id, "missing": True})
            continue
        out.append(
            {
                "id": pipeline_id,
                "label": row.get("label"),
                "group": row.get("group"),
                "schedule_hint": row.get("schedule_hint"),
                "freshness": row.get("freshness"),
                "contract": row.get("contract"),
            }
        )
    return out


def _metric_summary(names: List[str]) -> List[Dict[str, Any]]:
    out = []
    for name in names:
        row = find_metric(name)
        if row is None:
            out.append({"name": name, "missing": True})
            continue
        out.append(
            {
                "name": row.get("name"),
                "display_name": row.get("display_name"),
                "category": row.get("category"),
                "status": row.get("status"),
                "unit": row.get("unit"),
                "definition": row.get("definition"),
            }
        )
    return out


def _latest_snapshot(key: str) -> Optional[Dict[str, Any]]:
    """Return the newest P1 snapshot for a collection, or None."""
    try:
        doc = finance_db[SNAPSHOT_COLLECTION].find_one(
            {"key": key}, {"_id": 0}, sort=[("captured_at", -1)]
        )
    except Exception:  # noqa: BLE001 - optional collection must not break P0
        return None
    if not doc:
        return None
    doc["captured_at"] = _iso(doc.get("captured_at"))
    return doc


def _latest_snapshots(keys: List[str]) -> Dict[str, Dict[str, Any]]:
    """Return the newest snapshot per key in one aggregation."""
    if not keys:
        return {}
    try:
        rows = list(
            finance_db[SNAPSHOT_COLLECTION].aggregate(
                [
                    {"$match": {"key": {"$in": list(keys)}}},
                    {"$sort": {"captured_at": -1}},
                    {"$group": {"_id": "$key", "doc": {"$first": "$$ROOT"}}},
                ]
            )
        )
    except Exception:  # noqa: BLE001 - optional collection must not break P0
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        doc = dict(row.get("doc") or {})
        doc["captured_at"] = _iso(doc.get("captured_at"))
        out[str(row.get("_id"))] = doc
    return out


def _snapshot_summary(doc: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not doc:
        return None
    return {
        field: doc.get(field)
        for field in (
            "captured_at",
            "doc_count",
            "data_size_bytes",
            "storage_size_bytes",
            "index_count",
            "earliest_date",
            "latest_date",
            "latest_age_hours",
            "drift_status",
            "drift_reasons",
        )
    }


def _experiment_rows() -> List[Dict[str, Any]]:
    now = datetime.now(timezone.utc)
    out: List[Dict[str, Any]] = []
    try:
        docs = list(get_experiment_registry_collection().find({}).sort("expires_at", 1))
    except Exception:  # noqa: BLE001 - empty/not-created registry is fine
        return out

    for doc in docs:
        expires = _utc(doc.get("expires_at"))
        days_left = None
        expired = False
        if expires is not None:
            days_left = round((expires - now).total_seconds() / 86400, 1)
            expired = expires < now
        out.append(
            {
                "collection": doc.get("collection") or doc.get("_id"),
                "owner": doc.get("owner"),
                "purpose": doc.get("purpose"),
                "status": doc.get("status"),
                "expires_at": _iso(doc.get("expires_at")),
                "days_left": days_left,
                "expired": expired,
                "expiring_soon": bool(
                    days_left is not None
                    and 0 <= days_left <= EXPERIMENT_EXPIRING_DAYS
                ),
                "source_collections": doc.get("source_collections") or [],
                "created_at": _iso(doc.get("created_at")),
                "updated_at": _iso(doc.get("updated_at")),
            }
        )
    return out


def _cleanup_payload() -> Dict[str, Any]:
    now = time.time()
    if (
        _cleanup_cache.get("payload") is not None
        and float(_cleanup_cache.get("expires_at") or 0) > now
    ):
        return _cleanup_cache["payload"]
    payload = build_cleanup_candidates(databases=CATALOG_DATABASES)
    _cleanup_cache.update(
        {"payload": payload, "expires_at": now + CLEANUP_CACHE_SECONDS}
    )
    return payload


def _database_summaries() -> List[Dict[str, Any]]:
    registry = load_collections_registry()
    entries = load_collections_catalog()
    out = []
    for database in registry.get("databases") or []:
        key = database.get("key")
        rows = [entry for entry in entries if entry.get("database") == key]
        status_counts: Dict[str, int] = {}
        for entry in rows:
            status = str(entry.get("status") or "unknown")
            status_counts[status] = status_counts.get(status, 0) + 1
        out.append(
            {
                **database,
                "collection_count": len(rows),
                "status_counts": status_counts,
            }
        )
    return out


@router.get("")
def list_data_catalog(
    database: Optional[str] = Query(None, description="quant_data/quant_realtime/quant_ml"),
    domain: Optional[str] = Query(None),
    layer: Optional[str] = Query(None),
    status: Optional[str] = Query(None, description="支持逗号分隔"),
    owner: Optional[str] = Query(None, description="owner.repo"),
    q: Optional[str] = Query(None, max_length=120),
    limit: int = Query(200, ge=1, le=500),
    offset: int = Query(0, ge=0),
    _: dict = Depends(_require_catalog_access),
) -> Dict[str, Any]:
    """List curated collections. Runtime counts are P1; this is the catalog view."""
    entries = _filtered_entries(
        database=database,
        domain=domain,
        layer=layer,
        status=status,
        owner=owner,
        q=q,
    )
    registry = load_collections_registry()
    page_entries = entries[offset : offset + limit]
    snapshots = _latest_snapshots([entry["key"] for entry in page_entries])
    items = []
    for entry in page_entries:
        summary = _entry_summary(entry)
        summary["runtime"] = _snapshot_summary(snapshots.get(entry["key"]))
        items.append(summary)

    runtime_times = [
        row["captured_at"] for row in snapshots.values() if row.get("captured_at")
    ]
    return {
        "success": True,
        "meta": {
            "schema_version": registry.get("schema_version"),
            "updated": registry.get("updated"),
            "catalog_size": len(load_collections_catalog()),
            "runtime_available": bool(snapshots),
            "runtime_captured_at": max(runtime_times) if runtime_times else None,
            "runtime_note": "文档数/大小/最新日期来自夜间快照，不承诺实时。"
            if snapshots
            else "P1 夜间快照尚未生成；当前不展示文档数/大小。",
        },
        "total": len(entries),
        "offset": offset,
        "limit": limit,
        "items": items,
    }


@router.get("/databases")
def list_databases(
    _: dict = Depends(_require_catalog_access),
) -> Dict[str, Any]:
    registry = load_collections_registry()
    return {
        "success": True,
        "databases": _database_summaries(),
        "experiment_database": registry.get("experiment_database"),
    }


@router.get("/validate")
def validate_catalog(
    _: dict = Depends(get_current_admin_user),
) -> Dict[str, Any]:
    errors = validate_collections_catalog()
    return {
        "success": not errors,
        "catalog_env_var": COLLECTIONS_CATALOG_ENV_VAR,
        "errors": errors,
    }


@router.get("/governance")
def catalog_governance(
    _: dict = Depends(get_current_admin_user),
) -> Dict[str, Any]:
    """Admin-only: unknown/missing collections, experiments, unscoped databases."""
    entries = load_collections_catalog()
    catalog_index = collections_catalog_index()
    known_keys = set(catalog_index)

    actual: Dict[str, set[str]] = {}
    missing: List[str] = []
    unknown: List[Dict[str, Any]] = []
    for database, handle in CATALOG_DATABASES.items():
        try:
            names = {
                name
                for name in handle.list_collection_names()
                if not name.startswith("system.")
            }
        except Exception:  # noqa: BLE001 - governance must survive partial DB access
            names = set()
        actual[database] = names
        for name in sorted(names - {entry["collection"] for entry in entries if entry["database"] == database}):
            unknown.append({"key": f"{database}.{name}", "database": database, "collection": name})
        for key in sorted(
            entry["key"]
            for entry in entries
            if entry["database"] == database and entry["collection"] not in names
        ):
            missing.append(key)

    status_counts: Dict[str, int] = {}
    review_counts: Dict[str, int] = {}
    for entry in entries:
        status_counts[str(entry.get("status") or "unknown")] = (
            status_counts.get(str(entry.get("status") or "unknown"), 0) + 1
        )
        reviewer = str((entry.get("reviewed") or {}).get("by") or "unknown")
        review_counts[reviewer] = review_counts.get(reviewer, 0) + 1

    known_databases = set(CATALOG_DATABASES) | {"finance", "quant_trading", "quant_analyzer"}
    database_scope = {
        "quant_data": "catalogued",
        "quant_realtime": "catalogued",
        "quant_ml": "catalogued",
        "finance": "excluded_application_data",
        "quant_trading": "out_of_scope",
        "quant_analyzer": "out_of_scope",
    }
    try:
        all_databases = [
            name
            for name in client.list_database_names()
            if name not in {"admin", "config", "local"}
        ]
    except Exception as exc:  # noqa: BLE001
        all_databases = []
        database_error = str(exc)
    else:
        database_error = None

    return {
        "success": True,
        "catalog_size": len(entries),
        "known_keys": len(known_keys),
        "actual_collections": {database: len(names) for database, names in actual.items()},
        "unknown_collections": unknown,
        "missing_collections": missing,
        "status_counts": status_counts,
        "review_counts": review_counts,
        "cleanup_candidates": _cleanup_payload(),
        "experiments": _experiment_rows(),
        "databases": [
            {
                "name": name,
                "scope": database_scope.get(name, "unscoped"),
                "known": name in known_databases,
            }
            for name in sorted(all_databases)
        ],
        "database_error": database_error,
        "catalog_errors": validate_collections_catalog(),
    }


@router.post("/refresh")
def refresh_snapshot(
    background_tasks: BackgroundTasks,
    dry_run: bool = Query(False, description="只计算不写库"),
    _: dict = Depends(get_current_admin_user),
) -> Dict[str, Any]:
    """Trigger the P1 snapshot job now (admin)."""
    from services.data_catalog_snapshot import run_snapshot

    if dry_run:
        return {"success": True, "dry_run": True, "result": run_snapshot(dry_run=True)}
    background_tasks.add_task(run_snapshot)
    return {
        "success": True,
        "scheduled": True,
        "message": "快照任务已提交后台执行；结果写入 finance.data_catalog_snapshots",
    }


@router.get("/experiments")
def list_experiments(
    _: dict = Depends(get_current_admin_user),
) -> Dict[str, Any]:
    rows = _experiment_rows()
    return {
        "success": True,
        "total": len(rows),
        "expired": sum(1 for row in rows if row["expired"]),
        "expiring_soon": sum(1 for row in rows if row["expiring_soon"]),
        "items": rows,
    }


@router.get("/{database}/{collection}")
def get_collection_detail(
    database: str,
    collection: str,
    _: dict = Depends(_require_catalog_access),
) -> Dict[str, Any]:
    if database not in CATALOG_DATABASES:
        raise HTTPException(status_code=404, detail=f"database not catalogued: {database}")
    try:
        entry = resolve_collection(f"{database}.{collection}")
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    producer = entry.get("producer") or {}
    links = entry.get("links") or {}
    pipeline_ids = sorted(
        set(list(producer.get("pipelines") or []) + list(links.get("pipelines") or []))
    )
    metric_names = sorted(set(links.get("metrics") or []))
    runtime = _latest_snapshot(entry["key"])

    return {
        "success": True,
        "entry": entry,
        "pipelines": _pipeline_summary(pipeline_ids),
        "metrics": _metric_summary(metric_names),
        "runtime": runtime,
        "runtime_note": None
        if runtime
        else "P1 夜间快照尚未生成；当前不展示文档数/大小。",
    }
