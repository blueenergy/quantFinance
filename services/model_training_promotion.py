"""Walk-forward promotion: single index pool vs multi-pool group (recipe-matched jobs)."""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Dict, List, Optional, Sequence

PROMOTION_MIN_WALK_FORWARD_FOLDS = 3
PROMOTION_MIN_UNIVERSES = 2
PROMOTION_PERMUTATION_P = 0.05

log = logging.getLogger(__name__)


def _normalized_feature_names(params: Dict[str, Any]) -> Optional[List[str]]:
    value = params.get("feature_names")
    if value is None:
        return None
    if isinstance(value, str):
        return [value]
    try:
        return sorted({str(item) for item in value})
    except TypeError:
        return [str(value)]


def recipe_fingerprint(params: Dict[str, Any], *, code_version: Optional[str] = None) -> str:
    """Stable key for jobs that share training recipe (not per-pool artifact_hash).

    Includes feature_names (order-insensitive) and normalized label_col so two
    jobs with different feature sets cannot be merged into one promotion group.
    Raw model_params are intentionally excluded: equivalent configs can carry
    extra default keys from different API paths.
    """
    payload = {
        "model_kind": params.get("model_kind"),
        "train_days": params.get("train_days"),
        "test_days": params.get("test_days"),
        "purge_days": params.get("purge_days"),
        "label_col": params.get("label_col") or "label_fwd_20d",
        "feature_names": _normalized_feature_names(params),
        "code_version": code_version or params.get("code_version"),
    }
    blob = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _model_mean_ic_from_folds(fold_reports: Sequence[Dict[str, Any]]) -> Optional[float]:
    vals: List[float] = []
    for fold in fold_reports or []:
        model = fold.get("model") if isinstance(fold, dict) else None
        if not isinstance(model, dict):
            continue
        ic = model.get("mean_ic")
        if ic is not None:
            try:
                vals.append(float(ic))
            except (TypeError, ValueError):
                continue
    if not vals:
        return None
    return sum(vals) / len(vals)


def _baseline_mean_ic(result: Dict[str, Any]) -> Optional[float]:
    promo = result.get("promotion") or {}
    if promo.get("baseline_mean_ic") is not None:
        return float(promo["baseline_mean_ic"])
    baseline = result.get("baseline_ic") or {}
    if baseline.get("mean_ic") is not None:
        return float(baseline["mean_ic"])
    if promo.get("baseline") is not None:
        return float(promo["baseline"])
    return None


