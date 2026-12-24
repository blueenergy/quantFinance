"""概念跟涨预测（T+1）只读 API。"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from auth import get_current_active_user
from db import get_data_db
from services.concept_follow import (
    PREDICTION_COLLECTION,
    RULE_VERSION,
    VALIDATION_COLLECTION,
    compact_date,
    get_reliability_summary,
)

router = APIRouter()


def _json_safe(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items() if k != "_id"}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def _parse_date(raw: Optional[str]) -> str:
    if not raw:
        return ""
    td = compact_date(raw)
    if len(td) != 8:
        raise HTTPException(status_code=400, detail="date 须为 YYYYMMDD 或 YYYY-MM-DD")
    return td


def _latest_open_day(data: Dict[str, Any]) -> str:
    cal = data.get("trade_calendar")
    if cal is not None:
        try:
            doc = cal.find_one(
                {"exchange": "SSE", "is_open": {"$in": [1, "1", "true", "True", True]}},
                projection={"trade_date": 1},
                sort=[("trade_date", -1)],
            )
            td = str((doc or {}).get("trade_date") or "")
            if td:
                return td
        except Exception:
            pass
    return datetime.now().strftime("%Y%m%d")


def _available_dates(coll: Any, limit: int = 60) -> List[str]:
    try:
        values = coll.distinct("pred_date", {"rule_version": RULE_VERSION})
        return sorted([str(x) for x in values if x], reverse=True)[:limit]
    except Exception:
        try:
            docs = coll.find({"rule_version": RULE_VERSION}, {"_id": 0, "pred_date": 1})
            return sorted(
                {str(d.get("pred_date")) for d in docs if d.get("pred_date")}, reverse=True
            )[:limit]
        except Exception:
            return []


@router.get("/panel", summary="概念跟涨预测与验证面板")
def get_concept_follow_panel(
    date: Optional[str] = Query(None, description="预测日 YYYYMMDD/YYYY-MM-DD；不传取最近一份预测"),
    limit: int = Query(100, ge=1, le=300, description="返回候选排名前 N"),
    current_user: dict = Depends(get_current_active_user),
):
    _ = current_user
    data = get_data_db()
    pred_coll = data.get(PREDICTION_COLLECTION)
    val_coll = data.get(VALIDATION_COLLECTION)
    if pred_coll is None:
        raise HTTPException(status_code=500, detail="concept_follow_predictions 集合不可用")

    requested = _parse_date(date)
    available = _available_dates(pred_coll)
    pred_date = requested
    fallback_reason = ""
    if not pred_date:
        if available:
            pred_date = available[0]
        else:
            pred_date = _latest_open_day(data)

    pred = None
    if pred_date:
        try:
            pred = pred_coll.find_one(
                {"pred_date": pred_date, "rule_version": RULE_VERSION},
                sort=[("generated_at", -1)],
            )
        except Exception:
            pred = None
    if pred is None and requested and available:
        fallback_reason = f"{requested} 暂无预测，显示最近一份（{available[0]}）"
        pred_date = available[0]
        pred = pred_coll.find_one(
            {"pred_date": pred_date, "rule_version": RULE_VERSION},
            sort=[("generated_at", -1)],
        )

    validation = None
    if pred is not None and val_coll is not None:
        try:
            vdoc = val_coll.find_one(
                {"pred_date": pred_date, "rule_version": RULE_VERSION},
                sort=[("evaluated_at", -1)],
            )
        except Exception:
            vdoc = None
        if vdoc:
            outcomes = vdoc.get("outcomes") or []
            validation = {
                "status": vdoc.get("status"),
                "target_date": vdoc.get("target_date"),
                "evaluated_at": vdoc.get("evaluated_at"),
                "price_source": vdoc.get("price_source"),
                "price_count": vdoc.get("price_count"),
                "market_avg_pct": vdoc.get("market_avg_pct"),
                "aggregate": vdoc.get("aggregate") or {},
                "outcome_count": len(outcomes),
            }
            by_symbol = {
                str(o.get("symbol") or ""): o for o in outcomes if isinstance(o, dict)
            }
        else:
            by_symbol = {}
    else:
        by_symbol = {}

    prediction_payload = None
    if pred is not None:
        all_candidates = pred.get("candidates") or []
        shown: List[Dict[str, Any]] = []
        for cand in all_candidates[:limit]:
            row = dict(cand)
            out = by_symbol.get(str(row.get("symbol") or ""))
            if out:
                row["validation"] = {
                    "t1_date": out.get("t1_date"),
                    "t1_open": out.get("t1_open"),
                    "t1_close": out.get("t1_close"),
                    "t1_open_to_close_pct": out.get("t1_open_to_close_pct"),
                    "concept_avg_pct": out.get("concept_avg_pct"),
                    "concept_excess_pct": out.get("concept_excess_pct"),
                    "market_avg_pct": out.get("market_avg_pct"),
                    "market_excess_pct": out.get("market_excess_pct"),
                    "hit": out.get("hit"),
                    "beat_concept": out.get("beat_concept"),
                }
            else:
                row["validation"] = None
            shown.append(row)
        prediction_payload = {
            "pred_date": pred.get("pred_date"),
            "rule_version": pred.get("rule_version"),
            "horizon": pred.get("horizon"),
            "source_mode": pred.get("source_mode"),
            "generated_at": pred.get("generated_at"),
            "tree_data_updated_at": pred.get("tree_data_updated_at"),
            "tree_snapshot_minute": pred.get("tree_snapshot_minute"),
            "quotes_available": pred.get("quotes_available"),
            "catalog_date": pred.get("catalog_date"),
            "membership_dates": pred.get("membership_dates") or [],
            "membership_failed_codes": pred.get("membership_failed_codes") or [],
            "concepts": pred.get("concepts") or [],
            "candidate_count": pred.get("candidate_count", len(all_candidates)),
            "returned_count": len(shown),
            "excluded": pred.get("excluded") or {},
            "score_rules": pred.get("score_rules") or {},
            "notes": pred.get("notes") or [],
            "candidates": shown,
        }

    payload: Dict[str, Any] = {
        "success": True,
        "requested_date": requested,
        "trade_date": pred_date,
        "prediction": prediction_payload,
        "validation": validation,
        "reliability": get_reliability_summary(data),
        "available_dates": available,
        "fallback_reason": fallback_reason,
    }
    if pred is None:
        payload["message"] = (
            "暂无概念跟涨预测（预测任务在交易日 15:20 生成；"
            "需要当日概念盘中热度树与 Tushare 概念全量成员）"
        )
    return _json_safe(payload)


@router.get("/reliability", summary="概念跟涨规则历史验证汇总")
def get_concept_follow_reliability(
    days: int = Query(120, ge=1, le=365),
    current_user: dict = Depends(get_current_active_user),
):
    _ = current_user
    data = get_data_db()
    summary = get_reliability_summary(data, max_days=days)
    return _json_safe({"success": True, "reliability": summary})
