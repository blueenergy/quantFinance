"""Unit tests for the DSH analysis-sessions read API."""

from bson import ObjectId
from fastapi.testclient import TestClient

import main
from auth import get_current_active_user
from routers import analysis_sessions as mod


class _Cursor(list):
    def sort(self, *args, **kwargs):
        return self

    def limit(self, n):
        return _Cursor(self[:n])


class _Coll:
    def __init__(self, docs):
        self.docs = docs

    def _match(self, doc, query):
        for key, expected in query.items():
            actual = doc.get(key)
            if isinstance(expected, dict) and "$in" in expected:
                if actual not in expected["$in"]:
                    return False
            elif key == "_id":
                if str(actual) != str(expected):
                    return False
            elif actual != expected:
                return False
        return True

    def find(self, query, projection=None):
        return _Cursor([doc for doc in self.docs if self._match(doc, query)])

    def find_one(self, query):
        for doc in self.docs:
            if self._match(doc, query):
                return doc
        return None


def _docs():
    return [
        {
            "_id": ObjectId(),
            "user_id": "u1",
            "symbol": "600114.SH",
            "stock_name": "东睦股份",
            "as_of": "20261204",
            "verdict": "偏空",
            "confidence": "medium",
            "summary": "s1",
            "source": "dsh",
            "created_at": None,
            "imported_at": None,
            "memo": {"summary": "s1"},
            "artifact_path": "v/x.json",
        },
        {
            "_id": ObjectId(),
            "user_id": "u2",
            "symbol": "600519.SH",
            "summary": "s2",
            "verdict": "偏多",
            "source": "dsh",
            "created_at": None,
            "imported_at": None,
            "memo": {"summary": "s2"},
        },
    ]


def _client(monkeypatch, user):
    docs = _docs()
    monkeypatch.setattr(
        mod, "get_analyzer_db", lambda: {"analysis_sessions": _Coll(docs)}
    )
    main.app.dependency_overrides[get_current_active_user] = lambda: user
    return TestClient(main.app), docs


def test_list_only_current_user(monkeypatch):
    client, _ = _client(monkeypatch, {"id": "u1", "username": "blue_energy"})
    try:
        response = client.get("/api/analysis-sessions")
        assert response.status_code == 200
        body = response.json()
        assert body["success"] is True
        assert [item["symbol"] for item in body["items"]] == ["600114.SH"]
        assert body["items"][0]["is_head"] is True
        assert body["items"][0]["thesis_status"] == "active"
    finally:
        main.app.dependency_overrides.clear()


def test_list_symbol_variants(monkeypatch):
    client, _ = _client(monkeypatch, {"id": "u1"})
    try:
        response = client.get("/api/analysis-sessions?symbol=600114")
        assert response.status_code == 200
        assert len(response.json()["items"]) == 1
    finally:
        main.app.dependency_overrides.clear()


def test_detail_owner_and_forbidden(monkeypatch):
    client, docs = _client(monkeypatch, {"id": "u1"})
    try:
        own = client.get(f"/api/analysis-sessions/{docs[0]['_id']}")
        assert own.status_code == 200
        assert own.json()["session"]["memo"]["summary"] == "s1"

        other = client.get(f"/api/analysis-sessions/{docs[1]['_id']}")
        assert other.status_code == 403
    finally:
        main.app.dependency_overrides.clear()


def test_detail_invalid_id(monkeypatch):
    client, _ = _client(monkeypatch, {"id": "u1"})
    try:
        response = client.get("/api/analysis-sessions/not-an-object-id")
        assert response.status_code == 400
    finally:
        main.app.dependency_overrides.clear()
