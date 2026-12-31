"""Portfolio research jobs and strategy publishing API."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Dict, List, Literal, Optional, Union
from zoneinfo import ZoneInfo
import os
import uuid

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field, field_validator, model_validator
from pymongo import ASCENDING, DESCENDING

from auth import get_current_user
from services.module_registry import require_module_quota, consume_module_quota
from services.portfolio_lineage_state import (
    VALID_EXECUTION_VENUES,
    resolve_execution_venue,
)
from db import get_db_collections, get_ml_db_collections, get_trading_db_collections
from services import portfolio_research_s3 as research_s3
from services.model_registry_lifecycle import transition_model
from services.model_visibility import (
    can_use_prediction_set,
    can_view,
    find_model_doc,
    find_prediction_set,
)


router = APIRouter(prefix="/portfolio-research", tags=["portfolio-research"])
logger = logging.getLogger(__name__)

UNIVERSE_BENCHMARK_SYMBOLS = {
    "csi1000": "000852.SH",
    "csi2000": "932000.CSI",
}

ATOMIC_SCORE_DIMENSIONS = {
    "technical",
    "fundamental",
    "value",
    "growth",
    "money_flow",
    "cycle",
}
ALLOWED_SCORE_COLUMNS = {
    "composite_score",
    "composite_balanced_score",
    "composite_aggressive_score",
    "composite_conservative_score",
    "composite_defensive_score",
    "composite_value_oriented_score",
    "composite_trading_oriented_score",
    "composite_growth_oriented_score",
    "composite_cycle_oriented_score",
    "composite_growth_cycle_score",
    *(f"{dimension}_score" for dimension in ATOMIC_SCORE_DIMENSIONS),
}
ALLOWED_REGIME_RULES = {
    "k_slow_anchor",
    "k_slow_anchor_with_volume",
    "k_slow_anchor_with_volatility",
    "k_slow_anchor_with_vol_and_atr",
    "k_fast_price",
    "k_fast_symmetric",
    "k_fast_only",
}


def _blank_to_none(value: Any) -> Any:
    """Treat HTML empty inputs as unset so clients do not trip 422 float parsing."""
    if value == "" or value is None:
        return None
    return value


def _strip_to_none(value: Any) -> Any:
    """Trim free-form identifiers and treat whitespace-only values as unset."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _normalize_regime_rule(value: Any) -> Optional[str]:
    value = _blank_to_none(value)
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text not in ALLOWED_REGIME_RULES:
        raise ValueError(f"unsupported regime_rule: {text}")
    return text


def _normalize_regime_rules(value: Any) -> Optional[List[str]]:
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError("regime_rules must be a list of preset ids")
    rules: List[str] = []
    for item in value:
        normalized = _normalize_regime_rule(item)
        if normalized and normalized not in rules:
            rules.append(normalized)
    if not rules:
        raise ValueError("regime_rules must include at least one preset")
    return rules


class ColumnScoreSpec(BaseModel):
    mode: Literal["column"]
    column: str

    @field_validator("column")
    @classmethod
    def _validate_column(cls, value: str) -> str:
        column = str(value).strip()
        if column not in ALLOWED_SCORE_COLUMNS:
            raise ValueError(f"unsupported score column: {column}")
        return column


class WeightedScoreSpec(BaseModel):
    mode: Literal["weighted"]
    weights: Dict[str, float]

    @field_validator("weights")
    @classmethod
    def _validate_weights(cls, value: Dict[str, float]) -> Dict[str, float]:
        if not value:
            raise ValueError("weights must not be empty")
        unknown = sorted(set(value) - ATOMIC_SCORE_DIMENSIONS)
        if unknown:
            raise ValueError(f"unsupported score dimensions: {unknown}")
        if any(float(weight) < 0 for weight in value.values()):
            raise ValueError("weights must be non-negative")
        if sum(float(weight) for weight in value.values()) <= 0:
            raise ValueError("weights must have a positive total")
        return {str(dimension): float(weight) for dimension, weight in value.items()}


ScoreSpec = Annotated[
    Union[ColumnScoreSpec, WeightedScoreSpec],
    Field(discriminator="mode"),
]
RegimeMode = Literal["off", "bull_g60_else_cash"]


class CreateResearchJobRequest(BaseModel):
    name: str = Field(default="组合研究")
    universe_index: str = Field(default="csi1000")
    start_date: str
    end_date: str
    evaluation_protocol: Literal["in_sample", "walk_forward", "oos_holdout"] = Field(
        default="in_sample",
        description=(
            "Declared evaluation protocol. walk_forward means the model itself is "
            "walk-forward; oos_holdout means this job's window starts strictly after "
            "selection_end_date and the selection window is recorded in params."
        ),
    )
    selection_start_date: Optional[str] = Field(
        default=None, description="OOS holdout: start of the window used to select parameters"
    )
    selection_end_date: Optional[str] = Field(
        default=None, description="OOS holdout: end of the window used to select parameters"
    )
    score_column: str = Field(default="composite_growth_cycle_score")
    model_id: Optional[str] = Field(
        default=None,
        description=(
            "quant_ml.model_predictions model_id. Forces score_column=model_score; "
            "mutually exclusive with score_specs / growth_cycle_weights."
        ),
    )
    prediction_kind: Optional[Literal["research", "shadow"]] = Field(
        default=None,
        description=(
            "Model prediction stream: research = PIT backfill (research=true); "
            "shadow = live artifact rows (shadow=true). Defaults to research when "
            "model_id is set. Legacy jobs without this field keep the old all-rows merge."
        ),
    )
    prediction_set_id: Optional[str] = Field(
        default=None,
        max_length=200,
        description=(
            "Exact prediction_set_id from quant_ml.prediction_sets. When omitted, "
            "a single active set for model_id + prediction_kind is resolved; "
            "multiple matches require this field."
        ),
    )
    growth_cycle_weights: List[str] = Field(default_factory=lambda: ["30:70"])
    score_specs: Optional[List[ScoreSpec]] = None
    top_n_values: List[int] = Field(default_factory=lambda: [10, 20, 50])
    selection_mode: Literal["fixed_top_n", "dynamic_score_threshold"] = Field(default="fixed_top_n")
    threshold_lookback_days: int = Field(default=10, ge=1)
    max_positions: int = Field(default=20, ge=1)
    horizon: int = Field(default=20, ge=1)
    rebalance_interval_days: Optional[List[int]] = None
    active_caps: List[float] = Field(default_factory=lambda: [0.2, 0.25, 0.3, 0.4])
    volatility_modes: Optional[List[Literal["off", "cash_drag", "renormalize"]]] = Field(
        default=None,
        description="Volatility sweep modes; None keeps the legacy vol_off-only path.",
    )
    target_vols: Optional[List[float]] = Field(
        default=None,
        description="Annualized target vols paired with volatility_modes, e.g. 0.15.",
    )
    volatility_column: Optional[str] = Field(
        default=None,
        description="Panel column used for volatility scaling; default vol_20d_annual.",
    )
    transaction_cost: float = Field(default=0.001, ge=0)
    buy_commission_rate: Optional[float] = Field(default=None, ge=0)
    sell_commission_rate: Optional[float] = Field(default=None, ge=0)
    min_commission: Optional[float] = Field(default=None, ge=0)
    stamp_tax_rate: Optional[float] = Field(default=None, ge=0)
    transfer_fee_rate: Optional[float] = Field(default=None, ge=0)
    index_benchmark_symbol: str = Field(default="000852.SH")
    cash_buffer: float = Field(default=0.03, ge=0, le=1)
    initial_capital: float = Field(default=1_000_000.0, gt=0)
    intra_period_cash: bool = Field(
        default=False,
        description=(
            "Research-only one-way intra-period cash exit after the index turns bearish. "
            "Live construction does not implement it; activation blocks when true."
        ),
    )
    trailing_stop_pct: Optional[float] = Field(default=None, ge=0, le=1)
    trailing_stop_pcts: Optional[List[float]] = None
    industry_l1: Optional[str] = Field(default=None, description="Optional Shenwan L1 code or name filter")
    regime_cash: bool = Field(
        default=False,
        description="If true and regime_modes is omitted, run only bull-invest / non-bull-cash.",
    )
    regime_modes: Optional[List[RegimeMode]] = Field(
        default=None,
        min_length=1,
        description="Position modes to sweep: off and/or bull_g60_else_cash. Independent first-class arms.",
    )
    regime_rule: Optional[str] = Field(
        default=None,
        description=(
            "Index regime label preset used by non-bull cash. "
            "Default k_slow_anchor; k_slow_anchor_with_vol_and_atr is volume-price timing."
        ),
    )
    regime_rules: Optional[List[str]] = Field(
        default=None,
        min_length=1,
        description=(
            "Non-bull cash presets to sweep in one job (user-selected). "
            "When set, overrides regime_rule. Does not default to all presets."
        ),
    )
    force: bool = Field(default=False)

    @field_validator("industry_l1", mode="before")
    @classmethod
    def _optional_industry_blank(cls, value: Any) -> Any:
        return _blank_to_none(value)

    @field_validator("selection_start_date", "selection_end_date", mode="before")
    @classmethod
    def _optional_selection_dates(cls, value: Any) -> Any:
        return _strip_to_none(value)

    @field_validator("model_id", mode="before")
    @classmethod
    def _optional_model_id(cls, value: Any) -> Any:
        return _strip_to_none(value)

    @field_validator("volatility_column", mode="before")
    @classmethod
    def _optional_volatility_column(cls, value: Any) -> Any:
        return _blank_to_none(value)

    @field_validator("target_vols")
    @classmethod
    def _validate_target_vols(cls, value: Optional[List[float]]) -> Optional[List[float]]:
        if value is None:
            return None
        vols = [float(item) for item in value]
        if not vols:
            return None
        if any(vol <= 0 or vol > 2 for vol in vols):
            raise ValueError("target_vols must be in (0, 2]")
        return vols

    @field_validator(
        "buy_commission_rate",
        "sell_commission_rate",
        "min_commission",
        "stamp_tax_rate",
        "transfer_fee_rate",
        "trailing_stop_pct",
        mode="before",
    )
    @classmethod
    def _optional_float_blank(cls, value: Any) -> Any:
        return _blank_to_none(value)

    @field_validator("regime_rule", mode="before")
    @classmethod
    def _optional_regime_rule(cls, value: Any) -> Any:
        return _normalize_regime_rule(value)

    @field_validator("regime_rules", mode="before")
    @classmethod
    def _optional_regime_rules(cls, value: Any) -> Any:
        if value is None:
            return None
        return _normalize_regime_rules(value)

    @model_validator(mode="after")
    def _validate_score_inputs(self) -> "CreateResearchJobRequest":
        if self.score_specs and "growth_cycle_weights" in self.model_fields_set and self.growth_cycle_weights:
            raise ValueError("score_specs and growth_cycle_weights are mutually exclusive")
        if self.prediction_kind and not self.model_id and not self.prediction_set_id:
            raise ValueError("prediction_kind requires model_id or prediction_set_id")
        if self.prediction_set_id:
            if self.score_specs is not None:
                raise ValueError("prediction_set_id cannot be combined with score_specs")
            if "growth_cycle_weights" in self.model_fields_set and self.growth_cycle_weights:
                raise ValueError("prediction_set_id cannot be combined with growth_cycle_weights")
        if self.model_id:
            if self.score_specs is not None:
                raise ValueError("model_id cannot be combined with score_specs")
            if "growth_cycle_weights" in self.model_fields_set and self.growth_cycle_weights:
                raise ValueError("model_id cannot be combined with growth_cycle_weights")
            if "score_column" in self.model_fields_set and self.score_column != "model_score":
                raise ValueError("model_id requires score_column='model_score'")
        elif (
            "score_column" in self.model_fields_set
            and self.score_column == "model_score"
            and not self.prediction_set_id
        ):
            raise ValueError("score_column='model_score' requires model_id or prediction_set_id")
        if self.selection_mode == "dynamic_score_threshold":
            if len(self.top_n_values) != 1 or self.top_n_values[0] <= 0:
                raise ValueError("dynamic_score_threshold requires top_n_values to contain exactly one positive integer")
            if self.max_positions < self.top_n_values[0]:
                raise ValueError("max_positions must be greater than or equal to the dynamic top_n value")
        return self


class LivePreviewRequest(BaseModel):
    combo_key: Optional[str] = Field(
        default=None,
        description="Result row combo_key. Required when the result has multiple rows.",
    )
    selected_row: Optional[Dict[str, Any]] = Field(
        default=None,
        description=(
            "Row identity (score_variant/variant/top_n/rebalance_interval_days/"
            "trailing_stop_pct/regime_mode/max_industry_weight). Used when the row "
            "has no saved combo detail JSON."
        ),
    )
    as_of_date: Optional[str] = Field(
        default=None,
        description="YYYYMMDD preview date; defaults to today (UTC).",
    )


class ActivateResearchComboRequest(BaseModel):
    """Schedule a research combo to replace the live book at a rebalance date."""

    execution_venue: Literal["paper", "live"] = Field(
        default="paper",
        description="paper keeps the rollout simulated; live publishes real signals.",
    )
    effective_date: Optional[str] = Field(
        default=None,
        description="YYYYMMDD switch date; defaults to the next rebalance date of the active lineage.",
    )
    generate_now: bool = Field(
        default=False,
        description=(
            "Apply the activation today, generate the first plan immediately and "
            "auto-approve it. Live publish still requires the normal preflight."
        ),
    )
    auto_approve: bool = Field(
        default=True,
        description="Auto-approve the first generated plan (review is still required before publish).",
    )
    admin_override: bool = Field(
        default=False,
        description="Allow activation despite unexplained research/live parity differences.",
    )
    name: Optional[str] = None
    comment: str = ""

    @field_validator("effective_date")
    @classmethod
    def _validate_effective_date(cls, value: Optional[str]) -> Optional[str]:
        if value in (None, ""):
            return None
        normalized = _normalize_date(str(value))
        if not normalized:
            raise ValueError("effective_date must be YYYYMMDD")
        return normalized


class CreateOosValidationRequest(BaseModel):
    """Fixed-combo holdout check for a selected research row."""

    row: Dict[str, Any] = Field(description="Selected result row identity from the source job")
    selection_start_date: Optional[str] = None
    selection_end_date: Optional[str] = None
    holdout_start_date: str
    holdout_end_date: str
    name: Optional[str] = None


class PublishResearchResultRequest(BaseModel):
    status: str = Field(default="draft", pattern="^(draft|enabled)$")
    preset_id: Optional[str] = None
    name: Optional[str] = None
    create_new_version: bool = Field(default=False)
    comment: str = Field(default="")
    selected_row: Optional[Dict[str, Any]] = None


class RerunResearchJobRequest(BaseModel):
    """Clone a research job; optional fields override the source job params.

    Unset fields keep the source values. ``force`` defaults to true so a rerun
    is not skipped by cache/idempotency.
    """

    name: Optional[str] = None
    universe_index: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    evaluation_protocol: Optional[Literal["in_sample", "walk_forward", "oos_holdout"]] = None
    selection_start_date: Optional[str] = None
    selection_end_date: Optional[str] = None
    score_column: Optional[str] = None
    model_id: Optional[str] = None
    prediction_kind: Optional[Literal["research", "shadow"]] = None
    prediction_set_id: Optional[str] = Field(default=None, max_length=200)
    growth_cycle_weights: Optional[List[str]] = None
    score_specs: Optional[List[ScoreSpec]] = None
    top_n_values: Optional[List[int]] = None
    selection_mode: Optional[Literal["fixed_top_n", "dynamic_score_threshold"]] = None
    threshold_lookback_days: Optional[int] = Field(default=None, ge=1)
    max_positions: Optional[int] = Field(default=None, ge=1)
    horizon: Optional[int] = Field(default=None, ge=1)
    rebalance_interval_days: Optional[List[int]] = None
    active_caps: Optional[List[float]] = None
    volatility_modes: Optional[List[Literal["off", "cash_drag", "renormalize"]]] = None
    target_vols: Optional[List[float]] = None
    volatility_column: Optional[str] = None
    transaction_cost: Optional[float] = Field(default=None, ge=0)
    buy_commission_rate: Optional[float] = Field(default=None, ge=0)
    sell_commission_rate: Optional[float] = Field(default=None, ge=0)
    min_commission: Optional[float] = Field(default=None, ge=0)
    stamp_tax_rate: Optional[float] = Field(default=None, ge=0)
    transfer_fee_rate: Optional[float] = Field(default=None, ge=0)
    index_benchmark_symbol: Optional[str] = None
    cash_buffer: Optional[float] = Field(default=None, ge=0, le=1)
    initial_capital: Optional[float] = Field(default=None, gt=0)
    intra_period_cash: Optional[bool] = None
    trailing_stop_pct: Optional[float] = Field(default=None, ge=0, le=1)
    trailing_stop_pcts: Optional[List[float]] = None
    industry_l1: Optional[str] = None
    regime_cash: Optional[bool] = None
    regime_modes: Optional[List[RegimeMode]] = Field(default=None, min_length=1)
    regime_rule: Optional[str] = None
    regime_rules: Optional[List[str]] = Field(default=None, min_length=1)
    force: bool = Field(default=True, description="Default true so a rerun is not skipped by cache/idempotency")

    @field_validator(
        "horizon",
        "transaction_cost",
        "buy_commission_rate",
        "sell_commission_rate",
        "min_commission",
        "stamp_tax_rate",
        "transfer_fee_rate",
        "cash_buffer",
        "initial_capital",
        "trailing_stop_pct",
        "index_benchmark_symbol",
        "industry_l1",
        "volatility_column",
        mode="before",
    )
    @classmethod
    def _optional_blank(cls, value: Any) -> Any:
        return _blank_to_none(value)

    @field_validator("target_vols")
    @classmethod
    def _validate_target_vols(cls, value: Optional[List[float]]) -> Optional[List[float]]:
        if value is None:
            return None
        vols = [float(item) for item in value]
        if not vols:
            return None
        if any(vol <= 0 or vol > 2 for vol in vols):
            raise ValueError("target_vols must be in (0, 2]")
        return vols

    @field_validator("model_id", mode="before")
    @classmethod
    def _optional_model_id(cls, value: Any) -> Any:
        return _strip_to_none(value)

    @field_validator("regime_rule", mode="before")
    @classmethod
    def _optional_regime_rule(cls, value: Any) -> Any:
        return _normalize_regime_rule(value)

    @field_validator("regime_rules", mode="before")
    @classmethod
    def _optional_regime_rules_rerun(cls, value: Any) -> Any:
        if value is None:
            return None
        return _normalize_regime_rules(value)

    @field_validator("rebalance_interval_days", "top_n_values", "active_caps", "trailing_stop_pcts", "regime_modes", mode="before")
    @classmethod
    def _drop_null_list_items(cls, value: Any) -> Any:
        """Axios JSON-encodes NaN as null; drop those items instead of 422."""
        if not isinstance(value, list):
            return value
        return [item for item in value if item is not None]

    @model_validator(mode="after")
    def _validate_score_inputs(self) -> "RerunResearchJobRequest":
        if self.score_specs and self.growth_cycle_weights:
            raise ValueError("score_specs and growth_cycle_weights are mutually exclusive")
        # Only what the caller actually overrode is checked here; unset fields fall
        # back to the source job and the merged payload is revalidated by
        # CreateResearchJobRequest.
        if self.selection_mode == "dynamic_score_threshold":
            if self.top_n_values is not None and (len(self.top_n_values) != 1 or self.top_n_values[0] <= 0):
                raise ValueError("dynamic_score_threshold requires top_n_values to contain exactly one positive integer")
            if self.max_positions is not None and self.top_n_values and self.max_positions < self.top_n_values[0]:
                raise ValueError("max_positions must be greater than or equal to the dynamic top_n value")
        return self


