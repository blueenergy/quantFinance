"""Admin-only DSH tools for registering a shadow profile and entering Shadow.

Two-stage workflow mirroring the other DSH research actions:

1. ``prepare_model_shadow_profile`` validates the model's authoritative
   promotion gate (``promotion_context.effective``), picks a completed source
   training job with artifact, checks prediction-set/profile conflicts, merges
   the job recipe and resolves the canonical shadow snapshot. Nothing is
   written.
2. ``submit_model_shadow_profile(confirmed=true)`` creates/ensures the active
   shadow prediction set, creates/ensures the shadow profile, mirrors the
   profile into the registry document, and performs audited lifecycle
   transitions ``research -> validated -> shadow`` (or ``validated -> shadow``).

Registering an enabled shadow profile is effectively a Shadow promotion: the
daily shadow loop auto-transitions research/validated models with enabled
profiles. This module therefore mirrors the admin-only lifecycle transition
gate rather than allowing arbitrary DSH users to promote models.
"""

from __future__ import annotations

import os
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException
from pydantic import BaseModel, Field

from db import get_data_db, get_ml_db_collections
from services.model_registry_lifecycle import transition_model
from services.model_training_promotion import promotion_context_for_model_doc
from services.model_visibility import owner_user_id, visibility_of
from services.research_preparations import (
    compute_spec_hash,
    consume_preparation,
    create_preparation,
    get_preparation,
)

KIND = "model_shadow_profile"
_PROFILE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,119}$")
_PREDICTION_SET_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,199}$")
_JOB_PARAM_KEYS = (
    "index_code",
    "model_kind",
    "parquet_path",
    "snapshot_id",
    "label_col",
    "feature_names",
    "model_params",
    "data_source",
    "start_date",
    "end_date",
    "train_mode",
    "train_end_offset_days",
    "signal_date",
    "drop_incomplete_features",
)
_RESULT_KEYS = ("parquet_path", "snapshot_id", "artifact_uri", "model_kind", "artifact_hash")


class ModelShadowProfilePlan(BaseModel):
    """Narrow DSH plan for registering one shadow profile."""

    model_id: str = Field(..., min_length=3, max_length=200)
    profile_id: Optional[str] = Field(default=None, max_length=120)
    prediction_set_id: Optional[str] = Field(default=None, max_length=200)
    source_job_id: Optional[str] = Field(default=None, max_length=100)
    use_saved_artifact: bool = True
    reason: Optional[str] = Field(default=None, max_length=500)


def _require_admin(user: Dict[str, Any]) -> str:
    if not (user or {}).get("is_admin"):
        raise HTTPException(
            status_code=403,
            detail=(
                "admin access required: registering a shadow profile enters Shadow "
                "and mirrors the admin-only model lifecycle gate"
            ),
        )
    return str(user.get("username") or user.get("id") or "admin")


def _find_model(collections: Dict[str, Any], model_id: str) -> Dict[str, Any]:
    models = collections.get("models")
    if models is None:
        raise HTTPException(status_code=503, detail="models collection unavailable")
    doc = models.find_one({"model_id": model_id})
    if doc is None:
        doc = models.find_one({"_id": model_id})
    if doc is None:
        raise HTTPException(status_code=404, detail="model not found")
    return doc


def _linked_job_ids(doc: Dict[str, Any]) -> List[str]:
    ids: List[str] = []
    gate = doc.get("operational_gate") or {}
    if gate.get("job_id"):
        ids.append(str(gate["job_id"]))
    for key in ("training_jobs", "artifacts"):
        for item in doc.get(key) or []:
            if isinstance(item, dict) and item.get("job_id"):
                jid = str(item["job_id"])
                if jid not in ids:
                    ids.append(jid)
    return ids


