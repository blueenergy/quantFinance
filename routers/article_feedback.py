"""Public reader feedback for published articles (collect-only, never public).

Public articles live as static pages under ``/articles/``. Readers without an
account can submit a question or comment for one article. Submissions are
stored in ``finance.article_feedback`` and surface only as in-app
notifications for admins; nothing is rendered back on the public site.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from typing import Any, Deque, Dict, Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator

from auth import get_current_admin_user
from db import get_db_collections
from utils.stock_utils import serialize_doc

logger = logging.getLogger(__name__)

router = APIRouter(tags=["文章留言"])
admin_router = APIRouter(tags=["文章留言（管理）"])

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9/_-]{0,119}$")
_STATUSES = {"new", "read", "archived"}

# Per-IP in-process limiter: 5 submissions per 10 minutes. nginx also applies
# limit_req in front; this is the fallback when quant-api is reached directly.
RATE_LIMIT = 5
RATE_WINDOW_SECONDS = 600
_hits: Dict[str, Deque[float]] = defaultdict(deque)
_hits_lock = threading.Lock()


def _client_ip(request: Request) -> str:
    real_ip = (request.headers.get("x-real-ip") or "").strip()
    if real_ip:
        return real_ip
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if forwarded:
        return forwarded
    return request.client.host if request.client else "unknown"


def _allow(ip: str) -> bool:
    now = time.monotonic()
    cutoff = now - RATE_WINDOW_SECONDS
    with _hits_lock:
        bucket = _hits[ip]
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= RATE_LIMIT:
            return False
        bucket.append(now)
        return True


def _reset_rate_limit() -> None:
    with _hits_lock:
        _hits.clear()


def _ip_hash(ip: str) -> str:
    return hashlib.sha256(ip.encode("utf-8")).hexdigest()[:16]


class ArticleFeedbackPayload(BaseModel):
    slug: str = Field(..., min_length=1, max_length=120)
    content: str = Field(..., min_length=1, max_length=2000)
    name: Optional[str] = Field(None, max_length=50)
    contact: Optional[str] = Field(None, max_length=100)
    page_url: Optional[str] = Field(None, max_length=300)
    # Honeypot: real readers never fill this hidden field.
    website: Optional[str] = Field(None, max_length=200)

    @field_validator("slug")
    @classmethod
    def _check_slug(cls, value: str) -> str:
        value = value.strip()
        if not _SLUG_RE.fullmatch(value):
            raise ValueError("invalid article slug")
        return value

    @field_validator("content")
    @classmethod
    def _check_content(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("content must not be blank")
        return value

    @field_validator("name", "contact", "page_url", "website", mode="before")
    @classmethod
    def _blank_to_none(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = value.strip()
            return value or None
        return value


def _notify_admins(collections: Dict[str, Any], doc: Dict[str, Any], feedback_id: str) -> None:
    """Create an in-app notification for every active admin."""
    try:
        admins = list(collections["users"].find({"is_admin": True, "is_active": True}))
        if not admins:
            logger.warning("article feedback: no active admin to notify")
            return
        notifications = collections["notifications"]
        lines = [f"文章：{doc['slug']}", f"内容：{doc['content'][:1000]}"]
        if doc.get("name"):
            lines.append(f"称呼：{doc['name']}")
        if doc.get("contact"):
            lines.append(f"联系方式：{doc['contact']}")
        now = datetime.now(timezone.utc)
        for admin in admins:
            notification = {
                "user_id": str(admin.get("_id")),
                "type": "article_feedback",
                "title": "新的文章留言",
                "message": "\n".join(lines),
                "data": {
                    "feedback_id": feedback_id,
                    "slug": doc["slug"],
                    "name": doc.get("name"),
                    "contact": doc.get("contact"),
                },
                "is_read": False,
                "created_at": now,
                "read_at": None,
            }
            inserted = notifications.insert_one(notification)
            try:
                from services.web_push import dispatch_push_for_notification

                dispatch_push_for_notification(
                    collections, notification, getattr(inserted, "inserted_id", None)
                )
            except Exception:  # noqa: BLE001 - push is best-effort
                logger.exception("article feedback: Web Push dispatch failed")
    except Exception:  # noqa: BLE001 - notification must never fail the submission
        logger.exception("article feedback: failed to notify admins")


@router.post("/articles/feedback", summary="提交文章留言（公开，不公开展示）")
def submit_article_feedback(payload: ArticleFeedbackPayload, request: Request):
    if payload.website:
        # Honeypot filled: pretend success, store nothing.
        return {"success": True, "message": "留言已收到，感谢反馈"}

    ip = _client_ip(request)
    if not _allow(ip):
        raise HTTPException(status_code=429, detail="提交太频繁，请稍后再试")

    now = datetime.now(timezone.utc)
    doc = {
        "slug": payload.slug,
        "content": payload.content,
        "name": payload.name,
        "contact": payload.contact,
        "page_url": payload.page_url,
        "ip_hash": _ip_hash(ip),
        "user_agent": (request.headers.get("user-agent") or "")[:200] or None,
        "status": "new",
        "public": False,
        "source": "article",
        "created_at": now,
        "updated_at": now,
    }
    try:
        collections = get_db_collections()
        result = collections["article_feedback"].insert_one(doc)
        feedback_id = str(getattr(result, "inserted_id", "") or "")
    except Exception as exc:  # noqa: BLE001
        logger.exception("article feedback: failed to store submission")
        raise HTTPException(status_code=500, detail="留言提交失败，请稍后再试") from exc

    _notify_admins(collections, doc, feedback_id)
    return {"success": True, "message": "留言已收到，感谢反馈"}


@admin_router.get("/admin/article-feedback", summary="查看文章留言（管理）")
def list_article_feedback(
    status: Optional[str] = Query(None, description="new / read / archived"),
    limit: int = Query(100, ge=1, le=500),
    current_user: dict = Depends(get_current_admin_user),
):
    if status is not None and status not in _STATUSES:
        raise HTTPException(status_code=422, detail="invalid status")
    try:
        collections = get_db_collections()
        query = {"status": status} if status else {}
        docs = list(collections["article_feedback"].find(query))
    except Exception as exc:  # noqa: BLE001
        logger.exception("article feedback: failed to list submissions")
        raise HTTPException(status_code=500, detail="读取留言失败") from exc

    docs.sort(key=lambda item: item.get("created_at") or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    items = []
    for item in docs[:limit]:
        serialized = serialize_doc(item)
        serialized["id"] = serialized.pop("_id", None)
        items.append(serialized)
    return {"success": True, "data": {"items": items, "total": len(items)}}


class FeedbackStatusPayload(BaseModel):
    status: str = Field(..., pattern="^(new|read|archived)$")


@admin_router.patch("/admin/article-feedback/{feedback_id}", summary="更新留言状态（管理）")
def update_article_feedback_status(
    feedback_id: str,
    payload: FeedbackStatusPayload,
    current_user: dict = Depends(get_current_admin_user),
):
    try:
        collections = get_db_collections()
        result = collections["article_feedback"].update_one(
            {"_id": ObjectId(feedback_id)},
            {"$set": {"status": payload.status, "updated_at": datetime.now(timezone.utc)}},
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("article feedback: failed to update status")
        raise HTTPException(status_code=404, detail="留言不存在") from exc
    if getattr(result, "matched_count", 1) == 0:
        raise HTTPException(status_code=404, detail="留言不存在")
    return {"success": True, "data": {"id": feedback_id, "status": payload.status}}
