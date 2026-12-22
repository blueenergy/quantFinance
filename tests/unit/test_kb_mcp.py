"""Tests for the KB read-only MCP tools."""

import httpx
import mongomock
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routers.hermes_quant_tools as hq
from auth import require_hermes_quant_internal_key
from services.kb.config import KbSettings
from services.kb.weknora_client import SearchResponse

KB = "kb-1"


class FakeClient:
    def __init__(self, settings, hits=None):
        self.hits = hits or []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def hybrid_search(self, query, **kwargs):
        return SearchResponse(hits=self.hits)


class FakeDataDb:
    def __init__(self):
        self._db = mongomock.MongoClient()["quant_data"]

    def __getitem__(self, name):
        return self._db[name]


class FakeDb:
    def __init__(self):
        self._db = mongomock.MongoClient()["finance"]
        self._db["kb_documents"].insert_one(
            {
                "doc_id": "A02",
                "kb_id": KB,
                "title": "贵州茅台2025年年报",
                "doc_type": "annual_report",
                "ticker": "600519",
                "knowledge_ids": ["k-a02"],
                "status": "active",
                "acl": "public",
            }
        )

    def __getitem__(self, name):
        return self._db[name]


def _hit():
    return {
        "id": "c1",
        "knowledge_id": "k-a02",
        "score": 0.9,
        "content": "营收 168,838,102,514.79 元",
        "metadata": {"doc_id": "A02", "title": "贵州茅台2025年年报"},
        "source_locators": [{"page": 6}],
    }


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(hq, "db", FakeDb())
    data = FakeDataDb()
    data["research_facts"].insert_many(
        [
            {
                "fact_id": "f-b01",
                "doc_id": "B01",
                "ts_code": "600519.SH",
                "period": "20261231",
                "period_basis": "forecast",
                "metric": "revenue",
                "caliber": "reported",
                "unit": "CNY",
                "currency": "CNY",
                "value_num": "175300000000",
                "value_cny": "175300000000",
                "page": 2,
                "quote": "2026E 营业收入 1753 亿元",
            },
            {
                "fact_id": "f-b02",
                "doc_id": "B02",
                "ts_code": "600519.SH",
                "period": "20261231",
                "period_basis": "forecast",
                "metric": "revenue",
                "caliber": "reported",
                "unit": "CNY",
                "currency": "CNY",
                "value_num": "174700000000",
                "value_cny": "174700000000",
                "page": 2,
                "quote": "2026E 营业收入 1747 亿元",
            },
        ]
    )
    monkeypatch.setattr(hq, "data_db", data)
    monkeypatch.setattr(
        "services.kb.config.get_settings", lambda: KbSettings(weknora_kb_id=KB)
    )
    monkeypatch.setattr(
        "services.kb.weknora_client.WeKnoraClient",
        lambda settings: FakeClient(settings, [_hit()]),
    )
    app = FastAPI()
    app.include_router(hq.read_router, prefix="/api")
    app.dependency_overrides[require_hermes_quant_internal_key] = lambda: True
    return app


def test_knowledge_search_tool_returns_hits(app):
    client = TestClient(app)
    resp = client.get(
        "/api/hermes-tools/knowledge/search",
        params={"query": "茅台营收", "ticker": "600519"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["hits"][0]["doc_id"] == "A02"
    assert body["hits"][0]["pages"] == [6]


def test_knowledge_get_tool(app):
    client = TestClient(app)
    resp = client.get("/api/hermes-tools/knowledge/get", params={"doc_id": "A02"})
    assert resp.status_code == 200
    assert resp.json()["document"]["doc_id"] == "A02"

    resp = client.get("/api/hermes-tools/knowledge/get", params={"doc_id": "NOPE"})
    assert resp.status_code == 404


def test_knowledge_list_collections_tool(app):
    client = TestClient(app)
    resp = client.get("/api/hermes-tools/knowledge/collections")
    assert resp.status_code == 200
    body = resp.json()
    assert body["collections"][0]["document_count"] == 1
    assert body["collections"][0]["doc_type_counts"]["annual_report"] == 1


def test_kb_tools_are_read_only():
    operations = {
        route.operation_id
        for route in hq.read_router.routes
        if getattr(route, "operation_id", None)
    }
    assert {
        "knowledge_search",
        "knowledge_get",
        "knowledge_list_collections",
        "knowledge_compare",
    } <= operations
    # no write/upload surface on the read router
    paths = {route.path for route in hq.read_router.routes}
    assert not any("upload" in path for path in paths)


def test_knowledge_compare_tool_returns_deterministic_diff(app):
    client = TestClient(app)
    resp = client.get(
        "/api/hermes-tools/knowledge/compare",
        params=[
            ("left_doc_ids", "B01"),
            ("right_doc_ids", "B02"),
            ("ts_code", "600519.SH"),
            ("period", "2026-12-31"),
        ],
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["diff"]["summary"]["value_diff"] == 1
    assert body["diff"]["items"][0]["abs_diff"] == "600000000"
