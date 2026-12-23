"""Tests for compare/facts endpoints and LLM explanation guardrails."""

import mongomock
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routers.kb as kb_router
from auth import get_current_active_user
from services.kb import compare_report as kb_compare
from services.kb import llm as kb_llm
from services.kb.config import KbSettings
from services.kb.errors import LlmError
from services.kb.llm import LlmResult

FACTS = [
    {
        "fact_id": "f-b01-rev",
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
        "value_raw": "1753亿元",
        "unit_raw": "亿元",
        "page": 2,
        "quote": "2026E 营业收入 1753 亿元",
        "title": "B01",
    },
    {
        "fact_id": "f-b02-rev",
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
        "value_raw": "1747亿元",
        "unit_raw": "亿元",
        "page": 2,
        "quote": "2026E 营业收入 1747 亿元",
        "title": "B02",
    },
]


def _settings(**overrides):
    kwargs = dict(
        weknora_kb_id="kb-1",
        rerank_enabled=False,
        default_match_count=8,
        llm_base_url="http://llm.test/v1",
    )
    kwargs.update(overrides)
    return KbSettings(**kwargs)


@pytest.fixture
def app(monkeypatch):
    finance = mongomock.MongoClient()["finance"]
    data = mongomock.MongoClient()["quant_data"]
    data["research_facts"].insert_many([dict(r) for r in FACTS])
    monkeypatch.setattr(kb_router, "_facts_collection", lambda: data["research_facts"])
    monkeypatch.setattr(
        kb_router, "_reports_collection", lambda: finance["kb_compare_reports"]
    )
    monkeypatch.setattr(kb_router, "_audit_collection", lambda: finance["kb_audit"])
    monkeypatch.setattr(kb_router, "get_settings", lambda: _settings())
    app = FastAPI()
    app.include_router(kb_router.router, prefix="/api")
    app.dependency_overrides[get_current_active_user] = lambda: {
        "id": "u1",
        "username": "u1",
        "is_admin": False,
    }
    return app, finance, data


def _patch_chat(monkeypatch, texts):
    queue = list(texts)
    calls = []

    async def fake_chat(messages, **kwargs):
        calls.append(messages)
        return LlmResult(text=queue.pop(0), model="fake-model")

    monkeypatch.setattr(kb_compare.kb_llm, "chat", fake_chat)
    return calls


