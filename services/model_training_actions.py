"""DSH-facing model training creation tools (two-stage prepare/submit).

Mirrors the portfolio research write surface:

1. ``prepare_model_training_job`` validates the plan, checks quota, date-span
   feasibility and model-id conflicts, then stores the normalized spec under a
   short-lived user-scoped ``prepare_id``. No job is created.
2. ``submit_model_training_job`` requires explicit confirmation, consumes the
   stored spec, inserts the ``model_training_jobs`` document, and consumes the
   ``model-training`` module quota.

Synthetic panels are rejected here: the synthetic builder only generates 30
dates, which cannot produce the >=3 walk-forward folds required by the
promotion gate. Diagnostic/creation flows should use ``production_scores`` or
a registered dataset snapshot.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from fastapi import HTTPException
from pydantic import BaseModel, Field, field_validator

from db import get_ml_db_collections
from services.model_training_schemas import (
    CreateModelTrainingJobRequest,
    build_create_job_doc,
)
from services.model_training_tools import (
    FEATURE_SETS,
    MIN_PURGE_DAYS,
    MODULE_KEY,
    _quota_state,
    count_active_jobs,
    normalize_feature_names,
    normalize_model_params,
    production_data_availability,
)
from services.module_registry import consume_module_quota, require_module_quota
from services.research_preparations import (
    compute_spec_hash,
    consume_preparation,
    create_preparation,
    get_preparation,
)

KIND = "model_training_job"
MAX_RUNNING_JOBS = 2
MIN_FOLDS_REQUIRED = 3

_KNOWN_FEATURES = {name for names in FEATURE_SETS.values() for name in names}


class ModelTrainingPlan(BaseModel):
    """Narrow DSH plan for one training job.

    ``data_source`` defaults to production data; ``synthetic`` is rejected by
    the action validator because it cannot pass the walk-forward gate.
    """

    name: Optional[str] = Field(default=None, max_length=200)
    index_code: Optional[Literal["hs300", "a500", "csi1000", "csi2000"]] = None
    model_kind: Literal["rule_baseline", "ridge", "elasticnet", "lightgbm"] = "ridge"
    data_source: Literal["production_scores", "synthetic"] = "production_scores"
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    parquet_path: Optional[str] = None
    snapshot_id: Optional[str] = None
    train_days: int = Field(default=60, ge=5, le=500)
    test_days: int = Field(default=20, ge=1, le=120)
    purge_days: int = Field(default=60, ge=0, le=120)
    model_id: Optional[str] = Field(default=None, max_length=200)
    family_id: Optional[str] = Field(default=None, max_length=200)
    feature_names: Optional[List[str]] = None
    model_params: Optional[Dict[str, Any]] = None
    label_col: Optional[Literal["label_fwd_20d"]] = "label_fwd_20d"

    @field_validator("start_date", "end_date")
    @classmethod
    def _normalize_date(cls, value: Optional[str]) -> Optional[str]:
        if value in (None, ""):
            return None
        text = str(value).strip().replace("-", "").replace("/", "")
        if len(text) != 8 or not text.isdigit():
            raise ValueError("date must be YYYYMMDD")
        try:
            datetime.strptime(text, "%Y%m%d")
        except ValueError as exc:
            raise ValueError(f"invalid date: {value}") from exc
        return text

    @field_validator("feature_names")
    @classmethod
    def _validate_feature_names(cls, value: Optional[List[str]]) -> Optional[List[str]]:
        try:
            return normalize_feature_names(value)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc

    @field_validator("model_params")
    @classmethod
    def _validate_model_params(cls, value: Optional[Dict[str, Any]], info) -> Optional[Dict[str, Any]]:
        kind = str(info.data.get("model_kind") or "ridge")
        try:
            return normalize_model_params(kind, value)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc


def _effective_purge_days(purge_days: int) -> int:
    return max(int(purge_days or 0), MIN_PURGE_DAYS)


def _required_dates(train_days: int, test_days: int, purge_days: int) -> int:
    """Trading days needed for three non-overlapping walk-forward folds."""
    return int(train_days) + _effective_purge_days(purge_days) + MIN_FOLDS_REQUIRED * int(test_days)


def _estimate_folds(available_dates: int, train_days: int, test_days: int, purge_days: int) -> int:
    need = int(train_days) + _effective_purge_days(purge_days) + int(test_days)
    if available_dates < need:
        return 0
    return 1 + (int(available_dates) - need) // int(test_days)


def _count_open_days(start_date: str, end_date: str) -> Optional[int]:
    """Count SSE open days in ``[start_date, end_date]``; None if calendar absent."""
    try:
        from db import get_data_db

        calendar = get_data_db()["trade_calendar"]
        rows = list(
            calendar.find(
                {
                    "exchange": "SSE",
                    "is_open": {"$in": [1, "1"]},
                    "trade_date": {"$gte": start_date, "$lte": end_date},
                },
                {"_id": 0, "trade_date": 1},
            )
        )
        if rows:
            return len({str(row.get("trade_date")) for row in rows if row.get("trade_date")})
        # Distinguish "calendar exists but range has no open days" from
        # "calendar collection is unavailable/empty".
        if calendar.find_one({"exchange": "SSE"}, {"_id": 1}) is None:
            return None
        return 0
    except Exception:
        return None


def _resolve_snapshot(collections: Dict[str, Any], plan: ModelTrainingPlan) -> Optional[Dict[str, Any]]:
    snapshot_id = str(plan.snapshot_id or "").strip()
    if not snapshot_id:
        return None
    manifests = collections.get("dataset_manifests")
    if manifests is None:
        raise HTTPException(status_code=503, detail="dataset_manifests collection unavailable")
    doc = manifests.find_one({"snapshot_id": snapshot_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail=f"dataset snapshot not found: {snapshot_id}")
    path = str(doc.get("parquet_path") or doc.get("parquet_uri") or "").strip()
    if not path:
        raise HTTPException(status_code=422, detail=f"snapshot {snapshot_id} has no parquet_path")
    snap_index = str(doc.get("index_code") or "").strip()
    if snap_index and plan.index_code and snap_index != plan.index_code:
        raise HTTPException(
            status_code=422,
            detail=(
                f"snapshot {snapshot_id} belongs to index_code={snap_index}, "
                f"not {plan.index_code}; switch index_code or choose another snapshot"
            ),
        )
    return doc


def _validate_model_id(collections: Dict[str, Any], model_id: Optional[str]) -> Optional[str]:
    mid = str(model_id or "").strip()
    if not mid:
        return None
    models = collections.get("models")
    if models is not None:
        existing = models.find_one({"model_id": mid})
        if existing is None:
            existing = models.find_one({"_id": mid})
        if existing is not None:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": f"model_id={mid} already exists; choose a new version id",
                    "model_id": mid,
                },
            )
    jobs = collections.get("model_training_jobs")
    if jobs is not None:
        dup = jobs.find_one({"params.model_id": mid}, {"_id": 0, "job_id": 1})
        if dup:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": (
                        f"model_id={mid} is already used by training job "
                        f"{dup.get('job_id')}; choose a new version id"
                    ),
                    "model_id": mid,
                },
            )
    return mid


def _normalize_plan(
    plan: ModelTrainingPlan,
    collections: Dict[str, Any],
) -> Dict[str, Any]:
    """Return normalized request spec plus feasibility/warnings metadata."""
    if plan.data_source == "synthetic":
        raise HTTPException(
            status_code=422,
            detail=(
                "DSH creation does not accept data_source=synthetic: the synthetic "
                "panel has only ~30 trade dates, so train_days + purge_days + test_days "
                "cannot produce the >=3 walk-forward folds required for promotion. "
                "Use data_source=production_scores with start_date/end_date, or a "
                "registered snapshot_id. For a pipeline-only smoke test use the model "
                "factory UI/API directly."
            ),
        )

    warnings: List[str] = []
    snapshot = _resolve_snapshot(collections, plan) if plan.snapshot_id else None
    parquet_path = str(plan.parquet_path or "").strip() or None
    snapshot_id = str(plan.snapshot_id or "").strip() or None
    index_code = str(plan.index_code or "").strip() or None
    start_date = plan.start_date
    end_date = plan.end_date

    if snapshot is not None:
        snap_index = str(snapshot.get("index_code") or "").strip() or None
        if snap_index:
            index_code = index_code or snap_index
        snap_path = str(snapshot.get("parquet_path") or snapshot.get("parquet_uri") or "").strip()
        if parquet_path and parquet_path != snap_path:
            warnings.append(
                "parquet_path ignored: snapshot_id resolves to its registered parquet_path"
            )
        parquet_path = snap_path
        snap_start = str(snapshot.get("start_date") or "").strip() or None
        snap_end = str(snapshot.get("end_date") or "").strip() or None
        if snap_start and start_date and start_date != snap_start:
            warnings.append(
                f"start_date overridden by snapshot coverage: {snap_start} (was {start_date})"
            )
        if snap_end and end_date and end_date != snap_end:
            warnings.append(
                f"end_date overridden by snapshot coverage: {snap_end} (was {end_date})"
            )
        start_date = snap_start or start_date
        end_date = snap_end or end_date
    if not index_code:
        index_code = "csi1000"

    if not parquet_path:
        if not start_date or not end_date:
            raise HTTPException(
                status_code=422,
                detail=(
                    "production_scores requires start_date and end_date (YYYYMMDD) "
                    "unless snapshot_id/parquet_path is provided"
                ),
            )
        if end_date < start_date:
            raise HTTPException(
                status_code=422,
                detail=f"end_date {end_date} precedes start_date {start_date}",
            )

    effective_purge = _effective_purge_days(plan.purge_days)
    if effective_purge != int(plan.purge_days):
        warnings.append(
            f"purge_days={plan.purge_days} will be raised to the protocol minimum "
            f"effective purge {effective_purge}"
        )

    available_dates: Optional[int] = None
    if start_date and end_date:
        available_dates = _count_open_days(start_date, end_date)
    required_dates = _required_dates(plan.train_days, plan.test_days, plan.purge_days)
    estimated_folds = (
        _estimate_folds(available_dates, plan.train_days, plan.test_days, plan.purge_days)
        if available_dates is not None
        else None
    )

    if start_date and end_date:
        if available_dates is None:
            warnings.append(
                "trade_calendar unavailable: could not verify that the date range "
                f"covers the {required_dates} trade days needed for {MIN_FOLDS_REQUIRED} folds"
            )
        elif available_dates <= 0:
            raise HTTPException(
                status_code=422,
                detail=f"no SSE open trade days between {start_date} and {end_date}",
            )
        elif estimated_folds is not None and estimated_folds < MIN_FOLDS_REQUIRED:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"date range {start_date}..{end_date} has {available_dates} SSE open "
                    f"trade days; train_days={plan.train_days} + effective purge="
                    f"{effective_purge} + {MIN_FOLDS_REQUIRED}*test_days={plan.test_days} "
                    f"needs at least {required_dates} trade days for {MIN_FOLDS_REQUIRED} "
                    f"folds (estimated folds={estimated_folds}). Extend start_date/end_date, "
                    "or use a longer snapshot, and keep the requested windows consistent."
                ),
            )
    else:
        warnings.append(
            "no snapshot coverage dates: could not estimate available trade days or fold count"
        )

    availability = production_data_availability()
    latest = str(availability.get("latest_trade_date") or "")
    if end_date and latest and end_date > latest:
        warnings.append(
            f"end_date {end_date} is after the latest volume_price date {latest}; "
            "the worker will see fewer trade days than requested"
        )
    if not availability.get("available"):
        warnings.append(
            "production data availability could not be read; confirm dates against "
            "model_training_snapshots or model_training_options"
        )

    if plan.feature_names:
        unknown = [name for name in plan.feature_names if name not in _KNOWN_FEATURES]
        if unknown:
            warnings.append(
                "feature_names not in built-in legacy/raw sets; worker drops columns "
                f"missing or all-empty in the panel: {', '.join(unknown[:10])}"
            )

    model_id = _validate_model_id(collections, plan.model_id)
    family_id = str(plan.family_id or "").strip() or None
    index_token = str(index_code or "").lower()
    if model_id and index_token and index_token not in model_id.lower():
        warnings.append(
            f"model_id={model_id} does not include index_code={index_code}; "
            "use an index-prefixed version id (e.g. research-<index>-<recipe>-<date>) "
            "and one model_id per index/pool artifact"
        )
    if family_id and index_token and index_token not in family_id.lower():
        warnings.append(
            f"family_id={family_id} does not include index_code={index_code}; "
            "use an index-specific family id (e.g. <index>-<recipe>)"
        )
    name = str(plan.name or "").strip() or (
        f"{index_code}-{plan.model_kind}-{start_date or 'panel'}"
    )
    if len(name) > 200:
        name = name[:200]

    payload: Dict[str, Any] = {
        "name": name,
        "index_code": index_code,
        "model_kind": plan.model_kind,
        "data_source": plan.data_source,
        "start_date": start_date,
        "end_date": end_date,
        "parquet_path": parquet_path,
        "snapshot_id": snapshot_id,
        "train_days": plan.train_days,
        "test_days": plan.test_days,
        "purge_days": plan.purge_days,
        "model_id": model_id,
        "family_id": family_id,
        "feature_names": plan.feature_names,
        "model_params": plan.model_params,
        "label_col": plan.label_col or "label_fwd_20d",
    }
    request = CreateModelTrainingJobRequest(**payload)
    spec = request.model_dump(mode="json", exclude_none=True)
    feasibility = {
        "available_trade_days": available_dates,
        "required_trade_days_for_min_folds": required_dates,
        "effective_purge_days": effective_purge,
        "estimated_folds": estimated_folds,
        "min_folds_required": MIN_FOLDS_REQUIRED,
        "structurally_feasible": (
            estimated_folds is not None and estimated_folds >= MIN_FOLDS_REQUIRED
        )
        if available_dates is not None
        else None,
    }
    return {"spec": spec, "request": request, "feasibility": feasibility, "warnings": warnings}


def _check_active_jobs(collections: Dict[str, Any], user_id: str) -> int:
    active = count_active_jobs(collections, user_id)
    if active >= MAX_RUNNING_JOBS:
        raise HTTPException(
            status_code=429,
            detail=(
                f"已有 {active} 个模型训练任务在排队/运行；单用户同时最多 "
                f"{MAX_RUNNING_JOBS} 个，请先等待完成或删除旧任务"
            ),
        )
    return active


def prepare_model_training_job(
    user: Dict[str, Any], plan: ModelTrainingPlan
) -> Dict[str, Any]:
    user_id = str(user.get("id") or "")
    if not user_id:
        raise HTTPException(status_code=401, detail="user id missing from token")
    require_module_quota(user, MODULE_KEY)
    collections = get_ml_db_collections()
    active_jobs = _check_active_jobs(collections, user_id)
    normalized = _normalize_plan(plan, collections)
    spec = normalized["spec"]
    prepared = create_preparation(user_id=user_id, kind=KIND, spec=spec)
    return {
        "success": True,
        "prepare_id": prepared["prepare_id"],
        "spec": spec,
        "spec_hash": prepared["spec_hash"],
        "feasibility": normalized["feasibility"],
        "warnings": normalized["warnings"],
        "active_jobs": active_jobs,
        "max_running_jobs": MAX_RUNNING_JOBS,
        "quota": _quota_state(user),
        "expires_at": prepared["expires_at"].isoformat() + "Z",
        "next_step": (
            "把 spec、feasibility、warnings 与 quota 展示给用户；用户明确确认后，"
            "调用 submit_model_training_job(prepare_id, confirmed=true)。"
        ),
    }


def submit_model_training_job(
    user: Dict[str, Any], prepare_id: str, confirmed: bool
) -> Dict[str, Any]:
    if confirmed is not True:
        raise HTTPException(
            status_code=400,
            detail="explicit confirmation required: submit only after the user says to create it",
        )
    user_id = str(user.get("id") or "")
    if not user_id:
        raise HTTPException(status_code=401, detail="user id missing from token")
    require_module_quota(user, MODULE_KEY)
    prepared = get_preparation(prepare_id=prepare_id, user_id=user_id, kind=KIND)
    spec = prepared.get("spec") or {}
    if compute_spec_hash(spec) != prepared.get("spec_hash"):
        raise HTTPException(status_code=409, detail="prepared spec hash mismatch")

    request = CreateModelTrainingJobRequest(**spec)
    collections = get_ml_db_collections()
    _check_active_jobs(collections, user_id)
    _validate_model_id(collections, request.model_id)
    require_module_quota(user, MODULE_KEY)

    # Consume last: a validation/quota failure above must not burn the id.
    consume_preparation(prepare_id=prepare_id, user_id=user_id, kind=KIND)
    doc = build_create_job_doc(
        request,
        user_id,
        extra={
            "source": "dsh",
            "prepare_id": prepare_id,
            "spec_hash": prepared["spec_hash"],
            "requested_via": "dsh",
        },
    )
    collections["model_training_jobs"].insert_one(doc)
    consume_module_quota(user, MODULE_KEY)
    return {
        "success": True,
        "job_id": doc["job_id"],
        "status": doc["status"],
        "name": doc.get("name"),
        "params": doc.get("params"),
        "prepare_id": prepare_id,
        "spec_hash": prepared["spec_hash"],
        "quota": _quota_state(user),
        "next_step": (
            "轮询 model_training_result(job_id, include_folds=false) 或 "
            "model_training_jobs 查看状态；完成后用 model_training_result(job_id) 做诊断。"
        ),
    }
