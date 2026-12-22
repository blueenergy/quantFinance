"""Tests for admin LLM token usage aggregation endpoint."""

from datetime import datetime

import pytest
from bson import ObjectId

from routers import admin


class _FakeUsersCollection:
    def __init__(self, docs):
        self.docs = docs

    def find(self, query=None, projection=None):
        return list(self.docs)


class _FakeTasksCollection:
    def __init__(self, facet):
        self.facet = facet
        self.pipelines = []

    def aggregate(self, pipeline):
        self.pipelines.append(pipeline)
        return [self.facet]


def _setup(monkeypatch, facet, users):
    tasks = _FakeTasksCollection(facet)
    fake_collections = {
        "users": _FakeUsersCollection(users),
        "analysis_tasks": tasks,
    }
    monkeypatch.setattr(admin, "get_db_collections", lambda: fake_collections)
    monkeypatch.setattr(admin, "log_admin_action", lambda *args, **kwargs: None)
    admin._llm_token_usage_cache.clear()
    return tasks


@pytest.mark.unit
def test_llm_token_usage_merges_user_ids_and_accounts(client, monkeypatch):
    admin_id = "6a5122cb2703714b7ba223bf"
    blue_id = "6a563b1b433b707247eca2d0"
    users = [
        {"_id": admin_id, "username": "shuyolin"},
        {"_id": blue_id, "username": "blue_energy"},
    ]
    facet = {
        "by_user": [
            {
                "_id": blue_id,
                "tasks": 2,
                "calls": 3,
                "prompt_tokens": 100,
                "completion_tokens": 200,
                "total_tokens": 300,
                "last_used_at": datetime(2026, 12, 21, 10, 0),
            },
            {
                "_id": "blue_energy",
                "tasks": 1,
                "calls": 1,
                "prompt_tokens": 10,
                "completion_tokens": 20,
                "total_tokens": 30,
                "last_used_at": datetime(2026, 12, 22, 9, 0),
            },
            {
                "_id": "system",
                "tasks": 10,
                "calls": 12,
                "prompt_tokens": 1000,
                "completion_tokens": 2000,
                "total_tokens": 3000,
                "last_used_at": datetime(2026, 12, 20, 8, 0),
            },
        ],
        "by_account": [
            {
                "_id": {
                    "user": blue_id,
                    "provider": "deepseek",
                    "model": "deepseek-v4-flash",
                    "source": "platform_default",
                    "owner": admin_id,
                },
                "tasks": 2,
                "calls": 3,
                "prompt_tokens": 100,
                "completion_tokens": 200,
                "total_tokens": 300,
            },
            {
                "_id": {
                    "user": "blue_energy",
                    "provider": "七牛云",
                    "model": "deepseek/deepseek-v4.1-flash-1214",
                    "source": "user_active_config",
                    "owner": blue_id,
                },
                "tasks": 1,
                "calls": 1,
                "prompt_tokens": 10,
                "completion_tokens": 20,
                "total_tokens": 30,
            },
        ],
    }
    _setup(monkeypatch, facet, users)
    client.app.dependency_overrides[admin.get_current_admin_user] = lambda: {
        "id": "admin1",
        "username": "admin",
    }

    resp = client.get("/api/admin/llm-token-usage?days=30")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["success"] is True
    data = body["data"]

    assert data["summary"]["total_tokens"] == 3330
    assert data["summary"]["calls"] == 16
    assert data["summary"]["tasks"] == 13
    assert data["summary"]["active_users"] == 1

    rows = {r["username"]: r for r in data["rows"]}
    assert list(rows.keys()) == ["system", "blue_energy"]
    blue = rows["blue_energy"]
    assert blue["user_id"] == blue_id
    assert blue["tasks"] == 3
    assert blue["calls"] == 4
    assert blue["prompt_tokens"] == 110
    assert blue["completion_tokens"] == 220
    assert blue["total_tokens"] == 330
    assert blue["last_used_at"] == "2026-12-22 09:00:00"
    assert blue["share_pct"] == pytest.approx(9.91, abs=0.01)
    assert len(blue["accounts"]) == 2
    assert blue["accounts"][0]["total_tokens"] == 300
    assert blue["accounts"][0]["credential_owner"] == "shuyolin"
    assert blue["accounts"][1]["credential_source"] == "user_active_config"

    system = rows["system"]
    assert system["user_id"] is None
    assert system["accounts"] == []

    client.app.dependency_overrides.pop(admin.get_current_admin_user, None)
    admin._llm_token_usage_cache.clear()


@pytest.mark.unit
def test_llm_token_usage_date_filters_build_objectid_bounds(client, monkeypatch):
    tasks = _setup(monkeypatch, {"by_user": [], "by_account": []}, [])
    client.app.dependency_overrides[admin.get_current_admin_user] = lambda: {
        "id": "admin1",
        "username": "admin",
    }

    resp = client.get("/api/admin/llm-token-usage?days=7")
    assert resp.status_code == 200, resp.text
    match = tasks.pipelines[-1][0]["$match"]
    assert match["llm_audit.llm_calls"] == {"$gt": 0}
    assert "$gte" in match["_id"]
    assert isinstance(match["_id"]["$gte"], ObjectId)
    assert "$lt" not in match["_id"]

    admin._llm_token_usage_cache.clear()
    resp = client.get("/api/admin/llm-token-usage?days=0")
    assert resp.status_code == 200, resp.text
    match_all = tasks.pipelines[-1][0]["$match"]
    assert "_id" not in match_all

    admin._llm_token_usage_cache.clear()
    resp = client.get(
        "/api/admin/llm-token-usage?start_date=2026-12-01&end_date=2026-12-31"
    )
    assert resp.status_code == 200, resp.text
    match_range = tasks.pipelines[-1][0]["$match"]
    assert "$gte" in match_range["_id"] and "$lt" in match_range["_id"]
    summary = resp.json()["data"]["summary"]
    assert summary["start_date"] == "2026-12-01"
    assert summary["end_date"] == "2026-12-31"

    admin._llm_token_usage_cache.clear()
    resp = client.get("/api/admin/llm-token-usage?start_date=2026-13-01")
    assert resp.status_code == 400

    client.app.dependency_overrides.pop(admin.get_current_admin_user, None)
    admin._llm_token_usage_cache.clear()


@pytest.mark.unit
def test_llm_token_usage_requires_admin(client):
    resp = client.get("/api/admin/llm-token-usage")
    assert resp.status_code in (401, 403)
