"""Read-only DSH conversation analysis sessions.

Memos are written by the stock-deep-analysis skill into the tenant workspace
and imported by dsh-platform/scripts/collect-analysis-memos.py into
quant_analyzer.analysis_sessions. This router exposes them to the stock
workbench; it never writes.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query

from auth import get_current_active_user
from db import get_analyzer_db

router = APIRouter()

_LIST_PROJECTION = {
    "_id": 1,
    "symbol": 1,
    "stock_name": 1,
    "as_of": 1,
    "horizon": 1,
    "verdict": 1,
    "confidence": 1,
    "thesis_status": 1,
    "valid_until": 1,
    "next_check": 1,
    "supersedes": 1,
    "superseded_by": 1,
    "summary": 1,
    "created_at": 1,
    "imported_at": 1,
    "source": 1,
    "artifact_path": 1,
}


def _user_id(current_user: Dict[str, Any]) -> str:
    return str(current_user.get("id") or current_user.get("_id") or "")


def _symbol_filter(symbol: Optional[str]) -> Optional[Any]:
    if not symbol:
        return None
    value = symbol.strip().upper()
    if re.fullmatch(r"\d{6}", value):
        return {"$in": [value, f"{value}.SH", f"{value}.SZ", f"{value}.BJ"]}
    return value


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _serialize(doc: Dict[str, Any], include_memo: bool = False) -> Dict[str, Any]:
    out = {
        "id": str(doc["_id"]),
        "symbol": doc.get("symbol"),
        "stock_name": doc.get("stock_name"),
        "as_of": doc.get("as_of"),
        "horizon": doc.get("horizon"),
        "verdict": doc.get("verdict"),
        "confidence": doc.get("confidence"),
        "thesis_status": doc.get("thesis_status") or "active",
        "valid_until": doc.get("valid_until") or "",
        "next_check": doc.get("next_check") or "",
        "supersedes": doc.get("supersedes") or "",
        "superseded_by": doc.get("superseded_by") or "",
        "summary": doc.get("summary"),
        "source": doc.get("source"),
        "created_at": _iso(doc.get("created_at")),
        "imported_at": _iso(doc.get("imported_at")),
    }
    if include_memo:
        out["memo"] = doc.get("memo") or {}
        out["artifact_path"] = doc.get("artifact_path")
    return out


@router.get("/analysis-sessions")
def list_analysis_sessions(
    symbol: Optional[str] = Query(
        None, description="股票代码，支持 600114 或 600114.SH"
    ),
    limit: int = Query(20, ge=1, le=100),
    current_user: Dict[str, Any] = Depends(get_current_active_user),
):
    """List the current user's DSH analysis memos, newest first."""
    db = get_analyzer_db()
    query: Dict[str, Any] = {"user_id": _user_id(current_user)}
    symbol_filter = _symbol_filter(symbol)
    if symbol_filter is not None:
        query["symbol"] = symbol_filter
    docs = list(
        db["analysis_sessions"]
        .find(query, _LIST_PROJECTION)
        .sort("created_at", -1)
        .limit(limit)
    )
    seen_symbols: set[str] = set()
    items = []
    for doc in docs:
        item = _serialize(doc)
        symbol = item.get("symbol") or ""
        if symbol not in seen_symbols:
            item["is_head"] = not item.get("superseded_by")
            seen_symbols.add(symbol)
        else:
            item["is_head"] = False
        items.append(item)
    return {"success": True, "items": items}


@router.get("/analysis-sessions/{session_id}")
def get_analysis_session(
    session_id: str,
    current_user: Dict[str, Any] = Depends(get_current_active_user),
):
    """Return one memo; only the owner or an admin may read it."""
    try:
        oid = ObjectId(session_id)
    except Exception as exc:  # noqa: BLE001 - BSON rejects malformed ids
        raise HTTPException(status_code=400, detail="session_id 格式无效") from exc

    db = get_analyzer_db()
    doc = db["analysis_sessions"].find_one({"_id": oid})
    if not doc:
        raise HTTPException(status_code=404, detail="对话分析不存在")
    if str(doc.get("user_id")) != _user_id(current_user) and not current_user.get("is_admin"):
        raise HTTPException(status_code=403, detail="无权查看该对话分析")
    return {"success": True, "session": _serialize(doc, include_memo=True)}
