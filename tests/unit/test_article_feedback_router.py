"""Unit tests for the public article-feedback router (collect-only)."""

from datetime import datetime, timezone

import pytest
from bson import ObjectId
from fastapi import FastAPI
from fastapi.testclient import TestClient

from auth import get_current_admin_user
from routers import article_feedback


class _Result:
    def __init__(self, inserted_id=None, matched_count=1):
        self.inserted_id = inserted_id
        self.matched_count = matched_count


class _Coll:
    def __init__(self, docs=None):
        self.docs = list(docs or [])

    def find(self, query=None):
        query = query or {}
        return [d for d in self.docs if all(d.get(k) == v for k, v in query.items())]

    def insert_one(self, doc):
        doc = dict(doc)
        doc.setdefault("_id", ObjectId())
        self.docs.append(doc)
        return _Result(inserted_id=doc["_id"])

    def update_one(self, query, update):
        for doc in self.docs:
            if doc.get("_id") == query.get("_id"):
                doc.update(update.get("$set", {}))
                return _Result(matched_count=1)
        return _Result(matched_count=0)


@pytest.fixture(autouse=True)
def _reset_limiter():
    article_feedback._reset_rate_limit()
    yield
    article_feedback._reset_rate_limit()


def _collections():
    return {
        "article_feedback": _Coll(),
        "users": _Coll(
            [
                {"_id": ObjectId(), "username": "admin", "is_admin": True, "is_active": True},
                {"_id": ObjectId(), "username": "u1", "is_admin": False, "is_active": True},
            ]
        ),
        "notifications": _Coll(),
    }


def _client(monkeypatch, collections, admin=True):
    monkeypatch.setattr(article_feedback, "get_db_collections", lambda: collections)
    app = FastAPI()
    app.include_router(article_feedback.router, prefix="/api")
    app.include_router(article_feedback.admin_router, prefix="/api")
    if admin:
        app.dependency_overrides[get_current_admin_user] = lambda: {
            "id": "admin",
            "username": "admin",
            "is_admin": True,
        }
    return TestClient(app)


@pytest.mark.unit
def test_submit_stores_feedback_and_notifies_admins(monkeypatch):
    collections = _collections()
    client = _client(monkeypatch, collections)

    res = client.post(
        "/api/articles/feedback",
        json={
            "slug": "national-team",
            "content": "  文中的份额口径是只算 ETF 吗？  ",
            "name": " 小王 ",
            "contact": "a@example.com",
            "page_url": "/articles/national-team/",
        },
        headers={"X-Real-IP": "203.0.113.7", "User-Agent": "pytest"},
    )

    assert res.status_code == 200
    assert res.json()["success"] is True

    stored = collections["article_feedback"].docs
    assert len(stored) == 1
    doc = stored[0]
    assert doc["slug"] == "national-team"
    assert doc["content"] == "文中的份额口径是只算 ETF 吗？"
    assert doc["name"] == "小王"
    assert doc["contact"] == "a@example.com"
    assert doc["status"] == "new"
    assert doc["public"] is False
    assert isinstance(doc["created_at"], datetime) and doc["created_at"].tzinfo is not None
    assert "203.0.113.7" not in repr(doc)  # raw IP is not stored, only a hash

    notes = collections["notifications"].docs
    assert len(notes) == 1  # only the active admin, not the regular user
    assert notes[0]["type"] == "article_feedback"
    assert notes[0]["title"] == "新的文章留言"
    assert "national-team" in notes[0]["message"]
    assert "文中的份额口径" in notes[0]["message"]
    assert notes[0]["is_read"] is False


@pytest.mark.unit
def test_honeypot_accepts_silently_without_storing(monkeypatch):
    collections = _collections()
    client = _client(monkeypatch, collections)

    res = client.post(
        "/api/articles/feedback",
        json={
            "slug": "national-team",
            "content": "buy cheap watches",
            "website": "http://spam.example",
        },
    )

    assert res.status_code == 200
    assert res.json()["success"] is True
    assert collections["article_feedback"].docs == []
    assert collections["notifications"].docs == []


@pytest.mark.unit
@pytest.mark.parametrize(
    "payload",
    [
        {"slug": "national-team", "content": "   "},
        {"slug": "../etc/passwd", "content": "hi"},
        {"slug": "national-team", "content": "x" * 2001},
        {"slug": "national-team"},
    ],
)
def test_invalid_payload_rejected(monkeypatch, payload):
    collections = _collections()
    client = _client(monkeypatch, collections)

    res = client.post("/api/articles/feedback", json=payload)

    assert res.status_code == 422
    assert collections["article_feedback"].docs == []


@pytest.mark.unit
def test_rate_limit_per_ip(monkeypatch):
    collections = _collections()
    client = _client(monkeypatch, collections)
    payload = {"slug": "national-team", "content": "问题"}

    for _ in range(article_feedback.RATE_LIMIT):
        res = client.post("/api/articles/feedback", json=payload, headers={"X-Real-IP": "198.51.100.1"})
        assert res.status_code == 200

    res = client.post("/api/articles/feedback", json=payload, headers={"X-Real-IP": "198.51.100.1"})
    assert res.status_code == 429

    # A different IP is unaffected.
    res = client.post("/api/articles/feedback", json=payload, headers={"X-Real-IP": "198.51.100.2"})
    assert res.status_code == 200


@pytest.mark.unit
def test_admin_list_requires_admin(monkeypatch):
    collections = _collections()
    client = _client(monkeypatch, collections, admin=False)

    res = client.get("/api/admin/article-feedback")

    assert res.status_code in (401, 403)


@pytest.mark.unit
def test_admin_list_and_status_update(monkeypatch):
    collections = _collections()
    client = _client(monkeypatch, collections)

    for index in range(2):
        client.post(
            "/api/articles/feedback",
            json={"slug": "national-team", "content": f"问题 {index}"},
            headers={"X-Real-IP": f"203.0.113.{index + 1}"},
        )
    collections["article_feedback"].docs[0]["created_at"] = datetime(2026, 12, 1, tzinfo=timezone.utc)
    collections["article_feedback"].docs[1]["created_at"] = datetime(2026, 12, 2, tzinfo=timezone.utc)

    res = client.get("/api/admin/article-feedback")
    assert res.status_code == 200
    items = res.json()["data"]["items"]
    assert [item["content"] for item in items] == ["问题 1", "问题 0"]
    assert res.json()["data"]["total"] == 2

    feedback_id = items[0]["id"]
    res = client.patch(f"/api/admin/article-feedback/{feedback_id}", json={"status": "read"})
    assert res.status_code == 200
    assert collections["article_feedback"].docs[1]["status"] == "read"

    res = client.get("/api/admin/article-feedback", params={"status": "read"})
    assert [item["id"] for item in res.json()["data"]["items"]] == [feedback_id]

    res = client.patch("/api/admin/article-feedback/not-an-id", json={"status": "read"})
    assert res.status_code == 404
