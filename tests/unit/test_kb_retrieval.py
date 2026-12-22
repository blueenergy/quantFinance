"""Tests for retrieval orchestration (batching, post-filter, rerank fallback)."""

import asyncio

import mongomock
import pytest

from services.kb import retrieval
from services.kb.config import KbSettings
from services.kb.errors import WeKnoraError
from services.kb.weknora_client import SearchResponse

KB = "kb-1"


def _settings(**overrides):
    kwargs = dict(
        weknora_kb_id=KB,
        rerank_enabled=False,
        default_match_count=8,
        max_match_count=30,
        keyword_scope_max_docs=3,
        keyword_scope_max_ids=20,
    )
    kwargs.update(overrides)
    return KbSettings(**kwargs)


def _coll(docs):
    coll = mongomock.MongoClient()["finance"]["kb_documents"]
    rows = []
    for doc in docs:
        row = {"kb_id": KB, "status": "active", "acl": "public"}
        row.update(doc)
        rows.append(row)
    if rows:
        coll.insert_many(rows)
    return coll


class FakeClient:
    def __init__(self, handler=None):
        self.calls = []
        self.handler = handler

    async def hybrid_search(self, query, **kwargs):
        self.calls.append(kwargs)
        if self.handler:
            return self.handler(query, **kwargs)
        return SearchResponse(hits=[])


def _hit(chunk_id, kid, doc_id, *, pages=None, content="txt", score=0.5, metadata=None):
    hit = {
        "id": chunk_id,
        "knowledge_id": kid,
        "score": score,
        "content": content,
        "metadata": {"doc_id": doc_id, "title": f"title-{doc_id}"},
    }
    if pages is not None:
        hit["metadata"]["pages"] = pages
    if metadata:
        hit["metadata"].update(metadata)
    return hit


def test_no_filters_searches_whole_kb_and_post_filters():
    coll = _coll(
        [
            {"doc_id": "A01", "knowledge_ids": ["k-a01"]},
            {"doc_id": "A02", "knowledge_ids": ["k-a02"]},
        ]
    )

    def handler(query, **kwargs):
        return SearchResponse(
            hits=[
                _hit("c1", "k-a01", "A01", pages=[1]),
                _hit("c2", "k-other", "ZZZ", pages=[2]),
            ]
        )

    client = FakeClient(handler)
    result = asyncio.run(
        retrieval.search("q", None, client=client, settings=_settings(), collection=coll)
    )
    assert client.calls[0]["knowledge_ids"] is None
    assert [h["doc_id"] for h in result.hits] == ["A01"]
    assert result.dropped_hits == 1
    assert result.filter_mode == "all_public"


def test_restricted_filter_passes_knowledge_ids_and_drops_leaks():
    coll = _coll(
        [
            {"doc_id": "A01", "doc_type": "annual_report", "knowledge_ids": ["k-a01"]},
            {"doc_id": "B01", "doc_type": "research", "knowledge_ids": ["k-b01"]},
        ]
    )

    def handler(query, **kwargs):
        return SearchResponse(
            hits=[
                _hit("c1", "k-b01", "B01", score=0.9),  # leaked by backend
                _hit("c2", "k-a01", "A01", score=0.4),
            ]
        )

    client = FakeClient(handler)
    result = asyncio.run(
        retrieval.search(
            "q",
            {"doc_id": "A01"},
            client=client,
            settings=_settings(),
            collection=coll,
        )
    )
    assert client.calls[0]["knowledge_ids"] == ["k-a01"]
    assert result.filter_mode == "knowledge_ids"
    assert result.dropped_hits == 1
    assert [h["doc_id"] for h in result.hits] == ["A01"]


def test_more_than_20_ids_are_batched_and_merged():
    docs = [
        {"doc_id": f"D{i:02d}", "knowledge_ids": [f"k{i}"]} for i in range(25)
    ]
    coll = _coll(docs)

    def handler(query, **kwargs):
        ids = kwargs.get("knowledge_ids") or []
        hits = [_hit(f"c-{kid}", kid, f"D{int(kid[1:]):02d}", score=0.5) for kid in ids]
        return SearchResponse(hits=hits)

    client = FakeClient(handler)
    result = asyncio.run(
        retrieval.search(
            "q",
            {"doc_id": [d["doc_id"] for d in docs]},
            client=client,
            settings=_settings(max_search_batches=20, default_match_count=30),
            collection=coll,
        )
    )
    assert len(client.calls) == 2
    assert all(len(c["knowledge_ids"]) <= 20 for c in client.calls)
    assert result.batches == 2
    assert len({h["chunk_id"] for h in result.hits}) == 25


