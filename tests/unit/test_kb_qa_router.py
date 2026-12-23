"""Tests for the KB router (auth, audit, response shape) and QA pipeline."""

import asyncio

import mongomock
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import routers.kb as kb_router
from auth import get_current_active_user, get_current_admin_user
from services.kb import qa as kb_qa
from services.kb.config import KbSettings
from services.kb.llm import LlmResult
from services.kb.weknora_client import SearchResponse

KB = "kb-1"


def _settings(**overrides):
    kwargs = dict(
        weknora_kb_id=KB,
        rerank_enabled=False,
        default_match_count=8,
        llm_base_url="http://llm.test/v1",
    )
    kwargs.update(overrides)
    return KbSettings(**kwargs)


def _coll():
    coll = mongomock.MongoClient()["finance"]["kb_documents"]
    coll.insert_one(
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
    return coll


class FakeClient:
    def __init__(self, hits=None):
        self.hits = hits or []
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def hybrid_search(self, query, **kwargs):
        self.calls.append(kwargs)
        return SearchResponse(hits=self.hits)


def _hit():
    return {
        "id": "c1",
        "knowledge_id": "k-a02",
        "score": 0.9,
        "content": "2025年营业收入 168,838,102,514.79 元。",
        "metadata": {"doc_id": "A02", "title": "贵州茅台2025年年报"},
        "source_locators": [{"page": 6, "mapping": "exact"}],
    }


@pytest.fixture
def app(monkeypatch):
    coll = _coll()
    monkeypatch.setattr(kb_router, "_documents_collection", lambda: coll)
    monkeypatch.setattr(
        kb_router, "_audit_collection", lambda: coll.database["kb_audit"]
    )
    monkeypatch.setattr(
        kb_router, "_jobs_collection", lambda: coll.database["kb_ingest_jobs"]
    )
    monkeypatch.setattr(kb_router, "get_settings", lambda: _settings())
    app = FastAPI()
    app.include_router(kb_router.router, prefix="/api")
    app.dependency_overrides[get_current_active_user] = lambda: {
        "id": "u1",
        "username": "u1",
        "is_admin": False,
    }
    app.dependency_overrides[get_current_admin_user] = lambda: {
        "id": "admin",
        "username": "admin",
        "is_admin": True,
    }
    return app, coll


def _patch_llm(monkeypatch, answers):
    queue = list(answers)
    calls = []

    async def fake_chat(messages, **kwargs):
        calls.append(messages)
        return LlmResult(text=queue.pop(0), model="fake-model")

    monkeypatch.setattr(kb_qa.llm, "chat", fake_chat)
    return calls


def test_search_returns_hits(app, monkeypatch):
    app, coll = app
    fake = FakeClient([_hit()])
    monkeypatch.setattr(kb_router, "make_client", lambda settings: fake)
    client = TestClient(app)
    resp = client.post("/api/kb/search", json={"query": "营收", "filters": {"doc_id": "A02"}})
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["hits"][0]["doc_id"] == "A02"
    assert body["hits"][0]["pages"] == [6]
    audit = coll.database["kb_audit"].find_one({"endpoint": "search"})
    assert audit["user_id"] == "u1"
    assert audit["request_id"] == body["request_id"]


def test_search_rejects_user_supplied_knowledge_ids(app):
    app, _ = app
    client = TestClient(app)
    resp = client.post(
        "/api/kb/search",
        json={"query": "q", "filters": {"knowledge_ids": ["k-a02"]}},
    )
    assert resp.status_code == 422


def test_qa_returns_answer_and_validated_citations(app, monkeypatch):
    app, coll = app
    monkeypatch.setattr(kb_router, "make_client", lambda settings: FakeClient([_hit()]))
    _patch_llm(
        monkeypatch,
        ["营业收入 168,838,102,514.79 元 [S1]，同比数据以年报为准。"],
    )
    client = TestClient(app)
    resp = client.post("/api/kb/qa", json={"query": "2025营收"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["refused"] is False
    assert body["citations"][0]["doc_id"] == "A02"
    assert body["citations"][0]["pages"] == [6]
    assert body["model"] == "fake-model"
    audit = coll.database["kb_audit"].find_one({"endpoint": "qa"})
    assert audit["citations"][0]["doc_id"] == "A02"
    assert audit["model"] == "fake-model"


def test_qa_refuses_when_no_documents_match(app, monkeypatch):
    app, _ = app
    monkeypatch.setattr(kb_router, "make_client", lambda settings: FakeClient([]))
    calls = _patch_llm(monkeypatch, [])
    client = TestClient(app)
    resp = client.post(
        "/api/kb/qa", json={"query": "q", "filters": {"ticker": "999999"}}
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["refused"] is True
    assert body["refusal_reason"] == "no_hits"
    assert calls == []


def test_qa_retries_then_refuses_unsupported_numbers(app, monkeypatch):
    app, _ = app
    monkeypatch.setattr(kb_router, "make_client", lambda settings: FakeClient([_hit()]))
    _patch_llm(
        monkeypatch,
        [
            "营业收入 168,838,102,514.79 元，同比增长 99.99% [S1]",
            "营业收入 168,838,102,514.79 元，同比增长 88.88% [S1]",
        ],
    )
    client = TestClient(app)
    resp = client.post("/api/kb/qa", json={"query": "营收"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["refused"] is True
    assert body["refusal_reason"] == "unsupported_numbers"
    assert body["fabricated_numbers"]


def test_qa_retry_recovers_with_supported_numbers(app, monkeypatch):
    app, _ = app
    monkeypatch.setattr(kb_router, "make_client", lambda settings: FakeClient([_hit()]))
    _patch_llm(
        monkeypatch,
        [
            "营业收入 999 亿元 [S1]",
            "营业收入 168,838,102,514.79 元 [S1]",
        ],
    )
    client = TestClient(app)
    resp = client.post("/api/kb/qa", json={"query": "营收"})
    body = resp.json()
    assert body["refused"] is False
    assert "168,838,102,514.79" in body["answer"]


def test_admin_upload_and_duplicate_detection(app, tmp_path, monkeypatch):
    app, coll = app
    monkeypatch.setattr(
        kb_router, "get_settings", lambda: _settings(upload_dir=str(tmp_path))
    )
    client = TestClient(app)
    files = {"file": ("a.pdf", b"%PDF-1.4 test", "application/pdf")}
    data = {"title": "测试年报", "doc_type": "annual_report", "ticker": "600519"}
    resp = client.post("/api/kb/documents", files=files, data=data)
    assert resp.status_code == 200
    body = resp.json()
    assert body["duplicate"] is False
    assert body["job_id"]
    assert coll.count_documents({"doc_id": body["doc_id"]}) == 1
    assert coll.count_documents({}) == 2  # fixture A02 + uploaded doc
    assert coll.database["kb_ingest_jobs"].count_documents({}) == 1
    job = coll.database["kb_ingest_jobs"].find_one({})
    assert job["status"] == "queued"
    assert job.get("next_attempt_at") is not None

    resp = client.post("/api/kb/documents", files=files, data=data)
    assert resp.status_code == 200
    assert resp.json()["duplicate"] is True


def test_upload_requires_admin(app):
    app, _ = app
    app.dependency_overrides[get_current_admin_user] = lambda: (_ for _ in ()).throw(
        HTTPException(status_code=403, detail="Admin access required")
    )
    client = TestClient(app)
    resp = client.post(
        "/api/kb/documents",
        files={"file": ("a.pdf", b"x", "application/pdf")},
        data={"title": "t", "doc_type": "annual_report"},
    )
    assert resp.status_code == 403


def test_documents_list_and_detail(app):
    app, _ = app
    client = TestClient(app)
    resp = client.get("/api/kb/documents", params={"ticker": "600519"})
    assert resp.status_code == 200
    assert resp.json()["total"] == 1

    resp = client.get("/api/kb/documents/A02")
    assert resp.status_code == 200
    assert resp.json()["document"]["doc_id"] == "A02"

    resp = client.get("/api/kb/documents/NOPE")
    assert resp.status_code == 404


def test_qa_requires_login():
    app = FastAPI()
    app.include_router(kb_router.router, prefix="/api")
    client = TestClient(app)
    resp = client.post("/api/kb/qa", json={"query": "q"})
    assert resp.status_code == 401


def test_qa_prompt_checks_subject_match():
    assert "其他公司" in kb_qa.SYSTEM_PROMPT
    assert "其他机构或其他报告" in kb_qa.SYSTEM_PROMPT
