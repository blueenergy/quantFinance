"""Model training jobs API (quant_ml). Drained by quant-model-trainer worker."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from pymongo import DESCENDING

from auth import get_current_admin_user, get_current_user
from db import get_ml_db_collections, get_trading_db_collections
from services.module_registry import require_module_quota, consume_module_quota
from services.model_retrain import RetrainError, build_retrain_job_doc
from services.model_retrain_scheduler import initial_next_run_date, run_due_retrains
from services.model_scores_daily import accepted_model_reasons, _prediction_sets
from services.model_visibility import (
    annotate_visibility,
    can_use_prediction_set,
    can_view,
    find_model_doc,
)
from services.model_training_promotion import promotion_context_for_job
from services.model_training_schemas import (
    CreateModelTrainingJobRequest,
    UniverseIndex,
    build_create_job_doc,
)

router = APIRouter(prefix="/model-training", tags=["model-training"])
logger = logging.getLogger(__name__)


class RetrainModelTrainingJobRequest(BaseModel):
    model_id: str = Field(min_length=1, max_length=200, description="New model version id")
    family_id: Optional[str] = Field(default=None, max_length=200)
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    name: Optional[str] = Field(default=None, max_length=200)
    parquet_path: Optional[str] = None
    snapshot_id: Optional[str] = None

    @field_validator("start_date", "end_date")
    @classmethod
    def _normalize_date(cls, value: Optional[str]) -> Optional[str]:
        if value in (None, ""):
            return None
        text = str(value).replace("-", "").strip()
        if len(text) != 8 or not text.isdigit():
            raise ValueError("date must be YYYYMMDD")
        return text


class RetrainScheduleRequest(BaseModel):
    schedule_id: str = Field(min_length=1, max_length=120)
    family_id: str = Field(min_length=1, max_length=120)
    source_job_id: str = Field(min_length=1, max_length=120)
    cadence: Literal["monthly", "quarterly"]
    enabled: bool = True
    model_id_prefix: Optional[str] = Field(default=None, max_length=120)
    next_run_date: Optional[str] = None
    user_id: Optional[str] = None

    @field_validator("next_run_date")
    @classmethod
    def _normalize_next_run(cls, value: Optional[str]) -> Optional[str]:
        if value in (None, ""):
            return None
        text = str(value).replace("-", "").strip()
        if len(text) != 8 or not text.isdigit():
            raise ValueError("date must be YYYYMMDD")
        return text


@router.post("/jobs")
def create_model_training_job(
    body: CreateModelTrainingJobRequest,
    current_user: dict = Depends(get_current_user),
) -> Dict[str, Any]:
    require_module_quota(current_user, "model-training")
    collections = get_ml_db_collections()
    doc = build_create_job_doc(body, str(current_user.get("id") or ""))
    collections["model_training_jobs"].insert_one(doc)
    consume_module_quota(current_user, "model-training")
    return {"data": {"job_id": doc["job_id"], "status": "pending"}}


@router.post("/jobs/{job_id}/retrain")
def retrain_model_training_job(
    job_id: str,
    body: RetrainModelTrainingJobRequest,
    current_user: dict = Depends(get_current_user),
) -> Dict[str, Any]:
    """Clone a completed job's full recipe into a new version.

    The dashboard rerun form only carries the basic fields; this endpoint copies
    the stored params (feature_names, model_params, data_source, label_col,
    walk-forward windows) so a live model can be retrained faithfully. The new
    job must use a fresh model_id; lifecycle-managed ids are rejected.
    """
    collections = get_ml_db_collections()
    user_id = str(current_user.get("id") or "")
    source = collections["model_training_jobs"].find_one(
        {"job_id": job_id, "user_id": user_id},
    )
    if not source:
        raise HTTPException(status_code=404, detail="source training job not found")
    try:
        doc = build_retrain_job_doc(
            collections,
            source,
            model_id=body.model_id,
            start_date=body.start_date,
            end_date=body.end_date,
            name=body.name,
            family_id=body.family_id,
            parquet_path=body.parquet_path,
            snapshot_id=body.snapshot_id,
            user_id=user_id,
        )
    except RetrainError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    collections["model_training_jobs"].insert_one(doc)
    return {
        "data": {
            "job_id": doc["job_id"],
            "status": "pending",
            "model_id": doc["params"]["model_id"],
            "start_date": doc["params"]["start_date"],
            "end_date": doc["params"]["end_date"],
            "retrain_of": doc["retrain_of"],
        }
    }


@router.get("/retrain-schedules")
def list_retrain_schedules(
    current_user: dict = Depends(get_current_admin_user),
) -> Dict[str, Any]:
    _ = current_user
    schedules = get_ml_db_collections().get("model_retrain_schedules")
    if schedules is None:
        return {"data": []}
    rows = list(schedules.find({}, {"_id": 0}).sort("schedule_id", 1))
    return {"data": rows}


@router.post("/retrain-schedules")
def upsert_retrain_schedule(
    body: RetrainScheduleRequest,
    current_user: dict = Depends(get_current_admin_user),
) -> Dict[str, Any]:
    collections = get_ml_db_collections()
    schedules = collections.get("model_retrain_schedules")
    if schedules is None:
        raise HTTPException(status_code=503, detail="model_retrain_schedules collection unavailable")
    next_run_date = body.next_run_date or initial_next_run_date(body.cadence)
    now = datetime.utcnow()
    doc = {
        "schedule_id": body.schedule_id,
        "family_id": body.family_id,
        "source_job_id": body.source_job_id,
        "cadence": body.cadence,
        "enabled": bool(body.enabled),
        "model_id_prefix": body.model_id_prefix or body.family_id,
        "next_run_date": next_run_date,
        "user_id": body.user_id or str(current_user.get("id") or ""),
        "updated_at": now,
    }
    schedules.update_one(
        {"schedule_id": body.schedule_id},
        {"$set": doc, "$setOnInsert": {"created_at": now}},
        upsert=True,
    )
    return {"data": doc}


@router.post("/retrain-schedules/run-due")
def run_retrain_schedules(
    dry_run: bool = Query(default=False),
    current_user: dict = Depends(get_current_admin_user),
) -> Dict[str, Any]:
    _ = current_user
    return {"data": run_due_retrains(dry_run=dry_run)}


def _snapshot_parquet_path(doc: Dict[str, Any]) -> Optional[str]:
    path = doc.get("parquet_path") or doc.get("parquet_uri")
    if not path:
        return None
    text = str(path).strip()
    return text or None


def _serialize_snapshot_row(doc: Dict[str, Any]) -> Dict[str, Any]:
    created = doc.get("created_at")
    if isinstance(created, datetime):
        created_at = created.isoformat() + "Z"
    else:
        created_at = created
    parquet_path = _snapshot_parquet_path(doc)
    return {
        "snapshot_id": doc.get("snapshot_id"),
        "index_code": doc.get("index_code"),
        "start_date": doc.get("start_date"),
        "end_date": doc.get("end_date"),
        "row_count": doc.get("row_count"),
        "parquet_path": parquet_path,
        "created_at": created_at,
    }


@router.get("/snapshots")
def list_dataset_snapshots(
    index_code: Optional[UniverseIndex] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    current_user: dict = Depends(get_current_user),
) -> Dict[str, Any]:
    """Registered Parquet manifests from quant_ml.dataset_manifests (materialize job)."""
    collections = get_ml_db_collections()
    query: Dict[str, Any] = {"snapshot_id": {"$exists": True, "$ne": None}}
    if index_code:
        query["index_code"] = index_code
    cursor = (
        collections["dataset_manifests"]
        .find(query, {"_id": 0})
        .sort("created_at", DESCENDING)
        .limit(limit)
    )
    rows: List[Dict[str, Any]] = []
    for doc in cursor:
        row = _serialize_snapshot_row(doc)
        if row.get("snapshot_id") and row.get("parquet_path"):
            rows.append(row)
    return {"data": rows}


def _serialize_prediction_model_row(
    doc: Dict[str, Any],
    accepted_reasons: Optional[List[str]] = None,
    registry_doc: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    reasons = list(accepted_reasons or [])
    state = (registry_doc or {}).get("state")
    validated = state == "validated"
    validation = (registry_doc or {}).get("latest_validation") or {}
    return {
        "model_id": doc.get("_id"),
        "index_code": doc.get("index_code"),
        "first_trade_date": doc.get("first_trade_date"),
        "last_trade_date": doc.get("last_trade_date"),
        "date_count": int(doc.get("date_count") or 0),
        "prediction_count": int(doc.get("prediction_count") or 0),
        "research": bool(doc.get("research")),
        "shadow": bool(doc.get("shadow")),
        "source": doc.get("source"),
        "window": doc.get("window"),
        "accepted": bool(reasons),
        "accepted_reasons": reasons,
        "state": state,
        "validated": validated,
        "validation": (
            {"protocol": validation.get("protocol"), "verdict": validation.get("verdict")}
            if validation
            else None
        ),
    }


@router.get("/prediction-models")
def list_prediction_models(
    index_code: Optional[UniverseIndex] = Query(default=None),
    kind: Literal["all", "research", "shadow"] = Query(default="all"),
    accepted_only: bool = False,
    include_validated: bool = False,
    limit: int = Query(default=100, ge=1, le=500),
    current_user: dict = Depends(get_current_user),
) -> Dict[str, Any]:
    """Model ids available in ``quant_ml.model_predictions`` with date coverage.

    Portfolio research selects a model by ``model_id``; listing training jobs is
    not enough because only materialised / shadowed models have prediction rows,
    and the coverage decides whether a requested backtest window is usable.

    ``accepted_only`` keeps models the platform currently runs: an active
    strategy activation (live) or an enabled shadow profile. ``include_validated``
    additionally keeps models whose registry state is ``validated`` (research
    OOS evidence, not live/shadow). The registry in ``quant_ml.models`` is the
    source of truth; the older profile/activation derivation remains as a
    fallback for deployments that have not run the Phase 0 backfill.
    """
    collections = get_ml_db_collections()
    trading_collections = get_trading_db_collections()
    fallback_reasons = accepted_model_reasons(
        collections.get("model_shadow_profiles"),
        trading_collections.get("portfolio_strategy_activations"),
    )
    registry_docs = {}
    all_registry_docs = {}
    models_coll = collections.get("models")
    if models_coll is not None:
        all_registry_docs = {
            str(doc.get("model_id") or doc.get("_id")): doc
            for doc in models_coll.find(
                {},
                {
                    "model_id": 1,
                    "state": 1,
                    "accepted": 1,
                    "accepted_reasons": 1,
                    "latest_validation": 1,
                    "owner_user_id": 1,
                    "owner_user_ids": 1,
                    "visibility": 1,
                },
            )
            if doc.get("model_id") or doc.get("_id")
        }
        registry_docs = {
            model_id: doc
            for model_id, doc in all_registry_docs.items()
            if can_view(doc, current_user, is_admin=bool(current_user.get("is_admin")))
        }

    def reasons_for(model_id: str) -> List[str]:
        if model_id in registry_docs:
            return list(registry_docs[model_id].get("accepted_reasons") or [])
        return list(fallback_reasons.get(model_id, []))

    accepted_ids = {
        model_id
        for model_id in set(registry_docs) | set(fallback_reasons)
        if reasons_for(model_id)
    }
    validated_ids = {
        model_id
        for model_id, doc in registry_docs.items()
        if doc.get("state") == "validated"
    }
    allowed_ids = None
    if accepted_only:
        allowed_ids = set(accepted_ids)
        if include_validated:
            allowed_ids |= validated_ids
        if not allowed_ids:
            return {"data": []}

    match: Dict[str, Any] = {"model_id": {"$exists": True, "$nin": [None, ""]}}
    if allowed_ids is not None:
        match["model_id"] = {"$in": sorted(allowed_ids)}
    if index_code:
        match["index_code"] = index_code
    if kind == "research":
        match["research"] = True
    elif kind == "shadow":
        match["shadow"] = True

    pipeline = [
        {"$match": match},
        # First collapse to (model, date) so date_count is exact without
        # materialising a large set of dates in memory.
        {
            "$group": {
                "_id": {"model_id": "$model_id", "trade_date": "$trade_date"},
                "prediction_count": {"$sum": 1},
                "index_code": {"$max": "$index_code"},
                "research": {"$max": "$research"},
                "shadow": {"$max": "$shadow"},
                "source": {"$max": "$source"},
                "window": {"$max": "$window"},
            }
        },
        {
            "$group": {
                "_id": "$_id.model_id",
                "first_trade_date": {"$min": "$_id.trade_date"},
                "last_trade_date": {"$max": "$_id.trade_date"},
                "date_count": {"$sum": 1},
                "prediction_count": {"$sum": "$prediction_count"},
                "index_code": {"$max": "$index_code"},
                "research": {"$max": "$research"},
                "shadow": {"$max": "$shadow"},
                "source": {"$max": "$source"},
                "window": {"$max": "$window"},
            }
        },
        {"$sort": {"last_trade_date": DESCENDING, "_id": 1}},
        {"$limit": limit},
    ]
    rows = []
    for doc in collections["model_predictions"].aggregate(pipeline):
        row = _serialize_prediction_model_row(
            doc,
            reasons_for(str(doc.get("_id"))),
            registry_docs.get(str(doc.get("_id"))),
        )
        model_id = str(row.get("model_id") or "")
        model_doc = registry_docs.get(model_id)
        row["prediction_sets"] = _prediction_sets(
            collections["model_predictions"],
            model_id,
            prediction_sets=collections.get("prediction_sets"),
            user=current_user,
            model_doc=model_doc,
        )
        if model_doc:
            row.update(annotate_visibility(model_doc))
        rows.append(row)
    rows = [
        row
        for row in rows
        if str(row.get("model_id") or "") not in all_registry_docs
        or str(row.get("model_id") or "") in registry_docs
    ]
    if allowed_ids is not None:
        # ``$match`` already filters in production; the Python guard keeps the
        # contract true for test doubles and any pipeline that ignores ``$in``.
        rows = [row for row in rows if row["model_id"] in allowed_ids]
    return {"data": rows}


@router.get("/jobs")
def list_model_training_jobs(
    status: Optional[str] = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    current_user: dict = Depends(get_current_user),
) -> Dict[str, Any]:
    collections = get_ml_db_collections()
    query: Dict[str, Any] = {"user_id": str(current_user.get("id") or "")}
    if status:
        query["status"] = status
    rows = list(
        collections["model_training_jobs"]
        .find(query, {"_id": 0})
        .sort("created_at", DESCENDING)
        .limit(limit)
    )
    return {"data": rows}


@router.get("/shadow-runs")
def list_model_shadow_runs(
    status: Optional[str] = Query(default=None),
    model_id: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    current_user: dict = Depends(get_current_user),
) -> Dict[str, Any]:
    """Shadow-batch run log written by quant-model-trainer (``model_shadow_jobs``).

    The daily cron refits do not create ``model_training_jobs`` documents, so
    this endpoint is what the factory page uses to show in-flight and recent
    shadow runs (including walk-forward refits).
    """
    collections = get_ml_db_collections()
    coll = collections.get("model_shadow_jobs")
    if coll is None:
        return {"data": []}
    query: Dict[str, Any] = {}
    if status:
        query["status"] = status
    rows = list(
        coll.find(query, {"_id": 0})
        .sort("created_at", DESCENDING)
        .limit(limit)
    )
    models_coll = collections.get("models")
    is_admin = bool(current_user.get("is_admin"))
    visible_cache: Dict[str, bool] = {}
    filtered = []
    for row in rows:
        row_model_id = str(row.get("model_id") or (row.get("params") or {}).get("model_id") or "")
        if row_model_id:
            if row_model_id not in visible_cache:
                model_doc = find_model_doc(models_coll, row_model_id)
                visible_cache[row_model_id] = model_doc is None or can_view(
                    model_doc, current_user, is_admin=is_admin
                )
            if not visible_cache[row_model_id]:
                continue
        if model_id and row_model_id != str(model_id):
            continue
        filtered.append(row)
    return {"data": filtered}


@router.get("/periodic-tasks")
def list_periodic_model_tasks(
    current_user: dict = Depends(get_current_user),
) -> Dict[str, Any]:
    """Read-only periodic training definitions for the Model Factory page.

    Phase 1 exposes the two sources of periodic work side by side:
    ``model_shadow_profiles`` (daily shadow batch profiles, controlled by
    ``enabled``) and ``model_retrain_schedules`` (monthly/quarterly retrain
    schedules). Latest shadow run info is attached per profile so the page can
    show what last executed without turning this into a run log endpoint.
    """
    collections = get_ml_db_collections()
    profiles_coll = collections.get("model_shadow_profiles")
    shadow_jobs = collections.get("model_shadow_jobs")
    schedules_coll = collections.get("model_retrain_schedules")
    training_jobs = collections.get("model_training_jobs")

    shadow_profiles: List[Dict[str, Any]] = []
    if profiles_coll is not None:
        models_coll = collections.get("models")
        is_admin = bool(current_user.get("is_admin"))
        for doc in profiles_coll.find({}, {"_id": 0}):
            params = dict(doc.get("params") or {})
            model_id = str(doc.get("model_id") or params.get("model_id") or "")
            model_doc = find_model_doc(models_coll, model_id) if model_id else None
            if not can_use_prediction_set(doc, current_user, model_doc=model_doc, is_admin=is_admin):
                continue
            profile_id = str(doc.get("profile_id") or params.get("profile_id") or model_id)
            train_mode = str(
                params.get("train_mode")
                or params.get("deploy_mode")
                or doc.get("train_mode")
                or "full_sample"
            ).lower()
            if train_mode in {"walk_forward", "walk_forward_expanding"}:
                execution_mode = "walk_forward_refit"
            elif params.get("use_saved_artifact") and params.get("artifact_uri"):
                execution_mode = "artifact_inference"
            else:
                execution_mode = "full_sample_refit"
            labels = {
                profile_id,
                model_id,
                str(params.get("profile_id") or ""),
                str(params.get("model_id") or ""),
            }
            run_slots = (
                ["early", "full"]
                if labels & {"research-csi1000-clean-raw5", "wf-csi1000-raw5-defensive-20d"}
                else ["full"]
            )
            last_run = None
            if shadow_jobs is not None:
                query = (
                    {"profile_id": profile_id}
                    if doc.get("profile_id") or params.get("profile_id")
                    else {"model_id": model_id}
                )
                rows = list(
                    shadow_jobs.find(query, {"_id": 0})
                    .sort("created_at", DESCENDING)
                    .limit(1)
                )
                if rows:
                    row = rows[0]
                    last_run = {
                        key: row.get(key)
                        for key in (
                            "job_id",
                            "status",
                            "execution_mode",
                            "model_id",
                            "profile_id",
                            "trade_date",
                            "trigger",
                            "worker_id",
                            "created_at",
                            "started_at",
                            "completed_at",
                            "updated_at",
                            "error_message",
                        )
                        if key in row
                    }
            shadow_profiles.append(
                {
                    "profile_id": profile_id,
                    "model_id": model_id,
                    "index_code": doc.get("index_code") or params.get("index_code"),
                    "enabled": doc.get("enabled") is not False,
                    "execution_mode": execution_mode,
                    "train_mode": train_mode,
                    "run_slots": run_slots,
                    "source_job_id": doc.get("source_job_id") or params.get("source_job_id"),
                    "created_at": doc.get("created_at"),
                    "updated_at": doc.get("updated_at"),
                    "last_run": last_run,
                }
            )

    retrain_schedules: List[Dict[str, Any]] = []
    if schedules_coll is not None:
        rows = sorted(
            list(schedules_coll.find({}, {"_id": 0})),
            key=lambda row: str(row.get("schedule_id") or ""),
        )
        for row in rows:
            item = {
                key: row.get(key)
                for key in (
                    "schedule_id",
                    "family_id",
                    "model_id_prefix",
                    "source_job_id",
                    "cadence",
                    "next_run_date",
                    "last_run_date",
                    "last_model_id",
                    "last_job_id",
                    "last_skipped",
                    "last_error",
                    "created_at",
                    "updated_at",
                )
                if key in row
            }
            item["enabled"] = row.get("enabled") is not False
            last_job_id = row.get("last_job_id")
            if last_job_id and training_jobs is not None:
                job = training_jobs.find_one(
                    {"job_id": str(last_job_id)},
                    {"_id": 0, "status": 1, "created_at": 1, "completed_at": 1, "error_message": 1},
                )
                if job:
                    item["last_job_status"] = job.get("status")
                    item["last_job_created_at"] = job.get("created_at")
                    item["last_job_completed_at"] = job.get("completed_at")
                    if job.get("error_message"):
                        item["last_job_error"] = job.get("error_message")
            retrain_schedules.append(item)

    return {
        "data": {
            "shadow_profiles": shadow_profiles,
            "retrain_schedules": retrain_schedules,
        }
    }


@router.get("/jobs/{job_id}")
def get_model_training_job(job_id: str, current_user: dict = Depends(get_current_user)) -> Dict[str, Any]:
    collections = get_ml_db_collections()
    doc = collections["model_training_jobs"].find_one({"job_id": job_id, "user_id": str(current_user.get("id") or "")}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="job not found")
    return {"data": doc}


@router.get("/jobs/{job_id}/promotion-context")
def get_model_training_promotion_context(
    job_id: str,
    current_user: dict = Depends(get_current_user),
) -> Dict[str, Any]:
    """Single-pool vs recipe-matched multi-pool promotion (cross-job, same user)."""
    collections = get_ml_db_collections()
    user_id = str(current_user.get("id") or "")
    job = collections["model_training_jobs"].find_one(
        {"job_id": job_id, "user_id": user_id},
        {"_id": 0},
    )
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    result: Optional[Dict[str, Any]] = None
    result_id = job.get("result_id")
    if result_id:
        result = collections["model_training_results"].find_one({"result_id": result_id}, {"_id": 0})
    ctx = promotion_context_for_job(
        collections,
        user_id=user_id,
        job=job,
        result=result,
    )
    return {"data": ctx}


@router.get("/jobs/{job_id}/results")
def get_model_training_results(job_id: str, current_user: dict = Depends(get_current_user)) -> Dict[str, Any]:
    collections = get_ml_db_collections()
    job = collections["model_training_jobs"].find_one({"job_id": job_id, "user_id": str(current_user.get("id") or "")})
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    result_id = job.get("result_id")
    if not result_id:
        raise HTTPException(status_code=404, detail="results not ready")
    doc = collections["model_training_results"].find_one({"result_id": result_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="results not found")
    return {"data": doc}


@router.delete("/jobs/{job_id}")
def delete_model_training_job(
    job_id: str,
    current_user: dict = Depends(get_current_user),
) -> Dict[str, Any]:
    """Delete a finished training job and its result record.

    Pending/running jobs are kept because the trainer worker may still write a
    result back. Registered model entries, saved artifacts and dataset
    snapshots are deliberately preserved; this endpoint only clears the
    job/result rows shown in the model factory. A job referenced by an active
    retrain schedule is rejected so scheduled retraining does not break.
    """
    collections = get_ml_db_collections()
    user_id = str(current_user.get("id") or "")
    jobs = collections["model_training_jobs"]
    job = jobs.find_one({"job_id": job_id, "user_id": user_id}, {"_id": 0})
    if not job:
        raise HTTPException(status_code=404, detail="job not found")

    status = str(job.get("status") or "")
    if status in {"pending", "running"}:
        raise HTTPException(
            status_code=409,
            detail=f"cannot delete training job while status is {status}",
        )

    schedules = collections.get("model_retrain_schedules")
    if schedules is not None:
        schedule = schedules.find_one({"source_job_id": job_id}, {"_id": 0, "schedule_id": 1})
        if schedule:
            schedule_id = schedule.get("schedule_id") or "-"
            raise HTTPException(
                status_code=409,
                detail=(
                    f"job is referenced by retrain schedule {schedule_id}; "
                    "disable or update the schedule first"
                ),
            )

    result_id = job.get("result_id")
    results = collections["model_training_results"]
    if result_id:
        result_query: Dict[str, Any] = {"$or": [{"result_id": result_id}, {"job_id": job_id}]}
    else:
        result_query = {"job_id": job_id}
    deleted_results = results.delete_many(result_query)
    deleted_jobs = jobs.delete_one({"job_id": job_id, "user_id": user_id})

    params = job.get("params") or {}
    return {
        "data": {
            "job_id": job_id,
            "deleted_jobs": int(getattr(deleted_jobs, "deleted_count", 0) or 0),
            "deleted_results": int(getattr(deleted_results, "deleted_count", 0) or 0),
            "preserved_model_id": params.get("model_id"),
        }
    }
