"""DSH-facing factor research tools.

The factor backtest queue, factor catalog and factor registry already exist in
quantFinance / quant-factor-research. This module adds the narrow DSH surface:

- read-only catalog / registry / job / result helpers;
- two-stage ``prepare_factor_backtest`` / ``submit_factor_backtest`` writes.

Nothing here computes factors inline. Jobs are still drained by the
``quant-factor-researcher`` worker.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

from fastapi import HTTPException
from pydantic import BaseModel, Field

from db import get_db_collections, get_trading_db_collections
from routers import factor_registry as factor_registry_router
from routers.factor_backtest import (
    FACTOR_JOB_LIST_PROJECTION,
    CreateFactorBacktestJobRequest,
    _build_factor_job_document,
    _ensure_factor_indexes,
    _job_is_shared_evidence,
    _jsonable,
)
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

MODULE_KEY = "factor-backtest"
KIND = "factor_backtest"
MAX_YEARS = 10
MAX_RUNNING_JOBS = 1
RUNNING_STATUSES = ("pending", "running")

UNIVERSES = [
    {"value": "hs300", "label": "沪深300"},
    {"value": "a500", "label": "中证A500"},
    {"value": "csi1000", "label": "中证1000"},
    {"value": "csi2000", "label": "中证2000"},
]

FACTOR_SETS = [
    {"value": "alpha8", "label": "Alpha8（8 个基础量价因子）"},
    {"value": "alpha158", "label": "Alpha158（158 个量价因子）"},
    {"value": "alpha101", "label": "Alpha101（101 个量价因子）"},
]

DEFAULT_SPEC = {
    "index_code": "csi1000",
    "factor_set": "alpha8",
    "warmup_days": 60,
    "horizons": [1, 5, 10, 20],
    "quantiles": 5,
    "min_names": 30,
    "top_k": [20, 50],
    "screen_top": 20,
    "slippage_bps": 10.0,
    "turnover": 1.0,
}


class SubmitFactorBacktestRequest(BaseModel):
    prepare_id: str = Field(..., min_length=8, description="prepare_factor_backtest 返回的 id")
    confirmed: bool = Field(
        default=False,
        description="必须在用户明确确认后传 true；服务端拒绝未确认提交",
    )


def _user_id(user: Dict[str, Any]) -> str:
    user_id = str(user.get("id") or "").strip()
    if not user_id:
        raise HTTPException(status_code=401, detail="current user id is missing")
    return user_id


def _catalog_docs(collections: Dict[str, Any], factor_set: Optional[str] = None) -> List[Dict[str, Any]]:
    query: Dict[str, Any] = {"factor_set": factor_set} if factor_set else {}
    return list(collections["factor_catalog"].find(query, {"_id": 0}))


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


def _running_job_count(collections: Dict[str, Any], user_id: str) -> int:
    jobs = collections["factor_backtest_jobs"]
    return int(
        jobs.count_documents(
            {"user_id": str(user_id), "status": {"$in": list(RUNNING_STATUSES)}}
        )
    )


def _check_running_jobs(collections: Dict[str, Any], user_id: str) -> int:
    running = _running_job_count(collections, user_id)
    if running >= MAX_RUNNING_JOBS:
        raise HTTPException(
            status_code=429,
            detail=(
                f"已有 {running} 个因子回测任务在排队/运行；"
                f"单用户同时最多 {MAX_RUNNING_JOBS} 个，请先等待完成"
            ),
        )
    return running


def _span_years(start_date: str, end_date: str) -> float:
    start = datetime.strptime(start_date, "%Y%m%d").date()
    end = datetime.strptime(end_date, "%Y%m%d").date()
    return max(0.0, (end - start).days / 365.25)


def _check_span(start_date: str, end_date: str) -> float:
    span = _span_years(start_date, end_date)
    if span > MAX_YEARS:
        raise HTTPException(
            status_code=422,
            detail=f"date span {span:.1f} years exceeds DSH limit {MAX_YEARS} years",
        )
    return span


def _selected_factor_names(
    collections: Dict[str, Any], request: CreateFactorBacktestJobRequest
) -> List[str]:
    if request.factors:
        return list(request.factors)
    doc = collections["factor_catalog"].find_one(
        {"factor_set": request.factor_set}, {"_id": 0, "factors": 1}
    )
    factors = (doc or {}).get("factors") or []
    return [str(entry.get("name")) for entry in factors if entry.get("name")]


def _warnings(
    request: CreateFactorBacktestJobRequest,
    *,
    factor_count: int,
    span_years: float,
) -> List[str]:
    warnings: List[str] = []
    if request.factors is None:
        warnings.append(
            f"未指定 factors，将回测整个 {request.factor_set} 因子集（{factor_count or '未知'} 个）；"
            "大因子集可能运行数十分钟并占用较多内存。"
        )
    elif factor_count > 50:
        warnings.append(
            f"本次指定 {factor_count} 个因子，超过 50 个；运行时间和内存会明显上升。"
        )
    if span_years > 5:
        warnings.append(f"时间跨度 {span_years:.1f} 年（>5 年），数据加载与回测会明显变慢。")
    if request.factor_set == "alpha158" and factor_count > 50:
        warnings.append("Alpha158 全量回测在 csi1000 上可能接近 worker 内存预算。")
    if request.end_date > datetime.now().strftime("%Y%m%d"):
        warnings.append("end_date 晚于今天；区间末端可能没有可用行情数据。")
    return warnings


def factor_catalog(user: Dict[str, Any], factor_set: Optional[str] = None) -> Dict[str, Any]:
    """Published factor metadata: expression, family, window and blurb."""
    _user_id(user)
    if factor_set and factor_set not in {item["value"] for item in FACTOR_SETS}:
        raise HTTPException(status_code=400, detail=f"unsupported factor_set: {factor_set}")
    collections = get_trading_db_collections()
    docs = _catalog_docs(collections, factor_set)
    if not docs:
        raise HTTPException(
            status_code=503,
            detail="factor catalog is empty; the factor backtest worker publishes it on startup",
        )
    return {
        "success": True,
        "readonly": True,
        "data": _jsonable(sorted(docs, key=lambda doc: str(doc.get("factor_set")))),
    }


def factor_research_options(user: Dict[str, Any]) -> Dict[str, Any]:
    """Options, defaults and quota for the DSH factor research workflow."""
    collections = get_trading_db_collections()
    catalog = _catalog_docs(collections)
    by_set = {str(doc.get("factor_set")): doc for doc in catalog}
    factor_sets = []
    for item in FACTOR_SETS:
        doc = by_set.get(item["value"]) or {}
        factor_sets.append(
            {
                **item,
                "factor_count": int(doc.get("factor_count") or len(doc.get("factors") or []) or 0),
                "updated_at": doc.get("updated_at"),
                "published": bool(doc),
            }
        )
    return _jsonable(
        {
            "success": True,
            "readonly": True,
            "attributed_to": user.get("username"),
            "universes": UNIVERSES,
            "factor_sets": factor_sets,
            "defaults": DEFAULT_SPEC,
            "limits": {
                "max_years": MAX_YEARS,
                "max_running_jobs": MAX_RUNNING_JOBS,
                "max_factors": 200,
            },
            "quota": _quota_payload(user),
            "tools": [
                "factor_catalog",
                "factor_registry_summary",
                "factor_registry_list",
                "factor_registry_detail",
                "prepare_factor_backtest",
                "submit_factor_backtest",
                "factor_backtest_status",
                "factor_backtest_result",
            ],
            "notes": [
                "单因子健康检查复用现有 factor backtest worker；不要 inline 计算。",
                "先 prepare 展示 spec / warnings，用户明确确认后再 submit(confirmed=true)。",
                "结果含 RankIC / ICIR / t / non-overlap MDE80 与分层收益；screen 用于因子排序。",
                "worker 完成后会把证据写入 factor_registry / factor_tests。",
            ],
        }
    )


def prepare_factor_backtest(
    user: Dict[str, Any], request: CreateFactorBacktestJobRequest
) -> Dict[str, Any]:
    """Validate a factor backtest plan and store it under a short-lived id."""
    collections = get_trading_db_collections()
    require_module_quota(user, MODULE_KEY)
    _check_running_jobs(collections, _user_id(user))
    built = _build_factor_job_document(_user_id(user), request, collections)
    span = _check_span(built["start_date"], built["end_date"])

    selected = _selected_factor_names(collections, request)
    factor_count = len(selected) if selected else 0
    spec = request.model_dump(mode="json")
    spec["start_date"] = built["start_date"]
    spec["end_date"] = built["end_date"]
    spec["horizons"] = built["params"]["horizons"]
    spec["top_k"] = built["params"]["top_k"]
    prepared = create_preparation(
        user_id=_user_id(user), kind=KIND, spec=spec
    )
    return _jsonable(
        {
            "success": True,
            "prepare_id": prepared["prepare_id"],
            "spec": spec,
            "spec_hash": prepared["spec_hash"],
            "index_code": built["index_code"],
            "factor_set": built["factor_set"],
            "selected_factors": selected if request.factors else None,
            "factor_count": factor_count,
            "estimated_span_years": round(span, 1),
            "warnings": _warnings(request, factor_count=factor_count, span_years=span),
            "limits": {
                "max_years": MAX_YEARS,
                "max_running_jobs": MAX_RUNNING_JOBS,
                "max_factors": 200,
            },
            "quota": _quota_payload(user),
            "expires_at": prepared["expires_at"].isoformat() + "Z",
            "next_step": (
                "把 spec/factor_count/warnings 展示给用户；用户明确确认后，"
                "调用 submit_factor_backtest(prepare_id, confirmed=true)。"
            ),
        }
    )


def submit_factor_backtest(
    user: Dict[str, Any], prepare_id: str, confirmed: bool
) -> Dict[str, Any]:
    """Consume a prepared factor backtest spec and enqueue the job."""
    if confirmed is not True:
        raise HTTPException(
            status_code=400,
            detail="explicit confirmation required: submit only after the user says to run it",
        )
    collections = get_trading_db_collections()
    prepared = get_preparation(
        prepare_id=prepare_id, user_id=_user_id(user), kind=KIND
    )
    spec = prepared.get("spec") or {}
    if compute_spec_hash(spec) != prepared.get("spec_hash"):
        raise HTTPException(status_code=409, detail="prepared spec hash mismatch")

    request = CreateFactorBacktestJobRequest(**spec)
    require_module_quota(user, MODULE_KEY)
    _check_running_jobs(collections, _user_id(user))
    built = _build_factor_job_document(_user_id(user), request, collections)
    _check_span(built["start_date"], built["end_date"])

    _ensure_factor_indexes(collections)
    job = dict(built)
    job.update(
        {
            "source": "dsh",
            "requested_via": "dsh",
            "prepare_id": prepare_id,
            "spec_hash": prepared["spec_hash"],
        }
    )

    # Consume last: validation/quota failures above must not burn the id.
    consume_preparation(prepare_id=prepare_id, user_id=_user_id(user), kind=KIND)
    collections["factor_backtest_jobs"].insert_one(job)
    consume_module_quota(user, MODULE_KEY)

    return _jsonable(
        {
            "success": True,
            "job_id": job["job_id"],
            "status": job.get("status", "pending"),
            "name": job.get("name"),
            "index_code": job.get("index_code"),
            "factor_set": job.get("factor_set"),
            "start_date": job.get("start_date"),
            "end_date": job.get("end_date"),
            "prepare_id": prepare_id,
            "spec_hash": prepared["spec_hash"],
            "quota": _quota_payload(user),
            "next_step": (
                "轮询 factor_backtest_status(job_id)；完成后用 "
                "factor_backtest_result(job_id) 读因子健康指标。"
            ),
        }
    )


def _visible_job(
    user: Dict[str, Any], collections: Dict[str, Any], job_id: str
) -> Dict[str, Any]:
    user_id = _user_id(user)
    job = collections["factor_backtest_jobs"].find_one(
        {"job_id": job_id, "user_id": user_id}, FACTOR_JOB_LIST_PROJECTION
    )
    if not job and _job_is_shared_evidence(collections, job_id):
        job = collections["factor_backtest_jobs"].find_one(
            {"job_id": job_id}, FACTOR_JOB_LIST_PROJECTION
        )
    if not job:
        raise HTTPException(status_code=404, detail="factor backtest job not found")
    return job


def factor_backtest_jobs(
    user: Dict[str, Any],
    *,
    status: Optional[str] = None,
    factor_set: Optional[str] = None,
    index_code: Optional[str] = None,
    limit: int = 50,
) -> Dict[str, Any]:
    """List the current user's factor backtest jobs, newest first."""
    collections = get_trading_db_collections()
    query: Dict[str, Any] = {"user_id": _user_id(user)}
    if status:
        query["status"] = status
    if factor_set:
        query["factor_set"] = factor_set
    if index_code:
        query["index_code"] = index_code
    jobs = list(
        collections["factor_backtest_jobs"]
        .find(query, FACTOR_JOB_LIST_PROJECTION)
        .sort("created_at", -1)
        .limit(int(limit))
    )
    return _jsonable(
        {
            "success": True,
            "readonly": True,
            "total": len(jobs),
            "jobs": jobs,
            "attributed_to": user.get("username"),
        }
    )