def _jsonable(value: Any) -> Any:
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    return value


def _current_user_id(current_user: Dict[str, Any]) -> str:
    user_id = current_user.get("id")
    if not user_id:
        raise HTTPException(status_code=401, detail="current user id is missing")
    return str(user_id)


def _reviewer(current_user: Dict[str, Any]) -> str:
    return str(current_user.get("username") or current_user.get("email") or current_user.get("id") or "unknown")


def _normalize_date(value: str) -> str:
    raw = str(value or "").replace("-", "").strip()
    if len(raw) >= 8 and raw[:8].isdigit():
        return raw[:8]
    raise HTTPException(status_code=400, detail=f"invalid date: {value}")


def _ensure_research_indexes(collections: Dict[str, Any]) -> None:
    collections["portfolio_research_jobs"].create_index([("job_id", ASCENDING)], unique=True)
    collections["portfolio_research_jobs"].create_index([("user_id", ASCENDING), ("created_at", DESCENDING)])
    collections["portfolio_research_jobs"].create_index([("status", ASCENDING), ("created_at", ASCENDING)])
    collections["portfolio_research_results"].create_index([("result_id", ASCENDING)], unique=True)
    collections["portfolio_research_results"].create_index([("job_id", ASCENDING)])
    collections["portfolio_research_results"].create_index([("user_id", ASCENDING), ("created_at", DESCENDING)])
    collections["portfolio_research_reviews"].create_index([("job_id", ASCENDING), ("created_at", DESCENDING)])
    collections["portfolio_research_reviews"].create_index([("research_result_id", ASCENDING), ("created_at", DESCENDING)])
    collections["portfolio_strategy_param_presets"].create_index([("preset_id", ASCENDING)], unique=True)
    collections["portfolio_strategy_param_presets"].create_index([("strategy_template_id", ASCENDING), ("status", ASCENDING)])
    collections["portfolio_strategy_param_presets"].create_index(
        [("user_id", ASCENDING), ("strategy_template_id", ASCENDING), ("params_hash", ASCENDING), ("status", ASCENDING)]
    )
    collections["portfolio_strategy_activations"].create_index([("activation_id", ASCENDING)], unique=True)
    collections["portfolio_strategy_activations"].create_index([("status", ASCENDING), ("effective_date", ASCENDING)])
    collections["portfolio_strategy_activations"].create_index([("user_id", ASCENDING), ("created_at", DESCENDING)])


def _as_list(value: Any) -> List[str]:
    if isinstance(value, list):
        return [str(item) for item in value if item]
    if value:
        return [str(value)]
    return []


def _latest_stock_score_date(stock_scores: Any, job: Dict[str, Any]) -> Optional[str]:
    params = job.get("params") or {}
    end_date = str(params.get("end_date") or job.get("end_date") or "").replace("-", "")
    if not end_date:
        return None
    query: Dict[str, Any] = {"score_date": {"$lte": end_date}}
    universes = _as_list(params.get("universe_index") or job.get("universe_index"))
    if not universes:
        return None
    query["index_codes"] = {"$in": universes}
    row = stock_scores.find_one(query, {"_id": 0, "score_date": 1}, sort=[("score_date", DESCENDING)])
    return str(row["score_date"]) if row and row.get("score_date") else None


def _normalized_watermark(job: Dict[str, Any], result: Optional[Dict[str, Any]], stock_scores: Any = None) -> Dict[str, Any]:
    watermark = dict((result or {}).get("data_watermark") or job.get("data_watermark") or {})
    if "backtest_score_max_date" not in watermark and watermark.get("stock_scores_max_date"):
        # Older research results used stock_scores_max_date for the backtestable dataset max date.
        watermark["backtest_score_max_date"] = watermark.get("stock_scores_max_date")
        latest_score = _latest_stock_score_date(stock_scores, job) if stock_scores is not None else None
        if latest_score:
            watermark["stock_scores_max_date"] = latest_score
    return watermark


_STUDY_VOLATILE_PARAM_KEYS = {
    "name",
    "force",
    "resume_checkpoint",
    "use_panel_cache",
    "end_date",
    "rerun_of_job_id",
    "data_quality",
    "verbose",
}


def _research_data_quality(job: Dict[str, Any]) -> Dict[str, Any]:
    """Explicit or name-prefix data-quality marker for a research job.

    Existing invalid-hfq jobs were labelled manually in the name before the
    hfq/lot-sizing fix; keep that marker visible instead of letting them pass
    as normal evidence. New jobs can set ``params.data_quality`` directly.
    """

    explicit = job.get("data_quality") or (job.get("params") or {}).get("data_quality")
    if isinstance(explicit, dict) and explicit.get("status"):
        return explicit
    if isinstance(explicit, str) and explicit.strip():
        value = explicit.strip().lower()
        return {
            "status": "invalid" if value.startswith("invalid") else "valid",
            "reason": value if value.startswith("invalid") else None,
            "label": explicit.strip(),
        }

    name = str(job.get("name") or "").strip()
    lower = name.lower()
    if lower.startswith("[invalid-hfq]"):
        return {"status": "invalid", "reason": "invalid_hfq", "label": "invalid-hfq"}
    if lower.startswith("[invalid-"):
        closing = name.find("]")
        label = name[1:closing] if closing > 1 else name[1:].strip()
        return {
            "status": "invalid",
            "reason": label.replace("-", "_").lower(),
            "label": label,
        }
    return {"status": "valid", "reason": None, "label": None}


def _research_study_key(job: Dict[str, Any]) -> str:
    """Stable identity of a study across reruns / end-date extensions.

    ``end_date`` (and execution-only flags) are excluded so a rerun extending
    the same study does not masquerade as independent evidence.
    """

    params = dict(job.get("params") or {})
    params.setdefault("universe_index", job.get("universe_index"))
    params.setdefault("start_date", job.get("start_date"))
    for key in _STUDY_VOLATILE_PARAM_KEYS:
        params.pop(key, None)
    payload = json.dumps(
        params, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


_OOS_FIXED_COMBO_KEYS = (
    "top_n",
    "rebalance_interval_days",
    "variant",
    "construction_mode",
    "max_industry_weight",
    "trailing_stop_pct",
    "regime_mode",
    "regime_rule",
    "volatility_mode",
    "target_vol_annual",
    "selection_mode",
    "threshold_lookback_days",
    "max_positions",
    "score_variant",
    "score_column",
    "entry_stock_filter",
    "path_gate",
)


def _fixed_combo_from_row(row: Dict[str, Any]) -> Dict[str, Any]:
    return {key: row.get(key) for key in _OOS_FIXED_COMBO_KEYS if key in row}


def _job_summary(job: Dict[str, Any], result: Optional[Dict[str, Any]] = None, stock_scores: Any = None) -> Dict[str, Any]:
    row = dict(job)
    params = job.get("params") or {}
    row["data_quality"] = _research_data_quality(job)
    row["study_key"] = _research_study_key(job)
    prediction_kind = params.get("prediction_kind")
    if not prediction_kind and params.get("model_id"):
        # Pre-P0 ML jobs did not record the stream; label them so the UI does
        # not imply a precision the row does not have.
        prediction_kind = "legacy"
    row["prediction_kind"] = prediction_kind
    row["prediction_set_id"] = params.get("prediction_set_id")
    row["data_watermark"] = _normalized_watermark(job, result, stock_scores)
    if result:
        row["best_row"] = result.get("best_row")
        row["row_count_total"] = result.get("row_count_total")
        row["candidate_strategy_config"] = result.get("candidate_strategy_config")
        row["published_preset_id"] = result.get("published_preset_id")
        row["published_status"] = result.get("published_status")
        row["published_at"] = result.get("published_at")
        row["publish_action"] = result.get("publish_action")
    return row


_DEPLOYMENT_PAPER_STATUSES = frozenset({"executed_paper", "partially_executed"})


def _deployment_plan_is_paper(row: Dict[str, Any]) -> bool:
    """Mirror portfolio_plans._plan_is_paper_activity without importing it.

    `approved` counts only for rolling-paper lineages; an approved plan on an
    account-equity lineage is still gated on live signals.
    """

    status = str(row.get("status") or "")
    if status in _DEPLOYMENT_PAPER_STATUSES:
        return True
    if status != "approved":
        return False
    capital_basis = row.get("capital_basis") or (
        (row.get("params_snapshot") or {}).get("capital_basis")
    )
    return str(capital_basis or "") == "rolling_paper"


def _deployment_venue_by_lineage(
    collections: Dict[str, Any],
    finance_collections: Dict[str, Any],
    user_id: str,
    lineage_plans: Dict[tuple, List[Dict[str, Any]]],
) -> Dict[tuple, str]:
    controls_coll = collections.get("portfolio_lineage_controls")
    strategy_ids = sorted({key[0] for key in lineage_plans})
    params_hashes = sorted({key[1] for key in lineage_plans})
    control_by_key: Dict[tuple, Dict[str, Any]] = {}
    if controls_coll is not None and lineage_plans:
        for control in controls_coll.find(
            {
                "user_id": user_id,
                "strategy_template_id": {"$in": strategy_ids},
                "params_hash": {"$in": params_hashes},
            },
            {
                "_id": 0,
                "strategy_template_id": 1,
                "params_hash": 1,
                "execution_venue": 1,
            },
        ):
            key = (
                str(control.get("strategy_template_id") or ""),
                str(control.get("params_hash") or ""),
            )
            if key in lineage_plans:
                control_by_key[key] = control

    venue_by_key: Dict[tuple, str] = {}
    probe_keys = []
    for key in lineage_plans:
        stored = (control_by_key.get(key) or {}).get("execution_venue")
        if stored in VALID_EXECUTION_VENUES:
            venue_by_key[key] = str(stored)
        else:
            probe_keys.append(key)

    live_plan_ids: set = set()
    signals_coll = (finance_collections or {}).get("trade_signals")
    if probe_keys and signals_coll is not None:
        probe_plan_ids = [
            plan.get("plan_id")
            for key in probe_keys
            for plan in lineage_plans.get(key, [])
            if plan.get("plan_id")
        ]
        if probe_plan_ids:
            live_plan_ids = {
                str(plan_id)
                for plan_id in signals_coll.distinct(
                    "plan_id",
                    {
                        "user_id": user_id,
                        "plan_id": {"$in": probe_plan_ids},
                        "mode": "live",
                    },
                )
                if plan_id
            }

    for key, plans in lineage_plans.items():
        if key in venue_by_key:
            continue
        has_live = any(str(plan.get("plan_id")) in live_plan_ids for plan in plans)
        has_paper = any(_deployment_plan_is_paper(plan) for plan in plans)
        latest = plans[-1] if plans else {}
        capital_basis = latest.get("capital_basis") or (
            (latest.get("params_snapshot") or {}).get("capital_basis")
        )
        venue_by_key[key] = resolve_execution_venue(
            control_by_key.get(key),
            has_live_signals=has_live,
            has_paper_activity=has_paper,
            capital_basis=capital_basis,
        )
    return venue_by_key


def _attach_research_deployment(
    collections: Dict[str, Any],
    finance_collections: Dict[str, Any],
    user_id: str,
    jobs: List[Dict[str, Any]],
) -> None:
    """Attach research -> preset -> plan -> lineage deployment chain to jobs.

    Uses the preset-side ``research_job_id`` / ``research_result_id`` joins
    because ``portfolio_research_results.published_preset_id`` is not populated
    reliably. Venue comes from the lineage control, or a batched live-signal
    probe plus paper plan statuses when the control has no stored venue.
    """

    if not jobs:
        return
    presets_coll = collections.get("portfolio_strategy_param_presets")
    plans_coll = collections.get("portfolio_trade_plans")
    if presets_coll is None or plans_coll is None:
        return

    job_ids = {str(job.get("job_id")) for job in jobs if job.get("job_id")}
    result_ids = {str(job.get("result_id")) for job in jobs if job.get("result_id")}
    result_to_job = {
        str(job.get("result_id")): str(job.get("job_id"))
        for job in jobs
        if job.get("result_id") and job.get("job_id")
    }
    clauses = []
    if job_ids:
        clauses.append({"research_job_id": {"$in": sorted(job_ids)}})
        clauses.append({"latest_research_job_id": {"$in": sorted(job_ids)}})
    if result_ids:
        clauses.append({"research_result_id": {"$in": sorted(result_ids)}})
        clauses.append({"latest_research_result_id": {"$in": sorted(result_ids)}})
    if not clauses:
        return

    presets = list(
        presets_coll.find(
            {"$or": clauses},
            {
                "_id": 0,
                "preset_id": 1,
                "status": 1,
                "strategy_template_id": 1,
                "research_job_id": 1,
                "latest_research_job_id": 1,
                "research_result_id": 1,
                "latest_research_result_id": 1,
                "research_combo_key": 1,
            },
        )
    )
    preset_job: Dict[str, str] = {}
    for preset in presets:
        preset_id = str(preset.get("preset_id") or "")
        if not preset_id:
            continue
        for field in ("research_job_id", "latest_research_job_id"):
            value = str(preset.get(field) or "")
            if value and value in job_ids:
                preset_job[preset_id] = value
                break
        if preset_id in preset_job:
            continue
        for field in ("research_result_id", "latest_research_result_id"):
            value = str(preset.get(field) or "")
            if value and value in result_to_job:
                preset_job[preset_id] = result_to_job[value]
                break
    if not preset_job:
        return

    plan_projection = {
        "_id": 0,
        "plan_id": 1,
        "preset_id": 1,
        "strategy_template_id": 1,
        "params_hash": 1,
        "base_date": 1,
        "created_at": 1,
        "status": 1,
        "capital_basis": 1,
        "params_snapshot": 1,
    }
    plans = list(
        plans_coll.find(
            {"user_id": user_id, "preset_id": {"$in": sorted(preset_job)}},
            plan_projection,
        )
    )
    plans_by_preset: Dict[str, List[Dict[str, Any]]] = {}
    lineage_plans: Dict[tuple, List[Dict[str, Any]]] = {}
    for plan in plans:
        preset_id = str(plan.get("preset_id") or "")
        if not preset_id:
            continue
        plans_by_preset.setdefault(preset_id, []).append(plan)
        key = (
            str(plan.get("strategy_template_id") or ""),
            str(plan.get("params_hash") or ""),
        )
        if key[0] and key[1]:
            lineage_plans.setdefault(key, []).append(plan)

    def _plan_sort_key(row: Dict[str, Any]):
        return (
            str(row.get("base_date") or ""),
            str(row.get("created_at") or ""),
        )

    for rows in plans_by_preset.values():
        rows.sort(key=_plan_sort_key)
    for rows in lineage_plans.values():
        rows.sort(key=_plan_sort_key)

    venues = _deployment_venue_by_lineage(
        collections, finance_collections, user_id, lineage_plans
    )
    preset_blocks: Dict[str, List[Dict[str, Any]]] = {}
    for preset in presets:
        preset_id = str(preset.get("preset_id") or "")
        job_id = preset_job.get(preset_id)
        if not job_id:
            continue
        plans_for_preset = plans_by_preset.get(preset_id, [])
        latest = plans_for_preset[-1] if plans_for_preset else {}
        strategy_template_id = str(
            latest.get("strategy_template_id")
            or preset.get("strategy_template_id")
            or ""
        )
        params_hash = str(latest.get("params_hash") or "")
        lineage_key = (strategy_template_id, params_hash)
        preset_blocks.setdefault(job_id, []).append(
            {
                "preset_id": preset_id,
                "status": preset.get("status"),
                "combo_key": preset.get("research_combo_key"),
                "plan_count": len(plans_for_preset),
                "latest_plan_id": latest.get("plan_id"),
                "latest_plan_base_date": latest.get("base_date"),
                "latest_plan_status": latest.get("status"),
                "strategy_template_id": strategy_template_id,
                "params_hash": params_hash,
                "portfolio_key": (
                    f"{strategy_template_id}:{params_hash}"
                    if strategy_template_id and params_hash
                    else None
                ),
                "execution_venue": venues.get(lineage_key) if plans_for_preset else None,
            }
        )

    for job in jobs:
        blocks = sorted(
            preset_blocks.get(str(job.get("job_id")), []),
            key=lambda row: (str(row.get("latest_plan_base_date") or ""), row.get("preset_id") or ""),
            reverse=True,
        )
        active = [row for row in blocks if row.get("plan_count")]
        job["deployment"] = {
            "preset_count": len(blocks),
            "plan_count": sum(int(row.get("plan_count") or 0) for row in blocks),
            "has_live": any(
                row.get("execution_venue") == "live" for row in active
            ),
            "has_paper": any(
                row.get("execution_venue") == "paper" for row in active
            ),
            "latest_base_date": next(
                (
                    row.get("latest_plan_base_date")
                    for row in active
                    if row.get("latest_plan_base_date")
                ),
                None,
            ),
            "presets": blocks,
        }


RESEARCH_JOB_LIST_PROJECTION = {
    "_id": 0,
    "job_id": 1,
    "user_id": 1,
    "name": 1,
    "strategy_family": 1,
    "universe_index": 1,
    "start_date": 1,
    "end_date": 1,
    "params": 1,
    "status": 1,
    "attempts": 1,
    "result_id": 1,
    "error_message": 1,
    "created_at": 1,
    "updated_at": 1,
    "started_at": 1,
    "completed_at": 1,
    "heartbeat_at": 1,
    "progress_stage": 1,
    "progress_message": 1,
    "data_watermark": 1,
    "rerun_of_job_id": 1,
    "job_kind": 1,
    "selection_job_id": 1,
    "selection_result_id": 1,
}


RESEARCH_RESULT_SUMMARY_PROJECTION = {
    "_id": 0,
    "result_id": 1,
    "job_id": 1,
    "best_row": 1,
    "row_count_total": 1,
    "candidate_strategy_config": 1,
    "published_preset_id": 1,
    "published_status": 1,
    "published_at": 1,
    "publish_action": 1,
}


def _unique_preset_id(collections: Dict[str, Any], requested: str, create_new_version: bool) -> str:
    preset_id = requested
    existing = collections["portfolio_strategy_param_presets"].find_one({"preset_id": preset_id})
    if not existing:
        return preset_id
    if not create_new_version:
        raise HTTPException(status_code=409, detail="preset_id already exists")
    suffix = datetime.utcnow().strftime("v%Y%m%d%H%M%S")
    candidate = f"{preset_id}_{suffix}"
    if collections["portfolio_strategy_param_presets"].find_one({"preset_id": candidate}):
        candidate = f"{preset_id}_{suffix}_{uuid.uuid4().hex[:6]}"
    return candidate


PRESET_PARAM_KEYS = {
    "universe_index",
    "index_benchmark_symbol",
    "score_type",
    "score_column",
    "model_id",
    "growth_weight",
    "cycle_weight",
    "top_n",
    # selection_mode and its dynamic-threshold parameters are deliberately absent:
    # live construction only supports fixed Top-N, and adding keys here would change
    # params_hash for existing fixed presets, so republishing would fork a duplicate
    # preset instead of appending evidence to the current one.
    "rebalance_days",
    "construction_mode",
    "max_industry_weight",
    "entry_vol_cap",
    "lot_size",
    "transaction_cost",
    "buy_commission_rate",
    "sell_commission_rate",
    "min_commission",
    "stamp_tax_rate",
    "transfer_fee_rate",
    "execution_price",
    "cash_buffer",
    "initial_capital",
    "trailing_stop_pct",
    # Exit policy is lineage identity (see shared.strategies.PLAN_PARAM_KEYS):
    # a take-profit book is a different strategy from a hold-to-rebalance book.
    "exit_policy",
    "candidate_pool_enabled",
    # weighted_score recipes (dimension -> weight). Added 2026-10-03 when
    # weighted publish was productized; existing growth_cycle presets never
    # carry this key, so their params_hash is unchanged.
    "score_weights",
    "industry_l1",
    "regime_cash",
    "regime_rule",
}

# Score dimensions whose live stock_scores rows carry an atomic
# ``{dimension}_score`` column (canonical list lives in
# stock-scoring-system analysis/core/score_spec.py). Weighted recipes over
# these dimensions can be published: both live ranking paths (portfolio
# construction worker and the plans router) derive the blend from the atomic
# columns, so a recipe over any other dimension would silently rank on NaN.
LIVE_ATOMIC_SCORE_DIMENSIONS = {
    "growth",
    "cycle",
    "value",
    "fundamental",
    "technical",
    "money_flow",
}


def _report_dir_candidates() -> List[Path]:
    candidates: List[Path] = []
    for base_dir in (
        os.getenv("PORTFOLIO_RESEARCH_REPORT_DIR"),
        "/app/reports/portfolio-research",
        "reports/portfolio-research",
        Path(__file__).resolve().parents[2] / "shared" / "portfolio-research",
    ):
        if base_dir:
            candidates.append(Path(base_dir))
    return candidates


def _preset_params_from_candidate(candidate: Dict[str, Any]) -> Dict[str, Any]:
    return {key: value for key, value in candidate.items() if key in PRESET_PARAM_KEYS}


def _slug(value: Any) -> str:
    text = re.sub(r"[^0-9A-Za-z]+", "_", str(value or "")).strip("_")
    return text[:40] or "na"


def _candidate_strategy_config_from_row(job: Dict[str, Any], row: Dict[str, Any]) -> Dict[str, Any]:
    params = job.get("params") or {}
    universe = str(params.get("universe_index") or job.get("universe_index") or "csi1000")
    growth_weight = row.get("growth_weight")
    cycle_weight = row.get("cycle_weight")
    legacy_match = re.fullmatch(
        r"growth_cycle_g(\d+)_c(\d+)",
        str(row.get("score_variant") or ""),
    )
    if legacy_match and growth_weight is None and cycle_weight is None:
        total = float(int(legacy_match.group(1)) + int(legacy_match.group(2)))
        if total > 0:
            growth_weight = int(legacy_match.group(1)) / total
            cycle_weight = int(legacy_match.group(2)) / total
    if row.get("score_weights"):
        score_type = "weighted_score"
    elif growth_weight is not None and cycle_weight is not None:
        score_type = "growth_cycle_weighted"
    else:
        score_type = "score_column"
    top_n = int(row.get("top_n") or (params.get("top_n_values") or [10])[0])
    selection_mode = str(row.get("selection_mode") or params.get("selection_mode") or "fixed_top_n")
    threshold_lookback_days = int(
        row.get("threshold_lookback_days")
        if row.get("threshold_lookback_days") is not None
        else params.get("threshold_lookback_days", 10)
    )
    max_positions = int(
        row.get("max_positions") if row.get("max_positions") is not None else params.get("max_positions", 20)
    )
    rebalance_days = int(row.get("rebalance_interval_days") or params.get("horizon") or 20)
    variant = str(row.get("variant") or "top_n")
    score_variant = str(row.get("score_variant") or params.get("score_column") or "score")
    preset_id = "research_{universe}_{score}_{variant}_top{top_n}_{days}d_{suffix}".format(
        universe=_slug(universe),
        score=_slug(score_variant),
        variant=_slug(variant),
        top_n=top_n,
        days=rebalance_days,
        suffix=str(job.get("job_id") or uuid.uuid4())[:8],
    )
    trailing_stop_pct = row.get("trailing_stop_pct")
    if trailing_stop_pct is not None:
        try:
            trailing_stop_pct = float(trailing_stop_pct)
            if trailing_stop_pct <= 0:
                trailing_stop_pct = None
        except (TypeError, ValueError):
            trailing_stop_pct = None
    else:
        trailing_stop_pct = params.get("trailing_stop_pct")
    candidate = {
        "preset_id": preset_id,
        "strategy_template_id": "growth_cycle_index_enhanced",
        "name": f"{universe.upper()} {score_variant} {variant} Top{top_n} {rebalance_days}d",
        "universe_index": universe,
        "index_benchmark_symbol": params.get("index_benchmark_symbol") or row.get("index_benchmark_symbol") or "000852.SH",
        "score_type": score_type,
        "score_column": row.get("score_column") or params.get("score_column") or "composite_growth_cycle_score",
        "growth_weight": growth_weight,
        "cycle_weight": cycle_weight,
        "score_weights": row.get("score_weights"),
        "top_n": top_n,
        "selection_mode": selection_mode,
        "threshold_lookback_days": threshold_lookback_days,
        "max_positions": max_positions,
        "rebalance_days": rebalance_days,
        "construction_mode": row.get("construction_mode") or "top_n",
        "max_industry_weight": row.get("max_industry_weight"),
        "lot_size": int(params.get("lot_size") or 100),
        "transaction_cost": float(params.get("transaction_cost") or 0.001),
        "buy_commission_rate": params.get("buy_commission_rate"),
        "sell_commission_rate": params.get("sell_commission_rate"),
        "min_commission": params.get("min_commission"),
        "stamp_tax_rate": params.get("stamp_tax_rate"),
        "transfer_fee_rate": params.get("transfer_fee_rate"),
        "execution_price": params.get("execution_price") or "next_open",
        "cash_buffer": float(params.get("cash_buffer") or 0.03),
        "initial_capital": float(params.get("initial_capital") or 1_000_000.0),
        "trailing_stop_pct": trailing_stop_pct,
        "candidate_pool_enabled": bool(params.get("candidate_pool_enabled", True)),
        "industry_l1": str(params.get("industry_l1") or "").strip() or None,
        "status": "draft",
        "version": 1,
    }
    model_id = str(params.get("model_id") or row.get("model_id") or "").strip()
    if model_id:
        # Model-score research carries the prediction lineage; live construction
        # needs it to load quant_ml.model_predictions and to keep a separate
        # params_hash per model. Omit it for legacy growth/cycle candidates so
        # their existing preset hashes do not change.
        candidate["model_id"] = model_id
        # Live publish already blocks 20d annualized vol >= 1.0. Filter at
        # selection so a top10 book still holds ten tradable names instead of
        # silently losing two slots at publish.
        candidate["entry_vol_cap"] = float(params.get("entry_vol_cap") or 1.0)
    if str(row.get("regime_mode") or "off") == "bull_g60_else_cash":
        candidate["regime_cash"] = True
        rule = str(params.get("regime_rule") or "").strip()
        if rule:
            candidate["regime_rule"] = rule
    return candidate


def _assert_live_candidate(
    candidate: Dict[str, Any],
    job_params: Optional[Dict[str, Any]] = None,
    *,
    action: str = "activated",
) -> None:
    """Reject research configs the live construction path cannot reproduce."""
    job_params = job_params or {}
    if (
        (candidate.get("selection_mode") or "fixed_top_n") == "dynamic_score_threshold"
        or job_params.get("selection_mode") == "dynamic_score_threshold"
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                f"Dynamic score-threshold research results cannot be {action} because "
                "live portfolio construction does not support dynamic_score_threshold yet."
            ),
        )
    candidate_score_type = candidate.get("score_type")
    score_weights = candidate.get("score_weights")
    if candidate_score_type == "score_column":
        # Score-column recipes are allowed for live/paper only when the model
        # lineage is explicit. Without model_id the worker cannot tell which
        # quant_ml.model_predictions rows to use, and silently falling back to
        # growth/cycle weights would trade a different strategy.
        if not str(candidate.get("model_id") or "").strip():
            raise HTTPException(
                status_code=409,
                detail=(
                    f"score_column research results require model_id before they "
                    f"can be {action}."
                ),
            )
        if not str(candidate.get("score_column") or "").strip():
            raise HTTPException(
                status_code=409,
                detail=f"score_column research results require score_column before they can be {action}.",
            )
        # The model is trained on a 20-day forward label. h10/h40 and other
        # constructions are research-only; top10/top20 with h20 + industry
        # neutral + always-invest are the validated live/paper cluster.
        live_top_n = int(candidate.get("top_n") or 0)
        live_rebalance = int(candidate.get("rebalance_days") or 0)
        live_construction = str(candidate.get("construction_mode") or "top_n")
        if (
            live_top_n not in (10, 20)
            or live_rebalance != 20
            or live_construction != "industry_neutral"
            or bool(candidate.get("regime_cash"))
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Model-score live/paper is fixed to top10/top20 / 20-day / "
                    f"industry_neutral / always-invest; this row is "
                    f"top{live_top_n} / {live_rebalance}d / {live_construction} / "
                    f"regime_cash={bool(candidate.get('regime_cash'))}. "
                    "Use the research page to test other sizes or horizons."
                ),
            )
    elif candidate_score_type and candidate_score_type not in ("growth_cycle_weighted", "weighted_score"):
        raise HTTPException(
            status_code=409,
            detail=(
                f"Only growth_cycle_weighted, weighted_score and model-backed "
                f"score_column research results can be {action}."
            ),
        )
    if candidate_score_type == "weighted_score":
        if not isinstance(score_weights, dict) or not score_weights:
            raise HTTPException(
                status_code=400,
                detail="weighted_score requires a non-empty score_weights mapping.",
            )
        unknown = [dimension for dimension in score_weights if dimension not in LIVE_ATOMIC_SCORE_DIMENSIONS]
        if unknown:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown score dimensions in score_weights: {', '.join(map(str, unknown))}",
            )
        invalid = []
        for dimension, weight in score_weights.items():
            try:
                weight_value = float(weight)
            except (TypeError, ValueError):
                weight_value = -1.0
            if weight_value <= 0:
                invalid.append(dimension)
        if invalid:
            raise HTTPException(
                status_code=400,
                detail=f"score_weights entries must be positive numbers: {', '.join(map(str, invalid))}",
            )
    elif score_weights:
        raise HTTPException(
            status_code=400,
            detail=(
                "score_weights requires score_type weighted_score; "
                "growth_cycle_weighted recipes use growth_weight/cycle_weight."
            ),
        )


