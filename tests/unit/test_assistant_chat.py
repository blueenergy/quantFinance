"""Unit tests for in-page assistant persistence, suggestions and streaming."""

from __future__ import annotations

import json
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

    def find(self, query=None, projection=None):
        return [dict(d) for d in self.docs if self._matches(d, query)]

    def find_one(self, query=None, projection=None):
        for d in self.docs:
            if self._matches(d, query):
                return dict(d)
        return None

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
    monkeypatch.setattr(
        assistant_bff, "_chat_collections", lambda: (conversations, messages)
    )
    return conversations, messages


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
    conversations, messages = memory_store
    _, client, _ = app_and_client
    captured_bodies = []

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


def test_stream_unknown_conversation_returns_404(monkeypatch, memory_store, app_and_client):
    _, client, _ = app_and_client

    async def fake_stream(body):
        yield {"type": "token", "content": "x"}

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