def test_compare_returns_diff_and_persists_report(app, monkeypatch):
    app, finance, _ = app
    client = TestClient(app)
    resp = client.post(
        "/api/kb/compare",
        json={
            "left_doc_ids": ["B01"],
            "right_doc_ids": ["B02"],
            "ts_code": "600519.SH",
            "period": "2026-12-31",
            "explain": False,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    diff = body["diff"]
    assert diff["summary"]["value_diff"] == 1
    item = diff["items"][0]
    assert item["abs_diff"] == "600000000"
    assert body["explanation"] is None
    assert body["explanation_error"] == "disabled"
    assert finance["kb_compare_reports"].count_documents({}) == 1
    audit = finance["kb_audit"].find_one({"endpoint": "compare"})
    assert audit["user_id"] == "u1"
    assert audit["request_id"] == body["request_id"]

    resp2 = client.get(f"/api/kb/compare/{body['report_id']}")
    assert resp2.status_code == 200
    assert resp2.json()["report"]["diff"]["summary"]["value_diff"] == 1


def test_compare_explanation_grounded_in_diff(app, monkeypatch):
    app, _, _ = app
    calls = _patch_chat(
        monkeypatch,
        ["B01 预测营业收入 1753 亿元，B02 预测 1747 亿元，二者相差 6 亿元。"],
    )
    client = TestClient(app)
    resp = client.post(
        "/api/kb/compare",
        json={"left_doc_ids": ["B01"], "right_doc_ids": ["B02"]},
    )
    body = resp.json()
    assert body["explanation"].startswith("B01 预测")
    assert body["explanation_error"] == ""
    assert body["fabricated_numbers"] == []
    assert body["model"] == "fake-model"
    assert len(calls) == 1


def test_compare_fabricated_numbers_trigger_retry_then_drop(app, monkeypatch):
    app, finance, _ = app
    calls = _patch_chat(
        monkeypatch,
        [
            "B01 预测 1753 亿元，比 B02 高 999 亿元。",
            "B01 预测 1753 亿元，比 B02 高 888 亿元。",
        ],
    )
    client = TestClient(app)
    resp = client.post(
        "/api/kb/compare",
        json={"left_doc_ids": ["B01"], "right_doc_ids": ["B02"]},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert len(calls) == 2
    assert body["explanation"] is None
    assert body["explanation_error"] == "unsupported_numbers"
    assert "888亿元" in body["fabricated_numbers"]
    # The deterministic diff is untouched by the rejected explanation.
    assert body["diff"]["items"][0]["abs_diff"] == "600000000"
    stored = finance["kb_compare_reports"].find_one({"report_id": body["report_id"]})
    assert stored["diff"]["items"][0]["abs_diff"] == "600000000"


def test_compare_llm_failure_still_returns_diff(app, monkeypatch):
    app, _, _ = app

    async def failing(messages, **kwargs):
        raise LlmError("timeout")

    monkeypatch.setattr(kb_compare.kb_llm, "chat", failing)
    client = TestClient(app)
    resp = client.post(
        "/api/kb/compare",
        json={"left_doc_ids": ["B01"], "right_doc_ids": ["B02"]},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["diff"]["summary"]["value_diff"] == 1
    assert body["explanation"] is None
    assert body["explanation_error"] == "llm_unavailable"


def test_compare_rejects_extra_fields_and_missing_sides(app):
    app, _, _ = app
    client = TestClient(app)
    resp = client.post(
        "/api/kb/compare",
        json={
            "left_doc_ids": ["B01"],
            "right_doc_ids": ["B02"],
            "knowledge_ids": ["k"],
        },
    )
    assert resp.status_code == 422
    resp = client.post("/api/kb/compare", json={"left_doc_ids": ["B01"]})
    assert resp.status_code == 422
    resp = client.post(
        "/api/kb/compare",
        json={
            "left_doc_ids": ["B01"],
            "right_doc_ids": ["B02"],
            "explain": False,
            "absolute_tolerance": "-1",
        },
    )
    assert resp.status_code == 422


def test_compare_and_facts_require_login():
    app = FastAPI()
    app.include_router(kb_router.router, prefix="/api")
    client = TestClient(app)
    assert client.post(
        "/api/kb/compare",
        json={"left_doc_ids": ["a"], "right_doc_ids": ["b"]},
    ).status_code == 401
    assert client.get("/api/kb/facts").status_code == 401


def test_facts_list_filters(app):
    app, _, _ = app
    client = TestClient(app)
    resp = client.get(
        "/api/kb/facts",
        params={"ts_code": "600519", "metric": "revenue", "period": "2026-12-31"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 2
    assert {it["doc_id"] for it in body["items"]} == {"B01", "B02"}
    resp = client.get("/api/kb/facts", params={"doc_id": "B01"})
    assert resp.json()["total"] == 1
    resp = client.get("/api/kb/compare/cmp_missing")
    assert resp.status_code == 404


def test_compare_llm_prompt_is_compact_and_keeps_diff_numbers(app, monkeypatch):
    app, _, _ = app
    calls = _patch_chat(
        monkeypatch,
        ["B01 预测营业收入 1753 亿元，B02 预测 1747 亿元。"],
    )
    client = TestClient(app)
    resp = client.post(
        "/api/kb/compare",
        json={"left_doc_ids": ["B01"], "right_doc_ids": ["B02"]},
    )
    body = resp.json()
    assert body["explanation"]
    prompt = calls[0][1]["content"]
    assert '"summary"' in prompt
    assert "175300000000" in prompt
    assert "174700000000" in prompt
    assert "600000000" in prompt
    assert "fact_id" not in prompt
    assert '"title"' not in prompt
