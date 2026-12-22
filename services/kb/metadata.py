"""Metadata → knowledge_ids whitelist resolution.

The caller only supplies metadata filters.  This module turns them into the
exact WeKnora ``knowledge_ids`` allow-list and enforces a strict post-filter on
returned hits, so a WeKnora bug (e.g. ignoring ``knowledge_ids``) can never
leak a document outside the requested scope.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set

from stock_data_access.kb import (
    build_knowledge_id_lookup,
    filter_documents,
    get_document_knowledge_ids,
    get_kb_documents_collection,
    normalize_code,
    public_document,
    validate_filters,
)

_log = logging.getLogger(__name__)

_HIDDEN_STATUSES = ("disabled", "deleted", "draft")
_PRIVATE_ACLS = ("private",)


def documents_collection():
    """Lazy import so importing this module never opens a Mongo connection."""
    from db import db as finance_db

    return finance_db["kb_documents"]


@dataclass
class Whitelist:
    docs: List[Dict[str, Any]] = field(default_factory=list)
    restricted: bool = False
    doc_ids: Set[str] = field(default_factory=set)
    knowledge_ids: Set[str] = field(default_factory=set)
    by_doc_id: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    by_knowledge_id: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    def is_empty(self) -> bool:
        return len(self.doc_ids) == 0

    def match_hit(self, hit: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        """Return the owning document when the hit is within the allow-list."""
        metadata = hit.get("metadata") or {}
        doc_id = str(metadata.get("doc_id") or "").strip()
        kid = str(hit.get("knowledge_id") or "").strip()

        looked_up = self.by_knowledge_id.get(kid) if kid else None
        if looked_up is not None:
            doc_id = str(looked_up.get("doc_id") or doc_id)
        if not doc_id:
            return None
        if doc_id not in self.doc_ids:
            return None
        if kid and self.by_knowledge_id and kid not in self.by_knowledge_id:
            return None
        if kid and self.by_knowledge_id and self.by_knowledge_id[kid].get("doc_id") != doc_id:
            return None
        return self.by_doc_id.get(doc_id)


def load_active_documents(
    collection=None,
    *,
    kb_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    collection = collection if collection is not None else documents_collection()
    query: Dict[str, Any] = {
        "status": {"$nin": list(_HIDDEN_STATUSES)},
        "acl": {"$nin": list(_PRIVATE_ACLS)},
    }
    if kb_id:
        query["kb_id"] = kb_id
    rows = []
    for doc in collection.find(query):
        row = dict(doc)
        row.pop("_id", None)
        rows.append(row)
    rows.sort(key=lambda d: str(d.get("doc_id") or ""))
    return rows


def resolve_whitelist(
    filters: Optional[Mapping[str, Any]],
    *,
    collection=None,
    kb_id: Optional[str] = None,
) -> Whitelist:
    cleaned = validate_filters(filters)
    all_docs = load_active_documents(collection, kb_id=kb_id)
    matched = filter_documents(all_docs, cleaned) if cleaned else list(all_docs)
    matched = [dict(d) for d in matched]

    doc_ids: Set[str] = set()
    knowledge_ids: Set[str] = set()
    by_doc_id: Dict[str, Dict[str, Any]] = {}
    for doc in matched:
        doc_id = str(doc.get("doc_id") or "").strip()
        if not doc_id:
            continue
        doc_ids.add(doc_id)
        by_doc_id[doc_id] = doc
        for kid in get_document_knowledge_ids(doc):
            knowledge_ids.add(kid)
    by_knowledge_id = build_knowledge_id_lookup(matched)
    return Whitelist(
        docs=matched,
        restricted=bool(cleaned),
        doc_ids=doc_ids,
        knowledge_ids=knowledge_ids,
        by_doc_id=by_doc_id,
        by_knowledge_id=by_knowledge_id,
    )


def list_public_documents(
    filters: Optional[Mapping[str, Any]] = None,
    *,
    collection=None,
    kb_id: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
) -> Dict[str, Any]:
    whitelist = resolve_whitelist(filters, collection=collection, kb_id=kb_id)
    total = len(whitelist.docs)
    page = whitelist.docs[max(0, offset) : max(0, offset) + max(1, min(limit, 500))]
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [public_document(d) for d in page],
    }


def find_document(doc_id: str, *, collection=None, kb_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    collection = collection if collection is not None else documents_collection()
    query: Dict[str, Any] = {"doc_id": str(doc_id or "").strip()}
    if kb_id:
        query["kb_id"] = kb_id
    doc = collection.find_one(query)
    if not doc:
        return None
    row = dict(doc)
    row.pop("_id", None)
    if row.get("status") in _HIDDEN_STATUSES or row.get("acl") in _PRIVATE_ACLS:
        return None
    return row
