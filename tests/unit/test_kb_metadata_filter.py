"""Tests for metadata → knowledge_ids whitelist resolution and hit post-filter."""

import mongomock
import pytest

from services.kb.metadata import (
    Whitelist,
    load_active_documents,
    resolve_whitelist,
)
from stock_data_access.kb import InvalidFilterError

KB = "kb-1"


@pytest.fixture
def collection():
    coll = mongomock.MongoClient()["finance"]["kb_documents"]
    coll.insert_many(
        [
            {
                "doc_id": "A01",
                "kb_id": KB,
                "doc_type": "annual_report",
                "ticker": "600519",
                "report_period": "2024-12-31",
                "published_at": "2025-04-03",
                "knowledge_ids": ["k-a01"],
                "status": "active",
                "acl": "public",
            },
            {
                "doc_id": "A02",
                "kb_id": KB,
                "doc_type": "annual_report",
                "ticker": "600519",
                "report_period": "2025-12-31",
                "published_at": "2026-04-17",
                "knowledge_ids": ["k-a02-body", "k-a02-table"],
                "status": "active",
                "acl": "public",
            },
            {
                "doc_id": "B12",
                "kb_id": KB,
                "doc_type": "industry_research_report",
                "industry_name": "银行",
                "published_at": "2026-07-01",
                "knowledge_ids": ["k-b12"],
                "status": "active",
                "acl": "public",
            },
            {
                "doc_id": "DEL",
                "kb_id": KB,
                "knowledge_ids": ["k-del"],
                "status": "deleted",
            },
            {
                "doc_id": "PRIV",
                "kb_id": KB,
                "knowledge_ids": ["k-priv"],
                "status": "active",
                "acl": "private",
            },
            {
                "doc_id": "OTHERKB",
                "kb_id": "kb-2",
                "knowledge_ids": ["k-other"],
                "status": "active",
            },
        ]
    )
    return coll


def test_active_documents_excludes_hidden_private_and_other_kb(collection):
    rows = load_active_documents(collection, kb_id=KB)
    assert {d["doc_id"] for d in rows} == {"A01", "A02", "B12"}


def test_no_filters_allow_all_public_docs(collection):
    wl = resolve_whitelist(None, collection=collection, kb_id=KB)
    assert wl.restricted is False
    assert wl.doc_ids == {"A01", "A02", "B12"}
    assert wl.knowledge_ids == {"k-a01", "k-a02-body", "k-a02-table", "k-b12"}


def test_asof_boundary_inclusive(collection):
    wl = resolve_whitelist(
        {"ticker": "600519", "published_at_lte": "2025-04-03"},
        collection=collection,
        kb_id=KB,
    )
    assert wl.restricted is True
    assert wl.doc_ids == {"A01"}
    assert wl.knowledge_ids == {"k-a01"}

    wl = resolve_whitelist(
        {"ticker": "600519", "published_at_lte": "2025-04-02"},
        collection=collection,
        kb_id=KB,
    )
    assert wl.is_empty()


def test_unknown_filter_rejected(collection):
    with pytest.raises(InvalidFilterError):
        resolve_whitelist({"knowledge_ids": ["k-a01"]}, collection=collection)


def test_match_hit_requires_allowed_doc_and_knowledge_id(collection):
    wl = resolve_whitelist({"doc_id": "A01"}, collection=collection, kb_id=KB)

    allowed = wl.match_hit({"id": "c1", "knowledge_id": "k-a01", "metadata": {"doc_id": "A01"}})
    assert allowed["doc_id"] == "A01"

    # doc_id says allowed but the knowledge_id belongs to another document
    forged = wl.match_hit(
        {"id": "c2", "knowledge_id": "k-a02-body", "metadata": {"doc_id": "A01"}}
    )
    assert forged is None

    # unknown knowledge_id cannot be resolved
    unknown = wl.match_hit({"id": "c3", "knowledge_id": "k-random"})
    assert unknown is None

    # doc_id outside the whitelist
    leaked = wl.match_hit(
        {"id": "c4", "knowledge_id": "k-b12", "metadata": {"doc_id": "B12"}}
    )
    assert leaked is None


def test_table_companion_ids_share_one_doc(collection):
    wl = resolve_whitelist({"report_period": "20251231"}, collection=collection, kb_id=KB)
    assert wl.doc_ids == {"A02"}
    assert {"k-a02-body", "k-a02-table"} <= wl.knowledge_ids


def test_empty_whitelist_helper():
    wl = Whitelist()
    assert wl.is_empty()
