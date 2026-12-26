"""Read-only DSH-facing tools for the model factory.

Surfaces the existing quant_ml training jobs / results / promotion context /
registry and dataset snapshots as narrow, user-scoped payloads. Nothing here
writes to Mongo or creates training jobs; quota checks only read usage.

Canonical feature registries and gate thresholds live in quant-model-platform
(``dataset/features.py`` and ``protocol.py``); the copies below are kept in
sync with those constants for validation and for the MCP options tool.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder

from db import get_data_db, get_db_collections
from services.model_training_promotion import (
    PROMOTION_MIN_UNIVERSES,
    PROMOTION_MIN_WALK_FORWARD_FOLDS,
    PROMOTION_PERMUTATION_P,
    promotion_context_for_job,
    promotion_context_for_model_doc,
)
from services.model_visibility import can_view, find_model_doc
from services.module_registry import quota_profile
from services.quota_manager import QuotaManager

MODULE_KEY = "model-training"

UNIVERSES = [
    {"value": "hs300", "label": "沪深300"},
    {"value": "a500", "label": "中证A500"},
    {"value": "csi1000", "label": "中证1000"},
    {"value": "csi2000", "label": "中证2000"},
]
MODEL_KINDS = [
    {"value": "rule_baseline", "label": "规则基线（等权 z-score 均值）"},
    {"value": "ridge", "label": "Ridge"},
    {"value": "elasticnet", "label": "ElasticNet"},
    {"value": "lightgbm", "label": "LightGBM"},
]
DATA_SOURCES = [
    {"value": "synthetic", "label": "合成数据（仅验证管道，不能作为研究结论）"},
    {"value": "production_scores", "label": "生产数据面板（PIT）"},
]

#: ``quant-model-platform/quant_model_platform/protocol.py``
LABEL_HORIZON_DAYS = 20
MIN_PURGE_DAYS = LABEL_HORIZON_DAYS + 1
MAX_PURGE_DAYS = 60
PROMOTION_FDR_ALPHA = 0.05
DEFAULT_SLIPPAGE_BPS = 10.0
EXECUTION_PRICE = "next_open"
ALLOWED_LABELS = ("label_fwd_20d",)

GATES = {
    "min_walk_forward_folds": PROMOTION_MIN_WALK_FORWARD_FOLDS,
    "min_universes": PROMOTION_MIN_UNIVERSES,
    "permutation_p_max": PROMOTION_PERMUTATION_P,
    "fdr_alpha": PROMOTION_FDR_ALPHA,
    "label_horizon_days": LABEL_HORIZON_DAYS,
    "min_effective_purge_days": MIN_PURGE_DAYS,
    "max_purge_days": MAX_PURGE_DAYS,
    "default_slippage_bps": DEFAULT_SLIPPAGE_BPS,
    "execution_price": EXECUTION_PRICE,
}

TRAINING_DEFAULTS = {
    "index_code": "csi1000",
    "model_kind": "ridge",
    "data_source": "synthetic",
    "train_days": 60,
    "test_days": 20,
    "purge_days": 60,
    "label_col": "label_fwd_20d",
}

GATE_REASON_HINTS = {
    "insufficient_walk_forward_folds": "有效 walk-forward 折数 < 3；检查日期跨度与 train/test/purge 窗口。",
    "no_ic": "没有任何折产出有效 mean_ic；通常是折被跳过、标签/特征全缺或日期范围无可用样本。",
    "ic_below_baseline": "模型 mean_ic ≤ 0 或低于规则基线；先逐折对比基线，再判断过拟合/特征/正则。",
    "insufficient_universes": "单池已通过，但双池晋升要求 ≥2 个指数池同 recipe 通过；补另一指数池任务。",
    "permutation_failed": "OOS 置换检验 p > 0.05；证据不足，不要在同一数据上反复调参直到显著。",
    "passed": "effective.passed=true 且 scope=group 表示双池晋升通过，可进入 Shadow 流程。",
    "legacy_gate_unverified": "旧任务结果缺少 fold_reports/permutation_p 且旧字段为 insufficient_universes；需重训校验。",
}

#: ``quant-model-platform/quant_model_platform/dataset/features.py``
FEATURE_SETS: Dict[str, List[str]] = {
    "legacy": [
        "growth_score",
        "cycle_score",
        "value_score",
        "quality_score",
        "momentum_20d",
        "momentum_60d",
        "volatility_20d",
        "turnover_20d",
        "log_market_cap",
        "pe_ttm",
        "pb",
        "roe",
        "revenue_yoy",
        "profit_yoy",
        "analyst_rev_60d",
        "analyst_rev_fy2_60d",
        "unlock_overhang_60d",
        "cyq_conc",
        "cyq_skew",
    ],
    "raw": [
        "momentum_20d",
        "momentum_60d",
        "volatility_20d",
        "reversal_5d",
        "low_vol_60d",
        "turnover_20d",
        "log_market_cap",
        "analyst_rev_60d",
        "analyst_rev_fy2_60d",
        "unlock_overhang_60d",
        "cyq_conc",
        "cyq_skew",
    ],
}

_FEATURE_NAME_RE = r"^[A-Za-z_][A-Za-z0-9_]{0,63}$"
_MODEL_PARAM_RULES: Dict[str, Dict[str, str]] = {
    "ridge": {"alpha": "positive"},
    "elasticnet": {"alpha": "positive", "l1_ratio": "unit"},
    "lightgbm": {
        "num_leaves": "positive_int",
        "learning_rate": "unit_positive",
        "num_boost_round": "positive_int",
        "min_data_in_leaf": "positive_int",
        "feature_fraction": "unit_positive",
        "bagging_fraction": "unit_positive",
        "bagging_freq": "nonnegative_int",
        "lambda_l1": "nonnegative",
        "lambda_l2": "nonnegative",
        "max_depth": "signed_int",
        "min_split_gain": "nonnegative",
        "subsample": "unit_positive",
        "colsample_bytree": "unit_positive",
    },
}

_MAX_FEATURES = 100
_MAX_MODEL_PARAMS = 30


def _clean_number(value: Any) -> float:
    import math

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("must be finite")
    return number


def normalize_feature_names(value: Optional[Sequence[str]]) -> Optional[List[str]]:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)):
        raise ValueError("feature_names must be a list of strings")
    if len(value) > _MAX_FEATURES:
        raise ValueError(f"feature_names supports at most {_MAX_FEATURES} entries")
    import re

    out: List[str] = []
    seen: set[str] = set()
    for raw in value:
        name = str(raw or "").strip()
        if not re.fullmatch(_FEATURE_NAME_RE, name):
            raise ValueError(f"invalid feature name: {raw!r}")
        if name in seen:
            raise ValueError(f"duplicate feature name: {name}")
        seen.add(name)
        out.append(name)
    if not out:
        raise ValueError("feature_names must not be empty when provided")
    return out


def normalize_model_params(model_kind: str, value: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("model_params must be an object")
    kind = str(model_kind or "ridge").strip()
    if kind == "rule_baseline":
        if value:
            raise ValueError("rule_baseline does not accept model_params")
        return None
    rules = _MODEL_PARAM_RULES.get(kind, {})
    if not rules:
        raise ValueError(f"unknown model_kind: {kind}")
    if len(value) > _MAX_MODEL_PARAMS:
        raise ValueError(f"model_params supports at most {_MAX_MODEL_PARAMS} keys")
    out: Dict[str, Any] = {}
    for key, raw in value.items():
        name = str(key or "").strip()
        if name not in rules:
            allowed = ", ".join(sorted(rules))
            raise ValueError(f"unsupported model_params key for {kind}: {name!r} (allowed: {allowed})")
        rule = rules[name]
        if rule in ("positive", "unit", "unit_positive", "nonnegative"):
            number = _clean_number(raw)
            if rule == "positive" and number <= 0:
                raise ValueError(f"{name} must be > 0")
            if rule == "unit" and not (0 <= number <= 1):
                raise ValueError(f"{name} must be in [0, 1]")
            if rule == "unit_positive" and not (0 < number <= 1):
                raise ValueError(f"{name} must be in (0, 1]")
            if rule == "nonnegative" and number < 0:
                raise ValueError(f"{name} must be >= 0")
            out[name] = number
        else:
            number = _clean_number(raw)
            if not number.is_integer():
                raise ValueError(f"{name} must be an integer")
            integer = int(number)
            if rule == "positive_int" and integer <= 0:
                raise ValueError(f"{name} must be > 0")
            if rule == "nonnegative_int" and integer < 0:
                raise ValueError(f"{name} must be >= 0")
            out[name] = integer
    return out or None


def _quota_state(user: Dict[str, Any]) -> Dict[str, Any]:
    profile = quota_profile(user, MODULE_KEY)
    limit = int(profile.get("limit") or 0)
    state: Dict[str, Any] = {
        "limit": limit,
        "period": profile.get("period") or "week",
        "subscribed": bool(profile.get("subscribed")),
        "used": None,
        "remaining": None,
    }
    if limit <= 0:
        return state
    user_id = str(user.get("id") or user.get("_id") or "")
    if not user_id:
        return state
    try:
        remaining = QuotaManager(get_db_collections()).get_remaining_feature_weekly_quota(
            user_id, f"module:{MODULE_KEY}", limit
        )
    except Exception:
        return state
    state["used"] = max(0, limit - int(remaining))
    state["remaining"] = int(remaining)
    return state


def production_data_availability() -> Dict[str, Any]:
    """Latest/earliest accessible production training dates for plan selection.

    Best-effort read-only metadata; failures return ``available=False`` instead
    of breaking the options tool.
    """
    out: Dict[str, Any] = {
        "available": False,
        "latest_trade_date": None,
        "calendar_start_date": None,
        "calendar_end_date": None,
    }
    try:
        data_db = get_data_db()
        latest = data_db["volume_price"].find_one(
            {}, {"trade_date": 1}, sort=[("trade_date", -1)]
        )
        if latest and latest.get("trade_date"):
            out["latest_trade_date"] = str(latest["trade_date"])
        calendar = data_db["trade_calendar"]
        first = calendar.find_one(
            {"exchange": "SSE", "is_open": {"$in": [1, "1"]}},
            {"trade_date": 1},
            sort=[("trade_date", 1)],
        )
        last = calendar.find_one(
            {"exchange": "SSE", "is_open": {"$in": [1, "1"]}},
            {"trade_date": 1},
            sort=[("trade_date", -1)],
        )
        if first and first.get("trade_date"):
            out["calendar_start_date"] = str(first["trade_date"])
        if last and last.get("trade_date"):
            out["calendar_end_date"] = str(last["trade_date"])
        out["available"] = bool(out["latest_trade_date"] or out["calendar_start_date"])
    except Exception:
        pass
    return out


def count_active_jobs(collections: Dict[str, Any], user_id: str) -> int:
    jobs = collections.get("model_training_jobs")
    if jobs is None:
        return 0
    try:
        return int(
            jobs.count_documents(
                {
                    "user_id": str(user_id or ""),
                    "status": {"$in": ["pending", "running"]},
                }
            )
        )
    except Exception:
        return 0


def build_options_payload(
    user: Dict[str, Any],
    *,
    data_availability: Optional[Dict[str, Any]] = None,
    active_jobs: Optional[int] = None,
) -> Dict[str, Any]:
    return jsonable_encoder(
        {
            "success": True,
            "readonly": True,
            "attributed_to": user.get("username"),
            "quota": _quota_state(user),
            "universes": UNIVERSES,
            "model_kinds": MODEL_KINDS,
            "data_sources": DATA_SOURCES,
            "training_defaults": TRAINING_DEFAULTS,
            "dsh_creation": {
                "supported": True,
                "default_data_source": "production_scores",
                "default_windows": {"train_days": 60, "test_days": 20, "purge_days": 60},
                "max_running_jobs": 2,
                "active_jobs": active_jobs,
                "min_folds_required": PROMOTION_MIN_WALK_FORWARD_FOLDS,
                "min_dates_formula": "train_days + max(purge_days, 21) + 3 * test_days",
                "synthetic_accepted": False,
                "tools": [
                    "prepare_model_training_job",
                    "submit_model_training_job",
                ],
            },
            "production_data_availability": data_availability or {},
            "gates": GATES,
            "gate_reason_hints": GATE_REASON_HINTS,
            "promotion_contract": {
                "authoritative_field": "promotion_context.effective",
                "single_pool_field": "promotion_context.single_pool",
                "group_field": "promotion_context.group",
                "group_min_universes": PROMOTION_MIN_UNIVERSES,
                "legacy_field": "result.promotion",
                "note": (
                    "Dual-pool promotion and Shadow entry use promotion_context.effective "
                    "(group gate). result.promotion is a legacy training-time snapshot "
                    "and must not be used as the promotion verdict."
                ),
                "model_id_naming": (
                    "Include index_code in model_id and family_id, one model_id per "
                    "index/pool artifact; never share one model_id across pools."
                ),
            },
            "allowed_labels": list(ALLOWED_LABELS),
            "shadow_registration": {
                "admin_only": True,
                "tools": [
                    "prepare_model_shadow_profile",
                    "submit_model_shadow_profile",
                ],
                "requires_effective_passed": True,
                "requires_source_artifact": True,
                "creates": [
                    "prediction_sets(kind=shadow,status=active)",
                    "model_shadow_profiles(enabled=true)",
                ],
                "transitions": "research -> validated -> shadow (audited); or validated -> shadow",
                "prediction_timing": (
                    "weekday 20:00 shadow_loop; verify with model_registry_entry "
                    "after the run"
                ),
            },
            "feature_sets": FEATURE_SETS,
            "limits": {
                "train_days": {"min": 5, "max": 500},
                "test_days": {"min": 1, "max": 120},
                "purge_days": {"min": 0, "max": 120, "effective_min": MIN_PURGE_DAYS},
                "feature_names_max": _MAX_FEATURES,
                "model_params_max_keys": _MAX_MODEL_PARAMS,
            },
            "model_param_rules": _MODEL_PARAM_RULES,
            "model_param_notes": {
                "ridge": "alpha 默认 1.0",
                "elasticnet": "alpha 默认 0.01，l1_ratio 默认 0.5",
                "lightgbm": "num_leaves 默认 31，learning_rate 默认 0.05，num_boost_round 默认 50",
            },
        }
    )


def _serialize_job_summary(job: Dict[str, Any], result: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    params = dict(job.get("params") or {})
    promotion = _single_pool_promotion(result)
    return {
        "job_id": job.get("job_id"),
        "name": job.get("name"),
        "status": job.get("status"),
        "created_at": job.get("created_at"),
        "completed_at": job.get("completed_at"),
        "result_id": job.get("result_id"),
        "error_message": job.get("error_message"),
        "params": params,
        "promotion": promotion,
    }


def _single_pool_promotion(result: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    from services.model_training_promotion import evaluate_single_pool_promotion

    return evaluate_single_pool_promotion(result)


def list_training_jobs(
    collections: Dict[str, Any],
    user_id: str,
    *,
    status: Optional[str] = None,
    index_code: Optional[str] = None,
    limit: int = 20,
) -> Dict[str, Any]:
    query: Dict[str, Any] = {"user_id": str(user_id)}
    if status:
        query["status"] = status
    if index_code:
        query["params.index_code"] = index_code
    jobs_coll = collections["model_training_jobs"]
    results_coll = collections["model_training_results"]
    rows: List[Dict[str, Any]] = []
    cursor = jobs_coll.find(query, {"_id": 0}).sort("created_at", -1).limit(limit)
    for job in cursor:
        if str(job.get("user_id") or "") != str(user_id):
            continue
        result = None
        result_id = job.get("result_id")
        if result_id:
            result = results_coll.find_one({"result_id": result_id}, {"_id": 0})
        rows.append(_serialize_job_summary(job, result))
    return jsonable_encoder(
        {
            "success": True,
            "readonly": True,
            "total": len(rows),
            "jobs": rows,
        }
    )


def _registry_payload(doc: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(doc)
    out.pop("_id", None)
    runs = list(out.get("validation_runs") or [])
    if len(runs) > 20:
        out["validation_runs"] = runs[-20:]
    return out


def _find_user_job(collections: Dict[str, Any], user_id: str, job_id: str) -> Optional[Dict[str, Any]]:
    job = collections["model_training_jobs"].find_one(
        {"job_id": job_id, "user_id": str(user_id)}, {"_id": 0}
    )
    if not job or str(job.get("user_id") or "") != str(user_id):
        return None
    return job


def get_training_result(
    collections: Dict[str, Any],
    user_id: str,
    job_id: str,
    *,
    include_folds: bool = True,
) -> Dict[str, Any]:
    job = _find_user_job(collections, user_id, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="training job not found")
    job = dict(job)
    job.pop("user_id", None)
    params = dict(job.get("params") or {})
    result_doc: Optional[Dict[str, Any]] = None
    result_id = job.get("result_id")
    if result_id:
        result_doc = collections["model_training_results"].find_one(
            {"result_id": result_id}, {"_id": 0}
        )
    result_payload: Optional[Dict[str, Any]] = None
    if result_doc is not None:
        result_payload = dict(result_doc)
        if not include_folds and "fold_reports" in result_payload:
            folds = result_payload.pop("fold_reports") or []
            result_payload["fold_count"] = len(folds)
    promotion_context = None
    try:
        promotion_context = promotion_context_for_job(
            collections,
            user_id=str(user_id),
            job=job,
            result=result_doc,
        )
    except Exception:
        promotion_context = None
    registry = None
    model_id = str(params.get("model_id") or "").strip()
    if model_id:
        reg = find_model_doc(collections.get("models"), model_id)
        if reg is not None and not can_view(reg, user_id=user_id):
            # Another user's private model: the job is visible, the registry
            # entry is not.
            reg = None
        if reg is not None:
            registry = _registry_payload(reg)
    return jsonable_encoder(
        {
            "success": True,
            "readonly": True,
            "job": job,
            "result": result_payload,
            "promotion_context": promotion_context,
            "registry": registry,
        }
    )


def get_registry_entry(
    collections: Dict[str, Any],
    user_id: str,
    model_id: str,
    *,
    is_admin: bool = False,
) -> Dict[str, Any]:
    model_id = str(model_id or "").strip()
    if not model_id:
        raise HTTPException(status_code=404, detail="model not found")
    doc = find_model_doc(collections.get("models"), model_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="model not found")
    if not is_admin:
        if not can_view(doc, user_id=user_id):
            # Keep the legacy owner-via-training-job escape hatch for
            # documents that predate ownership backfill.
            owned = collections["model_training_jobs"].find_one(
                {"user_id": str(user_id), "params.model_id": model_id}, {"_id": 0}
            )
            if not owned:
                raise HTTPException(status_code=404, detail="model not found")
    promotion_context = promotion_context_for_model_doc(collections, doc)
    payload = _registry_payload(doc)
    payload["effective_promotion"] = (
        promotion_context.get("effective") if promotion_context else None
    )
    payload["promotion_context"] = promotion_context
    return jsonable_encoder(
        {
            "success": True,
            "readonly": True,
            "model": payload,
        }
    )


def _serialize_snapshot_row(doc: Dict[str, Any]) -> Dict[str, Any]:
    created = doc.get("created_at")
    if hasattr(created, "isoformat"):
        created_at = created.isoformat() + "Z"
    else:
        created_at = created
    parquet_path = doc.get("parquet_path") or doc.get("parquet_uri")
    path = str(parquet_path).strip() if parquet_path else None
    return {
        "snapshot_id": doc.get("snapshot_id"),
        "index_code": doc.get("index_code"),
        "start_date": doc.get("start_date"),
        "end_date": doc.get("end_date"),
        "row_count": doc.get("row_count"),
        "parquet_path": path,
        "created_at": created_at,
    }


def list_dataset_snapshots_payload(
    collections: Dict[str, Any],
    *,
    index_code: Optional[str] = None,
    limit: int = 50,
) -> Dict[str, Any]:
    query: Dict[str, Any] = {"snapshot_id": {"$exists": True, "$ne": None}}
    if index_code:
        query["index_code"] = index_code
    cursor = (
        collections["dataset_manifests"]
        .find(query, {"_id": 0})
        .sort("created_at", -1)
        .limit(limit)
    )
    rows: List[Dict[str, Any]] = []
    for doc in cursor:
        row = _serialize_snapshot_row(doc)
        if row.get("snapshot_id") and row.get("parquet_path"):
            rows.append(row)
    return jsonable_encoder({"success": True, "readonly": True, "snapshots": rows})
