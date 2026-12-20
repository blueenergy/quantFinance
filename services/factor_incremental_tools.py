"""DSH-facing factor incremental A/B tools (two-stage prepare/submit).

The actual paired walk-forward experiment runs in ``quant-model-trainer`` via
``quant_ml.factor_incremental_jobs``. This module only validates, stores a
prepared spec, enqueues the job and reads results back.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from fastapi import HTTPException
from pydantic import BaseModel, Field, field_validator, model_validator

from db import get_data_db, get_db_collections, get_ml_db_collections
from services.model_training_tools import FEATURE_SETS
from services.module_registry import (
    consume_module_quota,
    quota_profile,
    require_module_quota,
)
from services.quota_manager import QuotaManager
from services.research_preparations import (
    compute_spec_hash,
    consume_preparation,
    create_preparation,
    get_preparation,
)

MODULE_KEY = "factor-incremental"
KIND = "factor_incremental"
MAX_YEARS = 8
MAX_RUNNING_JOBS = 1
RUNNING_STATUSES = ("pending", "running")
MIN_FOLDS_REQUIRED = 3
MIN_PURGE_DAYS = 21
MAX_CANDIDATES = 20
MAX_BASELINE = 30

INDEX_CODES = ["hs300", "a500", "csi1000", "csi2000"]
RAW_FEATURES = list(FEATURE_SETS["raw"])
RAW_FEATURE_SET = set(RAW_FEATURES)
DEFAULT_BASELINE_FEATURES = [
    "momentum_20d",
    "momentum_60d",
    "volatility_20d",
    "turnover_20d",
    "log_market_cap",
]
DEFAULT_SPEC = {
    "index_code": "csi1000",
    "feature_set": "raw",
    "baseline_features": DEFAULT_BASELINE_FEATURES,
    "train_days": 500,
    "test_days": 20,
    "purge_days": 60,
    "expanding": False,
    "min_train_days": 250,
    "top_k": [20, 50],
    "num_boost_round": 50,
    "seed": 42,
}


class SubmitFactorIncrementalRequest(BaseModel):
    prepare_id: str = Field(..., min_length=8, description="prepare_factor_incremental 返回的 id")
    confirmed: bool = Field(
        default=False,
        description="必须在用户明确确认后传 true；服务端拒绝未确认提交",
    )


class FactorIncrementalPlan(BaseModel):
    name: str = Field(default="因子增量 A/B", max_length=200)
    index_code: Literal["hs300", "a500", "csi1000", "csi2000"] = "csi1000"
    start_date: str
    end_date: str
    feature_set: Literal["raw"] = "raw"
    baseline_features: List[str] = Field(
        default_factory=lambda: list(DEFAULT_BASELINE_FEATURES)
    )
    candidate_features: List[str]
    train_days: int = Field(default=500, ge=60, le=1500)
    test_days: int = Field(default=20, ge=5, le=60)
    purge_days: int = Field(default=60, ge=21, le=120)
    expanding: bool = False
    min_train_days: int = Field(default=250, ge=60, le=1500)
    top_k: List[int] = Field(default_factory=lambda: [20, 50], min_length=1, max_length=3)
    num_boost_round: int = Field(default=50, ge=10, le=500)
    seed: int = Field(default=42, ge=0, le=2**31 - 1)

    @field_validator("start_date", "end_date")
    @classmethod
    def _normalize_date(cls, value: str) -> str:
        text = str(value or "").strip().replace("-", "").replace("/", "")
        if len(text) != 8 or not text.isdigit():
            raise ValueError("date must be YYYYMMDD or YYYY-MM-DD")
        try:
            datetime.strptime(text, "%Y%m%d")
        except ValueError as exc:
            raise ValueError(f"invalid date: {value}") from exc
        return text

    @field_validator("baseline_features", "candidate_features")
    @classmethod
    def _validate_features(cls, value: List[str], info) -> List[str]:
        field_name = info.field_name
        if not value:
            raise ValueError(f"{field_name} must not be empty")
        out: List[str] = []
        seen: set[str] = set()
        for raw in value:
            name = str(raw or "").strip()
            if name not in RAW_FEATURE_SET:
                raise ValueError(f"unsupported raw feature: {raw!r}")
            if name in seen:
                raise ValueError(f"duplicate feature: {name}")
            seen.add(name)
            out.append(name)
        return out

    @field_validator("top_k")
    @classmethod
    def _validate_top_k(cls, value: List[int]) -> List[int]:
        if not value or any(int(item) <= 0 for item in value):
            raise ValueError("top_k must be a non-empty list of positive integers")
        return sorted({int(item) for item in value})

    @model_validator(mode="after")
    def _validate_plan(self) -> "FactorIncrementalPlan":
        if len(self.baseline_features) > MAX_BASELINE:
            raise ValueError(f"baseline_features supports at most {MAX_BASELINE} entries")
        if len(self.candidate_features) > MAX_CANDIDATES:
            raise ValueError(f"candidate_features supports at most {MAX_CANDIDATES} entries")
        overlap = sorted(set(self.baseline_features) & set(self.candidate_features))
        if overlap:
            raise ValueError(f"candidate_features overlap baseline_features: {', '.join(overlap)}")
        start = datetime.strptime(self.start_date, "%Y%m%d").date()
        end = datetime.strptime(self.end_date, "%Y%m%d").date()
        if start > end:
            raise ValueError("start_date must be <= end_date")
        span_days = (end - start).days
        if span_days > MAX_YEARS * 366:
            raise ValueError(f"date span exceeds {MAX_YEARS} years")
        required = _required_days(
            self.train_days, self.test_days, self.purge_days, self.expanding, self.min_train_days
        )
        if span_days < required:
            raise ValueError(
                f"date span {span_days} days is shorter than the {required} days "
                f"needed for {MIN_FOLDS_REQUIRED} walk-forward folds"
            )
        return self


def _effective_purge_days(purge_days: int) -> int:
    return max(int(purge_days or 0), MIN_PURGE_DAYS)


def _required_days(
    train_days: int,
    test_days: int,
    purge_days: int,
    expanding: bool = False,
    min_train_days: int = 250,
) -> int:
    base = int(min_train_days) if expanding else int(train_days)
    return base + _effective_purge_days(purge_days) + MIN_FOLDS_REQUIRED * int(test_days)


def _estimate_folds(
    available_dates: int,
    train_days: int,
    test_days: int,
    purge_days: int,
    expanding: bool = False,
    min_train_days: int = 250,
) -> int:
    base = int(min_train_days) if expanding else int(train_days)
    need = base + _effective_purge_days(purge_days) + int(test_days)
    if available_dates < need:
        return 0
    return 1 + (int(available_dates) - need) // int(test_days)


def _count_open_days(start_date: str, end_date: str) -> Optional[int]:
    try:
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
        if calendar.find_one({"exchange": "SSE"}, {"_id": 1}) is None:
            return None
        return 0
    except Exception:
        return None


def _user_id(user: Dict[str, Any]) -> str:
    user_id = str(user.get("id") or "").strip()
    if not user_id:
        raise HTTPException(status_code=401, detail="current user id is missing")
    return user_id


def _quota_payload(user: Dict[str, Any]) -> Dict[str, Any]:
    profile = quota_profile(user, MODULE_KEY)
    limit = int(profile.get("limit") or 0)
    remaining: Optional[int] = None
    if limit:
        try:
            manager = QuotaManager(get_db_collections())
            remaining = manager.get_remaining_feature_weekly_quota(
                str(user["id"]), f"module:{MODULE_KEY}", limit
            )
        except Exception:
            remaining = None
    return {
        "limit": limit,
        "period": profile.get("period") or "week",
        "subscribed": bool(profile.get("subscribed")),
        "remaining": remaining,
    }


def _running_job_count(user_id: str) -> int:
    jobs = get_ml_db_collections()["factor_incremental_jobs"]
    return int(
        jobs.count_documents(
            {"user_id": str(user_id), "status": {"$in": list(RUNNING_STATUSES)}}
        )
    )


def _check_running_jobs(user_id: str) -> int:
    running = _running_job_count(user_id)
    if running >= MAX_RUNNING_JOBS:
        raise HTTPException(
            status_code=429,
            detail=(
                f"已有 {running} 个因子增量任务在排队/运行；"
                f"单用户同时最多 {MAX_RUNNING_JOBS} 个，请先等待完成"
            ),
        )
    return running


def _ensure_indexes(collections: Dict[str, Any]) -> None:
    jobs = collections.get("factor_incremental_jobs")
    if jobs is not None:
        jobs.create_index([("job_id", 1)], unique=True)
        jobs.create_index([("status", 1), ("created_at", 1)])
        jobs.create_index([("user_id", 1), ("created_at", -1)])
    results = collections.get("factor_incremental_results")
    if results is not None:
        results.create_index([("result_id", 1)], unique=True)
        results.create_index([("job_id", 1)])


def factor_incremental_options(user: Dict[str, Any]) -> Dict[str, Any]:
    """Options, defaults and quota for the DSH incremental A/B workflow."""
    candidate_suggestions = [name for name in RAW_FEATURES if name not in DEFAULT_BASELINE_FEATURES]
    return {
        "success": True,
        "readonly": True,
        "attributed_to": user.get("username"),
        "universes": [
            {"value": code, "label": label}
            for code, label in (
                ("hs300", "沪深300"),
                ("a500", "中证A500"),
                ("csi1000", "中证1000"),
                ("csi2000", "中证2000"),
            )
        ],
        "feature_sets": [
            {
                "value": "raw",
                "label": "生产面板 raw 特征（10 个）",
                "features": RAW_FEATURES,
                "note": "仅包含生产 panel 实际填充的特征；外部 factor snapshot 暂未接入队列。",
            }
        ],
        "defaults": DEFAULT_SPEC,
        "candidate_suggestions": candidate_suggestions,
        "limits": {
            "max_years": MAX_YEARS,
            "max_candidates": MAX_CANDIDATES,
            "max_baseline": MAX_BASELINE,
            "max_running_jobs": MAX_RUNNING_JOBS,
            "min_folds_required": MIN_FOLDS_REQUIRED,
        },
        "quota": _quota_payload(user),
        "supported": {
            "feature_snapshot": False,
            "feature_set": "raw",
        },
        "tools": [
            "factor_incremental_options",
            "prepare_factor_incremental",
            "submit_factor_incremental",
            "factor_incremental_jobs",
            "factor_incremental_status",
            "factor_incremental_result",
        ],
        "notes": [
            "baseline 与 treatment 只差 candidate_features，其余 panel/折/模型超参完全一致。",
            "判定看 delta_ic_mean / t_ic_mean / mde80_ic_mean 与 verdict；|ΔIC| < MDE80 为 INCONCLUSIVE。",
            "提交后由 quant-model-trainer 顺序执行；用 factor_incremental_status 轮询。",
        ],
    }


def prepare_factor_incremental(
    user: Dict[str, Any], plan: FactorIncrementalPlan
) -> Dict[str, Any]:
    """Validate an incremental A/B plan and store it under a short-lived id."""
    require_module_quota(user, MODULE_KEY)
    _check_running_jobs(_user_id(user))
    open_days = _count_open_days(plan.start_date, plan.end_date)
    required_days = _required_days(
        plan.train_days, plan.test_days, plan.purge_days, plan.expanding, plan.min_train_days
    )
    estimated_folds: Optional[int] = None
    if open_days is not None:
        estimated_folds = _estimate_folds(
            open_days,
            plan.train_days,
            plan.test_days,
            plan.purge_days,
            plan.expanding,
            plan.min_train_days,
        )
        if open_days < required_days or estimated_folds < MIN_FOLDS_REQUIRED:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"date range has {open_days} SSE open days, estimated {estimated_folds} folds; "
                    f"need at least {required_days} trade days for {MIN_FOLDS_REQUIRED} folds"
                ),
            )

    warnings: List[str] = []
    if len(plan.candidate_features) > 5:
        warnings.append(
            f"一次加入 {len(plan.candidate_features)} 个候选特征；LightGBM 可能把增量归因到多个相关因子，"
            "建议先做单因子健康检查或逐个验证。"
        )
    if plan.top_k and 20 not in plan.top_k:
        warnings.append("top_k 未包含 20；verdict 会退回到现有 top_k 的超额收益判定。")
    if open_days is None:
        warnings.append("trade_calendar 不可用，未在 prepare 阶段校验可用交易日数。")
    span_years = (
        datetime.strptime(plan.end_date, "%Y%m%d").date()
        - datetime.strptime(plan.start_date, "%Y%m%d").date()
    ).days / 365.25
    if span_years > 5:
        warnings.append(f"时间跨度 {span_years:.1f} 年（>5 年），配对折数较多，运行会明显变慢。")

    spec = plan.model_dump(mode="json")
    prepared = create_preparation(user_id=_user_id(user), kind=KIND, spec=spec)
    return {
        "success": True,
        "prepare_id": prepared["prepare_id"],
        "spec": spec,
        "spec_hash": prepared["spec_hash"],
        "estimated_open_days": open_days,
        "estimated_folds": estimated_folds,
        "required_trade_days": required_days,
        "warnings": warnings,
        "limits": {
            "max_years": MAX_YEARS,
            "max_candidates": MAX_CANDIDATES,
            "max_baseline": MAX_BASELINE,
            "max_running_jobs": MAX_RUNNING_JOBS,
            "min_folds_required": MIN_FOLDS_REQUIRED,
        },
        "quota": _quota_payload(user),
        "expires_at": prepared["expires_at"].isoformat() + "Z",
        "next_step": (
            "把 spec/estimated_folds/warnings 展示给用户；用户明确确认后，"
            "调用 submit_factor_incremental(prepare_id, confirmed=true)。"
        ),
    }


def submit_factor_incremental(
    user: Dict[str, Any], prepare_id: str, confirmed: bool
) -> Dict[str, Any]:
    """Consume a prepared incremental A/B spec and enqueue the job."""
    if confirmed is not True:
        raise HTTPException(
            status_code=400,
            detail="explicit confirmation required: submit only after the user says to run it",
        )
    prepared = get_preparation(
        prepare_id=prepare_id, user_id=_user_id(user), kind=KIND
    )
    spec = prepared.get("spec") or {}
    if compute_spec_hash(spec) != prepared.get("spec_hash"):
        raise HTTPException(status_code=409, detail="prepared spec hash mismatch")

    plan = FactorIncrementalPlan(**spec)
    require_module_quota(user, MODULE_KEY)
    _check_running_jobs(_user_id(user))
    collections = get_ml_db_collections()
    _ensure_indexes(collections)
    now = datetime.utcnow()
    job = {
        "job_id": uuid.uuid4().hex,
        "user_id": _user_id(user),
        "name": plan.name,
        "index_code": plan.index_code,
        "feature_set": plan.feature_set,
        "candidate_features": list(plan.candidate_features),
        "baseline_features": list(plan.baseline_features),
        "status": "pending",
        "attempts": 0,
        "result_id": None,
        "error_message": None,
        "params": plan.model_dump(mode="json"),
        "source": "dsh",
        "requested_via": "dsh",
        "prepare_id": prepare_id,
        "spec_hash": prepared["spec_hash"],
        "created_at": now,
        "updated_at": now,
    }
    consume_preparation(prepare_id=prepare_id, user_id=_user_id(user), kind=KIND)
    collections["factor_incremental_jobs"].insert_one(job)
    consume_module_quota(user, MODULE_KEY)
    return {
        "success": True,
        "job_id": job["job_id"],
        "status": job["status"],
        "name": job["name"],
        "index_code": job["index_code"],
        "feature_set": job["feature_set"],
        "baseline_features": job["baseline_features"],
        "candidate_features": job["candidate_features"],
        "prepare_id": prepare_id,
        "spec_hash": prepared["spec_hash"],
        "quota": _quota_payload(user),
        "next_step": (
            "轮询 factor_incremental_status(job_id)；完成后用 "
            "factor_incremental_result(job_id) 读配对 ΔIC / t / MDE80 / verdict。"
        ),
    }


_JOB_PROJECTION = {
    "_id": 0,
    "job_id": 1,
    "user_id": 1,
    "name": 1,
    "index_code": 1,
    "feature_set": 1,
    "baseline_features": 1,
    "candidate_features": 1,
    "status": 1,
    "attempts": 1,
    "result_id": 1,
    "error_message": 1,
    "artifact": 1,
    "created_at": 1,
    "updated_at": 1,
    "started_at": 1,
    "completed_at": 1,
    "heartbeat_at": 1,
    "progress_stage": 1,
    "progress_message": 1,
    "worker_id": 1,
    "source": 1,
    "prepare_id": 1,
}


def _find_job(user: Dict[str, Any], collections: Dict[str, Any], job_id: str) -> Dict[str, Any]:
    job = collections["factor_incremental_jobs"].find_one(
        {"job_id": job_id, "user_id": _user_id(user)}, _JOB_PROJECTION
    )
    if not job:
        raise HTTPException(status_code=404, detail="factor incremental job not found")
    return job


def factor_incremental_jobs(
    user: Dict[str, Any],
    *,
    status: Optional[str] = None,
    index_code: Optional[str] = None,
    limit: int = 20,
) -> Dict[str, Any]:
    collections = get_ml_db_collections()
    query: Dict[str, Any] = {"user_id": _user_id(user)}
    if status:
        query["status"] = status
    if index_code:
        query["index_code"] = index_code
    jobs = list(
        collections["factor_incremental_jobs"]
        .find(query, _JOB_PROJECTION)
        .sort("created_at", -1)
        .limit(int(limit))
    )
    return {
        "success": True,
        "readonly": True,
        "total": len(jobs),
        "jobs": jobs,
        "attributed_to": user.get("username"),
    }


def factor_incremental_status(user: Dict[str, Any], job_id: str) -> Dict[str, Any]:
    collections = get_ml_db_collections()
    job = _find_job(user, collections, job_id)
    result_summary: Optional[Dict[str, Any]] = None
    result = collections["factor_incremental_results"].find_one(
        {"job_id": job_id},
        {
            "_id": 0,
            "result_id": 1,
            "created_at": 1,
            "index_code": 1,
            "feature_set": 1,
            "verdicts": 1,
            "meta.folds": 1,
        },
    )
    if result:
        meta = result.get("meta") or {}
        result_summary = {
            "result_id": result.get("result_id"),
            "created_at": result.get("created_at"),
            "index_code": result.get("index_code"),
            "feature_set": result.get("feature_set"),
            "folds": meta.get("folds"),
            "verdicts": result.get("verdicts"),
        }
    return {
        "success": True,
        "readonly": True,
        "job": job,
        "result_summary": result_summary,
        "attributed_to": user.get("username"),
    }


def factor_incremental_result(
    user: Dict[str, Any], job_id: str, *, include_per_fold: bool = False
) -> Dict[str, Any]:
    collections = get_ml_db_collections()
    job = _find_job(user, collections, job_id)
    result = collections["factor_incremental_results"].find_one(
        {"job_id": job_id}, {"_id": 0}
    )
    if not result:
        raise HTTPException(status_code=404, detail="factor incremental result not found")
    payload = dict(result)
    if not include_per_fold:
        payload.pop("per_fold", None)
    payload["meta"] = dict(payload.get("meta") or {})
    return {
        "success": True,
        "readonly": True,
        "job": job,
        "result": payload,
        "attributed_to": user.get("username"),
    }