def _result_for_job(
    collections: Dict[str, Any], job: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    rid = job.get("result_id")
    if not rid:
        return None
    results = collections.get("model_training_results")
    if results is None:
        return None
    return results.find_one({"result_id": rid}, {"_id": 0})


def _job_matches_model(job: Dict[str, Any], model_id: str) -> bool:
    jmid = str((job.get("params") or {}).get("model_id") or "").strip()
    return not jmid or jmid == model_id


def _sort_key(job: Dict[str, Any]) -> str:
    return str(job.get("completed_at") or job.get("created_at") or "")


def _resolve_source_job(
    collections: Dict[str, Any],
    doc: Dict[str, Any],
    model_id: str,
    source_job_id: Optional[str],
    use_saved_artifact: bool,
) -> Tuple[Dict[str, Any], Dict[str, Any], List[str]]:
    jobs_coll = collections.get("model_training_jobs")
    if jobs_coll is None:
        raise HTTPException(status_code=503, detail="model_training_jobs collection unavailable")
    warnings: List[str] = []
    if source_job_id:
        job = jobs_coll.find_one({"job_id": source_job_id}, {"_id": 0})
        if not job:
            raise HTTPException(status_code=404, detail=f"training job not found: {source_job_id}")
        if not _job_matches_model(job, model_id):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"source job {source_job_id} belongs to model_id="
                    f"{(job.get('params') or {}).get('model_id')}, not {model_id}"
                ),
            )
        if source_job_id not in _linked_job_ids(doc) and not (job.get("params") or {}).get("model_id"):
            raise HTTPException(
                status_code=409,
                detail=f"source job {source_job_id} is not linked to model {model_id}",
            )
        candidates = [(job, _result_for_job(collections, job))]
    else:
        candidates = []
        for jid in _linked_job_ids(doc):
            job = jobs_coll.find_one({"job_id": jid}, {"_id": 0})
            if not job or not _job_matches_model(job, model_id):
                continue
            candidates.append((job, _result_for_job(collections, job)))
        candidates.sort(key=lambda pair: _sort_key(pair[0]), reverse=True)
        if len(candidates) > 1:
            warnings.append(
                "multiple linked training jobs found; using the latest completed job with "
                f"result/artifact: {candidates[0][0].get('job_id')}"
            )
    valid: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    for job, result in candidates:
        if not job:
            continue
        if str(job.get("status") or "") != "completed":
            continue
        if not result:
            continue
        if use_saved_artifact and not result.get("artifact_uri"):
            continue
        valid.append((job, result))
    if not valid:
        raise HTTPException(
            status_code=409,
            detail=(
                "no completed source training job with a result"
                + (" and artifact_uri" if use_saved_artifact else "")
                + f" is linked to model {model_id}; complete training first"
            ),
        )
    job, result = valid[0]
    if not job.get("result_id") and result.get("result_id"):
        job = {**job, "result_id": result.get("result_id")}
    return job, result, warnings


def _resolve_profile_id(
    model_id: str,
    index_code: str,
    requested: Optional[str],
    warnings: List[str],
) -> str:
    if requested:
        pid = requested.strip()
        if not _PROFILE_ID_RE.match(pid):
            raise HTTPException(
                status_code=422,
                detail="profile_id must match ^[A-Za-z0-9][A-Za-z0-9._-]{2,119}$",
            )
        if index_code and index_code.lower() not in pid.lower():
            warnings.append(
                f"profile_id={pid} does not include index_code={index_code}; "
                "prefer an index-prefixed profile_id"
            )
        return pid
    base = model_id
    for prefix in ("research-", "promo-"):
        if base.startswith(prefix):
            base = base[len(prefix) :]
            break
    pid = base or f"{index_code}-shadow"
    if not _PROFILE_ID_RE.match(pid):
        raise HTTPException(
            status_code=422,
            detail="could not derive a valid default profile_id; pass profile_id explicitly",
        )
    return pid


def _resolve_prediction_set_id(
    model_id: str, requested: Optional[str]
) -> str:
    psid = (requested or f"ps-shadow-{model_id}").strip()
    if not _PREDICTION_SET_ID_RE.match(psid):
        raise HTTPException(
            status_code=422,
            detail="prediction_set_id must match ^[A-Za-z0-9][A-Za-z0-9._-]{2,199}$",
        )
    return psid