def _require_live_registry_state(candidate: Dict[str, Any]) -> None:
    """Live activation requires the registry state to be ``live`` or ``shadow``.

    A shadow model may be promoted to live by this activation; the activation
    hook then writes the ``shadow -> live`` transition. Validated/research
    models must go through shadow observation first. Paper activation may use
    shadow/validated models for observation; only the live venue is gated.
    """
    model_id = str(candidate.get("model_id") or "").strip()
    if not model_id:
        return
    models = (get_ml_db_collections() or {}).get("models")
    if models is None:
        return
    doc = models.find_one({"model_id": model_id}, {"state": 1})
    if not doc:
        return
    state = str(doc.get("state") or "")
    if state not in {"live", "shadow"}:
        raise HTTPException(
            status_code=409,
            detail={
                "message": f"model_id={model_id} is state={state or 'unknown'}; live activation requires state=live or shadow",
                "model_id": model_id,
                "state": state or "unknown",
            },
        )


def _activation_model_id(activation: Dict[str, Any]) -> str:
    return str((activation.get("params_override") or {}).get("model_id") or "").strip()


def _transition_registry_for_activation(
    activation: Dict[str, Any],
    target_state: str,
    *,
    actor: str,
    reason: str,
) -> None:
    """Best-effort registry transition for a paper/live activation.

    Live activation promotes a shadow model to live; cancellation demotes a
    live model back to shadow (or validated when no enabled shadow profile
    exists). Missing registry docs are ignored for legacy deployments.
    """
    model_id = _activation_model_id(activation)
    if not model_id:
        return
    ml = get_ml_db_collections() or {}
    models = ml.get("models")
    if models is None:
        return
    doc = models.find_one({"model_id": model_id}, {"state": 1})
    if not doc:
        return
    if str(doc.get("state") or "") == target_state:
        return
    transition_model(
        models,
        model_id,
        target_state,
        actor=actor,
        reason=reason,
        evidence={"activation_id": activation.get("activation_id")},
        shadow_profiles=ml.get("model_shadow_profiles"),
        activations=(get_trading_db_collections() or {}).get("portfolio_strategy_activations"),
    )


def _demote_registry_after_activation_cancel(
    activation: Dict[str, Any],
    *,
    actor: str,
    reason: str,
) -> None:
    """Demote a live model after its live activation is cancelled."""
    model_id = _activation_model_id(activation)
    if not model_id:
        return
    ml = get_ml_db_collections() or {}
    models = ml.get("models")
    if models is None:
        return
    doc = models.find_one({"model_id": model_id}, {"state": 1, "shadow_profiles": 1})
    if not doc or str(doc.get("state") or "") != "live":
        return
    shadow_enabled = any(
        profile.get("enabled") is not False
        for profile in (doc.get("shadow_profiles") or [])
    )
    target = "shadow" if shadow_enabled else "validated"
    transition_model(
        models,
        model_id,
        target,
        actor=actor,
        reason=reason,
        evidence={
            "activation_id": activation.get("activation_id"),
            "demotion": True,
        },
        shadow_profiles=ml.get("model_shadow_profiles"),
        activations=(get_trading_db_collections() or {}).get("portfolio_strategy_activations"),
    )


def _load_combo_payload(artifact: Dict[str, Any], combo_key: str) -> Optional[Dict[str, Any]]:
    """Load one combo detail JSON from the local artifact mount or S3."""
    entry = next(
        (item for item in (artifact.get("combos") or []) if item.get("combo_key") == combo_key),
        None,
    )
    if not entry:
        return None
    path = _resolve_combo_file(artifact.get("combos_dir"), entry.get("file"))
    if path is not None:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
    if research_s3.artifact_uses_s3(artifact):
        try:
            body = research_s3.fetch_combo_bytes(artifact, combo_key, entry.get("file"))
        except research_s3.ArtifactStorageUnavailable:
            return None
        if body:
            try:
                return json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return None
    return None


def _research_parity_inputs(
    payload: Optional[Dict[str, Any]],
    *,
    max_periods: int = 5,
) -> Dict[str, Any]:
    """Compact holdings/trades for the worker's research-vs-live parity check.

    Passing only the last few periods keeps the task document small; the worker
    recomputes live selection by itself.
    """
    if not payload:
        return {"research_periods": [], "research_trades": []}
    periods = list(payload.get("periods") or [])
    trades = list(payload.get("trades") or [])
    symbols_by_date: Dict[str, set] = {}
    for trade in trades:
        score_date = str(trade.get("score_date") or "").strip()
        symbol = str(trade.get("symbol") or "").strip()
        if score_date and symbol:
            symbols_by_date.setdefault(score_date, set()).add(symbol)
    selected_dates = []
    for period in periods:
        score_date = str(period.get("score_date") or "").strip()
        if not score_date:
            continue
        if symbols_by_date.get(score_date) or str(period.get("regime_action") or "") == "cash":
            selected_dates.append(score_date)
    selected_dates = sorted(set(selected_dates))[-max(1, int(max_periods)) :]
    selected = set(selected_dates)
    compact_periods = [
        {
            "score_date": str(period.get("score_date") or ""),
            "regime_action": period.get("regime_action"),
            "regime_label": period.get("regime_label"),
            "selected_count": period.get("selected_count"),
            "portfolio_exposure": period.get("portfolio_exposure"),
        }
        for period in periods
        if str(period.get("score_date") or "") in selected
    ]
    compact_trades = [
        {"score_date": str(trade.get("score_date") or ""), "symbol": str(trade.get("symbol") or "")}
        for trade in trades
        if str(trade.get("score_date") or "") in selected and trade.get("symbol")
    ]
    return {"research_periods": compact_periods, "research_trades": compact_trades}


def _load_full_result_rows(result: Dict[str, Any]) -> List[Dict[str, Any]]:
    preview_rows = list(result.get("rows") or [])
    json_path = (result.get("artifact") or {}).get("json_path")

    def _read_artifact_rows() -> Optional[List[Dict[str, Any]]]:
        if not json_path:
            return None
        path = _resolve_artifact_path(str(json_path))
        if path is None or not path.exists():
            candidate = Path(str(json_path))
            path = candidate if candidate.exists() else None
        if path is not None:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return None
            artifact_rows = list(payload.get("rows") or [])
            return artifact_rows or None
        artifact_meta = result.get("artifact") or {}
        if research_s3.artifact_uses_s3(artifact_meta):
            try:
                raw = research_s3.fetch_report_json_bytes(artifact_meta)
            except research_s3.ArtifactStorageUnavailable as exc:
                logger.warning("S3 research result unavailable: %s", exc)
                return None
            if raw:
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    return None
                artifact_rows = list(payload.get("rows") or [])
                return artifact_rows or None
        return None

    artifact_rows = _read_artifact_rows()
    if artifact_rows and len(artifact_rows) > len(preview_rows):
        return artifact_rows

    total = int(result.get("row_count_total") or len(preview_rows))
    if total <= len(preview_rows):
        return preview_rows
    return artifact_rows or preview_rows


_ROW_IDENTITY_KEYS = (
    "score_variant",
    "variant",
    "top_n",
    "rebalance_interval_days",
    "trailing_stop_pct",
    "regime_mode",
    "regime_rule",
    "max_industry_weight",
)

