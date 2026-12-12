"""Server-side prepared specs for DSH research actions.

The DSH research MCP splits a write into two calls:

1. ``prepare_*`` validates the request, shows the normalized spec to the user,
   and stores it under a short-lived ``prepare_id``. No job is created.
2. ``submit_*`` accepts only ``prepare_id`` + explicit confirmation, consumes
   the stored spec, and creates the job.

Keeping the spec server-side prevents the model from showing one grid to the
user and submitting a different one. The id is single-use and user-scoped.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from fastapi import HTTPException
from pymongo import ASCENDING, ReturnDocument

from db import get_trading_db_collections

PREPARE_TTL_SECONDS = int(os.getenv("RESEARCH_PREPARE_TTL_SECONDS", "600"))
_INDEXES_READY = False


def canonical_spec(spec: Dict[str, Any]) -> str:
    """Stable JSON for hashing, independent of dict insertion order."""
    return json.dumps(
        spec,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def compute_spec_hash(spec: Dict[str, Any]) -> str:
    return hashlib.sha256(canonical_spec(spec).encode("utf-8")).hexdigest()


def _collection():
    collections = get_trading_db_collections()
    collection = collections.get("research_preparations")
    if collection is None:
        raise HTTPException(
            status_code=503,
            detail="research_preparations collection unavailable",
        )
    return collection


def ensure_indexes(collection) -> None:
    """Create the unique/TTL indexes once per process.

    The TTL index only garbage-collects; every read also checks ``expires_at``
    so an expired preparation can never be consumed between sweeps.
    """
    global _INDEXES_READY
    if _INDEXES_READY:
        return
    collection.create_index(
        [("prepare_id", ASCENDING)], unique=True, name="uniq_prepare_id"
    )
    collection.create_index(
        [("expires_at", ASCENDING)], expireAfterSeconds=0, name="ttl_expires_at"
    )
    _INDEXES_READY = True


def create_preparation(
    *,
    user_id: str,
    kind: str,
    spec: Dict[str, Any],
    ttl_seconds: Optional[int] = None,
) -> Dict[str, Any]:
    collection = _collection()
    ensure_indexes(collection)
    now = datetime.utcnow()
    expire_seconds = max(30, int(ttl_seconds or PREPARE_TTL_SECONDS))
    doc = {
        "prepare_id": uuid.uuid4().hex,
        "user_id": str(user_id),
        "kind": kind,
        "spec": spec,
        "spec_hash": compute_spec_hash(spec),
        "created_at": now,
        "expires_at": now + timedelta(seconds=expire_seconds),
        "used_at": None,
    }
    collection.insert_one(doc)
    return doc


def _active_query(prepare_id: str, user_id: str, kind: str) -> Dict[str, Any]:
    return {
        "prepare_id": prepare_id,
        "user_id": str(user_id),
        "kind": kind,
        "used_at": None,
        "expires_at": {"$gt": datetime.utcnow()},
    }


def get_preparation(*, prepare_id: str, user_id: str, kind: str) -> Dict[str, Any]:
    """Read an active preparation without consuming it.

    The caller validates the stored spec first; ``consume_preparation`` then
    performs the atomic single-use transition.
    """
    doc = _collection().find_one(_active_query(prepare_id, user_id, kind))
    if not doc:
        raise HTTPException(
            status_code=409,
            detail="prepare 已过期、已使用或不属于当前用户，请重新 prepare",
        )
    return doc


def consume_preparation(*, prepare_id: str, user_id: str, kind: str) -> Dict[str, Any]:
    """Atomically mark a preparation used and return it.

    ``find_one_and_update`` is the gate: two concurrent submits race here and
    exactly one wins. Expiry is checked in the same filter.
    """
    now = datetime.utcnow()
    doc = _collection().find_one_and_update(
        _active_query(prepare_id, user_id, kind),
        {"$set": {"used_at": now, "used_by": str(user_id)}},
        return_document=ReturnDocument.AFTER,
    )
    if not doc:
        raise HTTPException(
            status_code=409,
            detail="prepare 已过期、已使用或不属于当前用户，请重新 prepare",
        )
    return doc