def _latest_price_date() -> Optional[str]:
    try:
        row = get_data_db()["volume_price"].find_one(
            {}, {"_id": 0, "trade_date": 1}, sort=[("trade_date", -1)]
        )
    except Exception:
        return None
    raw = (row or {}).get("trade_date")
    if not raw:
        return None
    text = str(raw).strip()[:10].replace("-", "")
    return text[:8] if len(text) >= 8 and text[:8].isdigit() else None


def _parse_yyyymmdd(value: str) -> Optional[datetime]:
    text = str(value or "").strip()[:8]
    try:
        return datetime.strptime(text, "%Y%m%d")
    except ValueError:
        return None


def _max_stale_calendar_days() -> int:
    raw = (os.getenv("MODEL_SHADOW_MAX_STALE_CALENDAR_DAYS") or "3").strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return 3


def _apply_canonical_parquet_resolution(
    collections: Dict[str, Any],
    params: Dict[str, Any],
    index_code: str,
    warnings: List[str],
) -> Dict[str, Any]:
    mode = str(
        params.get("parquet_resolution")
        or os.getenv("MODEL_SHADOW_PARQUET_RESOLUTION")
        or "canonical"
    ).strip().lower()
    if mode in ("job", "fixed", "false", "0", "off"):
        return params
    manifests = collections.get("dataset_manifests")
    if manifests is None:
        raise HTTPException(
            status_code=503, detail="dataset_manifests collection unavailable"
        )
    sid = f"{index_code}-current"
    manifest = manifests.find_one({"snapshot_id": sid}, {"_id": 0})
    if not manifest:
        manifest = manifests.find_one(
            {"index_code": index_code, "channel": "production_current"}, {"_id": 0}
        )
    if not manifest:
        raise HTTPException(
            status_code=409,
            detail=(
                f"no canonical dataset_manifests for index={index_code} "
                f"(snapshot_id={sid}); materialize current first"
            ),
        )
    path = str(manifest.get("parquet_path") or manifest.get("parquet_uri") or "").strip()
    if not path:
        raise HTTPException(
            status_code=409,
            detail=f"canonical manifest for {index_code} missing parquet_path",
        )
    end_date = str(manifest.get("end_date") or "").strip()
    latest = _latest_price_date()
    if latest and end_date:
        end_dt = _parse_yyyymmdd(end_date)
        latest_dt = _parse_yyyymmdd(latest)
        if end_dt and latest_dt:
            stale_days = (latest_dt - end_dt).days
            max_stale = _max_stale_calendar_days()
            if stale_days > max_stale:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"canonical snapshot end_date={end_date} is {stale_days} calendar "
                        f"days behind latest volume_price={latest} (max_stale={max_stale}); "
                        "materialize current first"
                    ),
                )
            if stale_days > 0:
                warnings.append(
                    f"canonical snapshot end_date={end_date} is {stale_days} calendar "
                    f"day(s) behind latest volume_price={latest}"
                )
    merged = dict(params)
    merged["parquet_path"] = path
    merged["snapshot_id"] = manifest.get("snapshot_id") or sid
    if end_date:
        merged["end_date"] = end_date
    merged["parquet_resolution"] = "canonical"
    return merged


def _merge_shadow_params(
    job: Dict[str, Any],
    result: Dict[str, Any],
    model_id: str,
    use_saved_artifact: bool,
) -> Dict[str, Any]:
    jp = dict(job.get("params") or {})
    params: Dict[str, Any] = {}
    for key in _JOB_PARAM_KEYS:
        if key in jp:
            params[key] = jp[key]
    for key in _RESULT_KEYS:
        if key not in params and result.get(key):
            params[key] = result[key]
    params["model_id"] = model_id
    params["source_job_id"] = str(job.get("job_id"))
    params["use_saved_artifact"] = bool(use_saved_artifact)
    return params