# Cluster diagnostics keep the candidate's structural setup fixed and average
# over the axes that are most likely to produce a lone survivor (top_n and
# trailing stop). This is the code version of "选簇不选最优行".
_CLUSTER_CORE_KEYS = (
    "score_variant",
    "score_column",
    "variant",
    "construction_mode",
    "max_industry_weight",
    "rebalance_interval_days",
    "horizon",
    "rebalance_step",
    "regime_mode",
    "regime_rule",
    "volatility_mode",
    "target_vol_annual",
    "volatility_column",
    "selection_mode",
    "threshold_lookback_days",
    "max_positions",
    "entry_stock_filter",
    "path_gate",
)
_CLUSTER_SOFT_KEYS = ("top_n", "trailing_stop_pct", "holding_buffer_n")


def _finite_number(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _quantile(values: List[float], q: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * q
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def _percentile_rank(value: Optional[float], values: List[float]) -> Optional[float]:
    if value is None or not values:
        return None
    if len(values) < 2:
        return 50.0
    below = sum(1 for item in values if item < value)
    equal = sum(1 for item in values if item == value)
    return (below + (equal - 1) / 2) / (len(values) - 1) * 100


def _cluster_core_values(row: Dict[str, Any]) -> Dict[str, Any]:
    core: Dict[str, Any] = {}
    for key in _CLUSTER_CORE_KEYS:
        value = _normalize_row_value(row.get(key))
        if value is not None:
            core[key] = value
    return core


def _cluster_rows(rows: List[Dict[str, Any]], candidate: Dict[str, Any]) -> List[Dict[str, Any]]:
    core = _cluster_core_values(candidate)
    cluster = [
        row
        for row in rows
        if all(_normalize_row_value(row.get(key)) == value for key, value in core.items())
    ]
    if not cluster:
        cluster = [candidate]
    return cluster


_DISTRIBUTION_AXES = (
    ("regime_mode", "regime"),
    ("regime_rule", "regime rule"),
    ("rebalance_interval_days", "rebalance"),
    ("top_n", "top_n"),
    ("variant", "variant"),
    ("trailing_stop_pct", "trailing"),
    ("volatility_mode", "volatility"),
)


def _row_stats(rows: List[Dict[str, Any]], candidate_excess: Optional[float]) -> Dict[str, Any]:
    excess = [
        value
        for value in (_finite_number(row.get("index_excess_cumulative_return")) for row in rows)
        if value is not None
    ]
    annualized = [
        value
        for value in (_finite_number(row.get("annualized_return")) for row in rows)
        if value is not None
    ]
    drawdown = [
        value
        for value in (_finite_number(row.get("max_drawdown")) for row in rows)
        if value is not None
    ]
    median = _quantile(excess, 0.5)
    return {
        "rows": len(rows),
        "metric_rows": len(excess),
        "excess_min": min(excess) if excess else None,
        "excess_p10": _quantile(excess, 0.10),
        "excess_median": median,
        "excess_p90": _quantile(excess, 0.90),
        "excess_max": max(excess) if excess else None,
        "positive_ratio": (
            sum(1 for value in excess if value > 0) / len(excess) if excess else None
        ),
        "annualized_median": _quantile(annualized, 0.5),
        "mdd_median": _quantile(drawdown, 0.5),
        "mdd_worst": min(drawdown) if drawdown else None,
        "best_minus_median": (
            candidate_excess - median
            if candidate_excess is not None and median is not None
            else None
        ),
    }


def _axis_marginals(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    marginals: List[Dict[str, Any]] = []
    for key, label in _DISTRIBUTION_AXES:
        groups: Dict[str, List[Dict[str, Any]]] = {}
        for row in rows:
            value = _normalize_row_value(row.get(key))
            if value is None:
                continue
            groups.setdefault(str(value), []).append(row)
        if len(groups) <= 1:
            continue
        group_rows = []
        for value, subset in sorted(groups.items()):
            excess = [
                item
                for item in (
                    _finite_number(row.get("index_excess_cumulative_return"))
                    for row in subset
                )
                if item is not None
            ]
            annualized = [
                item
                for item in (_finite_number(row.get("annualized_return")) for row in subset)
                if item is not None
            ]
            drawdown = [
                item
                for item in (_finite_number(row.get("max_drawdown")) for row in subset)
                if item is not None
            ]
            group_rows.append(
                {
                    "value": value,
                    "rows": len(subset),
                    "excess_median": _quantile(excess, 0.5),
                    "excess_p10": _quantile(excess, 0.10),
                    "excess_p90": _quantile(excess, 0.90),
                    "positive_ratio": (
                        sum(1 for item in excess if item > 0) / len(excess)
                        if excess
                        else None
                    ),
                    "annualized_median": _quantile(annualized, 0.5),
                    "mdd_median": _quantile(drawdown, 0.5),
                }
            )
        medians = [group.get("excess_median") for group in group_rows if group.get("excess_median") is not None]
        spread = (max(medians) - min(medians)) if len(medians) > 1 else None
        marginals.append({
            "axis": key,
            "label": label,
            "spread": spread,
            "groups": group_rows,
        })
    return marginals


def _profile_axes(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    axes: List[Dict[str, Any]] = []
    for key, label in _DISTRIBUTION_AXES:
        values = [
            str(value)
            for value in (_normalize_row_value(row.get(key)) for row in rows)
            if value is not None
        ]
        if not values:
            continue
        value, count = Counter(values).most_common(1)[0]
        axes.append(
            {
                "axis": key,
                "label": label,
                "value": value,
                "share": count / len(values),
                "coverage": len(values) / len(rows),
            }
        )
    return axes


def _distribution_profiles(rows: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Describe the high/low tail rows in parameter language.

    This is the compact "高行多为 bull + 30 日 + Top10，低行多为 off + 10 日"
    summary the comparison view needs. It is descriptive, not a score.
    """

    values = [
        (row, _finite_number(row.get("index_excess_cumulative_return")))
        for row in rows
    ]
    values = [(row, value) for row, value in values if value is not None]
    if len(values) < 20:
        return None
    ordered = sorted(values, key=lambda item: item[1])
    tail = max(5, int(len(ordered) * 0.10))
    tail = min(tail, len(ordered) // 2)
    high_rows = [row for row, _ in ordered[-tail:]]
    low_rows = [row for row, _ in ordered[:tail]]
    high_excess = [value for _, value in ordered[-tail:]]
    low_excess = [value for _, value in ordered[:tail]]
    return {
        "tail_fraction": tail / len(ordered),
        "tail_rows": tail,
        "high": {
            "excess_median": _quantile(high_excess, 0.5),
            "axes": _profile_axes(high_rows),
        },
        "low": {
            "excess_median": _quantile(low_excess, 0.5),
            "axes": _profile_axes(low_rows),
        },
    }


def _group_key_from_core(core: Dict[str, Any]) -> str:
    return json.dumps(core, sort_keys=True, separators=(",", ":"), default=str)


def _group_stats(subset: List[Dict[str, Any]], core: Dict[str, Any]) -> Dict[str, Any]:
    excess = [
        value
        for value in (_finite_number(row.get("index_excess_cumulative_return")) for row in subset)
        if value is not None
    ]
    annualized = []
    for row in subset:
        ann = _finite_number(row.get("annualized_return"))
        bench = _finite_number(row.get("annualized_index_benchmark_return"))
        if ann is not None and bench is not None:
            annualized.append(ann - bench)
    drawdown = [
        value
        for value in (_finite_number(row.get("max_drawdown")) for row in subset)
        if value is not None
    ]
    ir = [
        value
        for value in (
            _finite_number(row.get("index_information_ratio", row.get("information_ratio")))
            for row in subset
        )
        if value is not None
    ]
    return {
        "size": len(subset),
        "core": core,
        "excess_median": _quantile(excess, 0.5),
        "annualized_excess_median": _quantile(annualized, 0.5),
        "mdd_median": _quantile(drawdown, 0.5),
        "ir_median": _quantile(ir, 0.5),
        "positive_ratio": (
            sum(1 for value in excess if value > 0) / len(excess) if excess else None
        ),
    }


_RECOMMENDATION_MIN_IR = 0.3
_RECOMMENDATION_MAX_MDD = -0.35
_RECOMMENDATION_MIN_POSITIVE = 0.6


def _build_recommendation(
    job: Dict[str, Any], result: Dict[str, Any], rows: List[Dict[str, Any]], scorecard: Dict[str, Any]
) -> Dict[str, Any]:
    """Pick a robust parameter cluster, then its median row.

    The recommendation never returns the raw max-of-N best row: it first looks
    for a structural cluster with at least 3 members and a positive median, then
    scores those clusters, and finally picks the member closest to the selected
    cluster median. This is the one-click version of
    "选中 combo + 簇中位 + OOS + 数据质量门禁".
    """

    quality = _research_data_quality(job)
    total = int(result.get("row_count_total") or len(rows))
    evaluation = scorecard.get("evaluation") or {}
    protocol = str(evaluation.get("protocol") or "").strip()
    warnings: List[str] = []
    if total >= 50:
        warnings.append(f"全任务 {total} 组，搜索空间较大；best_row 有挑最大值偏差")
    if protocol not in ("oos_holdout", "walk_forward"):
        warnings.append("任务未声明样本外/走查，只能算样本内候选")
    if quality.get("status") == "invalid":
        return {
            "status": "blocked",
            "reason": f"数据无效（{quality.get('label')}），不能推荐",
            "row": None,
            "group": None,
            "warnings": warnings,
        }

    groups: Dict[str, List[Dict[str, Any]]] = {}
    cores: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        core = _cluster_core_values(row)
        key = _group_key_from_core(core)
        groups.setdefault(key, []).append(row)
        cores.setdefault(key, core)

    stats = []
    for key, subset in groups.items():
        group = _group_stats(subset, cores[key])
        if group["size"] >= 3 and group["excess_median"] is not None:
            stats.append(group)
    if not stats:
        return {
            "status": "no_robust_cluster",
            "reason": "没有参数邻域 ≥3 的结构簇，无法给出稳定推荐",
            "row": None,
            "group": None,
            "warnings": warnings,
        }

    def _score(group: Dict[str, Any]) -> Optional[float]:
        parts = []
        for key, weight in (
            ("annualized_excess_median", 35),
            ("ir_median", 20),
            ("mdd_median", 25),
            ("positive_ratio", 20),
        ):
            values = [item.get(key) for item in stats if item.get(key) is not None]
            pct = _percentile_rank(group.get(key), values)
            if pct is not None:
                parts.append((pct, weight))
        total_weight = sum(weight for _, weight in parts)
        if not total_weight:
            return None
        return sum(pct * weight for pct, weight in parts) / total_weight

    for group in stats:
        group["score"] = _score(group)
    chosen_group = max(
        stats,
        key=lambda item: (
            item.get("score") if item.get("score") is not None else -1,
            item["size"],
            item.get("annualized_excess_median") if item.get("annualized_excess_median") is not None else -1,
        ),
    )
    subset = groups[_group_key_from_core(chosen_group["core"])]
    median = chosen_group["excess_median"]
    candidates = [
        row for row in subset
        if row.get("combo_key") and row.get("has_detail") is not False
    ] or subset
    chosen_row = min(
        candidates,
        key=lambda row: (
            abs((_finite_number(row.get("index_excess_cumulative_return")) or 0) - median),
            -(_finite_number(row.get("risk_adjusted_score")) or 0),
        ),
    )
    verdict_reasons = []
    if protocol not in ("oos_holdout", "walk_forward"):
        verdict_reasons.append("任务未声明样本外/走查")
    annualized_median = chosen_group.get("annualized_excess_median")
    if annualized_median is None or annualized_median <= 0:
        verdict_reasons.append("簇中位年化超额 ≤ 0")
    ir_median = chosen_group.get("ir_median")
    if ir_median is not None and ir_median < _RECOMMENDATION_MIN_IR:
        verdict_reasons.append(f"簇中位 IR < {_RECOMMENDATION_MIN_IR}")
    mdd_median = chosen_group.get("mdd_median")
    if mdd_median is not None and mdd_median < _RECOMMENDATION_MAX_MDD:
        verdict_reasons.append(f"簇中位 MDD < {_RECOMMENDATION_MAX_MDD * 100}%")
    positive_ratio = chosen_group.get("positive_ratio")
    if positive_ratio is not None and positive_ratio < _RECOMMENDATION_MIN_POSITIVE:
        verdict_reasons.append(
            f"簇内正超额占比 < {_RECOMMENDATION_MIN_POSITIVE * 100}%"
        )
    return {
        "status": "recommended",
        "row": chosen_row,
        "group": chosen_group,
        "score": chosen_group.get("score"),
        "deployable": not verdict_reasons,
        "verdict_reasons": verdict_reasons,
        "warnings": warnings,
        "search_space": total,
    }


_OOS_COMPARISON_METRIC_KEYS = (
    "cumulative_return",
    "index_excess_cumulative_return",
    "annualized_return",
    "annualized_index_benchmark_return",
    "annualized_excess",
    "max_drawdown",
    "sharpe",
    "index_information_ratio",
    "periods",
    "span_years",
)


def _oos_row_metrics(row: Dict[str, Any]) -> Dict[str, Any]:
    annualized = _finite_number(row.get("annualized_return"))
    benchmark = _finite_number(row.get("annualized_index_benchmark_return"))
    metrics = {
        "cumulative_return": _finite_number(row.get("cumulative_return")),
        "index_excess_cumulative_return": _finite_number(
            row.get("index_excess_cumulative_return")
        ),
        "annualized_return": annualized,
        "annualized_index_benchmark_return": benchmark,
        "annualized_excess": (
            annualized - benchmark
            if annualized is not None and benchmark is not None
            else None
        ),
        "max_drawdown": _finite_number(row.get("max_drawdown")),
        "sharpe": _finite_number(row.get("sharpe")),
        "index_information_ratio": _finite_number(
            row.get("index_information_ratio", row.get("information_ratio"))
        ),
        "periods": _finite_number(row.get("periods")),
        "span_years": _finite_number(row.get("span_years")),
    }
    return {key: metrics.get(key) for key in _OOS_COMPARISON_METRIC_KEYS}


def _build_oos_comparison(
    collections: Dict[str, Any],
    job: Dict[str, Any],
    result: Dict[str, Any],
    rows: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    if str(job.get("job_kind") or "") != "oos_validation":
        return None
    source_job_id = str(job.get("selection_job_id") or "")
    source = collections["portfolio_research_jobs"].find_one(
        {"job_id": source_job_id, "user_id": job.get("user_id")}
    ) if source_job_id else None
    source_result = collections["portfolio_research_results"].find_one(
        {"job_id": source_job_id, "user_id": job.get("user_id")}
    ) if source_job_id else None
    if not source or not source_result:
        return {"source_missing": True, "source_job_id": source_job_id or None}
    source_rows = _load_full_result_rows(source_result)
    fixed_combo = (job.get("params") or {}).get("fixed_combo") or {}
    selection_row = _match_selected_row(source_rows, fixed_combo)
    if selection_row is None:
        return {"source_missing": True, "source_job_id": source_job_id}
    holdout_row = result.get("best_row") or (rows[0] if rows else {})
    if not holdout_row:
        return {"source_missing": True, "source_job_id": source_job_id}

    selection = _oos_row_metrics(selection_row)
    holdout = _oos_row_metrics(holdout_row)
    delta = {
        key: (
            holdout.get(key) - selection.get(key)
            if holdout.get(key) is not None and selection.get(key) is not None
            else None
        )
        for key in _OOS_COMPARISON_METRIC_KEYS
    }
    params = job.get("params") or {}
    return {
        "source_job_id": source_job_id,
        "source_result_id": source_result.get("result_id"),
        "source_data_quality": _research_data_quality(source),
        "selection": selection,
        "holdout": holdout,
        "delta": delta,
        "selection_window": {
            "start_date": params.get("selection_start_date")
            or source.get("start_date"),
            "end_date": params.get("selection_end_date")
            or source.get("end_date"),
        },
        "holdout_window": {
            "start_date": job.get("start_date"),
            "end_date": job.get("end_date"),
        },
        "row": fixed_combo,
    }


def _build_research_scorecard(
    job: Dict[str, Any], result: Dict[str, Any], rows: List[Dict[str, Any]]
) -> Dict[str, Any]:
    candidate = result.get("best_row") or {}
    cluster_rows = _cluster_rows(rows, candidate)
    all_excess = [
        value
        for value in (_finite_number(row.get("index_excess_cumulative_return")) for row in rows)
        if value is not None
    ]
    cluster_excess = [
        value
        for value in (
            _finite_number(row.get("index_excess_cumulative_return")) for row in cluster_rows
        )
        if value is not None
    ]
    cluster_mdd = [
        value
        for value in (_finite_number(row.get("max_drawdown")) for row in cluster_rows)
        if value is not None
    ]
    cluster_ir = [
        value
        for value in (
            _finite_number(row.get("index_information_ratio", row.get("information_ratio")))
            for row in cluster_rows
        )
        if value is not None
    ]
    cluster_annualized_excess = []
    for row in cluster_rows:
        annualized = _finite_number(row.get("annualized_return"))
        benchmark_annualized = _finite_number(row.get("annualized_index_benchmark_return"))
        if annualized is not None and benchmark_annualized is not None:
            cluster_annualized_excess.append(annualized - benchmark_annualized)
    candidate_excess = _finite_number(candidate.get("index_excess_cumulative_return"))
    candidate_annualized = _finite_number(candidate.get("annualized_return"))
    candidate_benchmark_annualized = _finite_number(
        candidate.get("annualized_index_benchmark_return")
    )
    excess_median = _quantile(cluster_excess, 0.5)
    positive_ratio = (
        sum(1 for value in cluster_excess if value > 0) / len(cluster_excess)
        if cluster_excess
        else None
    )

    total = int(result.get("row_count_total") or len(rows))
    loaded = len(rows)
    params = job.get("params") or {}
    protocol = str(params.get("evaluation_protocol") or "").strip()
    search_flag = "high" if total >= 50 else "medium" if total >= 10 else "low"
    row_stats = _row_stats(rows, candidate_excess)
    axis_marginals = _axis_marginals(rows)
    profiles = _distribution_profiles(rows)
    primary_axis = max(
        axis_marginals,
        key=lambda item: item.get("spread") if item.get("spread") is not None else -1,
        default=None,
    )

    return {
        "job_id": job.get("job_id"),
        "result_id": result.get("result_id"),
        "candidate": {
            **{key: candidate.get(key) for key in _CLUSTER_CORE_KEYS + _CLUSTER_SOFT_KEYS},
            "index_excess_cumulative_return": candidate_excess,
            "annualized_excess": (
                candidate_annualized - candidate_benchmark_annualized
                if candidate_annualized is not None
                and candidate_benchmark_annualized is not None
                else None
            ),
            "max_drawdown": _finite_number(candidate.get("max_drawdown")),
            "risk_adjusted_score": _finite_number(candidate.get("risk_adjusted_score")),
        },
        "cluster": {
            "size": len(cluster_rows),
            "metrics_rows": len(cluster_excess),
            "stable": bool(
                len(cluster_rows) >= 3
                and positive_ratio is not None
                and positive_ratio >= 0.6
            ),
            "excess_median": excess_median,
            "excess_p25": _quantile(cluster_excess, 0.25),
            "excess_p75": _quantile(cluster_excess, 0.75),
            "annualized_excess_median": _quantile(cluster_annualized_excess, 0.5),
            "excess_positive_ratio": positive_ratio,
            "mdd_median": _quantile(cluster_mdd, 0.5),
            "ir_median": _quantile(cluster_ir, 0.5),
            "candidate_rank_pct": _percentile_rank(candidate_excess, all_excess),
            "candidate_minus_cluster_median": (
                candidate_excess - excess_median
                if candidate_excess is not None and excess_median is not None
                else None
            ),
            "core": _cluster_core_values(candidate),
        },
        "coverage": {
            "rows": loaded,
            "total": total,
            "truncated": loaded < total,
        },
        "search_space": {
            "row_count_total": total,
            "flag": search_flag,
        },
        "row_stats": row_stats,
        "axis_marginals": axis_marginals,
        "primary_axis": primary_axis.get("axis") if primary_axis else None,
        "profiles": profiles,
        "evaluation": {
            "protocol": protocol or None,
            "declared": bool(protocol),
            "selection_start_date": params.get("selection_start_date"),
            "selection_end_date": params.get("selection_end_date"),
            "rerun_of_job_id": job.get("rerun_of_job_id"),
        },
    }


def _normalize_row_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value).strip().lower()
    return None if text in ("", "none", "null", "na", "n/a") else text


def _match_selected_row(rows: List[Dict[str, Any]], selected: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Match a table row back to the full result by swept dimensions.

    Rows without a combo detail JSON have no combo_key; the drawer still sends
    their identity so live preview can work without re-running the whole sweep.
    """
    wanted = {
        key: _normalize_row_value(selected.get(key))
        for key in _ROW_IDENTITY_KEYS
        if _normalize_row_value(selected.get(key)) is not None
    }
    matches = [
        row
        for row in rows
        if all(_normalize_row_value(row.get(key)) == value for key, value in wanted.items())
    ]
    if not matches:
        return None
    detailed = [row for row in matches if row.get("combo_key")]
    return (detailed or matches)[0]


def _params_hash(params: Dict[str, Any]) -> str:
    """Preset hash: 16 hex chars over ``PRESET_PARAM_KEYS`` (25 keys).

    Not the lineage hash. ``plan_params_hash`` in stock-scoring-system's
    ``shared/strategies.py`` is 12 chars over ``PLAN_PARAM_KEYS`` (11 keys)
    and normalizes first, so this one carries ``trailing_stop_pct`` /
    ``initial_capital`` / fee rates / ``regime_*`` that the lineage hash
    deliberately drops. The preset field this feeds is also called
    ``params_hash`` -- same name, different namespace, never compare the two.
    """
    payload = json.dumps(params, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


# Mirror of stock-scoring-system shared.strategies.PLAN_PARAM_KEYS. The live
# lineage hash is 12 hex chars over these keys; it is NOT the 16-char preset
# hash above (different key set and namespace).
LINEAGE_PARAM_KEYS = {
    "universe_index",
    "index_benchmark_symbol",
    "score_type",
    "score_column",
    "model_id",
    "growth_weight",
    "cycle_weight",
    "score_weights",
    "top_n",
    "rebalance_days",
    "construction_mode",
    "max_industry_weight",
    "entry_vol_cap",
    "exit_policy",
}


def _lineage_params_hash(config: Dict[str, Any]) -> str:
    payload = {
        key: config.get(key) for key in sorted(LINEAGE_PARAM_KEYS) if key in config
    }
    encoded = json.dumps(
        payload, sort_keys=True, default=str, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:12]


def _committed_plan(plan: Dict[str, Any]) -> bool:
    return str(plan.get("status") or "") in {"executed_paper", "partially_executed"} or bool(
        plan.get("live_signals_published_at")
    )


def _activation_replaces(
    collections: Dict[str, Any],
    *,
    user_id: str,
    strategy_template_id: str,
    params_hash: str,
    base_date: str,
    lookback_days: int = 120,
) -> List[Dict[str, str]]:
    """Live lineages the activation takes over, mirroring the auto scheduler."""
    try:
        cutoff = (
            datetime.strptime(base_date, "%Y%m%d") - timedelta(days=abs(int(lookback_days)))
        ).strftime("%Y%m%d")
    except (TypeError, ValueError):
        cutoff = ""
    query: Dict[str, Any] = {
        "user_id": user_id,
        "strategy_template_id": strategy_template_id,
    }
    if cutoff:
        query["base_date"] = {"$gte": cutoff}
    latest: Dict[tuple, Dict[str, Any]] = {}
    for plan in collections["portfolio_trade_plans"].find(
        query,
        {
            "_id": 0,
            "strategy_template_id": 1,
            "params_hash": 1,
            "base_date": 1,
            "status": 1,
            "live_signals_published_at": 1,
        },
    ):
        if not _committed_plan(plan):
            continue
        key = (plan.get("strategy_template_id"), plan.get("params_hash"))
        existing = latest.get(key)
        if existing is None or str(plan.get("base_date") or "") > str(existing.get("base_date") or ""):
            latest[key] = plan
    replaces = []
    for (template, lineage_hash), plan in latest.items():
        if not template or not lineage_hash or lineage_hash == params_hash:
            continue
        replaces.append({"strategy_template_id": str(template), "params_hash": str(lineage_hash)})
    return replaces


def _unsupported_research_features(
    task: Dict[str, Any],
    job_params: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """Research features the live construction path does not implement.

    Parity compares holdings at rebalance dates only, so a one-way intra-period
    cash exit or a path gate can be invisible there while still changing the
    live book's risk. Activation blocks these unless an admin overrides.
    """
    features = task.get("research_features") or {}
    params = job_params if job_params is not None else (features.get("params") or {})
    unsupported: List[str] = []
    if bool(features.get("intra_period_cash") or params.get("intra_period_cash")):
        unsupported.append("intra_period_cash")
    path_gate = str(features.get("path_gate") or params.get("path_gate") or "off").strip().lower()
    if path_gate not in ("", "off", "none"):
        unsupported.append(f"path_gate:{path_gate}")
    volatility_mode = str(
        features.get("volatility_mode") or params.get("volatility_mode") or "off"
    ).strip().lower()
    if volatility_mode not in ("", "off", "none"):
        unsupported.append(f"volatility_mode:{volatility_mode}")
    variant = str(features.get("variant") or "").strip().lower()
    if re.search(r"(^|_)(vol|cycle)\d", variant) or variant.startswith(("hipos", "distrib")):
        unsupported.append(f"entry_filter:{variant}")
    crowd_exit_k = int(features.get("crowd_exit_k") or params.get("crowd_exit_k") or 0)
    if crowd_exit_k > 0:
        unsupported.append(f"crowd_exit_k:{crowd_exit_k}")
    return unsupported


def _compact_parity(parity: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not parity:
        return {"status": "unavailable", "checked_dates": 0, "unexplained_dates": 0, "unexplained": []}
    return {
        "status": parity.get("status") or "unavailable",
        "checked_dates": parity.get("checked_dates") or 0,
        "matched_dates": parity.get("matched_dates") or 0,
        "backfilled_dates": parity.get("backfilled_dates") or 0,
        "unexplained_dates": parity.get("unexplained_dates") or 0,
        "unexplained": parity.get("unexplained") or [],
    }


def _research_evidence(job: Dict[str, Any], result: Dict[str, Any], status: str, comment: str) -> Dict[str, Any]:
    return {
        "research_job_id": job["job_id"],
        "research_result_id": result["result_id"],
        "status": status,
        "comment": comment,
        "best_row": result.get("best_row"),
        "data_window": {"start_date": job.get("start_date"), "end_date": job.get("end_date")},
        "data_watermark_snapshot": result.get("data_watermark"),
        "attached_at": datetime.utcnow(),
    }


def _resolve_artifact_path(html_path: str) -> Optional[Path]:
    candidates = [Path(html_path)]
    filename = Path(html_path).name
    for base_dir in _report_dir_candidates():
        candidates.append(base_dir / filename)

    seen = set()
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        if candidate.exists() and candidate.is_file():
            return candidate
    return None


def _resolved_report_roots() -> List[Path]:
    """Absolute allowed roots for research artifacts (env + known mounts)."""
    roots: List[Path] = []
    for candidate in _report_dir_candidates():
        try:
            roots.append(candidate.resolve())
        except OSError:
            continue
    return roots


def _is_safe_artifact_path(path: Path) -> bool:
    """True only for paths strictly inside an allowed report root (never the root itself)."""
    try:
        resolved = path.resolve()
    except OSError:
        return False
    for root in _resolved_report_roots():
        try:
            resolved.relative_to(root)
        except ValueError:
            continue
        if resolved == root:
            return False
        return True
    return False


def _resolve_existing_path(raw_path: Optional[str]) -> Optional[Path]:
    """Resolve a recorded artifact path to an existing file or directory."""
    if not raw_path:
        return None
    candidates = [Path(raw_path)]
    path = Path(raw_path)
    for base_dir in _report_dir_candidates():
        candidates.append(base_dir / path.name)
        if len(path.parts) >= 2:
            candidates.append(base_dir / Path(*path.parts[-2:]))

    seen = set()
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        if candidate.exists():
            return candidate
    return None


def _safe_remove_path(path: Path, *, is_dir: bool, stats: Dict[str, Any]) -> None:
    if not _is_safe_artifact_path(path):
        msg = f"{path}: refused (outside allowed report directories or is a report root)"
        stats["errors"].append(msg)
        logger.warning("refused unsafe research artifact delete: %s", path)
        return
    try:
        if is_dir:
            shutil.rmtree(path)
        else:
            path.unlink()
        stats["removed"].append(str(path))
    except OSError as exc:
        stats["errors"].append(f"{path}: {exc}")
        logger.warning("failed to delete research artifact %s: %s", path, exc)


def _delete_artifact_files(
    artifact: Optional[Dict[str, Any]],
    *,
    job_id: Optional[str] = None,
    result_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Best-effort removal of HTML/JSON/combos files. Never raises.

    Only deletes paths that resolve strictly inside configured report directories.
    """
    stats: Dict[str, Any] = {"removed": [], "missing": [], "errors": []}
    if not artifact:
        return stats

    if research_s3.artifact_uses_s3(artifact):
        if not job_id or not result_id:
            stats["errors"].append("refused S3 cleanup without job_id and result_id")
        else:
            expected_prefix = research_s3.artifact_prefix(job_id, result_id)
            s3_stats = research_s3.delete_artifact_prefix(artifact, expected_prefix=expected_prefix)
            stats["removed"].extend(s3_stats.get("removed") or [])
            stats["errors"].extend(s3_stats.get("errors") or [])

    for key in ("html_path", "json_path"):
        raw = artifact.get(key)
        if not raw:
            continue
        path = _resolve_existing_path(str(raw))
        if path is None or not path.is_file():
            stats["missing"].append(str(raw))
            continue
        _safe_remove_path(path, is_dir=False, stats=stats)

    combos_dir_raw = artifact.get("combos_dir")
    combos_dir = _resolve_existing_path(str(combos_dir_raw)) if combos_dir_raw else None
    if combos_dir_raw and combos_dir is None:
        stats["missing"].append(str(combos_dir_raw))
    elif combos_dir is not None and combos_dir.is_dir():
        _safe_remove_path(combos_dir, is_dir=True, stats=stats)
    else:
        for entry in artifact.get("combos") or []:
            file_rel = entry.get("file")
            if not file_rel:
                continue
            path = _resolve_combo_file(combos_dir_raw, file_rel)
            if path is None:
                stats["missing"].append(str(file_rel))
                continue
            _safe_remove_path(path, is_dir=False, stats=stats)

    return stats


@router.get("/sw-l1-catalog")
async def list_sw_l1_catalog(current_user: dict = Depends(get_current_user)):
    """Return Shenwan 2021 L1 industries for research UI pickers."""
    from db import data_db

    coll = data_db["sw_index_classify"]
    cursor = coll.find(
        {"src": "SW2021", "level": "L1"},
        {"_id": 0, "index_code": 1, "industry_name": 1, "name": 1},
    )
    rows: List[Dict[str, str]] = []
    seen: set[str] = set()
    for doc in cursor:
        code = str(doc.get("index_code") or "").strip()
        if not code or code in seen:
            continue
        name = str(doc.get("industry_name") or doc.get("name") or code).strip()
        rows.append({"code": code, "name": name})
        seen.add(code)
    rows.sort(key=lambda item: item["code"])
    return {"success": True, "data": rows}


@router.post("/jobs")
async def create_portfolio_research_job(request: CreateResearchJobRequest, current_user: dict = Depends(get_current_user)):
    require_module_quota(current_user, "portfolio-research")
    collections = get_trading_db_collections()
    _ensure_research_indexes(collections)
    user_id = _current_user_id(current_user)
    job = _build_research_job_document(
        user_id, request, is_admin=bool(current_user.get("is_admin"))
    )
    collections["portfolio_research_jobs"].insert_one(job)
    consume_module_quota(current_user, "portfolio-research")
    return {"success": True, "data": _jsonable(job)}


def _resolve_prediction_set(
    *,
    model_id: str,
    prediction_kind: Optional[str],
    prediction_set_id: Optional[str],
    user_id: Optional[str] = None,
    is_admin: bool = False,
) -> Optional[Dict[str, Any]]:
    """Resolve the exact prediction set for a research job.

    A set id wins; otherwise a single active set for model_id + kind is
    resolved. Zero or multiple active sets are rejected so a model with a
    segmented or ambiguous stream can never be silently merged.
    """
    ml = get_ml_db_collections()
    sets = ml.get("prediction_sets")
    models_coll = ml.get("models")
    parent_model = find_model_doc(models_coll, model_id) if model_id else None
    if parent_model is not None and not can_view(
        parent_model, user_id=user_id, is_admin=is_admin
    ):
        raise HTTPException(status_code=404, detail="model not found")
    if sets is None:
        if prediction_set_id:
            raise HTTPException(status_code=422, detail="prediction_sets collection unavailable")
        return None
    if prediction_set_id:
        doc = find_prediction_set(sets, prediction_set_id)
        if not doc:
            raise HTTPException(status_code=422, detail=f"unknown prediction_set_id: {prediction_set_id}")
        set_model = str(doc.get("model_id") or "")
        set_parent = parent_model or (
            find_model_doc(models_coll, set_model) if set_model else None
        )
        if not can_use_prediction_set(
            doc, user_id=user_id, model_doc=set_parent, is_admin=is_admin
        ):
            raise HTTPException(status_code=404, detail="prediction_set not found")
        status = str(doc.get("status") or "")
        if status != "active":
            raise HTTPException(
                status_code=422,
                detail=f"prediction_set_id {prediction_set_id} is {status or 'not active'}",
            )
        if model_id and set_model and set_model != model_id:
            raise HTTPException(
                status_code=422,
                detail=f"prediction_set_id {prediction_set_id} belongs to {set_model}, not {model_id}",
            )
        set_kind = str(doc.get("kind") or "")
        if prediction_kind and set_kind and set_kind != prediction_kind:
            raise HTTPException(
                status_code=422,
                detail=f"prediction_set_id {prediction_set_id} is kind={set_kind}, not {prediction_kind}",
            )
        return doc
    if not model_id:
        return None
    kind = prediction_kind or "research"
    candidates = [
        doc
        for doc in sets.find({"model_id": model_id, "kind": kind, "status": "active"})
        if can_use_prediction_set(
            doc, user_id=user_id, model_doc=parent_model, is_admin=is_admin
        )
    ]
    if not candidates:
        raise HTTPException(
            status_code=422,
            detail=f"model_id {model_id} has no active {kind} prediction set",
        )
    if len(candidates) > 1:
        raise HTTPException(
            status_code=422,
            detail=(
                f"model_id {model_id} has {len(candidates)} active {kind} prediction sets; "
                "pass prediction_set_id"
            ),
        )
    return candidates[0]


def _validate_prediction_set_coverage(
    set_doc: Dict[str, Any],
    start_date: str,
    end_date: str,
) -> None:
    set_id = str(set_doc.get("prediction_set_id") or set_doc.get("_id") or "")
    first_date = str(set_doc.get("first_trade_date") or "")
    last_date = str(set_doc.get("last_trade_date") or "")
    if not set_id or not first_date or not last_date:
        raise HTTPException(status_code=422, detail="prediction set has no date coverage")
    if last_date < start_date or first_date > end_date:
        raise HTTPException(
            status_code=422,
            detail=(
                f"prediction_set_id {set_id} covers {first_date}..{last_date}, "
                f"no overlap with requested {start_date}..{end_date}"
            ),
        )
    predictions = get_ml_db_collections()["model_predictions"]
    in_range = predictions.find_one(
        {"prediction_set_id": set_id, "trade_date": {"$gte": start_date, "$lte": end_date}},
        {"_id": 0, "trade_date": 1},
    )
    if in_range is None:
        raise HTTPException(
            status_code=422,
            detail=f"prediction_set_id {set_id} has no predictions between {start_date} and {end_date}",
        )


def _validate_model_id_coverage(
    model_id: str,
    start_date: str,
    end_date: str,
    prediction_kind: Optional[str] = None,
) -> None:
    """Reject ML jobs whose model has no predictions in the requested window.

    The model_id can carry both research (PIT backfill) and shadow (live
    artifact) rows. Validate only the requested kind so a model with a shadow
    stream but no research history fails loudly instead of merging the wrong
    stream.
    """
    predictions = get_ml_db_collections()["model_predictions"]
    projection = {"_id": 0, "trade_date": 1}
    if predictions.find_one({"model_id": model_id}, projection) is None:
        raise HTTPException(
            status_code=422,
            detail=f"unknown model_id: {model_id} (no rows in quant_ml.model_predictions)",
        )
    query: Dict[str, Any] = {"model_id": model_id}
    if prediction_kind == "research":
        query["$or"] = [
            {"research": True},
            {"research": {"$ne": True}, "shadow": {"$ne": True}},
        ]
    elif prediction_kind == "shadow":
        query["shadow"] = True
    first = predictions.find_one(query, projection, sort=[("trade_date", 1)])
    last = predictions.find_one(query, projection, sort=[("trade_date", -1)])
    kind_label = f" ({prediction_kind} prediction set)" if prediction_kind else ""
    if not first or not last:
        raise HTTPException(
            status_code=422,
            detail=(
                f"model_id {model_id} has no{kind_label} rows in "
                "quant_ml.model_predictions"
            ),
        )
    first_date = str(first.get("trade_date") or "")
    last_date = str(last.get("trade_date") or "")
    if not first_date or not last_date:
        raise HTTPException(status_code=422, detail=f"model_id {model_id}{kind_label} has no trade_date coverage")
    if last_date < start_date or first_date > end_date:
        raise HTTPException(
            status_code=422,
            detail=(
                f"model_id {model_id}{kind_label} predictions cover {first_date}..{last_date}, "
                f"no overlap with requested {start_date}..{end_date}"
            ),
        )
    in_range = predictions.find_one(
        {**query, "trade_date": {"$gte": start_date, "$lte": end_date}},
        projection,
    )
    if in_range is None:
        raise HTTPException(
            status_code=422,
            detail=f"model_id {model_id}{kind_label} has no predictions between {start_date} and {end_date}",
        )


MODEL_SCORE_LIVE_MAX_STALENESS_DAYS = 45


def _validate_live_model_score(candidate: Dict[str, Any], base_date: str) -> None:
    """Fail fast when a score_column candidate has no usable model prediction."""
    if str(candidate.get("score_type") or "") != "score_column":
        return
    model_id = str(candidate.get("model_id") or "").strip()
    score_column = str(candidate.get("score_column") or "").strip()
    if not model_id or not score_column:
        raise HTTPException(
            status_code=409,
            detail="score_column live preview requires model_id and score_column.",
        )
    normalized = _normalize_date(base_date)
    predictions = get_ml_db_collections()["model_predictions"]
    latest = predictions.find_one(
        {"model_id": model_id, "trade_date": {"$lte": normalized}},
        {"_id": 0, "trade_date": 1},
        sort=[("trade_date", -1)],
    )
    if not latest or not latest.get("trade_date"):
        raise HTTPException(
            status_code=409,
            detail=(
                f"model_id {model_id} has no prediction at or before {normalized}; "
                "run the shadow/training job before previewing."
            ),
        )
    pred_date = str(latest["trade_date"])
    try:
        age_days = (
            datetime.strptime(normalized, "%Y%m%d") - datetime.strptime(pred_date, "%Y%m%d")
        ).days
    except ValueError:
        age_days = 0
    if age_days > MODEL_SCORE_LIVE_MAX_STALENESS_DAYS:
        raise HTTPException(
            status_code=409,
            detail=(
                f"model_id {model_id} is stale: latest prediction {pred_date}, "
                f"base_date {normalized} ({age_days}d > "
                f"{MODEL_SCORE_LIVE_MAX_STALENESS_DAYS}d)."
            ),
        )
    count = predictions.count_documents({"model_id": model_id, "trade_date": pred_date})
    if count == 0:
        raise HTTPException(
            status_code=409,
            detail=f"model_id {model_id} has no scores on {pred_date}.",
        )


def _build_research_job_document(
    user_id: str,
    request: CreateResearchJobRequest,
    *,
    is_admin: bool = False,
) -> Dict[str, Any]:
    start_date = _normalize_date(request.start_date)
    end_date = _normalize_date(request.end_date)
    if start_date > end_date:
        raise HTTPException(status_code=400, detail="start_date must be <= end_date")

    model_id = str(request.model_id or "").strip()
    prediction_kind = request.prediction_kind
    requested_set_id = str(request.prediction_set_id or "").strip() or None
    set_doc = _resolve_prediction_set(
        model_id=model_id,
        prediction_kind=prediction_kind,
        prediction_set_id=requested_set_id,
        user_id=user_id,
        is_admin=is_admin,
    )
    if set_doc:
        model_id = model_id or str(set_doc.get("model_id") or "")
        prediction_kind = prediction_kind or str(set_doc.get("kind") or "")
        if prediction_kind not in {"research", "shadow"}:
            raise HTTPException(
                status_code=422,
                detail=f"prediction set kind={prediction_kind!r} cannot be used in research jobs",
            )
        _validate_prediction_set_coverage(set_doc, start_date, end_date)
    elif model_id:
        # New model jobs default to the PIT research stream. Legacy jobs in the
        # database have no prediction_kind and the worker keeps their old
        # all-rows behaviour; only jobs created through this API are stamped.
        model_doc = find_model_doc(get_ml_db_collections().get("models"), model_id)
        if model_doc is not None and not can_view(
            model_doc, user_id=user_id, is_admin=is_admin
        ):
            raise HTTPException(status_code=404, detail="model not found")
        prediction_kind = prediction_kind or "research"
        _validate_model_id_coverage(model_id, start_date, end_date, prediction_kind)
    elif requested_set_id:
        raise HTTPException(status_code=422, detail=f"unknown prediction_set_id: {requested_set_id}")

    now = datetime.utcnow()
    params = request.model_dump()
    protocol = str(params.get("evaluation_protocol") or "in_sample")
    params["evaluation_protocol"] = protocol
    if protocol == "oos_holdout":
        selection_start = (
            _normalize_date(str(request.selection_start_date))
            if request.selection_start_date
            else ""
        )
        selection_end = (
            _normalize_date(str(request.selection_end_date))
            if request.selection_end_date
            else ""
        )
        if not selection_start or not selection_end:
            raise HTTPException(
                status_code=422,
                detail="oos_holdout requires selection_start_date and selection_end_date",
            )
        if selection_start > selection_end:
            raise HTTPException(
                status_code=400,
                detail="selection_start_date must be <= selection_end_date",
            )
        if start_date <= selection_end:
            raise HTTPException(
                status_code=422,
                detail="oos_holdout evaluation start_date must be after selection_end_date",
            )
        params["selection_start_date"] = selection_start
        params["selection_end_date"] = selection_end
    else:
        params.pop("selection_start_date", None)
        params.pop("selection_end_date", None)
    if model_id:
        # model_id is the single source of truth for the ranking column. Clear
        # rule-score inputs so a stale default cannot silently win downstream.
        params["model_id"] = model_id
        params["prediction_kind"] = prediction_kind
        if set_doc:
            params["prediction_set_id"] = str(
                set_doc.get("prediction_set_id") or set_doc.get("_id") or ""
            )
        else:
            params.pop("prediction_set_id", None)
        params["score_column"] = "model_score"
        params.pop("score_specs", None)
        params.pop("growth_cycle_weights", None)
    if params.get("regime_rules"):
        params.pop("regime_rule", None)
    if request.score_specs:
        params.pop("growth_cycle_weights", None)
    params["start_date"] = start_date
    params["end_date"] = end_date
    params["rebalance_interval_days"] = request.rebalance_interval_days or [request.horizon]
    if request.universe_index == "csi2000" and request.index_benchmark_symbol == "000852.SH":
        params["index_benchmark_symbol"] = UNIVERSE_BENCHMARK_SYMBOLS["csi2000"]
    industry_l1 = str(request.industry_l1 or "").strip()
    if industry_l1:
        params["industry_l1"] = industry_l1
        default_bench = UNIVERSE_BENCHMARK_SYMBOLS.get(request.universe_index, "000852.SH")
        if str(params.get("index_benchmark_symbol") or "") == default_bench:
            if industry_l1.upper().endswith(".SI"):
                params["index_benchmark_symbol"] = industry_l1
            else:
                params.pop("index_benchmark_symbol", None)
    return {
        "job_id": str(uuid.uuid4()),
        "user_id": user_id,
        "name": request.name,
        "strategy_family": (
            "model_score"
            if model_id
            else "weighted_score"
            if request.score_specs and any(spec.mode == "weighted" for spec in request.score_specs)
            else "score_column"
            if request.score_specs or not request.growth_cycle_weights
            else "growth_cycle"
        ),
        "universe_index": request.universe_index,
        "start_date": start_date,
        "end_date": end_date,
        "params": params,
        "status": "pending",
        "attempts": 0,
        "result_id": None,
        "error_message": None,
        "created_at": now,
        "updated_at": now,
    }


def _rerun_name(base_name: Optional[str]) -> str:
    name = str(base_name or "组合研究").strip() or "组合研究"
    if name.endswith("(rerun)"):
        return name
    return f"{name} (rerun)"


def _create_request_from_job(
    job: Dict[str, Any],
    *,
    options: Optional[RerunResearchJobRequest] = None,
) -> CreateResearchJobRequest:
    """Rebuild a create payload from a stored job, applying optional overrides."""
    options = options or RerunResearchJobRequest()
    params = dict(job.get("params") or {})
    if not params.get("universe_index"):
        params["universe_index"] = job.get("universe_index")
    if not params.get("start_date"):
        params["start_date"] = job.get("start_date")
    if not params.get("end_date"):
        params["end_date"] = job.get("end_date")

    field_names = set(CreateResearchJobRequest.model_fields.keys())
    payload = {key: params[key] for key in field_names if key in params and params[key] is not None}

    overrides = options.model_dump(exclude_unset=True)
    if overrides.get("model_id") and (
        overrides.get("score_specs") or overrides.get("growth_cycle_weights")
    ):
        raise HTTPException(
            status_code=422,
            detail="model_id cannot be combined with score_specs or growth_cycle_weights",
        )
    if overrides.get("score_specs"):
        payload.pop("growth_cycle_weights", None)
    if overrides.get("growth_cycle_weights"):
        payload.pop("score_specs", None)
    if overrides.get("model_id"):
        # Switching a rule-score job onto a model: drop the source's rule inputs.
        payload.pop("score_specs", None)
        payload.pop("growth_cycle_weights", None)
        payload.pop("score_column", None)
    if overrides.get("score_specs") or overrides.get("growth_cycle_weights"):
        # Switching a model job back onto rule scores: drop the model selection.
        payload.pop("model_id", None)
    if overrides.get("score_column") and overrides["score_column"] != "model_score":
        payload.pop("model_id", None)
    for key, value in overrides.items():
        if key == "force":
            continue
        if value is not None and key in field_names:
            payload[key] = value

    name_override = overrides.get("name") if "name" in overrides else None
    payload["name"] = _rerun_name(name_override or job.get("name") or params.get("name"))
    payload["force"] = options.force
    try:
        return CreateResearchJobRequest(**payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"cannot rebuild research params for rerun: {exc}") from exc


def _carry_fixed_combo_holdout(source: Dict[str, Any], job: Dict[str, Any]) -> None:
    """Keep a rerun of an OOS validation a single-combo holdout.

    ``fixed_combo`` lives only in the source job's params (it is not a field of
    ``CreateResearchJobRequest``), so a plain rerun would rebuild the request
    without it and quietly turn the holdout into a full parameter grid -- the
    worst kind of silent change, because the job still says ``oos_holdout``.
    """

    if str(source.get("job_kind") or "") != "oos_validation":
        return
    source_params = source.get("params") or {}
    fixed_combo = source_params.get("fixed_combo")
    if not fixed_combo:
        return
    params = job.setdefault("params", {})
    params["fixed_combo"] = fixed_combo
    params["evaluation_protocol"] = "oos_holdout"
    for key in ("selection_start_date", "selection_end_date"):
        if not params.get(key) and source_params.get(key):
            params[key] = source_params[key]
    job["job_kind"] = "oos_validation"
    if source.get("selection_job_id"):
        job["selection_job_id"] = source.get("selection_job_id")


def _build_oos_validation_job(
    *,
    user_id: str,
    source: Dict[str, Any],
    source_job_id: str,
    matched: Dict[str, Any],
    selection_start: str,
    selection_end: str,
    holdout_start: str,
    holdout_end: str,
    name: str,
) -> Dict[str, Any]:
    """Assemble a fixed-combo holdout job document (not inserted here).

    Shared by the OOS-validation endpoint and the walk-forward research
    runner in ``scripts/run_walk_forward_selection.py``.
    """

    params = dict(source.get("params") or {})
    params.update(
        {
            "name": name,
            "start_date": holdout_start,
            "end_date": holdout_end,
            "evaluation_protocol": "oos_holdout",
            "selection_start_date": selection_start,
            "selection_end_date": selection_end,
            "fixed_combo": _fixed_combo_from_row(matched),
            "force": True,
            "use_panel_cache": True,
            "resume_checkpoint": False,
            "verbose": False,
        }
    )
    params.pop("data_quality", None)
    now = datetime.utcnow()
    return {
        "job_id": str(uuid.uuid4()),
        "user_id": user_id,
        "name": name,
        "strategy_family": source.get("strategy_family"),
        "universe_index": source.get("universe_index"),
        "start_date": holdout_start,
        "end_date": holdout_end,
        "params": params,
        "status": "pending",
        "attempts": 0,
        "result_id": None,
        "error_message": None,
        "created_at": now,
        "updated_at": now,
        "job_kind": "oos_validation",
        "selection_job_id": source_job_id,
        "selection_result_id": source.get("result_id"),
    }


@router.post("/jobs/{job_id}/rerun")
async def rerun_portfolio_research_job(
    job_id: str,
    request: Optional[RerunResearchJobRequest] = None,
    current_user: dict = Depends(get_current_user),
):
    """Clone a research job into a new pending job.

    Optional body fields override source params. Does not modify the source
    job/result — creates a fresh job_id so the original report remains available.
    """
    collections = get_trading_db_collections()
    _ensure_research_indexes(collections)
    user_id = _current_user_id(current_user)
    source = collections["portfolio_research_jobs"].find_one({"job_id": job_id, "user_id": user_id})
    if not source:
        raise HTTPException(status_code=404, detail="research job not found")

    options = request or RerunResearchJobRequest()
    create_request = _create_request_from_job(source, options=options)
    job = _build_research_job_document(
        user_id, create_request, is_admin=bool(current_user.get("is_admin"))
    )
    job["rerun_of_job_id"] = job_id
    _carry_fixed_combo_holdout(source, job)
    collections["portfolio_research_jobs"].insert_one(job)
    return {"success": True, "data": _jsonable(job)}


@router.post("/jobs/{job_id}/oos-validation")
async def create_portfolio_research_oos_validation(
    job_id: str,
    request: CreateOosValidationRequest,
    current_user: dict = Depends(get_current_user),
):
    """Create a fixed-combo holdout job from a selected source row."""

    require_module_quota(current_user, "portfolio-research")
    collections = get_trading_db_collections()
    _ensure_research_indexes(collections)
    user_id = _current_user_id(current_user)
    source = collections["portfolio_research_jobs"].find_one(
        {"job_id": job_id, "user_id": user_id}
    )
    if not source:
        raise HTTPException(status_code=404, detail="research job not found")
    if str(source.get("status") or "") != "completed" or not source.get("result_id"):
        raise HTTPException(status_code=409, detail="source research result is not ready")
    result = collections["portfolio_research_results"].find_one(
        {"job_id": job_id, "user_id": user_id}
    )
    if not result:
        raise HTTPException(status_code=404, detail="research result not found")
    rows = _load_full_result_rows(result)
    matched = _match_selected_row(rows, request.row)
    if matched is None:
        raise HTTPException(
            status_code=422,
            detail="selected row was not found in the source result",
        )

    selection_start = _normalize_date(
        request.selection_start_date or source.get("start_date")
    )
    selection_end = _normalize_date(
        request.selection_end_date or source.get("end_date")
    )
    holdout_start = _normalize_date(request.holdout_start_date)
    holdout_end = _normalize_date(request.holdout_end_date)
    if selection_start > selection_end:
        raise HTTPException(
            status_code=400, detail="selection_start_date must be <= selection_end_date"
        )
    source_end = _normalize_date(source.get("end_date")) if source.get("end_date") else None
    if source_end and source_end > selection_end:
        raise HTTPException(
            status_code=422,
            detail=(
                f"source job evaluates through {source_end}, after selection_end "
                f"{selection_end}; create a selection-only job ending on or before "
                f"{selection_end} first, otherwise the recommended row already saw "
                "the holdout period"
            ),
        )
    if holdout_start <= selection_end:
        raise HTTPException(
            status_code=422,
            detail="holdout_start_date must be after selection_end_date",
        )
    if holdout_end < holdout_start:
        raise HTTPException(
            status_code=400, detail="holdout_end_date must be >= holdout_start_date"
        )
    try:
        rebalance_days = int(float(matched.get("rebalance_interval_days") or 0))
    except (TypeError, ValueError):
        rebalance_days = 0
    if rebalance_days > 0:
        span_days = (
            datetime.strptime(holdout_end, "%Y%m%d")
            - datetime.strptime(holdout_start, "%Y%m%d")
        ).days
        if span_days < 2 * rebalance_days:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"holdout span {span_days} days is shorter than twice the combo "
                    f"rebalance interval ({rebalance_days} days); the fixed-combo "
                    "sweep would produce no rows. Extend the holdout or choose a "
                    "combo with a shorter rebalance interval."
                ),
            )

    combo_label = str(
        matched.get("combo_key")
        or f"Top{matched.get('top_n')}/{matched.get('rebalance_interval_days')}d"
    )
    job = _build_oos_validation_job(
        user_id=user_id,
        source=source,
        source_job_id=job_id,
        matched=matched,
        selection_start=selection_start,
        selection_end=selection_end,
        holdout_start=holdout_start,
        holdout_end=holdout_end,
        name=request.name or f"OOS 验证 · {source.get('name') or job_id} · {combo_label}",
    )
    collections["portfolio_research_jobs"].insert_one(job)
    consume_module_quota(current_user, "portfolio-research")
    return {"success": True, "data": _jsonable(job)}


@router.delete("/jobs/{job_id}")
async def delete_portfolio_research_job(job_id: str, current_user: dict = Depends(get_current_user)):
    """Hard-delete a research job and its result/reviews/artifacts.

    Does not delete published parameter presets (they may be referenced by plans).
    Pending/running jobs cannot be deleted while the worker may still write results.
    """
    collections = get_trading_db_collections()
    user_id = _current_user_id(current_user)
    job = collections["portfolio_research_jobs"].find_one({"job_id": job_id, "user_id": user_id})
    if not job:
        raise HTTPException(status_code=404, detail="research job not found")

    status = str(job.get("status") or "")
    if status in {"pending", "running"}:
        raise HTTPException(
            status_code=409,
            detail=f"cannot delete research job while status is {status}",
        )

    result = collections["portfolio_research_results"].find_one({"job_id": job_id, "user_id": user_id})
    artifact = (result or {}).get("artifact")
    published_preset_id = (result or {}).get("published_preset_id")

    # Delete durable DB records first; file cleanup is best-effort afterwards so a
    # later Mongo failure cannot leave a visible job with its report already gone.
    deleted_results = collections["portfolio_research_results"].delete_many({"job_id": job_id, "user_id": user_id})
    review_query: Dict[str, Any] = {
        "user_id": user_id,
        "$or": [
            {"job_id": job_id},
            {"research_job_id": job_id},
        ],
    }
    result_id = (result or {}).get("result_id")
    if result_id:
        review_query["$or"].append({"research_result_id": result_id})
    deleted_reviews = collections["portfolio_research_reviews"].delete_many(review_query)
    deleted_jobs = collections["portfolio_research_jobs"].delete_one({"job_id": job_id, "user_id": user_id})

    artifact_stats = _delete_artifact_files(artifact, job_id=job_id, result_id=result_id)
    return {
        "success": True,
        "data": {
            "job_id": job_id,
            "deleted_jobs": getattr(deleted_jobs, "deleted_count", 1 if deleted_jobs else 0),
            "deleted_results": getattr(deleted_results, "deleted_count", 0),
            "deleted_reviews": getattr(deleted_reviews, "deleted_count", 0),
            "artifact_cleanup": artifact_stats,
            "published_preset_kept": published_preset_id,
        },
    }


@router.get("/jobs")
async def list_portfolio_research_jobs(
    status: Optional[str] = Query(default=None),
    universe_index: Optional[str] = Query(default=None),
    growth_cycle_weight: Optional[str] = Query(
        default=None,
        description="Filter jobs whose params.growth_cycle_weights contains this pair, e.g. 30:70",
    ),
    limit: int = Query(default=50, ge=1, le=200),
    current_user: dict = Depends(get_current_user),
):
    collections = get_trading_db_collections()
    user_id = _current_user_id(current_user)
    query: Dict[str, Any] = {"user_id": user_id}
    if status:
        query["status"] = status
    universe = (universe_index or "").strip()
    if universe:
        # Jobs store universe both at top-level and inside params; match either.
        query["$or"] = [
            {"universe_index": universe},
            {"params.universe_index": universe},
        ]
    weight = _normalize_growth_cycle_weight(growth_cycle_weight)
    if weight:
        # Mongo equality on an array field means "array contains this element".
        query["params.growth_cycle_weights"] = weight
    jobs = list(collections["portfolio_research_jobs"].find(query, RESEARCH_JOB_LIST_PROJECTION).sort("created_at", -1).limit(limit))
    result_ids = [job.get("result_id") for job in jobs if job.get("result_id")]
    results = {
        row.get("result_id"): row
        for row in collections["portfolio_research_results"].find({"result_id": {"$in": result_ids}}, RESEARCH_RESULT_SUMMARY_PROJECTION)
    } if result_ids else {}
    finance_collections = get_db_collections()
    stock_scores = finance_collections["stock_scores"]
    summaries = [
        _job_summary(job, results.get(job.get("result_id")), stock_scores)
        for job in jobs
    ]
    _attach_research_deployment(
        collections, finance_collections, user_id, summaries
    )
    return {"success": True, "data": _jsonable(summaries)}


def _normalize_growth_cycle_weight(value: Optional[str]) -> Optional[str]:
    """Normalize ``30:70`` / ``30：70`` style weight pairs; empty → None."""
    if value is None:
        return None
    text = str(value).strip().replace("：", ":")
    if not text:
        return None
    return text


@router.get("/jobs/{job_id}")
async def get_portfolio_research_job(job_id: str, current_user: dict = Depends(get_current_user)):
    collections = get_trading_db_collections()
    user_id = _current_user_id(current_user)
    job = collections["portfolio_research_jobs"].find_one({"job_id": job_id, "user_id": user_id}, RESEARCH_JOB_LIST_PROJECTION)
    if not job:
        raise HTTPException(status_code=404, detail="research job not found")
    result = None
    if job.get("result_id"):
        result = collections["portfolio_research_results"].find_one({"result_id": job["result_id"], "user_id": user_id}, RESEARCH_RESULT_SUMMARY_PROJECTION)
    finance_collections = get_db_collections()
    stock_scores = finance_collections["stock_scores"]
    summary = _job_summary(job, result, stock_scores)
    _attach_research_deployment(collections, finance_collections, user_id, [summary])
    return {"success": True, "data": _jsonable(summary)}


@router.get("/jobs/{job_id}/results")
async def get_portfolio_research_results(job_id: str, current_user: dict = Depends(get_current_user)):
    collections = get_trading_db_collections()
    user_id = _current_user_id(current_user)
    job = collections["portfolio_research_jobs"].find_one({"job_id": job_id, "user_id": user_id})
    if not job:
        raise HTTPException(status_code=404, detail="research job not found")
    result = collections["portfolio_research_results"].find_one({"job_id": job_id, "user_id": user_id})
    if not result:
        raise HTTPException(status_code=404, detail="research result not found")
    return {"success": True, "data": _jsonable(result)}


@router.get("/jobs/{job_id}/scorecard")
async def get_portfolio_research_scorecard(
    job_id: str, current_user: dict = Depends(get_current_user)
):
    """Cluster diagnostics for the job's best row.

    Loads the full result rows (artifact first, Mongo preview fallback), fixes
    the candidate's structural setup, and averages over top_n / trailing-stop
    neighbours. The dashboard uses this to avoid treating a lone max-of-N row
    as a deployable edge.
    """

    collections = get_trading_db_collections()
    user_id = _current_user_id(current_user)
    job = collections["portfolio_research_jobs"].find_one({"job_id": job_id, "user_id": user_id})
    if not job:
        raise HTTPException(status_code=404, detail="research job not found")
    result = collections["portfolio_research_results"].find_one(
        {"job_id": job_id, "user_id": user_id}
    )
    if not result:
        raise HTTPException(status_code=404, detail="research result not found")
    rows = _load_full_result_rows(result)
    scorecard = _build_research_scorecard(job, result, rows)
    scorecard["recommendation"] = _build_recommendation(job, result, rows, scorecard)
    scorecard["oos_comparison"] = _build_oos_comparison(
        collections, job, result, rows
    )
    return {"success": True, "data": _jsonable(scorecard)}


@router.post("/results/{result_id}/live-preview")
async def create_portfolio_research_live_preview(
    result_id: str,
    request: LivePreviewRequest,
    current_user: dict = Depends(get_current_user),
):
    """Enqueue a read-only live preview of one research combo.

    The portfolio worker runs the same ``generate_trade_plan`` path with
    ``write=False``, so preview and the eventual plan share selection/execution
    semantics (lot size, backfill, overlay, capital baseline).
    """
    collections = get_trading_db_collections()
    user_id = _current_user_id(current_user)
    result = collections["portfolio_research_results"].find_one(
        {"result_id": result_id, "user_id": user_id}
    )
    if not result:
        raise HTTPException(status_code=404, detail="research result not found")
    job = collections["portfolio_research_jobs"].find_one(
        {"job_id": result.get("job_id"), "user_id": user_id}
    )
    if not job:
        raise HTTPException(status_code=404, detail="research job not found")

    rows = _load_full_result_rows(result)
    combo_key = str(request.combo_key or "").strip()
    if combo_key:
        row = next((item for item in rows if str(item.get("combo_key") or "") == combo_key), None)
        if row is None:
            raise HTTPException(status_code=404, detail="research combo not found")
    elif request.selected_row:
        row = _match_selected_row(rows, request.selected_row)
        if row is None:
            raise HTTPException(status_code=404, detail="research row not found")
        combo_key = str(row.get("combo_key") or "").strip()
    elif len(rows) == 1:
        row = rows[0]
    else:
        raise HTTPException(
            status_code=400,
            detail="combo_key or selected_row is required when the result has multiple rows",
        )

    candidate = _candidate_strategy_config_from_row(job, row)
    # Reject configs live construction cannot reproduce before enqueueing the
    # preview task. Otherwise the worker fails asynchronously with an opaque
    # error (e.g. score_column -> growth_weight=None -> float(None)).
    _assert_live_candidate(candidate, job.get("params") or {}, action="previewed")
    artifact = result.get("artifact") or {}
    combo_payload = _load_combo_payload(artifact, combo_key) if combo_key else None
    parity_inputs = _research_parity_inputs(combo_payload)
    base_date = _normalize_date(request.as_of_date or datetime.utcnow().strftime("%Y%m%d"))
    _validate_live_model_score(candidate, base_date)
    now = datetime.utcnow()
    task = {
        "task_id": str(uuid.uuid4()),
        "task_type": "preview_portfolio_plan",
        "user_id": user_id,
        "strategy_template_id": candidate.get("strategy_template_id")
        or "growth_cycle_index_enhanced",
        "base_date": base_date,
        "mode": "auto",
        "force": False,
        "preset_id": None,
        "params_override": candidate,
        "selected_row": row,
        "research_job_id": job.get("job_id"),
        "research_combo_key": combo_key or None,
        "research_features": {
            "intra_period_cash": bool((job.get("params") or {}).get("intra_period_cash")),
            "path_gate": row.get("path_gate"),
            "volatility_mode": row.get("volatility_mode"),
            "variant": row.get("variant"),
            "crowd_exit_k": row.get("crowd_exit_k")
            if row.get("crowd_exit_k") is not None
            else (job.get("params") or {}).get("crowd_exit_k"),
        },
        **parity_inputs,
        "source": "research_live_preview",
        "auto": False,
        "status": "pending",
        "attempts": 0,
        "plan_id": None,
        "result_id": result_id,
        "combo_key": combo_key or None,
        "error_message": None,
        "created_at": now,
        "updated_at": now,
    }
    collections["portfolio_plan_generation_tasks"].insert_one(task)
    return {"success": True, "data": {"task_id": task["task_id"], "base_date": base_date}}


@router.get("/live-preview/{task_id}")
async def get_portfolio_research_live_preview(
    task_id: str,
    current_user: dict = Depends(get_current_user),
):
    collections = get_trading_db_collections()
    user_id = _current_user_id(current_user)
    task = collections["portfolio_plan_generation_tasks"].find_one(
        {
            "task_id": task_id,
            "user_id": user_id,
            "task_type": "preview_portfolio_plan",
        }
    )
    if not task:
        raise HTTPException(status_code=404, detail="live preview task not found")
    activation = None
    if task.get("activation_id"):
        activation = collections["portfolio_strategy_activations"].find_one(
            {"activation_id": task.get("activation_id"), "user_id": user_id}
        )
    return {
        "success": True,
        "data": {
            "task_id": task.get("task_id"),
            "status": task.get("status"),
            "error_message": task.get("error_message"),
            "result": task.get("result"),
            "research_features": task.get("research_features") or {},
            "unsupported_features": _unsupported_research_features(task),
            "activation_id": task.get("activation_id"),
            "activation_status": task.get("activation_status"),
            "activation": _jsonable(activation) if activation else None,
        },
    }


def _pause_activation_lineages(
    collections: Dict[str, Any],
    replaces: List[Dict[str, str]],
    *,
    user_id: str,
    acted_by: str,
    now: datetime,
) -> List[Dict[str, str]]:
    paused: List[Dict[str, str]] = []
    for replaced in replaces:
        strategy_template_id = str(replaced.get("strategy_template_id") or "")
        params_hash = str(replaced.get("params_hash") or "")
        if not strategy_template_id or not params_hash:
            continue
        collections["portfolio_lineage_controls"].update_one(
            {
                "strategy_template_id": strategy_template_id,
                "params_hash": params_hash,
                "user_id": user_id,
            },
            {
                "$set": {
                    "strategy_template_id": strategy_template_id,
                    "params_hash": params_hash,
                    "user_id": user_id,
                    "paused": True,
                    "paused_at": now,
                    "paused_by": acted_by,
                    "paused_reason": "replaced_by_activation",
                    "updated_at": now,
                },
                "$unset": {"resumed_at": ""},
            },
            upsert=True,
        )
        paused.append(
            {"strategy_template_id": strategy_template_id, "params_hash": params_hash}
        )
    return paused


def _set_activation_lineage_venue(
    collections: Dict[str, Any],
    *,
    user_id: str,
    strategy_template_id: str,
    params_hash: str,
    execution_venue: str,
    activation_id: str,
    now: datetime,
) -> None:
    collections["portfolio_lineage_controls"].update_one(
        {
            "strategy_template_id": strategy_template_id,
            "params_hash": params_hash,
            "user_id": user_id,
        },
        {
            "$set": {
                "strategy_template_id": strategy_template_id,
                "params_hash": params_hash,
                "user_id": user_id,
                "execution_venue": execution_venue,
                "activation_id": activation_id,
                "updated_at": now,
            },
            "$setOnInsert": {"paused": False, "excluded_symbols": []},
        },
        upsert=True,
    )


def _enqueue_activation_task(
    collections: Dict[str, Any],
    *,
    activation: Dict[str, Any],
    base_date: str,
    now: datetime,
) -> Optional[str]:
    existing = collections["portfolio_plan_generation_tasks"].find_one(
        {
            "task_type": "generate_portfolio_plan",
            "activation_id": activation["activation_id"],
            "strategy_template_id": activation["strategy_template_id"],
            "params_hash": activation["params_hash"],
            "user_id": activation["user_id"],
            "base_date": base_date,
            "status": {"$in": ["pending", "waiting_for_scores", "running", "completed"]},
        },
        {"_id": 0, "task_id": 1},
    )
    if existing:
        return existing.get("task_id")
    task_id = str(uuid.uuid4())
    params_override = dict(activation.get("params_override") or {})
    params_override["capital_basis"] = (
        "rolling_paper" if activation.get("execution_venue") == "paper" else "account_equity"
    )
    collections["portfolio_plan_generation_tasks"].insert_one(
        {
            "task_id": task_id,
            "task_type": "generate_portfolio_plan",
            "user_id": activation["user_id"],
            "strategy_template_id": activation["strategy_template_id"],
            "params_hash": activation["params_hash"],
            "base_date": base_date,
            "mode": "rebalance",
            "force": False,
            "preset_id": activation.get("preset_id"),
            "params_override": params_override,
            "source": "strategy_activation",
            "activation_id": activation["activation_id"],
            "auto": False,
            "auto_approve": bool(activation.get("auto_approve")),
            "status": "pending",
            "attempts": 0,
            "plan_id": None,
            "error_message": None,
            "created_at": now,
            "updated_at": now,
        }
    )
    return task_id


@router.post("/live-preview/{task_id}/activate")
async def activate_portfolio_research_live_preview(
    task_id: str,
    request: ActivateResearchComboRequest,
    current_user: dict = Depends(get_current_user),
):
    """Promote a previewed research combo into a scheduled live/paper switch.

    The default blocks on unexplained research/live differences; ``admin_override``
    records the exception on the activation and in the review log.
    """
    collections = get_trading_db_collections()
    user_id = _current_user_id(current_user)
    task = collections["portfolio_plan_generation_tasks"].find_one(
        {
            "task_id": task_id,
            "user_id": user_id,
            "task_type": "preview_portfolio_plan",
        }
    )
    if not task:
        raise HTTPException(status_code=404, detail="live preview task not found")
    if task.get("activation_id"):
        raise HTTPException(
            status_code=409,
            detail={
                "message": "this preview has already been activated",
                "activation_id": task.get("activation_id"),
            },
        )
    if task.get("status") != "completed":
        raise HTTPException(status_code=409, detail="live preview is not completed")
    preview_result = task.get("result") or {}
    plan = preview_result.get("plan") or {}
    candidate = dict(task.get("params_override") or {})
    if not plan or not candidate:
        raise HTTPException(status_code=409, detail="live preview has no candidate plan")
    _assert_live_candidate(candidate)
    if request.execution_venue == "live":
        _require_live_registry_state(candidate)
    _validate_live_model_score(candidate, task.get("base_date") or datetime.utcnow().strftime("%Y%m%d"))
    parity_summary = _compact_parity(preview_result.get("parity"))
    unsupported_features = _unsupported_research_features(task)
    if (parity_summary.get("status") != "clean" or unsupported_features) and not request.admin_override:
        message = (
            "research uses features live construction does not implement"
            if unsupported_features
            else "research/live parity has unexplained differences"
        )
        raise HTTPException(
            status_code=409,
            detail={
                "message": f"{message}; pass admin_override to activate anyway",
                "parity": parity_summary,
                "unsupported_features": unsupported_features,
            },
        )

    # Use the local A-share calendar date. UTC is still the previous day between
    # 00:00 and 08:00 CN, which made "activate today" look like a future date.
    today = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")
    if request.generate_now:
        effective_date = today
    else:
        effective_date = _normalize_date(
            request.effective_date
            or preview_result.get("suggested_effective_date")
            or plan.get("next_rebalance_date")
            or today
        )
        if effective_date < today:
            effective_date = today

    strategy_template_id = str(
        candidate.get("strategy_template_id")
        or task.get("strategy_template_id")
        or "growth_cycle_index_enhanced"
    )
    preset_params = _preset_params_from_candidate(candidate)
    preset_params_hash = _params_hash(preset_params)
    lineage_hash = _lineage_params_hash(candidate)
    result_id = task.get("result_id")
    result_doc = (
        collections["portfolio_research_results"].find_one(
            {"result_id": result_id, "user_id": user_id}
        )
        if result_id
        else None
    )
    job_id = task.get("research_job_id") or (result_doc or {}).get("job_id")
    combo_key = task.get("combo_key") or task.get("research_combo_key")
    selected_row = task.get("selected_row") or {}

    now = datetime.utcnow()
    existing_preset = collections["portfolio_strategy_param_presets"].find_one(
        {
            "user_id": user_id,
            "strategy_template_id": strategy_template_id,
            "status": {"$in": ["draft", "enabled", "recommended"]},
            "$or": [{"params_hash": preset_params_hash}, {"params": preset_params}],
        }
    )
    if existing_preset:
        preset_id = existing_preset["preset_id"]
        preset_doc = existing_preset
    else:
        requested_id = str(
            candidate.get("preset_id") or f"research_{str(result_id or task_id)[:8]}"
        )
        preset_id = _unique_preset_id(collections, requested_id, True)
        preset_doc = {
            "preset_id": preset_id,
            "strategy_template_id": strategy_template_id,
            "user_id": user_id,
            "name": request.name or candidate.get("name") or preset_id,
            "description": request.comment,
            "params": preset_params,
            "params_hash": preset_params_hash,
            "spec_hash": lineage_hash,
            "status": "draft",
            "is_default": False,
            "priority": 100,
            "source": "portfolio_research_activation",
            "research_job_id": job_id,
            "research_result_id": result_id,
            "research_combo_key": combo_key,
            "backtest_summary": selected_row or None,
            "execution_venue": request.execution_venue,
            "parity_status": parity_summary.get("status"),
            "created_by": user_id,
            "created_at": now,
            "updated_at": now,
        }
        collections["portfolio_strategy_param_presets"].insert_one(preset_doc)

    replaces = _activation_replaces(
        collections,
        user_id=user_id,
        strategy_template_id=strategy_template_id,
        params_hash=lineage_hash,
        base_date=effective_date,
    )
    activation = {
        "activation_id": str(uuid.uuid4()),
        "user_id": user_id,
        "strategy_template_id": strategy_template_id,
        "preset_id": preset_id,
        "params_hash": lineage_hash,
        "preset_params_hash": preset_params_hash,
        "params_override": preset_params,
        "execution_venue": request.execution_venue,
        "effective_date": effective_date,
        "generate_now": bool(request.generate_now),
        "auto_approve": bool(request.auto_approve),
        "status": "scheduled",
        "replaces": replaces,
        "source_result_id": result_id,
        "source_job_id": job_id,
        "source_combo_key": combo_key,
        "parity_status": parity_summary.get("status"),
        "parity": parity_summary,
        "unsupported_features": unsupported_features,
        "admin_override": bool(request.admin_override),
        "requested_by": user_id,
        "comment": request.comment,
        # Snapshot of the read-only preview so the reviewed book survives after
        # the drawer closes; the first real plan is generated on the effective date.
        "advisory_plan_snapshot": {
            "plan": plan,
            "items": preview_result.get("items") or [],
        },
        "advisory_plan_id": plan.get("plan_id"),
        "created_at": now,
        "updated_at": now,
    }
    collections["portfolio_strategy_activations"].insert_one(activation)
    collections["portfolio_strategy_param_presets"].update_one(
        {"preset_id": preset_id, "user_id": user_id},
        {
            "$set": {
                "activation_id": activation["activation_id"],
                "activation_effective_date": effective_date,
                "activation_execution_venue": request.execution_venue,
                "activation_status": "scheduled",
                "spec_hash": lineage_hash,
                "parity_status": parity_summary.get("status"),
                "updated_at": now,
            }
        },
    )
    collections["portfolio_plan_generation_tasks"].update_one(
        {"task_id": task_id, "user_id": user_id},
        {
            "$set": {
                "activation_id": activation["activation_id"],
                "activation_status": "scheduled",
                "updated_at": now,
            }
        },
    )
    if result_doc:
        collections["portfolio_research_results"].update_one(
            {"result_id": result_id, "user_id": user_id},
            {
                "$set": {
                    "live_activation_id": activation["activation_id"],
                    "live_activation_status": "scheduled",
                    "live_activation_venue": request.execution_venue,
                    "live_activation_effective_date": effective_date,
                    "activated_preset_id": preset_id,
                    "updated_at": now,
                }
            },
        )
    review = {
        "review_id": str(uuid.uuid4()),
        "job_id": job_id,
        "research_result_id": result_id,
        "preset_id": preset_id,
        "activation_id": activation["activation_id"],
        "strategy_template_id": strategy_template_id,
        "decision": "activation_scheduled",
        "status": "scheduled",
        "execution_venue": request.execution_venue,
        "effective_date": effective_date,
        "parity_status": parity_summary.get("status"),
        "unsupported_features": unsupported_features,
        "admin_override": bool(request.admin_override),
        "comment": request.comment,
        "reviewer": _reviewer(current_user),
        "user_id": user_id,
        "created_at": now,
    }
    collections["portfolio_research_reviews"].insert_one(review)

    applied_now = False
    first_task_id = None
    paused: List[Dict[str, str]] = []
    if effective_date <= today:
        applied_now = True
        acted_by = str(user_id)
        paused = _pause_activation_lineages(
            collections, replaces, user_id=user_id, acted_by=acted_by, now=now
        )
        _set_activation_lineage_venue(
            collections,
            user_id=user_id,
            strategy_template_id=strategy_template_id,
            params_hash=lineage_hash,
            execution_venue=request.execution_venue,
            activation_id=activation["activation_id"],
            now=now,
        )
        first_task_id = _enqueue_activation_task(
            collections, activation=activation, base_date=effective_date, now=now
        )
        collections["portfolio_strategy_activations"].update_one(
            {"activation_id": activation["activation_id"]},
            {
                "$set": {
                    "status": "active",
                    "activated_at": now,
                    "activation_base_date": effective_date,
                    "first_task_id": first_task_id,
                    "paused_lineages": paused,
                    "updated_at": now,
                }
            },
        )
        activation = {
            **activation,
            "status": "active",
            "activated_at": now,
            "first_task_id": first_task_id,
            "paused_lineages": paused,
        }
        collections["portfolio_plan_generation_tasks"].update_one(
            {"task_id": task_id, "user_id": user_id},
            {"$set": {"activation_status": "active", "updated_at": now}},
        )
        collections["portfolio_strategy_param_presets"].update_one(
            {"preset_id": preset_id, "user_id": user_id},
            {"$set": {"activation_status": "active", "updated_at": now}},
        )
        if result_doc:
            collections["portfolio_research_results"].update_one(
                {"result_id": result_id, "user_id": user_id},
                {"$set": {"live_activation_status": "active", "updated_at": now}},
            )

    if request.execution_venue == "live":
        try:
            _transition_registry_for_activation(
                activation,
                "live",
                actor=str(user_id),
                reason=f"live activation {activation['activation_id']}",
            )
        except Exception:
            # Keep the activation and registry consistent: a failed
            # transition must not leave a scheduled live activation behind.
            collections["portfolio_strategy_activations"].update_one(
                {"activation_id": activation["activation_id"]},
                {
                    "$set": {
                        "status": "cancelled",
                        "cancelled_at": now,
                        "cancelled_by": user_id,
                        "updated_at": now,
                    }
                },
            )
            raise

    logger.info(
        "portfolio research activation scheduled: user=%s result=%s combo=%s venue=%s effective=%s parity=%s",
        user_id,
        result_id,
        combo_key,
        request.execution_venue,
        effective_date,
        parity_summary.get("status"),
    )
    return {
        "success": True,
        "data": _jsonable(
            {
                "activation": activation,
                "preset": preset_doc,
                "parity": parity_summary,
                "unsupported_features": unsupported_features,
                "applied_now": applied_now,
                "advisory_plan_id": plan.get("plan_id"),
                "advisory_item_count": len(preview_result.get("items") or []),
                "first_task_id": first_task_id,
                "paused_lineages": paused,
                "review": review,
            }
        ),
    }


@router.post("/activations/{activation_id}/cancel")
async def cancel_portfolio_research_activation(
    activation_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Cancel a scheduled activation before it switches the live book."""
    collections = get_trading_db_collections()
    user_id = _current_user_id(current_user)
    activation = collections["portfolio_strategy_activations"].find_one(
        {"activation_id": activation_id, "user_id": user_id}
    )
    if not activation:
        raise HTTPException(status_code=404, detail="activation not found")
    if activation.get("status") != "scheduled":
        raise HTTPException(
            status_code=409,
            detail=f"activation is already {activation.get('status')}",
        )
    now = datetime.utcnow()
    collections["portfolio_strategy_activations"].update_one(
        {"activation_id": activation_id, "user_id": user_id, "status": "scheduled"},
        {
            "$set": {
                "status": "cancelled",
                "cancelled_at": now,
                "cancelled_by": user_id,
                "updated_at": now,
            }
        },
    )
    collections["portfolio_strategy_param_presets"].update_one(
        {"preset_id": activation.get("preset_id"), "user_id": user_id},
        {"$set": {"activation_status": "cancelled", "updated_at": now}},
    )
    if activation.get("execution_venue") == "live":
        try:
            _demote_registry_after_activation_cancel(
                activation,
                actor=str(user_id),
                reason=f"activation {activation_id} cancelled",
            )
        except Exception as exc:
            logger.warning("registry demotion failed for activation %s: %s", activation_id, exc)
    collections["portfolio_research_reviews"].insert_one(
        {
            "review_id": str(uuid.uuid4()),
            "job_id": activation.get("source_job_id"),
            "research_result_id": activation.get("source_result_id"),
            "preset_id": activation.get("preset_id"),
            "activation_id": activation_id,
            "strategy_template_id": activation.get("strategy_template_id"),
            "decision": "activation_cancelled",
            "status": "cancelled",
            "reviewer": _reviewer(current_user),
            "user_id": user_id,
            "created_at": now,
        }
    )
    return {"success": True, "data": {"activation_id": activation_id, "status": "cancelled"}}


@router.get("/jobs/{job_id}/results/rows")
async def list_portfolio_research_result_rows(
    job_id: str,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=500),
    current_user: dict = Depends(get_current_user),
):
    collections = get_trading_db_collections()
    user_id = _current_user_id(current_user)
    job = collections["portfolio_research_jobs"].find_one({"job_id": job_id, "user_id": user_id})
    if not job:
        raise HTTPException(status_code=404, detail="research job not found")
    result = collections["portfolio_research_results"].find_one({"job_id": job_id, "user_id": user_id})
    if not result:
        raise HTTPException(status_code=404, detail="research result not found")
    rows = _load_full_result_rows(result)
    total = len(rows)
    start = (page - 1) * page_size
    end = start + page_size
    return {
        "success": True,
        "data": {
            "rows": _jsonable(rows[start:end]),
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": max(1, (total + page_size - 1) // page_size),
            "source": "artifact_json" if total > len(result.get("rows") or []) else "mongo_preview",
        },
    }


@router.get("/jobs/{job_id}/artifact")
async def get_portfolio_research_artifact(job_id: str, current_user: dict = Depends(get_current_user)):
    collections = get_trading_db_collections()
    user_id = _current_user_id(current_user)
    result = collections["portfolio_research_results"].find_one({"job_id": job_id, "user_id": user_id})
    if not result:
        raise HTTPException(status_code=404, detail="research result not found")
    artifact = result.get("artifact") or {}
    html_path = artifact.get("html_path")
    if not html_path:
        raise HTTPException(status_code=404, detail="artifact not found")
    path = _resolve_artifact_path(str(html_path))
    if path is not None:
        return FileResponse(str(path), media_type="text/html")
    if research_s3.artifact_uses_s3(artifact):
        try:
            body = research_s3.fetch_report_html_bytes(artifact)
        except research_s3.ArtifactStorageUnavailable as exc:
            raise HTTPException(status_code=503, detail="artifact storage unavailable") from exc
        if body is not None:
            return Response(content=body, media_type="text/html")
    raise HTTPException(status_code=404, detail="artifact file not found")


def _resolve_combo_file(combos_dir: Optional[str], file_rel: Optional[str]) -> Optional[Path]:
    """Resolve a per-combo detail JSON, mirroring the artifact path fallbacks.

    ``file_rel`` is usually ``<combo_key>.json`` under ``combos_dir``; legacy rows
    may store ``<combos_dir>/<key>.json`` or absolute container paths.
    """
    candidates: List[Path] = []
    file_path = Path(file_rel) if file_rel else None
    combos_path = Path(combos_dir) if combos_dir else None
    combo_file_name = file_path.name if file_path else None
    combos_leaf = combos_path.name if combos_path else None

    if file_path:
        candidates.append(file_path)
    if combos_path and combo_file_name:
        candidates.append(combos_path / combo_file_name)
    for base_dir in _report_dir_candidates():
        if combos_leaf and combo_file_name:
            candidates.append(base_dir / combos_leaf / combo_file_name)
        if file_path:
            candidates.append(base_dir / file_path)
        if combos_path and combo_file_name:
            candidates.append(base_dir / combos_path.name / combo_file_name)
        if file_path and len(file_path.parts) >= 2:
            candidates.append(base_dir / Path(*file_path.parts[-2:]))

    seen = set()
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        if candidate.exists() and candidate.is_file():
            return candidate
    return None


@router.get("/jobs/{job_id}/combos")
async def list_portfolio_research_combos(job_id: str, current_user: dict = Depends(get_current_user)):
    collections = get_trading_db_collections()
    user_id = _current_user_id(current_user)
    result = collections["portfolio_research_results"].find_one({"job_id": job_id, "user_id": user_id})
    if not result:
        raise HTTPException(status_code=404, detail="research result not found")
    combos = (result.get("artifact") or {}).get("combos") or []
    return {"success": True, "data": _jsonable(combos)}


@router.get("/jobs/{job_id}/combos/{combo_key}")
async def get_portfolio_research_combo_detail(job_id: str, combo_key: str, current_user: dict = Depends(get_current_user)):
    collections = get_trading_db_collections()
    user_id = _current_user_id(current_user)
    result = collections["portfolio_research_results"].find_one({"job_id": job_id, "user_id": user_id})
    if not result:
        raise HTTPException(status_code=404, detail="research result not found")
    artifact = result.get("artifact") or {}
    combos = artifact.get("combos") or []
    entry = next((c for c in combos if c.get("combo_key") == combo_key), None)
    if not entry:
        raise HTTPException(status_code=404, detail="combo detail not found")
    path = _resolve_combo_file(artifact.get("combos_dir"), entry.get("file"))
    if path is not None:
        return FileResponse(str(path), media_type="application/json")
    if research_s3.artifact_uses_s3(artifact):
        try:
            body = research_s3.fetch_combo_bytes(artifact, combo_key, entry.get("file"))
        except research_s3.ArtifactStorageUnavailable as exc:
            raise HTTPException(status_code=503, detail="artifact storage unavailable") from exc
        if body is not None:
            return Response(content=body, media_type="application/json")
    raise HTTPException(status_code=404, detail="combo detail file not found")


@router.post("/results/{result_id}/publish")
async def publish_portfolio_research_result(
    result_id: str,
    request: PublishResearchResultRequest,
    current_user: dict = Depends(get_current_user),
):
    collections = get_trading_db_collections()
    user_id = _current_user_id(current_user)
    result = collections["portfolio_research_results"].find_one({"result_id": result_id, "user_id": user_id})
    if not result:
        raise HTTPException(status_code=404, detail="research result not found")
    if result.get("published_preset_id"):
        raise HTTPException(status_code=409, detail="research result has already been published")
    job = collections["portfolio_research_jobs"].find_one({"job_id": result.get("job_id"), "user_id": user_id})
    if not job or job.get("status") != "completed":
        raise HTTPException(status_code=400, detail="research job is not completed")
    candidate = dict(result.get("candidate_strategy_config") or {})
    if request.selected_row:
        candidate = _candidate_strategy_config_from_row(job, request.selected_row)
    elif (
        "regime_cash" not in candidate
        and str((result.get("best_row") or {}).get("regime_mode") or "off") == "bull_g60_else_cash"
    ):
        # Backfill results emitted by workers from before regime mode was
        # included in candidate_strategy_config.
        candidate["regime_cash"] = True
    if not candidate:
        raise HTTPException(status_code=400, detail="candidate strategy config is missing")
    _assert_live_candidate(candidate, job.get("params") or {}, action="published")

    now = datetime.utcnow()
    strategy_template_id = str(candidate.get("strategy_template_id") or candidate.get("template_id") or "growth_cycle_index_enhanced")
    preset_params = _preset_params_from_candidate(candidate)
    params_hash = _params_hash(preset_params)
    existing_preset = collections["portfolio_strategy_param_presets"].find_one(
        {
            "user_id": user_id,
            "strategy_template_id": strategy_template_id,
            "status": {"$in": ["draft", "enabled", "recommended"]},
            "$or": [{"params_hash": params_hash}, {"params": preset_params}],
        }
    )
    if existing_preset:
        preset_id = existing_preset["preset_id"]
        evidence = _research_evidence(job, result, existing_preset.get("status") or request.status, request.comment)
        collections["portfolio_strategy_param_presets"].update_one(
            {"preset_id": preset_id, "user_id": user_id},
            {
                "$set": {
                    "params_hash": params_hash,
                    "updated_at": now,
                    "latest_evidence": evidence,
                    "latest_research_job_id": job["job_id"],
                    "latest_research_result_id": result_id,
                },
                "$push": {"evidence": evidence},
            },
        )
        review = {
            "review_id": str(uuid.uuid4()),
            "job_id": job["job_id"],
            "research_result_id": result_id,
            "preset_id": preset_id,
            "strategy_template_id": strategy_template_id,
            "decision": "evidence_attached",
            "status": existing_preset.get("status") or request.status,
            "comment": request.comment,
            "reviewer": _reviewer(current_user),
            "user_id": user_id,
            "created_at": now,
        }
        collections["portfolio_research_reviews"].insert_one(review)
        collections["portfolio_research_results"].update_one(
            {"result_id": result_id},
            {
                "$set": {
                    "published_preset_id": preset_id,
                    "published_status": existing_preset.get("status") or request.status,
                    "published_at": now,
                    "publish_action": "evidence_attached",
                }
            },
        )
        return {
            "success": True,
            "data": _jsonable({"preset": existing_preset, "review": review, "attached_to_existing": True}),
        }

    requested_id = request.preset_id or candidate.get("preset_id") or f"research_{result_id[:8]}"
    preset_id = _unique_preset_id(collections, str(requested_id), request.create_new_version)
    evidence = _research_evidence(job, result, request.status, request.comment)
    preset = {
        "preset_id": preset_id,
        "strategy_template_id": strategy_template_id,
        "user_id": user_id,
        "name": request.name or candidate.get("name") or preset_id,
        "description": request.comment,
        "params": preset_params,
        "params_hash": params_hash,
        "status": request.status,
        "is_default": False,
        "priority": 100,
        "source": "portfolio_research",
        "research_job_id": job["job_id"],
        "research_result_id": result_id,
        "backtest_summary": request.selected_row or result.get("best_row"),
        "data_window": {"start_date": job.get("start_date"), "end_date": job.get("end_date")},
        "data_watermark_snapshot": result.get("data_watermark"),
        "evidence": [evidence],
        "latest_evidence": evidence,
        "latest_research_job_id": job["job_id"],
        "latest_research_result_id": result_id,
        "created_by": user_id,
        "created_at": now,
        "updated_at": now,
    }
    collections["portfolio_strategy_param_presets"].insert_one(preset)
    review = {
        "review_id": str(uuid.uuid4()),
        "job_id": job["job_id"],
        "research_result_id": result_id,
        "preset_id": preset_id,
        "strategy_template_id": strategy_template_id,
        "decision": "preset_published",
        "status": request.status,
        "comment": request.comment,
        "reviewer": _reviewer(current_user),
        "user_id": user_id,
        "created_at": now,
    }
    collections["portfolio_research_reviews"].insert_one(review)
    collections["portfolio_research_results"].update_one(
        {"result_id": result_id},
        {
            "$set": {
                "published_preset_id": preset_id,
                "published_status": request.status,
                "published_at": now,
                "publish_action": "preset_published",
            }
        },
    )
    return {"success": True, "data": _jsonable({"preset": preset, "review": review, "attached_to_existing": False})}


@router.post("/parameter-presets/{preset_id}/disable")
async def disable_portfolio_research_preset(preset_id: str, current_user: dict = Depends(get_current_user)):
    collections = get_trading_db_collections()
    user_id = _current_user_id(current_user)
    preset = collections["portfolio_strategy_param_presets"].find_one({"preset_id": preset_id, "user_id": user_id})
    if not preset:
        raise HTTPException(status_code=404, detail="parameter preset not found")
    if preset.get("source") != "portfolio_research":
        raise HTTPException(status_code=400, detail="only portfolio research presets can be disabled here")
    now = datetime.utcnow()
    collections["portfolio_strategy_param_presets"].update_one(
        {"preset_id": preset_id, "user_id": user_id},
        {"$set": {"status": "disabled", "disabled_by": user_id, "disabled_at": now, "updated_at": now}},
    )
    review = {
        "review_id": str(uuid.uuid4()),
        "job_id": preset.get("research_job_id"),
        "research_result_id": preset.get("research_result_id"),
        "preset_id": preset_id,
        "strategy_template_id": preset.get("strategy_template_id"),
        "decision": "disabled",
        "reviewer": _reviewer(current_user),
        "user_id": user_id,
        "created_at": now,
    }
    collections["portfolio_research_reviews"].insert_one(review)
    return {"success": True, "data": _jsonable(review)}
