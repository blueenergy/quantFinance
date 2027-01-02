"""Unit tests for in-page assistant persistence, suggestions and streaming."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from auth import get_current_active_user
from routers import assistant_bff
from services import assistant_chat


class MemoryCollection:
    def __init__(self, docs=None):
        self.docs = [dict(d) for d in (docs or [])]

    def create_index(self, *args, **kwargs):
        return "idx"

    @staticmethod
    def _matches(doc, query):
        for key, expected in (query or {}).items():
            actual = doc.get(key)
            if isinstance(expected, dict) and "$in" in expected:
                if actual not in expected["$in"]:
                    return False
            elif actual != expected:
                return False
        return True

    def insert_one(self, doc):
        self.docs.append(dict(doc))
        return SimpleNamespace(inserted_id=doc.get("_id"))

    def find(self, query=None, projection=None, **kwargs):
        rows = [dict(d) for d in self.docs if self._matches(d, query)]
        sort = kwargs.get("sort")
        if sort:
            for key, direction in reversed(list(sort)):
                rows.sort(
                    key=lambda d: (d.get(key) is None, d.get(key)),
                    reverse=direction < 0,
                )
        return rows

    def find_one(self, query=None, projection=None, **kwargs):
        rows = self.find(query, projection, **kwargs)
        return rows[0] if rows else None

    def update_one(self, query, update):
        updated = 0
        for d in self.docs:
            if self._matches(d, query):
                d.update((update or {}).get("$set") or {})
                updated += 1
                break
        return SimpleNamespace(modified_count=updated)

    def delete_one(self, query):
        for i, d in enumerate(self.docs):
            if self._matches(d, query):
                self.docs.pop(i)
                return SimpleNamespace(deleted_count=1)
        return SimpleNamespace(deleted_count=0)

    def delete_many(self, query):
        before = len(self.docs)
        self.docs = [d for d in self.docs if not self._matches(d, query)]
        return SimpleNamespace(deleted_count=before - len(self.docs))


@pytest.fixture
def memory_store(monkeypatch):
    conversations = MemoryCollection()
    messages = MemoryCollection()
    preferences = MemoryCollection()
    monkeypatch.setattr(
        assistant_bff, "_chat_collections", lambda: (conversations, messages)
    )
    monkeypatch.setattr(assistant_bff, "_preference_collection", lambda: preferences)
    return conversations, messages, preferences


@pytest.fixture(autouse=True)
def _no_real_mongo(monkeypatch):
    """Status now also reads the assistant module; never touch a real Mongo."""
    users = MemoryCollection()
    requests = MemoryCollection()
    monkeypatch.setattr(
        assistant_bff,
        "_finance_collections",
        lambda: {"users": users, "module_requests": requests},
    )
    monkeypatch.setattr(assistant_bff, "_suggestion_collections", lambda: {})


@pytest.fixture
def app_and_client(monkeypatch):
    app = FastAPI()
    app.include_router(assistant_bff.router, prefix="/api/assistant")
    current = {"id": "user-1", "username": "alice"}
    app.dependency_overrides[get_current_active_user] = lambda: current
    client = TestClient(app)
    return app, client, current


def _parse_events(text: str):
    events = []
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            events.append("__DONE__")
            continue
        events.append(json.loads(payload))
    return events


def test_suggestions_stock_tab_resolves_name_and_context(monkeypatch, app_and_client):
    _, client, _ = app_and_client
    dummy = {"stock_info": MemoryCollection([{"symbol": "600114.SH", "name": "东睦股份"}])}
    monkeypatch.setattr(assistant_bff, "_finance_collections", lambda: dummy)

    resp = client.get("/api/assistant/suggestions?tab=stock-workbench&symbol=600114")
    assert resp.status_code == 200
    body = resp.json()
    texts = [s["text"] for s in body["suggestions"]]
    assert len(texts) == 4
    assert all("东睦股份（600114）" in t for t in texts)
    assert body["context"]["symbol"] == "600114"


def test_suggestions_use_watchlist_count(monkeypatch, app_and_client):
    _, client, _ = app_and_client
    dummy = {
        "user_watchlists": MemoryCollection(
            [{"user_id": "user-1", "symbols": ["600114.SH", "000001.SZ"]}]
        )
    }
    monkeypatch.setattr(assistant_bff, "_finance_collections", lambda: dummy)
    resp = client.get("/api/assistant/suggestions?tab=watchlist")
    assert resp.status_code == 200
    texts = [s["text"] for s in resp.json()["suggestions"]]
    assert any("2 只" in t for t in texts)


def test_suggestions_default_home_has_four_items(app_and_client):
    _, client, _ = app_and_client
    resp = client.get("/api/assistant/suggestions")
    assert resp.status_code == 200
    assert len(resp.json()["suggestions"]) == 4


def test_suggestions_details_are_sanitized_and_used(app_and_client):
    _, client, _ = app_and_client
    resp = client.get(
        "/api/assistant/suggestions",
        params={
            "tab": "strategy-lab",
            "details": json.dumps(
                {"batch_id": " batch-42 ", "view": "scan", "unknown": "drop-me"}
            ),
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    texts = [item["text"] for item in body["suggestions"]]
    assert any("batch-42" in text for text in texts)
    assert body["context"]["details"] == {"view": "scan", "batch_id": "batch-42"}


def test_suggestions_page_profiles_cover_non_key_tabs(app_and_client):
    _, client, _ = app_and_client
    risk = client.get("/api/assistant/suggestions?tab=market-risk")
    assert risk.status_code == 200
    assert any("风险预警" in item["text"] for item in risk.json()["suggestions"])

    catalog = client.get(
        "/api/assistant/suggestions",
        params={
            "tab": "data-catalog",
            "details": json.dumps({"entry_key": "finance.stock_kline"}),
        },
    )
    assert catalog.status_code == 200
    assert any(
        "finance.stock_kline" in item["text"]
        for item in catalog.json()["suggestions"]
    )

    invalid = client.get(
        "/api/assistant/suggestions",
        params={"tab": "data-catalog", "details": "not-json"},
    )
    assert invalid.status_code == 200
    assert "details" not in invalid.json()["context"]


def _today_cst() -> datetime:
    return datetime.now(timezone(timedelta(hours=8)))


def test_suggestions_market_use_latest_regime_and_mood(monkeypatch, app_and_client):
    _, client, _ = app_and_client
    today = _today_cst()
    extra = {
        "market_regime_reports": MemoryCollection(
            [{"scan_date": today.strftime("%Y%m%d"), "composite_alert": "high"}]
        ),
        "market_analysis_cache": MemoryCollection(
            [
                {
                    "analysis_date": today.strftime("%Y-%m-%d"),
                    "time_slot": "1630",
                    "analysis_result": {
                        "mood": "谨慎乐观",
                        "analysisType": "盘后复盘",
                    },
                }
            ]
        ),
    }
    monkeypatch.setattr(assistant_bff, "_suggestion_collections", lambda: extra)

    resp = client.get("/api/assistant/suggestions?tab=market-analysis")
    assert resp.status_code == 200
    texts = [s["text"] for s in resp.json()["suggestions"]]
    assert len(texts) == 4
    assert "温度计" in texts[0] and "高风险" in texts[0]
    assert any("谨慎乐观" in text for text in texts)


def test_suggestions_portfolio_use_selected_account(monkeypatch, app_and_client):
    _, client, _ = app_and_client
    dummy = {
        "trader_accounts": MemoryCollection(
            [
                {
                    "user_id": "user-1",
                    "securities_account_id": "acc1",
                    "account_id": "A1",
                    "synced_at": "2027-01-01T10:00:00",
                    "total_asset": 100000,
                    "cash": 40000,
                },
                {
                    "user_id": "user-1",
                    "securities_account_id": "acc2",
                    "account_id": "A2",
                    "synced_at": "2027-01-02T10:00:00",
                    "total_asset": 500000,
                    "cash": 1000,
                },
            ]
        ),
        "trader_positions": MemoryCollection(
            [
                {
                    "user_id": "user-1",
                    "securities_account_id": "acc1",
                    "symbol": "600114.SH",
                    "qty": 1000,
                    "market_value": 100000,
                    "avg_price": 30,
                    "last_price": 21,
                    "unrealized_pnl_pct": -29.0,
                },
                {
                    "user_id": "user-1",
                    "securities_account_id": "acc2",
                    "symbol": "000001.SZ",
                    "qty": 100,
                    "market_value": 900000,
                    "avg_price": 10,
                    "last_price": 12,
                    "unrealized_pnl_pct": 20.0,
                },
            ]
        ),
        "stock_info": MemoryCollection(
            [
                {"symbol": "600114.SH", "name": "东睦股份"},
                {"symbol": "000001.SZ", "name": "平安银行"},
            ]
        ),
    }
    monkeypatch.setattr(assistant_bff, "_finance_collections", lambda: dummy)

    resp = client.get(
        "/api/assistant/suggestions",
        params={
            "tab": "securities",
            "details": json.dumps(
                {"securities_account_id": "acc1", "unknown": "drop"}
            ),
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    texts = [s["text"] for s in body["suggestions"]]
    assert len(texts) == 4
    assert "东睦股份" in texts[0] and "浮亏约 29%" in texts[0]
    assert "平安银行" not in " ".join(texts)
    assert any("现金占比约 40%" in text for text in texts)
    assert body["context"]["details"] == {"securities_account_id": "acc1"}


def test_suggestions_stock_use_score_and_user_holding(monkeypatch, app_and_client):
    _, client, _ = app_and_client
    today = _today_cst().strftime("%Y%m%d")
    dummy = {
        "stock_info": MemoryCollection(
            [{"symbol": "600114.SH", "name": "东睦股份"}]
        ),
        "stock_scores": MemoryCollection(
            [
                {
                    "symbol": "600114.SH",
                    "name": "东睦股份",
                    "score_date": today,
                    "composite_score": {"balanced": 52.69},
                    "overall_rating": "⚠️ 不推荐",
                    "technical_score": 42.0,
                    "fundamental_score": 56.3,
                    "money_flow_score": 48.0,
                    "recommendations": {"risk_level": "高风险"},
                }
            ]
        ),
        "trader_positions": MemoryCollection(
            [
                {
                    "user_id": "user-1",
                    "symbol": "600114.SH",
                    "qty": 1000,
                    "market_value": 20000,
                    "avg_price": 30,
                    "last_price": 21,
                    "unrealized_pnl_pct": -29.0,
                },
                {
                    "user_id": "someone-else",
                    "symbol": "600114.SH",
                    "qty": 999,
                    "market_value": 999999,
                    "avg_price": 1,
                    "last_price": 100,
                    "unrealized_pnl_pct": 9900.0,
                },
            ]
        ),
    }
    monkeypatch.setattr(assistant_bff, "_finance_collections", lambda: dummy)

    resp = client.get(
        "/api/assistant/suggestions?tab=stock-workbench&symbol=600114"
    )
    assert resp.status_code == 200
    texts = [s["text"] for s in resp.json()["suggestions"]]
    assert len(texts) == 4
    assert "综合评分 53 分" in texts[0] and "不推荐" in texts[0]
    assert any("技术面" in text for text in texts)
    assert any("你持有" in text and "浮亏约 29%" in text for text in texts)


def test_suggestions_watchlist_use_realtime_leader_and_laggard(
    monkeypatch, app_and_client
):
    _, client, _ = app_and_client
    today = _today_cst().strftime("%Y%m%d")
    dummy = {
        "user_watchlists": MemoryCollection(
            [
                {
                    "user_id": "user-1",
                    "symbols": ["600114.SH", "600389.SH", "000001.SZ"],
                }
            ]
        ),
        "stock_info": MemoryCollection(
            [
                {"symbol": "600114.SH", "name": "东睦股份"},
                {"symbol": "600389.SH", "name": "江山股份"},
                {"symbol": "000001.SZ", "name": "平安银行"},
            ]
        ),
    }
    extra = {
        "volume_price_realtime_latest": MemoryCollection(
            [
                {"symbol": "600114.SH", "pct_chg": 3.2, "trade_date": today},
                {"symbol": "600389.SH", "pct_chg": -4.1, "trade_date": today},
                {"symbol": "000001.SZ", "pct_chg": 0.4, "trade_date": today},
            ]
        )
    }
    monkeypatch.setattr(assistant_bff, "_finance_collections", lambda: dummy)
    monkeypatch.setattr(assistant_bff, "_suggestion_collections", lambda: extra)

    resp = client.get("/api/assistant/suggestions?tab=watchlist")
    assert resp.status_code == 200
    texts = [s["text"] for s in resp.json()["suggestions"]]
    assert len(texts) == 4
    assert "领涨" in texts[0] and "东睦股份" in texts[0]
    assert "领跌" in texts[1] and "江山股份" in texts[1]
    assert any("3 只" in text for text in texts)


def test_conversation_crud_is_user_scoped(memory_store, app_and_client):
    _, client, current = app_and_client

    created = client.post("/api/assistant/conversations", json={"title": "测试会话"})
    assert created.status_code == 200
    conv_id = created.json()["id"]
    assert created.json()["title"] == "测试会话"

    listed = client.get("/api/assistant/conversations")
    assert [c["id"] for c in listed.json()["conversations"]] == [conv_id]

    renamed = client.patch(f"/api/assistant/conversations/{conv_id}", json={"title": "改名"})
    assert renamed.status_code == 200
    assert renamed.json()["title"] == "改名"

    # another user cannot see / rename / delete it
    current["id"] = "user-2"
    assert client.get("/api/assistant/conversations").json()["conversations"] == []
    assert client.get(f"/api/assistant/conversations/{conv_id}").status_code == 404
    assert client.patch(f"/api/assistant/conversations/{conv_id}", json={"title": "x"}).status_code == 404
    assert client.delete(f"/api/assistant/conversations/{conv_id}").status_code == 404

    current["id"] = "user-1"
    deleted = client.delete(f"/api/assistant/conversations/{conv_id}")
    assert deleted.status_code == 200
    assert client.get(f"/api/assistant/conversations/{conv_id}").status_code == 404


def test_stream_persists_messages_and_sends_history(monkeypatch, memory_store, app_and_client):
    conversations, messages, preferences = memory_store
    _, client, _ = app_and_client
    captured_bodies = []

    monkeypatch.setattr(assistant_bff, "_ASSISTANT_BACKEND", "hermes")

    async def fake_stream(body):
        captured_bodies.append(body)
        yield {"type": "token", "content": "你好"}
        yield {"type": "token", "content": "，世界"}

    monkeypatch.setattr(assistant_bff, "_hermes_stream_deltas", fake_stream)

    resp = client.post(
        "/api/assistant/chat/stream",
        json={
            "message": "帮我看看东睦股份",
            "context": {"tab": "stock-workbench", "symbol": "600114", "name": "东睦股份"},
        },
    )
    assert resp.status_code == 200
    events = _parse_events(resp.text)
    types = [e if isinstance(e, str) else e["type"] for e in events]
    assert types[0] == "conv_id"
    assert "msg_id" in types
    assert "conv_title" in types
    assert types[-2:] == ["done", "__DONE__"]

    conv_id = events[0]["conversation_id"]
    assert assistant_chat.get_active_conversation_id(preferences, "user-1") == conv_id
    tokens = "".join(e["content"] for e in events if isinstance(e, dict) and e.get("type") == "token")
    assert tokens == "你好，世界"

    stored = messages.find({"conversation_id": conv_id})
    assert [m["role"] for m in stored] == ["user", "assistant"]
    assert stored[1]["content"] == "你好，世界"

    conv = conversations.find_one({"_id": conv_id})
    assert conv["title"].startswith("帮我看看东睦股份")
    assert conv["message_count"] == 2

    # system prompt carries page context, and messages carry the user turn
    first_messages = captured_bodies[0]["messages"]
    assert first_messages[0]["role"] == "system"
    assert "600114" in first_messages[0]["content"]
    assert first_messages[-1] == {"role": "user", "content": "帮我看看东睦股份"}

    # second turn reuses conversation and includes prior history
    resp2 = client.post(
        "/api/assistant/chat/stream",
        json={"message": "继续说", "conversation_id": conv_id},
    )
    assert resp2.status_code == 200
    second_messages = captured_bodies[1]["messages"]
    assert [m["role"] for m in second_messages] == [
        "system",
        "user",
        "assistant",
        "user",
    ]
    assert second_messages[2]["content"] == "你好，世界"

    detail = client.get(f"/api/assistant/conversations/{conv_id}").json()
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant", "user", "assistant"]


def test_stream_hermes_injects_page_summary(monkeypatch, memory_store, app_and_client):
    _, client, _ = app_and_client
    captured_bodies = []
    captured_context = {}

    monkeypatch.setattr(assistant_bff, "_ASSISTANT_BACKEND", "hermes")

    async def fake_summary(context, current_user):
        captured_context["context"] = context
        captured_context["user"] = current_user
        return "【当前页面实时摘要】\nMARKER-SUMMARY"

    async def fake_stream(body):
        captured_bodies.append(body)
        yield {"type": "token", "content": "ok"}

    monkeypatch.setattr(
        assistant_bff.assistant_page_summaries,
        "build_page_summary_fragment",
        fake_summary,
    )
    monkeypatch.setattr(assistant_bff, "_hermes_stream_deltas", fake_stream)

    resp = client.post(
        "/api/assistant/chat/stream",
        json={
            "message": "解释当前任务结果",
            "context": {
                "tab": "portfolio-research",
                "details": {"job_id": "job-1"},
            },
        },
    )
    assert resp.status_code == 200
    assert captured_context["user"]["id"] == "user-1"
    assert captured_context["context"]["details"] == {"job_id": "job-1"}
    system_content = captured_bodies[0]["messages"][0]["content"]
    assert "【当前页面上下文】" in system_content
    assert "MARKER-SUMMARY" in system_content
    assert system_content.index("【当前页面上下文】") < system_content.index(
        "MARKER-SUMMARY"
    )


def test_stream_unknown_conversation_returns_404(monkeypatch, memory_store, app_and_client):
    _, client, _ = app_and_client

    async def fake_stream(body):
        yield {"type": "token", "content": "x"}

    monkeypatch.setattr(assistant_bff, "_ASSISTANT_BACKEND", "hermes")
    monkeypatch.setattr(assistant_bff, "_hermes_stream_deltas", fake_stream)
    resp = client.post(
        "/api/assistant/chat/stream",
        json={"message": "hi", "conversation_id": "missing-id"},
    )
    assert resp.status_code == 404


def test_context_fragment_formats_known_tab():
    text = assistant_chat.context_fragment(
        {"tab": "limit-up-ladder", "symbol": "", "name": ""}
    )
    assert "连板天梯" in text
    assert "don't" not in text
    assert "不要编造" in text


def test_context_fragment_includes_profile_details_and_hint():
    text = assistant_chat.context_fragment(
        {
            "tab": "portfolio-research",
            "symbol": "",
            "name": "",
            "details": {
                "job_id": "job-123",
                "job_name": "测试任务\n第二行",
                "not_allowed": "should-drop",
            },
        }
    )
    assert "组合研究" in text
    assert "页面定位" in text
    assert "数据提示" in text
    assert '"job_id": "job-123"' in text
    assert "测试任务 第二行" in text
    assert "not_allowed" not in text
    assert "should-drop" not in text


def test_normalize_context_drops_unknown_or_nested_details():
    ctx = assistant_chat.normalize_context(
        {
            "tab": "model-training",
            "details": {
                "job_id": "job-9",
                "model_id": {"nested": "nope"},
                "evil": "nope",
            },
        }
    )
    assert ctx["details"] == {"job_id": "job-9"}
    assert "evil" not in ctx["details"]


def test_all_page_profiles_generate_context_and_suggestions():
    from services import assistant_pages

    for tab in assistant_pages.all_tab_ids():
        text = assistant_chat.context_fragment({"tab": tab})
        assert "【当前页面上下文】" in text
        assert "页面定位" in text
        items = assistant_chat.build_suggestions(tab=tab)
        assert 3 <= len(items) <= 4
        assert all(item["id"] and item["text"] for item in items)


# ── DSH tenant assistant (Plan A) ───────────────────────────────────────────


def test_dsh_status_reports_entitlement_state(monkeypatch, app_and_client):
    _, client, _ = app_and_client
    monkeypatch.setattr(assistant_bff, "_ASSISTANT_BACKEND", "dsh")

    async def fake_request(method, path, *, params=None, json_body=None):
        assert method == "GET"
        assert path == "/internal/assistant/status"
        assert params == {"username": "alice"}
        return 200, {
            "ok": True,
            "supported": False,
            "available": False,
            "entitled": False,
            "initialized": False,
            "running": False,
            "reason": "not_entitled",
            "message": "当前账号暂未开通「问小悟」使用权，请联系管理员。",
        }

    monkeypatch.setattr(assistant_bff, "_dsh_request_json", fake_request)
    resp = client.get("/api/assistant/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["backend"] == "dsh"
    assert body["supported"] is False
    assert body["available"] is False
    assert body["reason"] == "not_entitled"
    assert "「问小悟」" in body["message"] and "尚未开通" in body["message"]


def test_dsh_status_message_uses_reason_copy_not_upstream_wording(monkeypatch, app_and_client):
    """Orchestrator still returns legacy DSH wording; the BFF must localize it."""
    _, client, _ = app_and_client
    monkeypatch.setattr(assistant_bff, "_ASSISTANT_BACKEND", "dsh")

    async def fake_request(method, path, *, params=None, json_body=None):
        return 200, {
            "ok": True,
            "supported": False,
            "available": False,
            "entitled": False,
            "initialized": False,
            "running": False,
            "reason": "not_entitled",
            "message": "当前账号暂未开通 DSH 使用权，暂不支持「问小悟」。",
        }

    monkeypatch.setattr(assistant_bff, "_dsh_request_json", fake_request)
    body = client.get("/api/assistant/status").json()
    assert body["message"] == "「问小悟」尚未开通。"
    assert "DSH" not in body["message"]


def test_dsh_status_unreachable_is_reported(monkeypatch, app_and_client):
    _, client, _ = app_and_client
    monkeypatch.setattr(assistant_bff, "_ASSISTANT_BACKEND", "dsh")
    monkeypatch.setattr(assistant_bff, "_DSH_ASSISTANT_KEY", "secret")

    async def fake_request(method, path, *, params=None, json_body=None):
        return 503, {"ok": False, "error": "dsh_unreachable", "message": "boom"}

    monkeypatch.setattr(assistant_bff, "_dsh_request_json", fake_request)
    body = client.get("/api/assistant/status").json()
    assert body["supported"] is False
    assert body["available"] is False
    assert body["reason"] == "dsh_unreachable"
    assert "无法连接「问小悟」" in body["message"]


def test_dsh_chat_binds_session_and_streams_done_answer(
    monkeypatch, memory_store, app_and_client
):
    conversations, messages, preferences = memory_store
    _, client, _ = app_and_client
    monkeypatch.setattr(assistant_bff, "_ASSISTANT_BACKEND", "dsh")
    calls = []

    async def fake_events(
        username, message, *, session_id="", request_id="", client_time_zone=""
    ):
        calls.append(
            {
                "username": username,
                "message": message,
                "session_id": session_id,
                "request_id": request_id,
                "client_time_zone": client_time_zone,
            }
        )
        yield {"type": "session", "session_id": "dsh-session-1"}
        yield {"type": "title", "title": "东睦股份观察"}
        yield {"type": "token", "content": "你好"}
        yield {"type": "token", "content": "！"}
        yield {
            "type": "done",
            "session_id": "dsh-session-1",
            "answer": "你好！",
            "title": "东睦股份观察",
        }

    monkeypatch.setattr(assistant_bff, "_dsh_stream_events", fake_events)
    resp = client.post(
        "/api/assistant/chat/stream",
        json={
            "message": "帮我看看东睦股份",
            "context": {
                "tab": "stock-workbench",
                "symbol": "600114",
                "name": "东睦股份",
            },
            "client_time_zone": "Asia/Shanghai",
        },
    )
    assert resp.status_code == 200
    events = _parse_events(resp.text)
    conv_id = events[0]["conversation_id"]
    tokens = "".join(
        e["content"] for e in events if isinstance(e, dict) and e.get("type") == "token"
    )
    assert tokens == "你好！"
    done = [e for e in events if isinstance(e, dict) and e.get("type") == "done"][-1]
    assert done["conversation_id"] == conv_id
    assert done["answer"] == "你好！"

    first_call = calls[0]
    assert first_call["username"] == "alice"
    assert first_call["session_id"] == ""
    assert first_call["client_time_zone"] == "Asia/Shanghai"
    assert "帮我看看东睦股份" in first_call["message"]
    assert "600114" in first_call["message"]
    assert "量化交易看板内置的 AI 助手" not in first_call["message"]

    conv = conversations.find_one({"_id": conv_id})
    assert conv["dsh_session_id"] == "dsh-session-1"
    assert conv["title"] == "东睦股份观察"
    stored = messages.find({"conversation_id": conv_id})
    assert [m["role"] for m in stored] == ["user", "assistant"]
    assert stored[1]["content"] == "你好！"

    resp2 = client.post(
        "/api/assistant/chat/stream",
        json={"message": "继续说", "conversation_id": conv_id},
    )
    assert resp2.status_code == 200
    assert calls[1]["session_id"] == "dsh-session-1"
    assert conversations.find_one({"_id": conv_id})["message_count"] == 4


def test_dsh_chat_prefixes_legacy_history_for_unmapped_conversation(
    monkeypatch, memory_store, app_and_client
):
    conversations, messages, preferences = memory_store
    _, client, _ = app_and_client
    monkeypatch.setattr(assistant_bff, "_ASSISTANT_BACKEND", "dsh")
    conv = assistant_chat.create_conversation(conversations, "user-1", title="旧会话")
    assistant_chat.add_message(
        messages, conversations, "user-1", conv["id"], "user", "旧问题"
    )
    assistant_chat.add_message(
        messages, conversations, "user-1", conv["id"], "assistant", "旧回答"
    )
    captured = []

    async def fake_events(
        username, message, *, session_id="", request_id="", client_time_zone=""
    ):
        captured.append((session_id, message))
        yield {"type": "session", "session_id": "dsh-session-legacy"}
        yield {"type": "done", "session_id": "dsh-session-legacy", "answer": "新回答"}

    monkeypatch.setattr(assistant_bff, "_dsh_stream_events", fake_events)
    resp = client.post(
        "/api/assistant/chat/stream",
        json={"message": "接着问", "conversation_id": conv["id"]},
    )
    assert resp.status_code == 200
    assert captured[0][0] == ""
    assert "旧问题" in captured[0][1]
    assert "旧回答" in captured[0][1]
    assert "接着问" in captured[0][1]
    assert (
        conversations.find_one({"_id": conv["id"]})["dsh_session_id"]
        == "dsh-session-legacy"
    )


def test_dsh_chat_maps_entitlement_error(monkeypatch, memory_store, app_and_client):
    _, messages, _ = memory_store
    _, client, _ = app_and_client
    monkeypatch.setattr(assistant_bff, "_ASSISTANT_BACKEND", "dsh")

    async def fake_events(
        username, message, *, session_id="", request_id="", client_time_zone=""
    ):
        yield {
            "type": "error",
            "code": "not_entitled",
            "message": "not_entitled",
        }

    monkeypatch.setattr(assistant_bff, "_dsh_stream_events", fake_events)
    resp = client.post("/api/assistant/chat/stream", json={"message": "hi"})
    events = _parse_events(resp.text)
    err = [e for e in events if isinstance(e, dict) and e.get("type") == "error"][0]
    assert err["code"] == "not_entitled"
    assert "「问小悟」" in err["message"] and "尚未开通" in err["message"]
    stored = [d for d in messages.docs if d.get("role") == "assistant"]
    assert stored == []


def test_dsh_conversations_merge_native_sessions(monkeypatch, memory_store, app_and_client):
    conversations, _, _ = memory_store
    _, client, _ = app_and_client
    monkeypatch.setattr(assistant_bff, "_ASSISTANT_BACKEND", "dsh")
    mapped = assistant_chat.create_conversation(
        conversations,
        "user-1",
        title="本地标题",
        conversation_id="local-mapped",
        dsh_session_id="s1",
    )
    assert mapped["dsh_session_id"] == "s1"
    assistant_chat.create_conversation(
        conversations, "user-1", title="迁移前旧会话", conversation_id="legacy"
    )

    async def fake_list(username):
        assert username == "alice"
        return True, [
            {
                "session_id": "s1",
                "title": "DSH 标题一",
                "updated_at": "2026-12-22T10:00:00+00:00",
            },
            {
                "session_id": "s2",
                "title": "DSH 原生会话",
                "updated_at": "2026-12-22T11:00:00+00:00",
            },
            {
                "session_id": "s-archived",
                "title": "",
                "updated_at": "2026-12-22T09:00:00+00:00",
            },
        ]

    monkeypatch.setattr(assistant_bff, "_dsh_list_sessions", fake_list)
    resp = client.get("/api/assistant/conversations")
    items = resp.json()["conversations"]
    by_id = {c["id"]: c for c in items}
    assert set(by_id) == {"local-mapped", "legacy", "dsh:s2", "dsh:s-archived"}
    assert by_id["local-mapped"]["title"] == "DSH 标题一"
    assert by_id["dsh:s2"]["title"] == "DSH 原生会话"
    assert by_id["dsh:s-archived"]["title"] == "新对话"

    async def fake_list_archived(username):
        return True, [
            {
                "session_id": "s2",
                "title": "DSH 原生会话",
                "updated_at": "2026-12-22T11:00:00+00:00",
            }
        ]

    monkeypatch.setattr(assistant_bff, "_dsh_list_sessions", fake_list_archived)
    items2 = client.get("/api/assistant/conversations").json()["conversations"]
    ids2 = {c["id"] for c in items2}
    assert "local-mapped" not in ids2  # archived/deleted in DSH
    assert "legacy" in ids2
    assert "dsh:s2" in ids2


def test_dsh_native_conversation_detail_and_mutations(
    monkeypatch, memory_store, app_and_client
):
    _, client, _ = app_and_client
    monkeypatch.setattr(assistant_bff, "_ASSISTANT_BACKEND", "dsh")
    calls = []

    async def fake_get(username, session_id):
        return 200, {
            "session_id": session_id,
            "title": "DSH 原生会话",
            "created_at": "2026-12-22T10:00:00+00:00",
            "updated_at": "2026-12-22T10:05:00+00:00",
            "message_count": 2,
            "messages": [
                {
                    "id": "u:1",
                    "role": "user",
                    "content": "今日天梯怎么看？",
                    "created_at": "2026-12-22T10:00:00+00:00",
                },
                {
                    "id": "a:2",
                    "role": "assistant",
                    "content": "核心分歧在...",
                    "created_at": "2026-12-22T10:05:00+00:00",
                },
            ],
        }, None

    async def fake_rename(username, session_id, title):
        calls.append(("rename", username, session_id, title))
        return 200, {"ok": True, "title": title}

    async def fake_archive(username, session_id):
        calls.append(("archive", username, session_id))
        return 200, {"ok": True}

    monkeypatch.setattr(assistant_bff, "_dsh_get_session", fake_get)
    monkeypatch.setattr(assistant_bff, "_dsh_rename_session", fake_rename)
    monkeypatch.setattr(assistant_bff, "_dsh_archive_session", fake_archive)

    detail = client.get("/api/assistant/conversations/dsh:s2")
    assert detail.status_code == 200
    body = detail.json()
    assert body["id"] == "dsh:s2"
    assert body["dsh_session_id"] == "s2"
    assert [m["content"] for m in body["messages"]] == ["今日天梯怎么看？", "核心分歧在..."]

    renamed = client.patch(
        "/api/assistant/conversations/dsh:s2", json={"title": "新标题"}
    )
    assert renamed.status_code == 200
    assert renamed.json()["title"] == "新标题"
    deleted = client.delete("/api/assistant/conversations/dsh:s2")
    assert deleted.status_code == 200
    assert calls == [
        ("rename", "alice", "s2", "新标题"),
        ("archive", "alice", "s2"),
    ]


def test_active_conversation_roundtrip_scoped_and_delete_clears(
    memory_store, app_and_client
):
    conversations, _, preferences = memory_store
    _, client, current = app_and_client

    assert client.get("/api/assistant/active-conversation").json() == {
        "conversation_id": None,
        "stale": False,
    }

    created = client.post("/api/assistant/conversations", json={"title": "会话一"})
    conv_id = created.json()["id"]
    saved = client.put(
        "/api/assistant/active-conversation", json={"conversation_id": conv_id}
    )
    assert saved.status_code == 200
    assert saved.json()["conversation_id"] == conv_id
    assert client.get("/api/assistant/active-conversation").json() == {
        "conversation_id": conv_id,
        "stale": False,
    }

    current["id"] = "user-2"
    assert client.get("/api/assistant/active-conversation").json() == {
        "conversation_id": None,
        "stale": False,
    }
    assert client.put(
        "/api/assistant/active-conversation", json={"conversation_id": conv_id}
    ).status_code == 404
    current["id"] = "user-1"

    cleared = client.put(
        "/api/assistant/active-conversation", json={"conversation_id": None}
    )
    assert cleared.status_code == 200
    assert cleared.json()["conversation_id"] is None

    client.put("/api/assistant/active-conversation", json={"conversation_id": conv_id})
    assert client.delete(f"/api/assistant/conversations/{conv_id}").status_code == 200
    assert assistant_chat.get_active_conversation_id(preferences, "user-1") == ""


def test_active_conversation_marks_stale_when_local_missing(
    memory_store, app_and_client
):
    _, _, preferences = memory_store
    _, client, _ = app_and_client
    assistant_chat.set_active_conversation_id(preferences, "user-1", "missing-id")

    body = client.get("/api/assistant/active-conversation").json()
    assert body == {"conversation_id": None, "stale": True}
    assert assistant_chat.get_active_conversation_id(preferences, "user-1") == ""


def test_active_dsh_native_checks_authoritative_list_when_available(
    monkeypatch, memory_store, app_and_client
):
    _, _, preferences = memory_store
    _, client, _ = app_and_client
    monkeypatch.setattr(assistant_bff, "_ASSISTANT_BACKEND", "dsh")
    assistant_chat.set_active_conversation_id(preferences, "user-1", "dsh:s-gone")

    async def fake_list(username):
        assert username == "alice"
        return True, [{"session_id": "s-other"}]

    monkeypatch.setattr(assistant_bff, "_dsh_list_sessions", fake_list)
    assert client.get("/api/assistant/active-conversation").json() == {
        "conversation_id": None,
        "stale": True,
    }

    # A stopped/unreachable workspace is inconclusive; keep the preference.
    assistant_chat.set_active_conversation_id(preferences, "user-1", "dsh:s2")

    async def fake_list_stopped(username):
        return False, []

    monkeypatch.setattr(assistant_bff, "_dsh_list_sessions", fake_list_stopped)
    assert client.get("/api/assistant/active-conversation").json() == {
        "conversation_id": "dsh:s2",
        "stale": False,
    }

    saved = client.put(
        "/api/assistant/active-conversation", json={"conversation_id": "dsh:s3"}
    )
    assert saved.status_code == 200
    assert saved.json()["conversation_id"] == "dsh:s3"
    assert client.put(
        "/api/assistant/active-conversation", json={"conversation_id": "dsh:"}
    ).status_code == 400


def test_provision_signs_user_token_and_posts_to_orchestrator(monkeypatch, app_and_client):
    _, client, _ = app_and_client
    monkeypatch.setattr(assistant_bff, "_ASSISTANT_BACKEND", "dsh")
    captured = {}

    async def fake_request(method, path, *, params=None, json_body=None):
        captured["method"] = method
        captured["path"] = path
        captured["body"] = json_body
        return 200, {"ok": True, "status": {"available": True, "reason": None}}

    monkeypatch.setattr(assistant_bff, "_dsh_request_json", fake_request)
    monkeypatch.setattr(
        assistant_bff,
        "create_access_token",
        lambda data, expires_delta=None: f"token:{data['sub']}",
    )
    resp = client.post("/api/assistant/provision")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["status"]["available"] is True
    assert captured["method"] == "POST"
    assert captured["path"] == "/internal/assistant/provision"
    assert captured["body"]["username"] == "alice"
    assert captured["body"]["userToken"] == "token:alice"


def test_provision_maps_not_entitled_error(monkeypatch, app_and_client):
    _, client, _ = app_and_client
    monkeypatch.setattr(assistant_bff, "_ASSISTANT_BACKEND", "dsh")

    async def fake_request(method, path, *, params=None, json_body=None):
        return 403, {"ok": False, "error": "not_entitled", "message": "not entitled"}

    monkeypatch.setattr(assistant_bff, "_dsh_request_json", fake_request)
    monkeypatch.setattr(assistant_bff, "create_access_token", lambda data, expires_delta=None: "t")
    body = client.post("/api/assistant/provision").json()
    assert body["ok"] is False
    assert body["error"] == "not_entitled"
    assert "「问小悟」" in body["message"] and "尚未开通" in body["message"]


def test_provision_skipped_on_hermes_backend(monkeypatch, app_and_client):
    _, client, _ = app_and_client
    monkeypatch.setattr(assistant_bff, "_ASSISTANT_BACKEND", "hermes")
    body = client.post("/api/assistant/provision").json()
    assert body == {"ok": True, "skipped": True, "reason": "hermes"}


def _module_cols(monkeypatch, *, entitlements=None, pending=False):
    users = MemoryCollection([{"username": "alice", "entitlements": entitlements or []}])
    requests = MemoryCollection(
        [{"username": "alice", "module_key": "assistant", "status": "pending"}] if pending else []
    )
    monkeypatch.setattr(
        assistant_bff,
        "_finance_collections",
        lambda: {"users": users, "module_requests": requests},
    )
    return users, requests


def _not_entitled_status(monkeypatch):
    monkeypatch.setattr(assistant_bff, "_ASSISTANT_BACKEND", "dsh")

    async def fake_request(method, path, *, params=None, json_body=None):
        return 200, {"ok": True, "supported": False, "available": False,
                     "entitled": False, "initialized": False, "running": False,
                     "reason": "not_entitled", "message": ""}

    monkeypatch.setattr(assistant_bff, "_dsh_request_json", fake_request)


def test_status_reports_assistant_module_can_request(monkeypatch, app_and_client):
    _, client, _ = app_and_client
    _module_cols(monkeypatch)
    _not_entitled_status(monkeypatch)
    module = client.get("/api/assistant/status").json()["module"]
    assert module["key"] == "assistant"
    assert module["granted"] is False
    assert module["can_request"] is True
    assert module["pending_request"] is False


def test_status_reports_pending_module_request(monkeypatch, app_and_client):
    _, client, _ = app_and_client
    _module_cols(monkeypatch, pending=True)
    _not_entitled_status(monkeypatch)
    module = client.get("/api/assistant/status").json()["module"]
    assert module["pending_request"] is True
    assert module["can_request"] is True


def test_status_reports_granted_module(monkeypatch, app_and_client):
    _, client, _ = app_and_client
    _module_cols(monkeypatch, entitlements=["assistant"])
    _not_entitled_status(monkeypatch)
    module = client.get("/api/assistant/status").json()["module"]
    assert module["granted"] is True
    assert module["can_request"] is False


def test_status_survives_module_lookup_failure(monkeypatch, app_and_client):
    _, client, _ = app_and_client

    def boom():
        raise RuntimeError("mongo down")

    monkeypatch.setattr(assistant_bff, "_finance_collections", lambda: boom())
    _not_entitled_status(monkeypatch)
    body = client.get("/api/assistant/status").json()
    assert body["reason"] == "not_entitled"
    assert body["module"]["granted"] is False
    assert body["module"]["can_request"] is False