def _embedded_profile(rows: Any, profile_id: str) -> Optional[Dict[str, Any]]:
    for row in rows or []:
        if str((row or {}).get("profile_id") or "") == profile_id:
            return row
    return None


def _build_plan(
    collections: Dict[str, Any],
    *,
    model_id: str,
    profile_id: Optional[str],
    prediction_set_id: Optional[str],
    source_job_id: Optional[str],
    use_saved_artifact: bool,
    reason: Optional[str],
) -> Tuple[
    Dict[str, Any],
    Dict[str, Any],
    Dict[str, Any],
    Dict[str, Any],
    Dict[str, Any],
    Dict[str, Any],
    Dict[str, Any],
]:
    model_id = str(model_id or "").strip()
    if not model_id:
        raise HTTPException(status_code=422, detail="model_id is required")
    doc = _find_model(collections, model_id)
    state = str(doc.get("state") or "research")
    if state in ("retired", "rejected"):
        raise HTTPException(
            status_code=409,
            detail=f"model {model_id} is {state}; terminal models cannot enter Shadow",
        )
    if state == "live":
        raise HTTPException(
            status_code=409,
            detail=f"model {model_id} is live; shadow profile registration is not applicable",
        )

    promotion_context = promotion_context_for_model_doc(collections, doc)
    effective = (promotion_context or {}).get("effective")
    if not effective:
        raise HTTPException(
            status_code=409,
            detail=(
                f"cannot compute promotion_context.effective for {model_id}; "
                "shadow entry requires a verifiable promotion context"
            ),
        )
    if not effective.get("passed"):
        raise HTTPException(
            status_code=409,
            detail={
                "message": (
                    "effective promotion gate is not passed; shadow entry requires "
                    "passed=true (group scope)"
                ),
                "effective_promotion": effective,
            },
        )

    job, result, warnings = _resolve_source_job(
        collections, doc, model_id, source_job_id, use_saved_artifact
    )
    index_code = str(
        (job.get("params") or {}).get("index_code")
        or doc.get("index_code")
        or ""
    ).strip()
    if not index_code:
        raise HTTPException(
            status_code=422, detail=f"cannot determine index_code for model {model_id}"
        )

    pid = _resolve_profile_id(model_id, index_code, profile_id, warnings)
    psid = _resolve_prediction_set_id(model_id, prediction_set_id)

    profiles_coll = collections.get("model_shadow_profiles")
    if profiles_coll is None:
        raise HTTPException(
            status_code=503, detail="model_shadow_profiles collection unavailable"
        )
    existing_profile = profiles_coll.find_one({"profile_id": pid})
    profile_action = "create"
    if existing_profile:
        same = (
            str(existing_profile.get("model_id") or "") == model_id
            and str(existing_profile.get("source_job_id") or "")
            == str(job.get("job_id"))
            and existing_profile.get("enabled") is not False
        )
        if not same:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": f"profile_id={pid} already exists with different binding or is disabled",
                    "profile_id": pid,
                    "model_id": existing_profile.get("model_id"),
                    "source_job_id": existing_profile.get("source_job_id"),
                    "enabled": existing_profile.get("enabled"),
                },
            )
        profile_action = "reuse"
    other_profile = profiles_coll.find_one(
        {"model_id": model_id, "enabled": {"$ne": False}}
    )
    if other_profile and str(other_profile.get("profile_id") or "") != pid:
        raise HTTPException(
            status_code=409,
            detail={
                "message": f"model {model_id} already has an enabled shadow profile",
                "profile_id": other_profile.get("profile_id"),
            },
        )
    for row in doc.get("shadow_profiles") or []:
        if (
            (row or {}).get("enabled") is not False
            and str((row or {}).get("profile_id") or "") != pid
        ):
            raise HTTPException(
                status_code=409,
                detail={
                    "message": f"model {model_id} already has an enabled embedded shadow profile",
                    "profile_id": (row or {}).get("profile_id"),
                },
            )

    sets_coll = collections.get("prediction_sets")
    if sets_coll is None:
        raise HTTPException(status_code=503, detail="prediction_sets collection unavailable")
    active_sets = list(
        sets_coll.find({"model_id": model_id, "kind": "shadow", "status": "active"})
    )
    pred_action = "create"
    if len(active_sets) > 1:
        raise HTTPException(
            status_code=409,
            detail={
                "message": (
                    f"model {model_id} has multiple active shadow prediction sets; "
                    "resolve the registry before registering a profile"
                ),
                "prediction_sets": [
                    str(s.get("prediction_set_id") or s.get("_id") or "") for s in active_sets
                ],
            },
        )
    if len(active_sets) == 1:
        existing_set = active_sets[0]
        existing_psid = str(
            existing_set.get("prediction_set_id") or existing_set.get("_id") or ""
        )
        if prediction_set_id and psid != existing_psid:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": (
                        f"model {model_id} already has active shadow prediction_set_id="
                        f"{existing_psid}"
                    ),
                    "prediction_set_id": existing_psid,
                },
            )
        psid = existing_psid
        pred_action = "reuse"
    else:
        existing_set = sets_coll.find_one({"_id": psid}) or sets_coll.find_one(
            {"prediction_set_id": psid}
        )
        if existing_set:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": f"prediction_set_id={psid} already exists",
                    "prediction_set_id": psid,
                    "status": existing_set.get("status"),
                    "kind": existing_set.get("kind"),
                },
            )

    merged = _merge_shadow_params(job, result, model_id, use_saved_artifact)
    merged = _apply_canonical_parquet_resolution(
        collections, merged, index_code, warnings
    )

    result_id = str(job.get("result_id") or result.get("result_id") or "").strip()
    transitions: List[Dict[str, Any]] = []
    if state == "research":
        if not result_id:
            raise HTTPException(
                status_code=409,
                detail="source training result_id is required to validate the model before Shadow",
            )
        transitions.append(
            {
                "from": "research",
                "to": "validated",
                "evidence": {
                    "result_id": result_id,
                    "job_id": str(job.get("job_id")),
                    "protocol": (doc.get("latest_validation") or {}).get("protocol")
                    or "training_gate",
                },
            }
        )
        transitions.append(
            {
                "from": "validated",
                "to": "shadow",
                "evidence": {
                    "profile_id": pid,
                    "prediction_set_id": psid,
                },
            }
        )
    elif state == "validated":
        transitions.append(
            {
                "from": "validated",
                "to": "shadow",
                "evidence": {
                    "profile_id": pid,
                    "prediction_set_id": psid,
                },
            }
        )
    # state == "shadow": reuse path; submit only ensures the embedded profile

    reason_text = str(reason or "").strip() or (
        f"DSH admin: register shadow profile {pid} and enter Shadow after "
        "effective promotion passed"
    )
    if len(reason_text) < 3:
        raise HTTPException(status_code=422, detail="reason must be at least 3 characters")

    spec = {
        "model_id": model_id,
        "profile_id": pid,
        "prediction_set_id": psid,
        "source_job_id": str(job.get("job_id")),
        "use_saved_artifact": bool(use_saved_artifact),
        "reason": reason_text,
    }
    plan = {
        "model_id": model_id,
        "index_code": index_code,
        "family_id": doc.get("family_id"),
        "current_state": state,
        "state_after": "shadow",
        "source_job_id": str(job.get("job_id")),
        "result_id": result_id or None,
        "artifact_uri": result.get("artifact_uri"),
        "effective_promotion": effective,
        "single_pool": promotion_context.get("single_pool"),
        "profile": {
            "profile_id": pid,
            "action": profile_action,
            "enabled": True,
        },
        "prediction_set": {
            "prediction_set_id": psid,
            "kind": "shadow",
            "status": "active",
            "action": pred_action,
        },
        "shadow_params": merged,
        "transitions": transitions,
        "reason": reason_text,
        "warnings": warnings,
    }
    return doc, job, result, spec, plan, merged, effective