def factor_backtest_status(user: Dict[str, Any], job_id: str) -> Dict[str, Any]:
    """Status and lightweight result summary for one factor backtest job."""
    collections = get_trading_db_collections()
    job = _visible_job(user, collections, job_id)
    result_summary: Optional[Dict[str, Any]] = None
    result = collections["factor_backtest_results"].find_one(
        {"job_id": job_id},
        {
            "_id": 0,
            "result_id": 1,
            "created_at": 1,
            "report.rows": 1,
            "report.distinct_dates": 1,
            "report.symbols": 1,
            "report.score_date_range": 1,
            "report.source": 1,
        },
    )
    if result:
        report = result.get("report") or {}
        source = report.get("source") or {}
        result_summary = {
            "result_id": result.get("result_id"),
            "created_at": result.get("created_at"),
            "rows": report.get("rows"),
            "distinct_dates": report.get("distinct_dates"),
            "symbols": report.get("symbols"),
            "score_date_range": report.get("score_date_range"),
            "factor_set": source.get("factor_set"),
            "index_code": source.get("index_code"),
        }
    return _jsonable(
        {
            "success": True,
            "readonly": True,
            "job": job,
            "result_summary": result_summary,
            "attributed_to": user.get("username"),
        }
    )


def _split_factors(factors: Optional[Any]) -> Optional[List[str]]:
    if factors is None:
        return None
    if isinstance(factors, str):
        values = [part.strip() for part in factors.split(",") if part.strip()]
    else:
        values = [str(part).strip() for part in factors if str(part).strip()]
    return values or None