def test_too_many_batches_falls_back_to_post_filter_only():
    docs = [
        {"doc_id": f"D{i:03d}", "knowledge_ids": [f"k{i}"]} for i in range(45)
    ]
    coll = _coll(docs)
    client = FakeClient(
        lambda query, **kw: SearchResponse(
            hits=[_hit("c1", "k0", "D000", score=1.0)]
        )
    )
    result = asyncio.run(
        retrieval.search(
            "q",
            {"doc_id": [d["doc_id"] for d in docs]},
            client=client,
            settings=_settings(max_search_batches=2),
            collection=coll,
        )
    )
    assert result.filter_mode == "post_filter_only"
    assert "whitelist_too_large_post_filter_only" in result.warnings
    assert client.calls[0]["knowledge_ids"] is None


def test_doc_scoped_keyword_fallback_runs_for_small_scope():
    coll = _coll([{"doc_id": "A01", "knowledge_ids": ["k-a01"]}])
    client = FakeClient(
        lambda query, **kw: SearchResponse(
            hits=[_hit("c1", "k-a01", "A01", score=1.0)]
        )
    )
    result = asyncio.run(
        retrieval.search(
            "q",
            {"doc_id": "A01"},
            client=client,
            settings=_settings(keyword_scope_max_docs=3),
            collection=coll,
        )
    )
    assert len(client.calls) == 2
    assert client.calls[0]["keyword_only"] is False
    assert client.calls[1]["keyword_only"] is True
    assert result.hits


def test_rerank_failure_retries_without_rerank():
    coll = _coll([{"doc_id": "A01", "knowledge_ids": ["k-a01"]}])
    calls = []

    def handler(query, **kw):
        calls.append(kw)
        if kw.get("rerank"):
            raise WeKnoraError("rerank failed")
        return SearchResponse(hits=[_hit("c1", "k-a01", "A01")])

    client = FakeClient(handler)
    result = asyncio.run(
        retrieval.search(
            "q",
            None,
            client=client,
            settings=_settings(rerank_enabled=True),
            collection=coll,
        )
    )
    assert [c["rerank"] for c in calls] == [True, False]
    assert result.degraded is True
    assert "rerank_failed_retried_without_rerank" in result.warnings
    assert result.hits


def test_pages_from_locators_or_metadata():
    coll = _coll(
        [
            {"doc_id": "A01", "knowledge_ids": ["k-a01"]},
            {"doc_id": "A02", "knowledge_ids": ["k-a02-body", "k-a02-table"]},
        ]
    )

    def handler(query, **kw):
        return SearchResponse(
            hits=[
                {
                    "id": "c1",
                    "knowledge_id": "k-a01",
                    "score": 1.0,
                    "content": "body",
                    "metadata": {"doc_id": "A01", "title": "A01"},
                    "source_locators": [{"page": 6, "mapping": "exact"}, {"page": 7}],
                },
                _hit(
                    "c2",
                    "k-a02-table",
                    "A02",
                    pages=[11],
                    metadata={"chunk_kind": "table"},
                ),
                {
                    "id": "c3",
                    "knowledge_id": "k-a02-body",
                    "score": 0.5,
                    "content": "summary",
                    "metadata": {"doc_id": "A02", "title": "A02"},
                },
            ]
        )

    client = FakeClient(handler)
    result = asyncio.run(
        retrieval.search("q", None, client=client, settings=_settings(), collection=coll)
    )
    by_id = {h["chunk_id"]: h for h in result.hits}
    assert by_id["c1"]["pages"] == [6, 7]
    assert by_id["c1"]["page_source"] == "locator"
    assert by_id["c1"]["citable_page"] is True
    assert by_id["c2"]["pages"] == [11]
    assert by_id["c2"]["page_source"] == "metadata"
    assert by_id["c2"]["chunk_type"] == "table"
    assert by_id["c3"]["pages"] == []
    assert by_id["c3"]["citable_page"] is False


def test_empty_whitelist_short_circuits_without_calls():
    coll = _coll([{"doc_id": "A01", "knowledge_ids": ["k-a01"]}])
    client = FakeClient()
    result = asyncio.run(
        retrieval.search(
            "q", {"ticker": "999999"}, client=client, settings=_settings(), collection=coll
        )
    )
    assert client.calls == []
    assert result.hits == []
    assert "no_documents_match_filters" in result.warnings