def _embed_profile_into_model(
    collections: Dict[str, Any],
    model_id: str,
    profile_doc: Dict[str, Any],
) -> List[Dict[str, Any]]:
    models = collections["models"]
    doc = _find_model(collections, model_id)
    pid = str(profile_doc.get("profile_id") or "")
    entry = {
        "profile_id": pid,
        "owner_user_id": profile_doc.get("owner_user_id"),
        "visibility": profile_doc.get("visibility") or visibility_of(doc),
        "enabled": profile_doc.get("enabled") is not False,
        "source_job_id": profile_doc.get("source_job_id"),
        "created_at": profile_doc.get("created_at"),
        "updated_at": profile_doc.get("updated_at"),
    }
    rows = []
    found = False
    for row in doc.get("shadow_profiles") or []:
        if str((row or {}).get("profile_id") or "") == pid:
            rows.append({**(row or {}), **entry})
            found = True
        else:
            rows.append(row)
    if not found:
        rows.append(entry)
    query = {"model_id": model_id} if models.find_one({"model_id": model_id}) else {"_id": model_id}
    models.update_one(query, {"$set": {"shadow_profiles": rows, "updated_at": datetime.utcnow()}})
    return rows


def _prediction_set_summary(set_doc: Dict[str, Any]) -> Dict[str, Any]:
    set_id = str(set_doc.get("prediction_set_id") or set_doc.get("_id") or "")
    segments = list(set_doc.get("source_segments") or [])
    return {
        "prediction_set_id": set_id,
        "kind": set_doc.get("kind") or "shadow",
        "status": set_doc.get("status") or "active",
        "source": segments[0].get("source") if segments else set_doc.get("source"),
        "window": set_doc.get("window")
        or (segments[0].get("window") if segments else None),
        "first_trade_date": set_doc.get("first_trade_date"),
        "last_trade_date": set_doc.get("last_trade_date"),
        "date_count": int(set_doc.get("date_count") or 0),
        "prediction_count": int(set_doc.get("prediction_count") or 0),
        "source_segments": segments,
        "owner_user_id": set_doc.get("owner_user_id"),
        "visibility": set_doc.get("visibility") or "public",
    }


