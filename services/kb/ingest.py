"""Upload hand-off: store the immutable original + enqueue an ingest job.

The actual parsing/OCR/upload to WeKnora is done asynchronously by the
``quant-kb-ingest`` worker (P1-B); the API never blocks on PDF parsing.
"""
from __future__ import annotations

import hashlib
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from .config import KbSettings, get_settings

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._\-一-鿿]+")


def _documents_collection():
    from db import db as finance_db

    return finance_db["kb_documents"]


def _jobs_collection():
    from db import db as finance_db

    return finance_db["kb_ingest_jobs"]


def _safe_filename(filename: str) -> str:
    base = os.path.basename(str(filename or "upload.bin"))
    cleaned = _SAFE_NAME_RE.sub("_", base).strip("._") or "upload.bin"
    return cleaned[:120]


def register_upload(
    *,
    filename: str,
    content: bytes,
    metadata: Mapping[str, Any],
    user: Mapping[str, Any],
    settings: Optional[KbSettings] = None,
    documents_collection=None,
    jobs_collection=None,
) -> Dict[str, Any]:
    settings = settings or get_settings()
    documents_collection = (
        documents_collection if documents_collection is not None else _documents_collection()
    )
    jobs_collection = (
        jobs_collection if jobs_collection is not None else _jobs_collection()
    )

    sha256 = hashlib.sha256(content).hexdigest()
    existing = documents_collection.find_one({"sha256": sha256, "status": {"$ne": "deleted"}})
    if existing:
        return {
            "duplicate": True,
            "doc_id": existing.get("doc_id"),
            "status": existing.get("status"),
            "parse_status": existing.get("parse_status"),
            "job_id": None,
        }

    doc_id = str(metadata.get("doc_id") or "").strip() or f"KB-{sha256[:12]}"
    safe_name = _safe_filename(filename)
    now = datetime.now(timezone.utc)

    upload_dir = Path(settings.upload_dir)
    upload_dir.mkdir(parents=True, exist_ok=True)
    stored_path = upload_dir / f"{doc_id}_{sha256[:12]}_{safe_name}"
    if not stored_path.exists():
        tmp_path = stored_path.with_suffix(stored_path.suffix + ".tmp")
        tmp_path.write_bytes(content)
        tmp_path.replace(stored_path)

    doc = {
        "doc_id": doc_id,
        "kb_id": settings.weknora_kb_id,
        "title": metadata.get("title") or safe_name,
        "filename": safe_name,
        "stored_path": str(stored_path),
        "sha256": sha256,
        "size_bytes": len(content),
        "ticker": metadata.get("ticker") or "",
        "ts_code": metadata.get("ts_code") or "",
        "company": metadata.get("company") or "",
        "doc_type": metadata.get("doc_type") or "",
        "report_period": metadata.get("report_period") or "",
        "published_at": metadata.get("published_at") or "",
        "industry_name": metadata.get("industry_name") or metadata.get("industry") or "",
        "industry": metadata.get("industry") or "",
        "source": metadata.get("source") or "",
        "source_url": metadata.get("source_url") or "",
        "license": metadata.get("license") or "",
        "page_count": metadata.get("page_count"),
        "is_scanned": metadata.get("is_scanned"),
        "acl": "public",
        "status": "pending",
        "parse_status": "pending",
        "summary_status": "pending",
        "knowledge_ids": [],
        "knowledge_id": "",
        "created_by": str(user.get("id") or user.get("username") or ""),
        "created_at": now,
        "updated_at": now,
    }
    documents_collection.insert_one(doc)

    job_id = uuid.uuid4().hex
    job = {
        "job_id": job_id,
        "doc_id": doc_id,
        "kind": "ingest",
        "status": "queued",
        "attempts": 0,
        "stored_path": str(stored_path),
        "filename": safe_name,
        "sha256": sha256,
        "requested_by": str(user.get("id") or user.get("username") or ""),
        "next_attempt_at": now,
        "created_at": now,
        "updated_at": now,
    }
    jobs_collection.insert_one(job)
    return {
        "duplicate": False,
        "doc_id": doc_id,
        "status": "pending",
        "parse_status": "pending",
        "job_id": job_id,
    }
