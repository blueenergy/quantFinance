"""Knowledge-base API (quant-api adapter over the WeKnora document engine).

Public surface (P1):
  POST /api/kb/qa                    JWT  检索 + 回答 + 页级引用 + 拒答
  POST /api/kb/search                JWT  仅检索（不调用 LLM）
  GET  /api/kb/documents             JWT  元数据列表
  GET  /api/kb/documents/{doc_id}    JWT  元数据详情 + 状态
  POST /api/kb/documents             admin 上传原件并入队（worker 异步解析/入库）
  POST /api/kb/documents/{id}/reparse admin 重新解析

The adapter never proxies WeKnora's high-level search/chat endpoints; document
filters are resolved to knowledge_ids server-side from ``kb_documents``.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Union

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel, ConfigDict, Field

from auth import get_current_active_user, get_current_admin_user
from services.kb import audit as kb_audit
from services.kb import compare_report as kb_compare
from services.kb import ingest as kb_ingest
from services.kb import metadata as kb_metadata
from services.kb import qa as kb_qa
from services.kb import retrieval as kb_retrieval
from services.kb.config import KbSettings, get_settings
from services.kb.errors import (
    KbError,
    LlmError,
    LlmNotConfigured,
    WeKnoraCircuitOpen,
    WeKnoraError,
)
from services.kb.weknora_client import WeKnoraClient
from stock_data_access.kb import validate_filters

_log = logging.getLogger(__name__)

router = APIRouter(prefix="/kb", tags=["投研知识库"])

_MAX_QUERY_CHARS = 2000
_DEFAULT_MAX_UPLOAD_MB = 100


class KbFilters(BaseModel):
    """Controlled metadata filters. ``knowledge_ids`` is intentionally absent."""

    model_config = ConfigDict(extra="forbid")

    ticker: Optional[str] = Field(None, description="股票代码，如 600519 或 600519.SH")
    doc_type: Optional[str] = Field(None, description="文档类型，如 annual_report")
    report_period: Optional[str] = Field(None, description="报告期，如 2025-12-31")
    published_at_lte: Optional[str] = Field(None, description="披露日期上限（as-of），YYYY-MM-DD")
    industry_name: Optional[str] = Field(None, description="行业名称（含别名匹配）")
    source: Optional[str] = Field(None, description="数据来源，如 cninfo")
    doc_id: Optional[Union[str, List[str]]] = Field(None, description="限定文档 ID（会校验白名单）")

    def cleaned(self) -> Dict[str, Any]:
        return validate_filters(self.model_dump(exclude_none=True))


class KbSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(..., min_length=1, max_length=_MAX_QUERY_CHARS)
    filters: KbFilters = Field(default_factory=KbFilters)
    top_k: Optional[int] = Field(None, ge=1, le=30)
    rerank: Optional[bool] = None


class KbQaRequest(KbSearchRequest):
    pass


class KbCompareRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    left_doc_ids: List[str] = Field(..., min_length=1, max_length=20)
    right_doc_ids: List[str] = Field(..., min_length=1, max_length=20)
    ts_code: Optional[str] = Field(None, max_length=20)
    period: Optional[str] = Field(None, max_length=20)
    metrics: Optional[List[str]] = Field(None, max_length=50)
    explain: bool = True
    absolute_tolerance: str = Field("0", max_length=40)
    relative_tolerance: str = Field("0", max_length=40)


def make_client(settings: KbSettings) -> WeKnoraClient:
    """Factory indirection so unit tests can inject a fake client."""
    return WeKnoraClient(settings)


def _documents_collection():
    from db import db as finance_db

    return finance_db["kb_documents"]


def _jobs_collection():
    from db import db as finance_db

    return finance_db["kb_ingest_jobs"]


def _audit_collection():
    from db import db as finance_db

    return finance_db["kb_audit"]


def _facts_collection():
    from db import data_db

    return data_db["research_facts"]


def _reports_collection():
    from db import db as finance_db

    return finance_db["kb_compare_reports"]


def _user_id(user: Dict[str, Any]) -> str:
    return str(user.get("id") or user.get("username") or "")


def _raise_kb_http(exc: Exception) -> None:
    if isinstance(exc, WeKnoraCircuitOpen):
        raise HTTPException(
            status_code=503,
            detail={"error": "kb_unavailable", "message": "知识库暂时不可用，请稍后重试"},
        ) from exc
    if isinstance(exc, LlmNotConfigured):
        raise HTTPException(
            status_code=503,
            detail={"error": "kb_llm_not_configured", "message": "知识库问答模型未配置"},
        ) from exc
    if isinstance(exc, LlmError):
        raise HTTPException(
            status_code=504,
            detail={"error": "kb_llm_timeout", "message": "知识库问答模型超时，请稍后重试"},
        ) from exc
    if isinstance(exc, WeKnoraError):
        raise HTTPException(
            status_code=502,
            detail={"error": "kb_backend_error", "message": "知识库后端错误"},
        ) from exc
    if isinstance(exc, KbError):
        raise HTTPException(
            status_code=502,
            detail={"error": "kb_error", "message": str(exc)},
        ) from exc


def _write_audit(
    *,
    user: Dict[str, Any],
    endpoint: str,
    query: str,
    filters: Dict[str, Any],
    result: Dict[str, Any],
    request_id: str,
) -> None:
    retrieval = result.get("retrieval") or {}
    kb_audit.write_audit(
        {
            "request_id": request_id,
            "user_id": _user_id(user),
            "endpoint": endpoint,
            "query": query,
            "filters": filters,
            "allowed_doc_count": retrieval.get("allowed_doc_count"),
            "retrieved_doc_ids": retrieval.get("doc_ids") or [],
            "hit_count": retrieval.get("hit_count"),
            "citations": result.get("citations") or [],
            "invalid_refs": result.get("invalid_refs") or [],
            "refused": bool(result.get("refused")),
            "refusal_reason": result.get("refusal_reason") or "",
            "fabricated_numbers": result.get("fabricated_numbers") or [],
            "filter_mode": retrieval.get("filter_mode"),
            "degraded": bool(retrieval.get("degraded")),
            "latency_ms": result.get("latency_ms"),
            "retrieval_latency_ms": retrieval.get("latency_ms"),
            "model": result.get("model"),
            "fallback_used": bool(result.get("fallback_used")),
        },
        collection=_audit_collection(),
    )


@router.post("/search")
async def kb_search(
    body: KbSearchRequest,
    current_user: dict = Depends(get_current_active_user),
):
    settings = get_settings()
    filters = body.filters.cleaned()
    request_id = kb_audit.new_request_id()
    client = make_client(settings)
    try:
        async with client:
            result = await kb_retrieval.search(
                body.query,
                filters,
                client=client,
                settings=settings,
                collection=_documents_collection(),
                top_k=body.top_k,
                rerank=body.rerank,
            )
    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, (KbError, WeKnoraError)):
            _raise_kb_http(exc)
        raise

    payload = {
        "success": True,
        "request_id": request_id,
        "query": body.query,
        "filters": filters,
        "hits": [
            {
                "chunk_id": h.get("chunk_id"),
                "doc_id": h.get("doc_id"),
                "title": h.get("title"),
                "pages": h.get("pages") or [],
                "page_source": h.get("page_source"),
                "citable_page": bool(h.get("citable_page")),
                "chunk_type": h.get("chunk_type"),
                "score": h.get("score"),
                "content": h.get("content"),
            }
            for h in result.hits
        ],
        "retrieval": {
            "filter_mode": result.filter_mode,
            "batches": result.batches,
            "dropped_hits": result.dropped_hits,
            "degraded": result.degraded,
            "warnings": result.warnings,
            "latency_ms": result.latency_ms,
            "allowed_doc_count": len(result.whitelist.doc_ids) if result.whitelist else 0,
            "doc_ids": sorted(
                {h.get("doc_id") for h in result.hits if h.get("doc_id")}
            ),
        },
    }
    _write_audit(
        user=current_user,
        endpoint="search",
        query=body.query,
        filters=filters,
        result=payload,
        request_id=request_id,
    )
    return payload


@router.post("/qa")
async def kb_qa_endpoint(
    body: KbQaRequest,
    current_user: dict = Depends(get_current_active_user),
):
    settings = get_settings()
    filters = body.filters.cleaned()
    request_id = kb_audit.new_request_id()
    client = make_client(settings)
    try:
        async with client:
            result = await kb_qa.answer_question(
                body.query,
                filters,
                settings=settings,
                client=client,
                collection=_documents_collection(),
                top_k=body.top_k,
                rerank=body.rerank,
            )
    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, (KbError, WeKnoraError)):
            _raise_kb_http(exc)
        raise

    payload = {"success": True, "request_id": request_id, **result}
    _write_audit(
        user=current_user,
        endpoint="qa",
        query=body.query,
        filters=filters,
        result=result,
        request_id=request_id,
    )
    return payload


@router.get("/documents")
async def kb_list_documents(
    ticker: Optional[str] = Query(None),
    doc_type: Optional[str] = Query(None),
    report_period: Optional[str] = Query(None),
    published_at_lte: Optional[str] = Query(None),
    industry_name: Optional[str] = Query(None),
    source: Optional[str] = Query(None),
    doc_id: Optional[List[str]] = Query(None),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    current_user: dict = Depends(get_current_active_user),
):
    settings = get_settings()
    raw_filters = {
        "ticker": ticker,
        "doc_type": doc_type,
        "report_period": report_period,
        "published_at_lte": published_at_lte,
        "industry_name": industry_name,
        "source": source,
        "doc_id": doc_id,
    }
    filters = validate_filters(raw_filters)
    try:
        body = kb_metadata.list_public_documents(
            filters,
            collection=_documents_collection(),
            kb_id=settings.weknora_kb_id or None,
            limit=limit,
            offset=offset,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"success": True, **body}


@router.get("/documents/{doc_id}")
async def kb_get_document(
    doc_id: str,
    current_user: dict = Depends(get_current_active_user),
):
    settings = get_settings()
    doc = kb_metadata.find_document(
        doc_id, collection=_documents_collection(), kb_id=settings.weknora_kb_id or None
    )
    if not doc:
        raise HTTPException(status_code=404, detail="document not found")
    return {"success": True, "document": kb_metadata.public_document(doc)}


@router.get("/documents/{doc_id}/status")
async def kb_document_status(
    doc_id: str,
    current_user: dict = Depends(get_current_active_user),
):
    settings = get_settings()
    doc = kb_metadata.find_document(
        doc_id, collection=_documents_collection(), kb_id=settings.weknora_kb_id or None
    )
    if not doc:
        raise HTTPException(status_code=404, detail="document not found")
    return {
        "success": True,
        "doc_id": doc.get("doc_id"),
        "status": doc.get("status"),
        "parse_status": doc.get("parse_status"),
        "summary_status": doc.get("summary_status"),
        "knowledge_id_count": len(doc.get("knowledge_ids") or []),
        "preprocessing": doc.get("preprocessing"),
        "updated_at": doc.get("updated_at"),
    }


@router.post("/documents")
async def kb_upload_document(
    file: UploadFile = File(...),
    title: str = Form(...),
    doc_type: str = Form(...),
    ticker: str = Form(""),
    ts_code: str = Form(""),
    company: str = Form(""),
    report_period: str = Form(""),
    published_at: str = Form(""),
    industry: str = Form(""),
    industry_name: str = Form(""),
    source: str = Form(""),
    source_url: str = Form(""),
    license: str = Form(""),
    doc_id: str = Form(""),
    current_user: dict = Depends(get_current_admin_user),
):
    settings = get_settings()
    max_upload_mb = _max_upload_mb()
    content = await file.read()
    if len(content) > max_upload_mb * 1024 * 1024:
        raise HTTPException(status_code=413, detail=f"file exceeds {max_upload_mb}MB")
    if not content:
        raise HTTPException(status_code=400, detail="empty file")
    metadata = {
        "doc_id": doc_id.strip() or None,
        "title": title.strip(),
        "doc_type": doc_type.strip(),
        "ticker": ticker.strip(),
        "ts_code": ts_code.strip(),
        "company": company.strip(),
        "report_period": report_period.strip(),
        "published_at": published_at.strip(),
        "industry": industry.strip(),
        "industry_name": industry_name.strip(),
        "source": source.strip(),
        "source_url": source_url.strip(),
        "license": license.strip(),
    }
    result = kb_ingest.register_upload(
        filename=file.filename or "upload.bin",
        content=content,
        metadata=metadata,
        user=current_user,
        settings=settings,
        documents_collection=_documents_collection(),
        jobs_collection=_jobs_collection(),
    )
    return {"success": True, **result}


@router.post("/documents/{doc_id}/reparse")
async def kb_reparse_document(
    doc_id: str,
    current_user: dict = Depends(get_current_admin_user),
):
    settings = get_settings()
    doc = kb_metadata.find_document(
        doc_id, collection=_documents_collection(), kb_id=settings.weknora_kb_id or None
    )
    if not doc:
        raise HTTPException(status_code=404, detail="document not found")
    from datetime import datetime, timezone
    import uuid

    now = datetime.now(timezone.utc)
    job_id = uuid.uuid4().hex
    _jobs_collection().insert_one(
        {
            "job_id": job_id,
            "doc_id": doc_id,
            "kind": "reparse",
            "status": "queued",
            "attempts": 0,
            "requested_by": _user_id(current_user),
            "next_attempt_at": now,
            "created_at": now,
            "updated_at": now,
        }
    )
    _documents_collection().update_one(
        {"doc_id": doc_id},
        {"$set": {"status": "pending", "updated_at": now}},
    )
    return {"success": True, "doc_id": doc_id, "job_id": job_id, "status": "queued"}


@router.post("/compare")
async def kb_compare_endpoint(
    body: KbCompareRequest,
    current_user: dict = Depends(get_current_active_user),
):
    from decimal import Decimal, InvalidOperation

    for value in (body.absolute_tolerance, body.relative_tolerance):
        try:
            tol = Decimal(str(value))
        except InvalidOperation as exc:
            raise HTTPException(status_code=422, detail="invalid tolerance") from exc
        if not tol.is_finite() or tol < 0:
            raise HTTPException(status_code=422, detail="tolerance must be >= 0")
    settings = get_settings()
    try:
        report = await kb_compare.build_compare_report(
            left_doc_ids=body.left_doc_ids,
            right_doc_ids=body.right_doc_ids,
            facts_collection=_facts_collection(),
            reports_collection=_reports_collection(),
            user=current_user,
            settings=settings,
            ts_code=body.ts_code,
            period=body.period,
            metrics=body.metrics,
            explain=body.explain,
            absolute_tolerance=body.absolute_tolerance,
            relative_tolerance=body.relative_tolerance,
        )
    except LlmNotConfigured:
        # build_compare_report never raises for LLM configuration; kept for
        # defensive parity with other KB endpoints.
        raise HTTPException(status_code=503, detail="llm not configured")
    kb_audit.write_audit(
        {
            "request_id": report.get("request_id"),
            "user_id": _user_id(current_user),
            "endpoint": "compare",
            "query": f"compare:{body.left_doc_ids}->{body.right_doc_ids}",
            "filters": report.get("request") or {},
            "allowed_doc_count": len(body.left_doc_ids) + len(body.right_doc_ids),
            "retrieved_doc_ids": list(body.left_doc_ids) + list(body.right_doc_ids),
            "hit_count": (report.get("diff") or {}).get("summary", {}).get("items"),
            "citations": [],
            "refused": False,
            "refusal_reason": "",
            "fabricated_numbers": report.get("fabricated_numbers") or [],
            "latency_ms": report.get("latency_ms"),
            "model": report.get("model"),
            "fallback_used": bool(report.get("fallback_used")),
        },
        collection=_audit_collection(),
    )
    return {
        "success": True,
        "report_id": report["report_id"],
        "request_id": report["request_id"],
        **report,
    }


@router.get("/compare/{report_id}")
async def kb_get_compare_report(
    report_id: str,
    current_user: dict = Depends(get_current_active_user),
):
    report = kb_compare.get_report(_reports_collection(), report_id)
    if not report:
        raise HTTPException(status_code=404, detail="compare report not found")
    return {"success": True, "report": report}


@router.get("/facts")
async def kb_list_facts(
    ts_code: Optional[str] = Query(None),
    period: Optional[str] = Query(None),
    metric: Optional[str] = Query(None),
    doc_id: Optional[str] = Query(None),
    review_status: Optional[str] = Query(None),
    limit: int = Query(200, ge=1, le=1000),
    current_user: dict = Depends(get_current_active_user),
):
    rows = kb_compare.list_facts(
        _facts_collection(),
        ts_code=ts_code,
        period=period,
        metric=metric,
        doc_id=doc_id,
        review_status=review_status,
        limit=limit,
    )
    return {"success": True, "total": len(rows), "items": rows}


def _max_upload_mb() -> int:
    import os

    try:
        return max(1, int(os.getenv("KB_MAX_UPLOAD_MB", str(_DEFAULT_MAX_UPLOAD_MB))))
    except ValueError:
        return _DEFAULT_MAX_UPLOAD_MB