def _upsert_model_prediction_set_summary(
    collections: Dict[str, Any],
    model_id: str,
    set_doc: Dict[str, Any],
) -> None:
    """Keep ``models.prediction_sets`` readable immediately after registration.

    The daily health refresh owns the canonical recomputation; this only
    mirrors the newly registered active set so ``model_registry_entry`` shows
    it before the first shadow run.
    """
    models = collections["models"]
    doc = _find_model(collections, model_id)
    summary = _prediction_set_summary(set_doc)
    set_id = summary["prediction_set_id"]
    if not set_id:
        return
    rows = []
    found = False
    for row in doc.get("prediction_sets") or []:
        if str((row or {}).get("prediction_set_id") or "") == set_id:
            rows.append({**(row or {}), **summary})
            found = True
        else:
            rows.append(row)
    if not found:
        rows.append(summary)
    query = (
        {"model_id": model_id}
        if models.find_one({"model_id": model_id})
        else {"_id": model_id}
    )
    models.update_one(query, {"$set": {"prediction_sets": rows}})


def prepare_model_shadow_profile(
    user: Dict[str, Any], plan: ModelShadowProfilePlan
) -> Dict[str, Any]:
    _require_admin(user)
    user_id = str(user.get("id") or "")
    if not user_id:
        raise HTTPException(status_code=401, detail="user id missing from token")
    collections = get_ml_db_collections()
    doc, job, result, spec, preview, merged, effective = _build_plan(
        collections,
        model_id=plan.model_id,
        profile_id=plan.profile_id,
        prediction_set_id=plan.prediction_set_id,
        source_job_id=plan.source_job_id,
        use_saved_artifact=plan.use_saved_artifact,
        reason=plan.reason,
    )
    prepared = create_preparation(user_id=user_id, kind=KIND, spec=spec)
    return {
        "success": True,
        "admin_only": True,
        "prepare_id": prepared["prepare_id"],
        "spec": spec,
        "spec_hash": prepared["spec_hash"],
        "preview": preview,
        "warnings": preview.get("warnings") or [],
        "expires_at": prepared["expires_at"].isoformat() + "Z",
        "next_step": (
            "把 preview（profile_id、prediction_set_id、source_job_id、effective_promotion、"
            "状态转换与 warnings）展示给用户；用户明确确认后调用 "
            "submit_model_shadow_profile(prepare_id, confirmed=true)。"
        ),
    }