def _compact_ic(ic: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    data = dict(ic or {})
    return {
        key: data.get(key)
        for key in (
            "observations",
            "avg_names",
            "ic_mean",
            "ic_std",
            "ic_ir",
            "t_stat",
            "positive_ratio",
        )
        if key in data
    }


def _factor_health(
    report: Dict[str, Any], requested: Optional[Sequence[str]]
) -> Dict[str, Any]:
    factors = report.get("factors") or {}
    wanted = set(requested) if requested else None
    rows: List[Dict[str, Any]] = []
    unknown: List[str] = []
    if wanted:
        unknown = sorted(name for name in wanted if name not in factors)
    for name in sorted(factors):
        if wanted and name not in wanted:
            continue
        horizons = factors.get(name) or {}
        for horizon_key in sorted(horizons, key=lambda value: int(value)):
            payload = horizons.get(horizon_key) or {}
            rows.append(
                {
                    "factor": name,
                    "horizon": int(horizon_key),
                    "ic": _compact_ic(payload.get("ic")),
                    "nonoverlap": payload.get("nonoverlap"),
                    "quantiles": payload.get("quantiles"),
                }
            )
    return {
        "rows": rows,
        "factor_count": len({row["factor"] for row in rows}),
        "unknown_factors": unknown,
    }


def factor_backtest_result(
    user: Dict[str, Any],
    job_id: str,
    *,
    factors: Optional[Any] = None,
    compact: bool = True,
    include_full_report: bool = False,
) -> Dict[str, Any]:
    """Read a factor backtest report, defaulting to a compact health summary."""
    collections = get_trading_db_collections()
    job = _visible_job(user, collections, job_id)
    result = collections["factor_backtest_results"].find_one(
        {"job_id": job_id}, {"_id": 0}
    )
    if not result:
        raise HTTPException(status_code=404, detail="factor backtest result not found")
    report = result.get("report") or {}
    if include_full_report or not compact:
        return _jsonable(
            {
                "success": True,
                "readonly": True,
                "job": job,
                "result": result,
                "attributed_to": user.get("username"),
            }
        )

    requested = _split_factors(factors)
    health = _factor_health(report, requested)
    screen = report.get("screen") or {}
    ranked = screen.get("ranked") or []
    if requested:
        allowed = set(requested)
        ranked = [row for row in ranked if str(row.get("factor")) in allowed]
    meta = report.get("factor_meta") or {}
    if requested and isinstance(meta, dict):
        meta = {name: value for name, value in meta.items() if name in set(requested)}
    elif requested and isinstance(meta, list):
        allowed = set(requested)
        meta = [row for row in meta if str(row.get("name") or row.get("factor")) in allowed]

    return _jsonable(
        {
            "success": True,
            "readonly": True,
            "job": job,
            "result_id": result.get("result_id"),
            "created_at": result.get("created_at"),
            "source": report.get("source"),
            "params": report.get("params") or result.get("params"),
            "rows": report.get("rows"),
            "distinct_dates": report.get("distinct_dates"),
            "symbols": report.get("symbols"),
            "score_date_range": report.get("score_date_range"),
            "estimated_memory_gb": report.get("estimated_memory_gb"),
            "cost_assumptions": report.get("cost_assumptions"),
            "skipped_factors": report.get("skipped_factors"),
            "empty_factors": report.get("empty_factors"),
            "factor_health": health["rows"],
            "factor_count": health["factor_count"],
            "unknown_factors": health["unknown_factors"],
            "factor_meta": meta,
            "screen": {"horizon": screen.get("horizon"), "ranked": ranked},
            "net_returns": report.get("net_returns"),
            "note": (
                "compact 结果省略 per_year 与完整 raw report；"
                "需要逐年的 IC 或原始结构时传 include_full_report=true。"
            ),
            "attributed_to": user.get("username"),
        }
    )


def factor_registry_summary(user: Dict[str, Any]) -> Dict[str, Any]:
    """Counts for the factor registry header."""
    _user_id(user)
    return _jsonable(factor_registry_router.factor_registry_summary(current_user=user))


def factor_registry_list(
    user: Dict[str, Any],
    *,
    status: Optional[str] = None,
    source: Optional[str] = None,
    family: Optional[str] = None,
    q: Optional[str] = None,
    tested: Optional[bool] = None,
    limit: int = 200,
) -> Dict[str, Any]:
    """Filterable factor registry list with test counts and latest verdict."""
    _user_id(user)
    return _jsonable(
        factor_registry_router.list_factors(
            status=status,
            source=source,
            family=family,
            q=q,
            tested=tested,
            limit=limit,
            current_user=user,
        )
    )


def factor_registry_detail(user: Dict[str, Any], factor_id: str) -> Dict[str, Any]:
    """Definition, evidence ledger and model usage for one factor."""
    _user_id(user)
    return _jsonable(
        factor_registry_router.factor_detail(
            factor_id, current_user=user
        )
    )