def evaluate_single_pool_promotion(result: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Per-index gates (walk-forward, IC vs baseline, permutation); ignores universe_count."""
    if not result:
        return {"passed": False, "reason": "no_result", "scope": "single_pool"}
    fold_reports = result.get("fold_reports") or []
    model_folds = [f.get("model") for f in fold_reports if isinstance(f, dict) and f.get("model")]
    if len(model_folds) < PROMOTION_MIN_WALK_FORWARD_FOLDS:
        return {
            "passed": False,
            "reason": "insufficient_walk_forward_folds",
            "scope": "single_pool",
            "fold_count": len(model_folds),
        }
    model_mean = _model_mean_ic_from_folds(fold_reports)
    if model_mean is None:
        return {"passed": False, "reason": "no_ic", "scope": "single_pool"}
    baseline_mean = _baseline_mean_ic(result)
    if baseline_mean is None:
        baseline_mean = 0.0
    if model_mean <= 0 or model_mean < baseline_mean:
        return {
            "passed": False,
            "reason": "ic_below_baseline",
            "scope": "single_pool",
            "model_mean_ic": model_mean,
            "baseline_mean_ic": baseline_mean,
            "fold_count": len(model_folds),
        }
    perm_p = result.get("permutation_p")
    try:
        perm_val = float(perm_p) if perm_p is not None else 1.0
    except (TypeError, ValueError):
        perm_val = 1.0
    if perm_val > PROMOTION_PERMUTATION_P:
        return {
            "passed": False,
            "reason": "permutation_failed",
            "scope": "single_pool",
            "p_value": perm_val,
            "model_mean_ic": model_mean,
            "baseline_mean_ic": baseline_mean,
            "fold_count": len(model_folds),
        }
    return {
        "passed": True,
        "reason": "passed",
        "scope": "single_pool",
        "model_mean_ic": model_mean,
        "baseline_mean_ic": baseline_mean,
        "permutation_p": perm_val,
        "fold_count": len(model_folds),
    }


def _effective_promotion(
    single_pool: Dict[str, Any],
    group: Dict[str, Any],
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """One authoritative read field for UI/DSH/registry.

    Dual-pool promotion and Shadow entry use the group result; single-pool
    diagnostics stay available in ``single_pool``. Historical
    ``result.promotion`` is a training-time snapshot and never consulted here.
    """
    group_passed = bool(group.get("passed"))
    single_passed = bool(single_pool.get("passed"))
    if group_passed:
        passed = True
        reason = "passed"
        scope = "group"
    elif not single_passed:
        passed = False
        reason = str(single_pool.get("reason") or "unknown")
        scope = "single_pool"
    else:
        passed = False
        reason = "insufficient_universes"
        scope = "group"
    return {
        "passed": passed,
        "reason": reason,
        "scope": scope,
        "index_code": params.get("index_code"),
        "single_pool_passed": single_passed,
        "single_pool_reason": single_pool.get("reason"),
        "group_passed": group_passed,
        "group_reason": "passed" if group_passed else "insufficient_universes",
        "passed_pool_count": int(group.get("passed_pool_count") or 0),
        "required_pools": int(group.get("required_pools") or PROMOTION_MIN_UNIVERSES),
    }


def _member_summary(job: Dict[str, Any], result: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    params = job.get("params") or {}
    single = evaluate_single_pool_promotion(result)
    return {
        "job_id": job.get("job_id"),
        "index_code": params.get("index_code"),
        "name": job.get("name"),
        "status": job.get("status"),
        "single_pool": single,
        "model_kind": params.get("model_kind") or (result or {}).get("model_kind"),
        "snapshot_id": params.get("snapshot_id") or (result or {}).get("snapshot_id"),
    }


def build_promotion_context(
    job: Dict[str, Any],
    result: Optional[Dict[str, Any]],
    sibling_jobs: Sequence[Dict[str, Any]],
    sibling_results: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    params = job.get("params") or {}
    code_version = (result or {}).get("code_version")
    fingerprint = recipe_fingerprint(params, code_version=code_version)
    single_pool = evaluate_single_pool_promotion(result)

    members: List[Dict[str, Any]] = []
    seen_indices: set[str] = set()
    for member_job in sibling_jobs:
        jid = member_job.get("job_id")
        if not jid:
            continue
        member_result = sibling_results.get(jid)
        summary = _member_summary(member_job, member_result)
        idx = summary.get("index_code")
        if idx in seen_indices:
            continue
        seen_indices.add(idx)
        members.append(summary)

    members.sort(key=lambda m: (str(m.get("index_code") or ""), str(m.get("job_id") or "")))

    passed_members = [m for m in members if m.get("single_pool", {}).get("passed")]
    passed_index_codes = sorted({str(m.get("index_code")) for m in passed_members if m.get("index_code")})
    passed_pool_count = len(passed_index_codes)
    group_passed = passed_pool_count >= PROMOTION_MIN_UNIVERSES
    group = {
        "passed": group_passed,
        "required_pools": PROMOTION_MIN_UNIVERSES,
        "passed_pool_count": passed_pool_count,
        "passed_index_codes": passed_index_codes,
        "recipe_fingerprint": fingerprint,
        "members": members,
    }

    return {
        "effective": _effective_promotion(single_pool, group, params),
        "single_pool": single_pool,
        "group": group,
    }


def find_recipe_sibling_jobs(
    collections: Dict[str, Any],
    *,
    user_id: str,
    fingerprint: str,
    code_version: Optional[str],
    limit: int = 80,
) -> List[Dict[str, Any]]:
    """Completed jobs for user with same recipe fingerprint (may include multiple index_code)."""
    jobs_coll = collections["model_training_jobs"]
    results_coll = collections["model_training_results"]
    cursor = (
        jobs_coll.find(
            {"user_id": user_id, "status": "completed", "result_id": {"$exists": True, "$ne": None}},
            {"_id": 0},
        )
        .sort("created_at", -1)
        .limit(limit)
    )
    matched: List[Dict[str, Any]] = []
    for doc in cursor:
        params = doc.get("params") or {}
        result_id = doc.get("result_id")
        result = results_coll.find_one({"result_id": result_id}, {"_id": 0}) if result_id else None
        cv = (result or {}).get("code_version")
        fp = recipe_fingerprint(params, code_version=cv)
        if fp == fingerprint:
            matched.append(doc)
    return matched


def promotion_context_for_job(
    collections: Dict[str, Any],
    *,
    user_id: str,
    job: Dict[str, Any],
    result: Optional[Dict[str, Any]] = None,
    cache: Optional[Dict[Any, Any]] = None,
) -> Dict[str, Any]:
    """Build promotion context for one job, optionally caching sibling scans.

    ``cache`` is a per-request dict keyed by ``(user_id, fingerprint, code_version)``
    holding ``(siblings, sibling_results)`` so registry list endpoints do not
    re-scan jobs for every model.
    """
    if result is None:
        result_id = job.get("result_id")
        if result_id:
            result = collections["model_training_results"].find_one(
                {"result_id": result_id}, {"_id": 0}
            )
    params = job.get("params") or {}
    code_version = (result or {}).get("code_version")
    fingerprint = recipe_fingerprint(params, code_version=code_version)
    cache_key = (str(user_id), fingerprint, str(code_version))
    cached = cache.get(cache_key) if cache is not None else None
    if cached is not None:
        cached_siblings, cached_results = cached
        siblings = list(cached_siblings)
        sibling_results = dict(cached_results)
    else:
        siblings = find_recipe_sibling_jobs(
            collections,
            user_id=str(user_id),
            fingerprint=fingerprint,
            code_version=code_version,
        )
        sibling_results = {}
        for sib in siblings:
            rid = sib.get("result_id")
            if not rid:
                continue
            doc = collections["model_training_results"].find_one({"result_id": rid}, {"_id": 0})
            if doc and sib.get("job_id"):
                sibling_results[str(sib["job_id"])] = doc
        if cache is not None:
            cache[cache_key] = (list(siblings), dict(sibling_results))
    job_id = str(job.get("job_id") or "")
    if not any(str(j.get("job_id")) == job_id for j in siblings):
        siblings = [job] + [j for j in siblings if str(j.get("job_id")) != job_id]
    if result is not None and job_id:
        sibling_results.setdefault(job_id, result)
    return build_promotion_context(job, result, siblings, sibling_results)


def _resolve_linked_job(
    collections: Dict[str, Any], doc: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    jobs_coll = collections.get("model_training_jobs")
    if jobs_coll is None:
        return None
    job_ids: List[str] = []
    gate = doc.get("operational_gate") or {}
    if gate.get("job_id"):
        job_ids.append(str(gate["job_id"]))
    for key in ("training_jobs", "artifacts"):
        for item in doc.get(key) or []:
            if isinstance(item, dict) and item.get("job_id"):
                jid = str(item["job_id"])
                if jid not in job_ids:
                    job_ids.append(jid)
    for jid in job_ids:
        job = jobs_coll.find_one({"job_id": jid}, {"_id": 0})
        if job:
            return job
    return None


def promotion_context_for_model_doc(
    collections: Dict[str, Any],
    doc: Optional[Dict[str, Any]],
    *,
    cache: Optional[Dict[Any, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Resolve a model registry document's linked training job and build context."""
    if not doc or collections.get("model_training_jobs") is None:
        return None
    if collections.get("model_training_results") is None:
        return None
    try:
        job = _resolve_linked_job(collections, doc)
        if not job:
            return None
        user_id = job.get("user_id")
        if not user_id:
            owners = doc.get("owner_user_ids") or []
            user_id = owners[0] if owners else None
        if not user_id:
            return None
        return promotion_context_for_job(
            collections,
            user_id=str(user_id),
            job=job,
            cache=cache,
        )
    except Exception:
        log.warning("failed to build promotion context for model %s", doc.get("model_id"), exc_info=True)
        return None
