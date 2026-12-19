"""Shared request schema and job document builder for model training creation.

Both the regular HTTP endpoint and the DSH prepare/submit tools validate the
same payload so the two paths cannot drift on field limits or param whitelists.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Literal, Optional
import uuid

from pydantic import BaseModel, Field, field_validator

from services.model_training_tools import (
    normalize_feature_names,
    normalize_model_params,
)

UniverseIndex = Literal["hs300", "a500", "csi1000", "csi2000"]
ModelKind = Literal["rule_baseline", "ridge", "elasticnet", "lightgbm"]
DataSource = Literal["synthetic", "production_scores"]


class CreateModelTrainingJobRequest(BaseModel):
    name: str = Field(default="ML训练", max_length=200)
    index_code: UniverseIndex = Field(default="csi1000")
    model_kind: ModelKind = Field(default="ridge")
    data_source: DataSource = Field(default="synthetic")
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    parquet_path: Optional[str] = None
    snapshot_id: Optional[str] = None
    train_days: int = Field(default=60, ge=5, le=500)
    test_days: int = Field(default=20, ge=1, le=120)
    purge_days: int = Field(default=60, ge=0, le=120)
    model_id: Optional[str] = Field(
        default=None,
        max_length=200,
        description="Optional registry model_id; the training worker creates a research-state model entry.",
    )
    family_id: Optional[str] = Field(default=None, max_length=200)
    feature_names: Optional[List[str]] = Field(
        default=None,
        description="Optional ordered feature list; omit to let the worker use the default registry.",
    )
    model_params: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Optional model hyper-parameters; keys are validated per model_kind.",
    )
    label_col: Optional[Literal["label_fwd_20d"]] = Field(
        default=None,
        description="Optional label column; protocol currently locks label_fwd_20d.",
    )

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


def build_create_job_doc(
    request: CreateModelTrainingJobRequest,
    user_id: str,
    *,
    job_id: Optional[str] = None,
    now: Optional[datetime] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Return a pending ``model_training_jobs`` document."""
    doc: Dict[str, Any] = {
        "job_id": job_id or str(uuid.uuid4()),
        "user_id": str(user_id or ""),
        "name": request.name,
        "status": "pending",
        "created_at": now or datetime.utcnow(),
        # Omit unset optional fields: worker code reads ``params.get(k, default)``
        # and an explicit ``label_col: None`` would become the literal "None".
        "params": request.model_dump(exclude_none=True),
    }
    if extra:
        doc.update(extra)
    return doc
