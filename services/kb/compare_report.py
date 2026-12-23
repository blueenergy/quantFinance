"""Cross-source comparison orchestration: facts → deterministic diff → report.

The diff is always computed first by :mod:`services.kb.fact_diff`.  The LLM is
optional and only explains the diff JSON; its output is checked against the
diff's numbers, and any failure still returns the deterministic diff.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence

from stock_data_access.research_facts import (
    RESEARCH_FACTS_COLLECTION,
    normalize_period,
    normalize_ts_code,
)

from . import llm as kb_llm
from .config import KbSettings
from .errors import KbError, LlmError, LlmNotConfigured
from .fact_diff import diff_facts
from .refusal import unsupported_numeric_claims

_log = logging.getLogger(__name__)

COMPARE_REPORTS_COLLECTION = "kb_compare_reports"
_COMPARE_SYSTEM_PROMPT = (
    "你是投研对比分析助手。给定的是已经由确定性引擎计算完成的 diff JSON。"
    "你只能解释差异、口径/期间原因、预测完成度和风险。"
    "严禁重新计算、修正或引入 diff JSON 中不存在的新数字；"
    "回答中出现的所有数字必须原样来自 diff JSON。用中文分点回答，简洁准确。"
)


_LLM_FACT_KEYS = (
    "doc_id",
    "page",
    "period",
    "period_basis",
    "value_raw",
    "value_num",
    "value_cny",
    "value_pct",
    "value_text",
    "unit_raw",
    "unit",
    "currency",
)


def _compact_fact_for_llm(fact: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        key: fact[key]
        for key in _LLM_FACT_KEYS
        if fact.get(key) is not None
    }


def _compact_diff_for_llm(diff: Mapping[str, Any]) -> Dict[str, Any]:
    """Trim diff JSON to the fields needed for explanation.

    Keeps every deterministic summary/diff number but drops fact_id,
    knowledge_id, titles and confidence metadata to keep the prompt small
    enough for the compare timeout.
    """
    items = []
    for item in diff.get("items") or []:
        row: Dict[str, Any] = {}
        for key in (
            "status",
            "key",
            "missing_side",
            "left_value",
            "right_value",
            "abs_diff",
            "pct_diff",
            "range_check",
            "basis_differs",
        ):
            if item.get(key) is not None:
                row[key] = item[key]
        row["left"] = [
            _compact_fact_for_llm(f) for f in (item.get("left") or [])
        ]
        row["right"] = [
            _compact_fact_for_llm(f) for f in (item.get("right") or [])
        ]
        items.append(row)
    return {
        "version": diff.get("version"),
        "summary": diff.get("summary") or {},
        "items": items,
    }


def _clean(doc: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    if doc is None:
        return None
    row = dict(doc)
    row.pop("_id", None)
    return row


def load_side_facts(
    collection,
    *,
    doc_ids: Sequence[str],
    ts_code: Optional[str] = None,
    period: Optional[str] = None,
    metrics: Optional[Sequence[str]] = None,
    limit: int = 500,
) -> List[Dict[str, Any]]:
    doc_ids = [str(d) for d in doc_ids if str(d or "").strip()]
    if not doc_ids:
        return []
    query: Dict[str, Any] = {"doc_id": {"$in": doc_ids}}
    if ts_code:
        query["ts_code"] = normalize_ts_code(ts_code)
    if period:
        query["period"] = normalize_period(period)
    if metrics:
        query["metric"] = {"$in": [str(m) for m in metrics if str(m or "").strip()]}
    rows = []
    for doc in collection.find(query).limit(max(1, int(limit))):
        rows.append(_clean(doc) or {})
    rows.sort(
        key=lambda f: (
            str(f.get("ts_code") or ""),
            str(f.get("period") or ""),
            str(f.get("metric") or ""),
            str(f.get("doc_id") or ""),
            int(f.get("page") or 0),
            str(f.get("fact_id") or ""),
        )
    )
    return rows


async def explain_diff(
    diff: Mapping[str, Any],
    *,
    settings: KbSettings,
    transport=None,
) -> Dict[str, Any]:
    """Generate a grounded explanation; never raises for LLM failures."""
    if not settings.llm_base_url:
        return {
            "explanation": None,
            "explanation_error": "llm_not_configured",
            "fabricated_numbers": [],
            "model": None,
            "fallback_used": False,
        }
    compact = _compact_diff_for_llm(diff)
    evidence = json.dumps(compact, ensure_ascii=False, sort_keys=True)
    diff_for_prompt = evidence[:60000]
    messages = [
        {"role": "system", "content": _COMPARE_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": "diff JSON：\n" + diff_for_prompt + "\n\n请解释该对比结果。",
        },
    ]
    model = None
    fallback = False
    fabricated: List[str] = []
    for attempt in range(2):
        try:
            result = await kb_llm.chat(
                messages,
                settings=settings,
                transport=transport,
                timeout=max(settings.llm_timeout, 25.0),
            )
        except (LlmNotConfigured, LlmError) as exc:
            _log.warning("compare explanation unavailable: %s", exc)
            return {
                "explanation": None,
                "explanation_error": "llm_unavailable",
                "fabricated_numbers": [],
                "model": model,
                "fallback_used": fallback,
            }
        model = result.model
        fallback = result.fallback_used or fallback
        fabricated = unsupported_numeric_claims(result.text, evidence)
        if not fabricated:
            return {
                "explanation": result.text,
                "explanation_error": "",
                "fabricated_numbers": [],
                "model": model,
                "fallback_used": fallback,
            }
        if attempt == 0:
            messages.append({"role": "assistant", "content": result.text})
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "你引用了 diff 中不存在的数字："
                        + ", ".join(fabricated[:10])
                        + "。请只使用 diff JSON 中原样出现的数字重新解释，不要计算。"
                    ),
                }
            )
    return {
        "explanation": None,
        "explanation_error": "unsupported_numbers",
        "fabricated_numbers": fabricated,
        "model": model,
        "fallback_used": fallback,
    }


def new_report_id() -> str:
    return "cmp_" + uuid.uuid4().hex[:16]


async def build_compare_report(
    *,
    left_doc_ids: Sequence[str],
    right_doc_ids: Sequence[str],
    facts_collection,
    reports_collection,
    user: Mapping[str, Any],
    settings: KbSettings,
    ts_code: Optional[str] = None,
    period: Optional[str] = None,
    metrics: Optional[Sequence[str]] = None,
    explain: bool = True,
    absolute_tolerance: str = "0",
    relative_tolerance: str = "0",
    llm_transport=None,
) -> Dict[str, Any]:
    started = time.monotonic()
    left_facts = load_side_facts(
        facts_collection,
        doc_ids=left_doc_ids,
        ts_code=ts_code,
        period=period,
        metrics=metrics,
    )
    right_facts = load_side_facts(
        facts_collection,
        doc_ids=right_doc_ids,
        ts_code=ts_code,
        period=period,
        metrics=metrics,
    )
    diff = diff_facts(
        left_facts,
        right_facts,
        absolute_tolerance=absolute_tolerance,
        relative_tolerance=relative_tolerance,
    )
    if explain:
        explanation = await explain_diff(diff, settings=settings, transport=llm_transport)
    else:
        explanation = {
            "explanation": None,
            "explanation_error": "disabled",
            "fabricated_numbers": [],
            "model": None,
            "fallback_used": False,
        }
    report_id = new_report_id()
    request_id = uuid.uuid4().hex
    created_at = datetime.now(timezone.utc)
    latency_ms = int((time.monotonic() - started) * 1000)
    report = {
        "report_id": report_id,
        "request_id": request_id,
        "created_by": str(user.get("id") or user.get("username") or ""),
        "created_at": created_at,
        "request": {
            "left_doc_ids": list(left_doc_ids),
            "right_doc_ids": list(right_doc_ids),
            "ts_code": normalize_ts_code(ts_code) if ts_code else None,
            "period": normalize_period(period) if period else None,
            "metrics": list(metrics) if metrics else None,
            "absolute_tolerance": str(absolute_tolerance),
            "relative_tolerance": str(relative_tolerance),
            "explain": bool(explain),
        },
        "diff": diff,
        "explanation": explanation.get("explanation"),
        "explanation_error": explanation.get("explanation_error") or "",
        "fabricated_numbers": explanation.get("fabricated_numbers") or [],
        "model": explanation.get("model"),
        "fallback_used": bool(explanation.get("fallback_used")),
        "latency_ms": latency_ms,
    }
    reports_collection.insert_one(dict(report))
    return report


def get_report(reports_collection, report_id: str) -> Optional[Dict[str, Any]]:
    return _clean(reports_collection.find_one({"report_id": report_id}))


def list_facts(
    facts_collection,
    *,
    ts_code: Optional[str] = None,
    period: Optional[str] = None,
    metric: Optional[str] = None,
    doc_id: Optional[str] = None,
    review_status: Optional[str] = None,
    limit: int = 200,
) -> List[Dict[str, Any]]:
    query: Dict[str, Any] = {}
    if ts_code:
        query["ts_code"] = normalize_ts_code(ts_code)
    if period:
        query["period"] = normalize_period(period)
    if metric:
        query["metric"] = metric
    if doc_id:
        query["doc_id"] = doc_id
    if review_status:
        query["review_status"] = review_status
    rows = []
    cursor = facts_collection.find(query).limit(max(1, min(int(limit), 1000)))
    for doc in cursor:
        rows.append(_clean(doc) or {})
    rows.sort(
        key=lambda f: (
            str(f.get("ts_code") or ""),
            str(f.get("period") or ""),
            str(f.get("metric") or ""),
            str(f.get("doc_id") or ""),
            int(f.get("page") or 0),
        )
    )
    return rows
