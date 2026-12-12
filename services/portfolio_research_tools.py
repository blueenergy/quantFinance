"""DSH-facing portfolio research tools.

This module adapts the existing ``portfolio_research`` job API into a narrow,
two-stage MCP surface:

- ``prepare_portfolio_research`` validates a v1 plan and stores it server-side;
- ``submit_portfolio_research`` consumes that stored plan and creates the job.

The actual sweep engine and result attribution stay in quant-portfolio-research
and the existing read tools. Nothing here runs a backtest inline.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Literal, Optional

from fastapi import HTTPException
from pydantic import BaseModel, Field, field_validator, model_validator

from db import get_db_collections, get_trading_db_collections
from routers.portfolio_research import (
    ALLOWED_REGIME_RULES,
    ALLOWED_SCORE_COLUMNS,
    CreateResearchJobRequest,
    _build_research_job_document,
    _ensure_research_indexes,
)
from services.module_registry import (
    consume_module_quota,
    quota_profile,
    require_module,
    require_module_quota,
)
from services.quota_manager import QuotaManager
from services.research_preparations import (
    compute_spec_hash,
    consume_preparation,
    create_preparation,
    get_preparation,
)

MODULE_KEY = "portfolio-research"
KIND = "portfolio_research"
MAX_ROWS = 200
MAX_YEARS = 10
MAX_RUNNING_JOBS = 1
RUNNING_STATUSES = ("pending", "running")

UNIVERSE_BENCHMARKS: Dict[str, str] = {
    "csi1000": "000852.SH",
    "csi2000": "932000.CSI",
    "hs300": "000300.SH",
    "a500": "000510.SH",
}
UNIVERSE_LABELS: Dict[str, str] = {
    "csi1000": "中证1000",
    "csi2000": "中证2000",
    "hs300": "沪深300",
    "a500": "中证A500",
}

# Deliberately narrower than CreateResearchJobRequest. Model scores, weighted
# score specs and ``force`` stay out of the DSH surface in v1; they need
# prediction-set resolution or would lower the confirmation bar.
class PortfolioResearchPlan(BaseModel):
    name: Optional[str] = Field(default=None, max_length=200)
    universe_index: Literal["csi1000", "csi2000", "hs300", "a500"] = "csi1000"
    start_date: str
    end_date: str
    score_column: str = "composite_growth_cycle_score"
    top_n_values: List[int] = Field(default_factory=lambda: [10, 20, 50])
    max_positions: int = Field(default=20, ge=1)
    horizon: int = Field(default=20, ge=1)
    rebalance_interval_days: Optional[List[int]] = None
    active_caps: List[float] = Field(default_factory=lambda: [0.2, 0.25, 0.3, 0.4])
    transaction_cost: float = Field(default=0.001, ge=0)
    trailing_stop_pcts: Optional[List[float]] = None
    regime_modes: Optional[List[Literal["off", "bull_g60_else_cash"]]] = None
    regime_rules: Optional[List[str]] = None
    selection_mode: Literal["fixed_top_n", "dynamic_score_threshold"] = "fixed_top_n"
    threshold_lookback_days: int = Field(default=10, ge=1)
    industry_l1: Optional[str] = None
    initial_capital: float = Field(default=1_000_000.0, gt=0)
    cash_buffer: float = Field(default=0.03, ge=0, le=1)

    @field_validator("start_date", "end_date")
    @classmethod
    def _normalize_date(cls, value: str) -> str:
        cleaned = str(value or "").strip().replace("-", "").replace("/", "")
        if len(cleaned) != 8 or not cleaned.isdigit():
            raise ValueError("date must be YYYYMMDD or YYYY-MM-DD")
        try:
            datetime.strptime(cleaned, "%Y%m%d")
        except ValueError as exc:
            raise ValueError(f"invalid date: {value}") from exc
        return cleaned

    @field_validator("score_column")
    @classmethod
    def _validate_score_column(cls, value: str) -> str:
        column = str(value or "").strip()
        if column not in ALLOWED_SCORE_COLUMNS:
            raise ValueError(f"unsupported score_column: {column}")
        if column == "model_score":
            raise ValueError("model_score is not supported in DSH v1; use a rule score column")
        return column

    @field_validator("top_n_values")
    @classmethod
    def _validate_top_n(cls, value: List[int]) -> List[int]:
        if not value or any(int(item) <= 0 for item in value):
            raise ValueError("top_n_values must be a non-empty list of positive integers")
        return [int(item) for item in value]

    @field_validator("active_caps")
    @classmethod
    def _validate_active_caps(cls, value: List[float]) -> List[float]:
        if not value or any(not (0 < float(item) <= 1) for item in value):
            raise ValueError("active_caps must be a non-empty list in (0, 1]")
        return [float(item) for item in value]

    @field_validator("rebalance_interval_days")
    @classmethod
    def _validate_rebalance(cls, value: Optional[List[int]]) -> Optional[List[int]]:
        if value is None:
            return None
        if not value or any(int(item) <= 0 for item in value):
            raise ValueError("rebalance_interval_days must be non-empty positive integers")
        return [int(item) for item in value]

    @field_validator("trailing_stop_pcts")
    @classmethod
    def _validate_trailing_stops(cls, value: Optional[List[float]]) -> Optional[List[float]]:
        if value is None:
            return None
        if not value or any(not (0 <= float(item) <= 1) for item in value):
            raise ValueError("trailing_stop_pcts must be a non-empty list in [0, 1]")
        return [float(item) for item in value]

    @field_validator("regime_modes")
    @classmethod
    def _validate_regime_modes(cls, value: Optional[List[str]]) -> Optional[List[str]]:
        if value is None:
            return None
        if not value:
            raise ValueError("regime_modes must not be empty when provided")
        return value

    @field_validator("regime_rules")
    @classmethod
    def _validate_regime_rules(cls, value: Optional[List[str]]) -> Optional[List[str]]:
        if value is None:
            return None
        if not value:
            raise ValueError("regime_rules must not be empty when provided")
        unknown = [item for item in value if item not in ALLOWED_REGIME_RULES]
        if unknown:
            raise ValueError(f"unsupported regime_rules: {unknown}")
        return value

    @model_validator(mode="after")
    def _validate_window(self) -> "PortfolioResearchPlan":
        start = datetime.strptime(self.start_date, "%Y%m%d").date()
        end = datetime.strptime(self.end_date, "%Y%m%d").date()
        if start > end:
            raise ValueError("start_date must be <= end_date")
        if (end - start).days > MAX_YEARS * 366:
            raise ValueError(f"date span exceeds {MAX_YEARS} years")
        return self

    def to_create_request(self) -> CreateResearchJobRequest:
        benchmark = UNIVERSE_BENCHMARKS[self.universe_index]
        weights = ["30:70"] if self.score_column == "composite_growth_cycle_score" else []
        return CreateResearchJobRequest(
            name=self.name or "DSH 组合回测",
            universe_index=self.universe_index,
            start_date=self.start_date,
            end_date=self.end_date,
            score_column=self.score_column,
            growth_cycle_weights=weights,
            top_n_values=self.top_n_values,
            selection_mode=self.selection_mode,
            threshold_lookback_days=self.threshold_lookback_days,
            max_positions=self.max_positions,
            horizon=self.horizon,
            rebalance_interval_days=self.rebalance_interval_days,
            active_caps=self.active_caps,
            transaction_cost=self.transaction_cost,
            trailing_stop_pcts=self.trailing_stop_pcts,
            regime_modes=self.regime_modes,
            regime_rules=self.regime_rules,
            industry_l1=self.industry_l1,
            initial_capital=self.initial_capital,
            cash_buffer=self.cash_buffer,
            index_benchmark_symbol=benchmark,
        )


def _validate_create_request(request: CreateResearchJobRequest) -> None:
    """Defensive v1 gate for a reconstructed stored spec."""
    if request.model_id or request.prediction_set_id or request.prediction_kind:
        raise HTTPException(
            status_code=422,
            detail="model_id/prediction_set_id 暂未开放给 DSH；v1 只支持 score_column",
        )
    if request.score_specs:
        raise HTTPException(
            status_code=422,
            detail="score_specs 暂未开放给 DSH；v1 只支持 score_column",
        )
    if request.force:
        raise HTTPException(status_code=422, detail="force is not allowed via DSH")
    if request.score_column == "model_score":
        raise HTTPException(status_code=422, detail="model_score is not supported in DSH v1")
    if request.universe_index not in UNIVERSE_BENCHMARKS:
        raise HTTPException(
            status_code=422,
            detail=f"unsupported universe_index: {request.universe_index}",
        )


def _span_years(start_date: str, end_date: str) -> float:
    start = datetime.strptime(start_date, "%Y%m%d").date()
    end = datetime.strptime(end_date, "%Y%m%d").date()
    return max(0.0, (end - start).days / 365.25)


def estimate_grid(request: CreateResearchJobRequest) -> Dict[str, Any]:
    """Approximate the sweep grid from the request's explicit axes.

    The worker can add dimensions from resolved regime/volatility arms; this
    estimate is deliberately a lower bound and is paired with a hard cap in
    prepare. The exact row count is written back by the worker on completion.
    """
    if request.score_specs:
        score_variants = len(request.score_specs)
    elif request.model_id:
        score_variants = 1
    else:
        score_variants = max(1, len(request.growth_cycle_weights or []))

    vol_arms = max(1, len(request.volatility_modes or [None]))
    target_vol_arms = max(1, len(request.target_vols or [None]))
    trailing_arms = (
        len(request.trailing_stop_pcts)
        if request.trailing_stop_pcts
        else 1
    )
    rebalance_arms = len(request.rebalance_interval_days or [request.horizon])
    regime_mode_arms = max(1, len(request.regime_modes or [None]))
    has_bull_regime = bool(
        request.regime_cash
        or any(mode == "bull_g60_else_cash" for mode in (request.regime_modes or []))
    )
    regime_rule_arms = (
        max(1, len(request.regime_rules or [request.regime_rule or "k_slow_anchor"]))
        if has_bull_regime
        else 1
    )

    rows = (
        score_variants
        * max(1, len(request.top_n_values))
        * max(1, len(request.active_caps))
        * rebalance_arms
        * vol_arms
        * target_vol_arms
        * trailing_arms
        * regime_mode_arms
        * regime_rule_arms
    )
    years = _span_years(request.start_date, request.end_date)
    if rows <= 20 and years <= 3:
        runtime_class = "small"
    elif rows <= 60 and years <= 5:
        runtime_class = "medium"
    else:
        runtime_class = "large"
    return {
        "estimated_rows": int(rows),
        "estimated_runtime_class": runtime_class,
        "span_years": round(years, 1),
        "axes": {
            "score_variants": score_variants,
            "top_n": len(request.top_n_values),
            "active_caps": len(request.active_caps),
            "rebalance": rebalance_arms,
            "volatility": vol_arms * target_vol_arms,
            "trailing_stop": trailing_arms,
            "regime_modes": regime_mode_arms,
            "regime_rules": regime_rule_arms,
        },
        "note": "estimated_rows 是显式轴的乘积下界；worker 解析出的派生轴可能使实际网格更大。",
    }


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
    jobs = get_trading_db_collections()["portfolio_research_jobs"]
    return int(
        jobs.count_documents(
            {"user_id": str(user_id), "status": {"$in": list(RUNNING_STATUSES)}}
        )
    )


def _check_running_jobs(user_id: str, *, hard: bool) -> int:
    running = _running_job_count(user_id)
    if hard and running >= MAX_RUNNING_JOBS:
        raise HTTPException(
            status_code=429,
            detail=(
                f"已有 {running} 个组合研究任务在排队/运行；"
                f"单用户同时最多 {MAX_RUNNING_JOBS} 个，请先等待完成"
            ),
        )
    return running


def _warnings(request: CreateResearchJobRequest, estimate: Dict[str, Any]) -> List[str]:
    warnings: List[str] = []
    if estimate["estimated_rows"] > 60:
        warnings.append("网格较大（>60 行），全历史窗口可能运行数小时。")
    if estimate["span_years"] > 5:
        warnings.append("时间跨度超过 5 年，数据加载与回测会明显变慢。")
    if estimate["estimated_rows"] > MAX_ROWS:
        warnings.append(f"估算行数超过硬上限 {MAX_ROWS}，prepare 会被拒绝。")
    if request.regime_rules and not (
        request.regime_cash
        or any(mode == "bull_g60_else_cash" for mode in (request.regime_modes or []))
    ):
        warnings.append("regime_rules 只有在 bull_g60_else_cash 模式下生效；当前组合可能不会用到。")
    if len(request.active_caps) * len(request.top_n_values) > 40:
        warnings.append("top_n × active_caps 组合较多，建议先缩小到一两个档位。")
    return warnings


def build_portfolio_research_options(user: Dict[str, Any]) -> Dict[str, Any]:
    today = date.today()
    suggested_start = today - timedelta(days=3 * 365)
    defaults = PortfolioResearchPlan(
        start_date=suggested_start.strftime("%Y%m%d"),
        end_date=today.strftime("%Y%m%d"),
    )
    return {
        "success": True,
        "module": MODULE_KEY,
        "universes": [
            {
                "key": key,
                "label": UNIVERSE_LABELS[key],
                "benchmark": UNIVERSE_BENCHMARKS[key],
            }
            for key in ("csi1000", "csi2000", "hs300", "a500")
        ],
        "score_columns": sorted(
            column for column in ALLOWED_SCORE_COLUMNS if column != "model_score"
        ),
        "regime_modes": ["off", "bull_g60_else_cash"],
        "regime_rules": sorted(ALLOWED_REGIME_RULES),
        "selection_modes": ["fixed_top_n", "dynamic_score_threshold"],
        "defaults": {
            "universe_index": defaults.universe_index,
            "score_column": defaults.score_column,
            "top_n_values": defaults.top_n_values,
            "max_positions": defaults.max_positions,
            "horizon": defaults.horizon,
            "active_caps": defaults.active_caps,
            "transaction_cost": defaults.transaction_cost,
            "selection_mode": defaults.selection_mode,
            "threshold_lookback_days": defaults.threshold_lookback_days,
            "initial_capital": defaults.initial_capital,
            "cash_buffer": defaults.cash_buffer,
        },
        "limits": {
            "max_rows": MAX_ROWS,
            "max_years": MAX_YEARS,
            "max_running_jobs": MAX_RUNNING_JOBS,
        },
        "quota": _quota_payload(user),
        "supported": {
            "model_id": False,
            "score_specs": False,
            "force": False,
            "activation": False,
        },
        "notes": [
            "结果均为样本内参数扫描，不是实盘预期；推荐需另行验证。",
            "提交后由 quant-portfolio-researcher 异步执行；用 portfolio_research_status 轮询。",
            "完整结果与按轴归因用 portfolio_research_result 读取。",
        ],
    }


def prepare_portfolio_research(
    user: Dict[str, Any], plan: PortfolioResearchPlan
) -> Dict[str, Any]:
    request = plan.to_create_request()
    _validate_create_request(request)
    require_module(user, MODULE_KEY)
    require_module_quota(user, MODULE_KEY)
    _check_running_jobs(str(user["id"]), hard=True)

    # Reuse the existing job builder for date/parameter validation. It does not
    # write anything; submit rebuilds the document from the consumed spec.
    _build_research_job_document(str(user["id"]), request)

    estimate = estimate_grid(request)
    if estimate["estimated_rows"] > MAX_ROWS:
        raise HTTPException(
            status_code=422,
            detail=(
                f"估算网格 {estimate['estimated_rows']} 行，超过 DSH 单次上限 "
                f"{MAX_ROWS} 行；请减少 top_n / active_caps / regime 档位"
            ),
        )

    spec = request.model_dump(mode="json")
    prepared = create_preparation(user_id=str(user["id"]), kind=KIND, spec=spec)
    return {
        "success": True,
        "prepare_id": prepared["prepare_id"],
        "spec": spec,
        "spec_hash": prepared["spec_hash"],
        "estimated_rows": estimate["estimated_rows"],
        "estimated_runtime_class": estimate["estimated_runtime_class"],
        "span_years": estimate["span_years"],
        "axes": estimate["axes"],
        "warnings": _warnings(request, estimate),
        "limits": {
            "max_rows": MAX_ROWS,
            "max_years": MAX_YEARS,
            "max_running_jobs": MAX_RUNNING_JOBS,
        },
        "quota": _quota_payload(user),
        "expires_at": prepared["expires_at"].isoformat() + "Z",
        "next_step": "把 spec/estimated_rows/warnings 展示给用户；用户明确确认后，调用 submit_portfolio_research(prepare_id, confirmed=true)。",
    }


def submit_portfolio_research(
    user: Dict[str, Any], prepare_id: str, confirmed: bool
) -> Dict[str, Any]:
    if confirmed is not True:
        raise HTTPException(
            status_code=400,
            detail="explicit confirmation required: submit only after the user says to run it",
        )
    require_module(user, MODULE_KEY)
    prepared = get_preparation(
        prepare_id=prepare_id, user_id=str(user["id"]), kind=KIND
    )
    spec = prepared.get("spec") or {}
    if compute_spec_hash(spec) != prepared.get("spec_hash"):
        raise HTTPException(status_code=409, detail="prepared spec hash mismatch")

    request = CreateResearchJobRequest(**spec)
    _validate_create_request(request)
    require_module_quota(user, MODULE_KEY)
    _check_running_jobs(str(user["id"]), hard=True)

    collections = get_trading_db_collections()
    _ensure_research_indexes(collections)
    job = _build_research_job_document(str(user["id"]), request)
    job.update(
        {
            "source": "dsh",
            "prepare_id": prepare_id,
            "spec_hash": prepared["spec_hash"],
            "requested_via": "dsh",
        }
    )

    # Consume last: a validation/quota failure above must not burn the id.
    consume_preparation(prepare_id=prepare_id, user_id=str(user["id"]), kind=KIND)
    collections["portfolio_research_jobs"].insert_one(job)
    consume_module_quota(user, MODULE_KEY)

    return {
        "success": True,
        "job_id": job["job_id"],
        "status": job.get("status", "pending"),
        "name": job.get("name"),
        "universe_index": job.get("universe_index"),
        "start_date": job.get("start_date"),
        "end_date": job.get("end_date"),
        "prepare_id": prepare_id,
        "spec_hash": prepared["spec_hash"],
        "quota": _quota_payload(user),
        "next_step": "轮询 portfolio_research_status(job_id)；完成后用 portfolio_research_result(job_id) 复盘。",
    }


def portfolio_research_status(user: Dict[str, Any], job_id: str) -> Dict[str, Any]:
    collections = get_trading_db_collections()
    job = collections["portfolio_research_jobs"].find_one(
        {"job_id": job_id, "user_id": str(user["id"])},
        {
            "_id": 0,
            "job_id": 1,
            "name": 1,
            "status": 1,
            "universe_index": 1,
            "start_date": 1,
            "end_date": 1,
            "result_id": 1,
            "created_at": 1,
            "updated_at": 1,
            "started_at": 1,
            "completed_at": 1,
            "heartbeat_at": 1,
            "progress_stage": 1,
            "progress_message": 1,
            "error_message": 1,
            "source": 1,
            "prepare_id": 1,
        },
    )
    if not job:
        raise HTTPException(status_code=404, detail="research job not found")

    result_summary: Optional[Dict[str, Any]] = None
    if job.get("result_id"):
        result = collections["portfolio_research_results"].find_one(
            {"job_id": job_id, "user_id": str(user["id"])},
            {
                "_id": 0,
                "result_id": 1,
                "row_count_total": 1,
                "data_watermark": 1,
                "created_at": 1,
            },
        )
        if result:
            result_summary = {
                "result_id": result.get("result_id"),
                "row_count_total": result.get("row_count_total"),
                "data_watermark": result.get("data_watermark"),
                "created_at": result.get("created_at"),
            }
    return {
        "success": True,
        "job": job,
        "result_summary": result_summary,
        "attributed_to": user.get("username"),
    }
