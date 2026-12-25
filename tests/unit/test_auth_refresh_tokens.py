import hashlib
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

import auth as auth_module
from main import app
from routers import auth as auth_routes

USER_OID = ObjectId("64b000000000000000000001")


class FakeRefreshTokenCollection:
    def __init__(self):
        self.docs = []
        self.indexes = []
        self._seq = 0

    def create_index(self, *args, **kwargs):
        self.indexes.append((args, kwargs))

    def insert_one(self, doc):
        self._seq += 1
        d = dict(doc)
        d.setdefault("_id", f"rt{self._seq}")
        self.docs.append(d)
        return SimpleNamespace(inserted_id=d["_id"])

    @staticmethod
    def _match(query, doc):
        for key, expected in query.items():
            actual = doc.get(key)
            if isinstance(expected, dict):
                if "$gt" in expected and not (actual is not None and actual > expected["$gt"]):
                    return False
            elif actual != expected:
                return False
        return True

    def find_one(self, query):
        for d in self.docs:
            if self._match(query, d):
                return dict(d)
        return None

    def find_one_and_update(self, query, update):
        for d in self.docs:
            if self._match(query, d):
                before = dict(d)
                d.update(update.get("$set", {}))
                return before
        return None

    def update_one(self, query, update):
        for d in self.docs:
            if self._match(query, d):
                d.update(update.get("$set", {}))
                return SimpleNamespace(modified_count=1, matched_count=1)
        return SimpleNamespace(modified_count=0, matched_count=0)

    def update_many(self, query, update):
        n = 0
        for d in self.docs:
            if self._match(query, d):
                d.update(update.get("$set", {}))
                n += 1
        return SimpleNamespace(modified_count=n, matched_count=n)


class FakeUsersCollection:
    def __init__(self, doc):
        self.doc = doc

    def find_one(self, query):
        qid = query.get("_id")
        if qid is not None and str(self.doc.get("_id")) == str(qid):
            return dict(self.doc)
        return None


def _user_doc(is_active=True):
    return {
        "_id": USER_OID,
        "username": "alice",
        "email": "alice@example.com",
        "full_name": "Alice",
        "is_active": is_active,
        "is_admin": False,
        "service_level": "free",
        "created_at": datetime.utcnow(),
        "last_login": None,
    }


@pytest.fixture
def refresh_store(monkeypatch):
    fake = FakeRefreshTokenCollection()
    monkeypatch.setattr(auth_module, "refresh_tokens_collection", fake)
    monkeypatch.setattr(auth_module, "_refresh_index_ready", False)
    return fake


@pytest.fixture
def users_store(monkeypatch):
    fake = FakeUsersCollection(_user_doc())
    monkeypatch.setattr(auth_module, "users_collection", fake)
    return fake


def _issue(user_id=None, username="alice"):
    return auth_module.issue_refresh_token(
        {"id": user_id or str(USER_OID), "username": username}
    )


def _hash(raw):
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _patch_login(monkeypatch):
    monkeypatch.setattr(auth_routes, "authenticate_user", lambda u, p: {**_user_doc(), "id": str(USER_OID)})
    monkeypatch.setattr(auth_routes, "create_access_token", lambda **kwargs: "test-access")
    monkeypatch.setattr(auth_routes, "log_login_attempt", lambda **kwargs: None)
    monkeypatch.setattr(auth_routes, "verify_captcha", lambda cid, code: True)


def test_login_returns_refresh_token_and_stores_only_hash(refresh_store, users_store, monkeypatch):
    _patch_login(monkeypatch)
    client = TestClient(app)

    resp = client.post(
        "/api/auth/login",
        json={"username": "alice", "password": "pw", "captcha_id": "c1", "captcha_code": "AB"},
    )

    assert resp.status_code == 200
    body = resp.json()
    raw = body["refresh_token"]
    assert raw and body["access_token"] == "test-access"
    assert len(refresh_store.docs) == 1
    doc = refresh_store.docs[0]
    assert doc["token_hash"] == _hash(raw)
    assert raw not in doc.values()
    assert doc["user_id"] == str(USER_OID)
    assert doc["revoked"] is False
    assert doc["expires_at"] > datetime.utcnow() + timedelta(days=29)


def test_login_succeeds_even_if_refresh_issue_fails(refresh_store, users_store, monkeypatch):
    _patch_login(monkeypatch)
    monkeypatch.setattr(auth_routes, "issue_refresh_token", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    client = TestClient(app)

    resp = client.post(
        "/api/auth/login",
        json={"username": "alice", "password": "pw", "captcha_id": "c1", "captcha_code": "AB"},
    )

    assert resp.status_code == 200
    assert resp.json()["access_token"] == "test-access"
    assert resp.json()["refresh_token"] is None


def test_refresh_rotates_and_revokes_old(refresh_store, users_store, monkeypatch):
    monkeypatch.setattr(auth_routes, "create_access_token", lambda **kwargs: "new-access")
    raw = _issue()
    client = TestClient(app)

    resp = client.post("/api/auth/refresh", json={"refresh_token": raw})

    assert resp.status_code == 200
    body = resp.json()
    assert body["access_token"] == "new-access"
    assert body["refresh_token"] and body["refresh_token"] != raw
    assert body["user"]["username"] == "alice"
    old_doc = next(d for d in refresh_store.docs if d["token_hash"] == _hash(raw))
    new_doc = next(d for d in refresh_store.docs if d["token_hash"] == _hash(body["refresh_token"]))
    assert old_doc["revoked"] is True
    assert new_doc["revoked"] is False

    # 旧 refresh token 不能再用
    again = client.post("/api/auth/refresh", json={"refresh_token": raw})
    assert again.status_code == 401


def test_refresh_rejects_unknown_and_expired(refresh_store, users_store):
    client = TestClient(app)

    unknown = client.post("/api/auth/refresh", json={"refresh_token": "nope"})
    assert unknown.status_code == 401

    raw = _issue()
    refresh_store.docs[0]["expires_at"] = datetime.utcnow() - timedelta(seconds=1)
    expired = client.post("/api/auth/refresh", json={"refresh_token": raw})
    assert expired.status_code == 401


def test_refresh_rejects_inactive_user_and_revokes(refresh_store, users_store):
    users_store.doc["is_active"] = False
    raw = _issue()
    client = TestClient(app)

    resp = client.post("/api/auth/refresh", json={"refresh_token": raw})

    assert resp.status_code == 401
    assert refresh_store.docs[0]["revoked"] is True


def test_logout_revokes_refresh_token(refresh_store, users_store):
    raw = _issue()
    client = TestClient(app)

    out = client.post("/api/auth/logout", json={"refresh_token": raw})
    assert out.status_code == 200
    assert refresh_store.docs[0]["revoked"] is True

    resp = client.post("/api/auth/refresh", json={"refresh_token": raw})
    assert resp.status_code == 401

    # 幂等：再次登出不报错
    assert client.post("/api/auth/logout", json={"refresh_token": raw}).status_code == 200


def test_revoke_all_refresh_tokens(refresh_store):
    first = _issue()
    second = _issue()
    assert auth_module.revoke_all_refresh_tokens(user_id=str(USER_OID)) == 2
    assert all(d["revoked"] for d in refresh_store.docs)
    assert auth_module.consume_refresh_token(first) is None
    assert auth_module.consume_refresh_token(second) is None
