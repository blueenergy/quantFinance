"""KB audit log (best-effort write; never blocks the response path)."""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional

_log = logging.getLogger(__name__)


def new_request_id() -> str:
    return uuid.uuid4().hex


def audit_collection():
    from db import db as finance_db

    return finance_db["kb_audit"]


def write_audit(record: Dict[str, Any], *, collection=None) -> bool:
    collection = collection if collection is not None else audit_collection()
    doc = dict(record)
    doc.setdefault("created_at", datetime.now(timezone.utc))
    doc.setdefault("request_id", new_request_id())
    try:
        collection.insert_one(doc)
        return True
    except Exception as exc:  # noqa: BLE001
        _log.error("kb audit write failed: %r", exc)
        return False