def submit_model_shadow_profile(
    user: Dict[str, Any], prepare_id: str, confirmed: bool
) -> Dict[str, Any]:
    username = _require_admin(user)
    if confirmed is not True:
        raise HTTPException(
            status_code=400,
            detail="explicit confirmation required: submit only after the user says to proceed",
        )
    user_id = str(user.get("id") or "")
    if not user_id:
        raise HTTPException(status_code=401, detail="user id missing from token")
    prepared = get_preparation(prepare_id=prepare_id, user_id=user_id, kind=KIND)
    spec = prepared.get("spec") or {}
    if compute_spec_hash(spec) != prepared.get("spec_hash"):
        raise HTTPException(status_code=409, detail="prepared spec hash mismatch")

    collections = get_ml_db_collections()
    doc, job, result, resolved_spec, plan, merged, effective = _build_plan(
        collections,
        model_id=spec.get("model_id") or "",
        profile_id=spec.get("profile_id"),
        prediction_set_id=spec.get("prediction_set_id"),
        source_job_id=spec.get("source_job_id"),
        use_saved_artifact=bool(spec.get("use_saved_artifact", True)),
        reason=spec.get("reason"),
    )
    # Fresh validation must agree with the prepared identity before any write.
    if resolved_spec.get("source_job_id") != spec.get("source_job_id"):
        raise HTTPException(
            status_code=409,
            detail="source training job changed since prepare; prepare again",
        )

    # Consume last before writes: stale/conflicting plans must not burn the id.
    consume_preparation(prepare_id=prepare_id, user_id=user_id, kind=KIND)

    now = datetime.utcnow()
    model_id = plan["model_id"]
    pid = plan["profile"]["profile_id"]
    psid = plan["prediction_set"]["prediction_set_id"]
    source_job_id = plan["source_job_id"]
    result_id = plan.get("result_id")
    actions: Dict[str, Any] = {
        "prediction_set": plan["prediction_set"]["action"],
        "shadow_profile": plan["profile"]["action"],
        "transitions": [],
    }

    model_context = _find_model(collections, model_id)
    lineage_owner = owner_user_id(model_context)
    lineage_visibility = visibility_of(model_context)
    sets_coll = collections["prediction_sets"]
    if plan["prediction_set"]["action"] == "create":
        sets_coll.insert_one(
            {
                "_id": psid,
                "prediction_set_id": psid,
                "model_id": model_id,
                "kind": "shadow",
                "status": "active",
                "model_state": plan["current_state"],
                "owner_user_id": lineage_owner,
                "visibility": lineage_visibility,
                "window": None,
                "first_trade_date": None,
                "last_trade_date": None,
                "date_count": 0,
                "prediction_count": 0,
                "schema_version": 1,
                "source": "dsh_shadow_registration",
                "notes": None,
                "created_at": now,
                "updated_at": now,
            }
        )

    profiles_coll = collections["model_shadow_profiles"]
    if plan["profile"]["action"] == "create":
        profile_doc = {
            "profile_id": pid,
            "source_job_id": source_job_id,
            "model_id": model_id,
            "index_code": plan["index_code"],
            "owner_user_id": lineage_owner,
            "visibility": lineage_visibility,
            "enabled": True,
            "params": merged,
            "created_at": now,
            "updated_at": now,
            "registered_by": username,
            "registration_source": "dsh",
            "prepare_id": prepare_id,
        }
        profiles_coll.insert_one(profile_doc)
    else:
        profile_doc = profiles_coll.find_one({"profile_id": pid}) or {}
        profile_doc = dict(profile_doc)
        profile_doc.setdefault("profile_id", pid)
        profile_doc.setdefault("source_job_id", source_job_id)
        profile_doc.setdefault("model_id", model_id)
        if lineage_owner:
            profile_doc.setdefault("owner_user_id", lineage_owner)
        if lineage_visibility and "visibility" not in profile_doc:
            profile_doc["visibility"] = lineage_visibility
        profile_doc.setdefault("enabled", True)
        profile_doc.setdefault("created_at", now)
        profile_doc["updated_at"] = now

    actor = f"dsh:{username}"
    reason = spec.get("reason") or plan["reason"]
    models_coll = collections["models"]
    current_state = str(_find_model(collections, model_id).get("state") or "research")

    if current_state == "research":
        single_pool = plan.get("single_pool") or {}
        metrics = {
            key: single_pool.get(key)
            for key in ("model_mean_ic", "baseline_mean_ic", "permutation_p", "fold_count")
            if single_pool.get(key) is not None
        }
        metrics["passed_pool_count"] = effective.get("passed_pool_count")
        metrics["required_pools"] = effective.get("required_pools")
        evidence = {
            "result_id": result_id,
            "job_id": source_job_id,
            "protocol": "training_gate",
            "verdict": "pass",
            "metrics": metrics,
            "profile_id": pid,
            "prediction_set_id": psid,
            "registered_via": "dsh",
            "prepare_id": prepare_id,
        }
        transition_model(
            models_coll,
            model_id,
            "validated",
            actor=actor,
            reason=reason,
            evidence=evidence,
            expected_state="research",
            shadow_profiles=profiles_coll,
        )
        actions["transitions"].append({"from": "research", "to": "validated"})
        current_state = "validated"

    _embed_profile_into_model(collections, model_id, profile_doc)

    if current_state == "validated":
        transition_model(
            models_coll,
            model_id,
            "shadow",
            actor=actor,
            reason=reason,
            evidence={
                "profile_id": pid,
                "prediction_set_id": psid,
                "job_id": source_job_id,
                "result_id": result_id,
                "registered_via": "dsh",
                "prepare_id": prepare_id,
            },
            expected_state="validated",
            shadow_profiles=profiles_coll,
        )
        actions["transitions"].append({"from": "validated", "to": "shadow"})
    elif current_state == "shadow":
        # Reuse/idempotent path: make sure flags reflect the enabled profile.
        fresh = _find_model(collections, model_id)
        flags = dict(fresh.get("state_flags") or {})
        flags["shadow_enabled"] = True
        flags["shadow_profile_any"] = True
        models_coll.update_one(
            {"_id": fresh.get("_id", model_id)},
            {"$set": {"state_flags": flags, "updated_at": datetime.utcnow()}},
        )

    set_doc = (
        sets_coll.find_one({"prediction_set_id": psid}, {"_id": 0})
        or sets_coll.find_one({"_id": psid}, {"_id": 0})
        or {
            "prediction_set_id": psid,
            "model_id": model_id,
            "kind": "shadow",
            "status": "active",
            "source": "dsh_shadow_registration",
            "date_count": 0,
            "prediction_count": 0,
        }
    )
    _upsert_model_prediction_set_summary(collections, model_id, set_doc)

    updated = _find_model(collections, model_id)
    return {
        "success": True,
        "admin_only": True,
        "prepare_id": prepare_id,
        "model_id": model_id,
        "state": updated.get("state"),
        "profile_id": pid,
        "prediction_set_id": psid,
        "source_job_id": source_job_id,
        "result_id": result_id,
        "effective_promotion": effective,
        "actions": actions,
        "shadow_profile": {
            "profile_id": pid,
            "enabled": True,
            "source_job_id": source_job_id,
            "index_code": plan["index_code"],
        },
        "next_step": (
            "用 model_registry_entry(model_id) 复核 shadow_profiles / prediction_sets / "
            "state；模型预测由工作日 20:00 的 shadow_loop 生成，之后 health 才会更新。"
        ),
    }
