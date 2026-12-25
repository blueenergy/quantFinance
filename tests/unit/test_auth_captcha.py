import base64
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from main import app
from routers import auth as auth_routes
from services import captcha as captcha_service


class FakeCaptchaCollection:
    """Minimal pymongo-like collection for the captcha challenge docs."""

    def __init__(self):
        self.docs = {}
        self.created_indexes = []

    def create_index(self, *args, **kwargs):
        self.created_indexes.append((args, kwargs))

    def insert_one(self, doc):
        self.docs[doc["_id"]] = dict(doc)

    def find_one_and_update(self, query, update):
        doc = self.docs.get(query.get("_id"))
        if not doc or doc.get("used") is not False:
            return None
        expires_at = doc.get("expires_at")
        not_before = (query.get("expires_at") or {}).get("$gt")
        if not_before is not None and not (expires_at and expires_at > not_before):
            return None
        before = dict(doc)
        doc.update(update.get("$set", {}))
        return before


@pytest.fixture
def fake_captcha(monkeypatch):
    fake = FakeCaptchaCollection()
    monkeypatch.setattr(captcha_service, "captchas_collection", fake)
    monkeypatch.setattr(captcha_service, "_index_ready", False)
    return fake


@pytest.fixture
def fixed_code(monkeypatch):
    monkeypatch.setattr(captcha_service, "_new_code", lambda: "ABCD")


def _active_user():
    return {
        "_id": "u1",
        "id": "u1",
        "username": "alice",
        "email": "alice@example.com",
        "full_name": "Alice",
        "is_active": True,
        "is_admin": False,
        "service_level": "free",
        "created_at": datetime.utcnow(),
        "last_login": None,
        "hashed_password": "hash",
    }


def _patch_successful_auth(monkeypatch):
    calls = []

    def _authenticate(username, password):
        calls.append((username, password))
        return _active_user()

    monkeypatch.setattr(auth_routes, "authenticate_user", _authenticate)
    monkeypatch.setattr(auth_routes, "log_login_attempt", lambda **kwargs: None)
    monkeypatch.setattr(auth_routes, "create_access_token", lambda **kwargs: "test-token")
    monkeypatch.setattr(auth_routes, "issue_refresh_token", lambda *args, **kwargs: "test-refresh-token")
    return calls


@pytest.mark.unit
def test_captcha_endpoint_returns_png_and_stores_only_hash(fake_captcha, fixed_code):
    client = TestClient(app)

    resp = client.get("/api/auth/captcha")

    assert resp.status_code == 200
    body = resp.json()
    assert body["captcha_id"]
    assert body["expires_in"] == captcha_service.CAPTCHA_TTL_SECONDS
    assert body["image"].startswith("data:image/png;base64,")
    png = base64.b64decode(body["image"].split(",", 1)[1])
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert resp.headers["cache-control"] == "no-store, max-age=0"

    doc = fake_captcha.docs[body["captcha_id"]]
    assert "code" not in doc
    assert doc["code_hash"]
    assert doc["used"] is False
    assert doc["expires_at"] > datetime.utcnow()


@pytest.mark.unit
def test_captcha_is_single_use(fake_captcha, fixed_code):
    challenge = captcha_service.create_captcha()

    assert captcha_service.verify_captcha(challenge["captcha_id"], "abcd") is True
    # 同一个 challenge 第二次使用必须失败（无论对错都已被消费）
    assert captcha_service.verify_captcha(challenge["captcha_id"], "ABCD") is False


@pytest.mark.unit
def test_captcha_wrong_code_consumes_challenge(fake_captcha, fixed_code):
    challenge = captcha_service.create_captcha()

    assert captcha_service.verify_captcha(challenge["captcha_id"], "WXYZ") is False
    assert captcha_service.verify_captcha(challenge["captcha_id"], "ABCD") is False


@pytest.mark.unit
def test_login_without_captcha_is_rejected_before_password_check(fake_captcha, monkeypatch):
    auth_calls = []
    monkeypatch.setattr(
        auth_routes,
        "authenticate_user",
        lambda username, password: auth_calls.append(username) or None,
    )
    monkeypatch.setattr(auth_routes, "log_login_attempt", lambda **kwargs: None)
    client = TestClient(app)

    resp = client.post("/api/auth/login", json={"username": "alice", "password": "x"})

    assert resp.status_code == 400
    assert "验证码" in resp.json()["detail"]
    assert auth_calls == []


@pytest.mark.unit
def test_login_with_wrong_captcha_is_rejected(fake_captcha, fixed_code, monkeypatch):
    auth_calls = []
    failures = []
    monkeypatch.setattr(
        auth_routes,
        "authenticate_user",
        lambda username, password: auth_calls.append(username) or None,
    )
    monkeypatch.setattr(
        auth_routes,
        "log_login_attempt",
        lambda **kwargs: failures.append(kwargs),
    )
    client = TestClient(app)
    challenge = captcha_service.create_captcha()

    resp = client.post(
        "/api/auth/login",
        json={
            "username": "alice",
            "password": "x",
            "captcha_id": challenge["captcha_id"],
            "captcha_code": "WXYZ",
        },
    )

    assert resp.status_code == 400
    assert "验证码错误或已过期" in resp.json()["detail"]
    assert auth_calls == []
    assert failures[0]["failure_reason"] == "Invalid or expired captcha"


@pytest.mark.unit
def test_login_with_valid_captcha_succeeds(fake_captcha, fixed_code, monkeypatch):
    auth_calls = _patch_successful_auth(monkeypatch)
    client = TestClient(app)
    challenge = captcha_service.create_captcha()

    resp = client.post(
        "/api/auth/login",
        json={
            "username": "alice",
            "password": "password123",
            "captcha_id": challenge["captcha_id"],
            "captcha_code": "abcd",
        },
    )

    assert resp.status_code == 200
    assert resp.json()["access_token"] == "test-token"
    assert auth_calls == [("alice", "password123")]


@pytest.mark.unit
def test_internal_key_bypasses_captcha(fake_captcha, monkeypatch):
    monkeypatch.setenv("HERMES_QUANT_INTERNAL_KEY", "service-secret")
    auth_calls = _patch_successful_auth(monkeypatch)
    client = TestClient(app)

    resp = client.post(
        "/api/auth/login",
        json={"username": "alice", "password": "password123"},
        headers={"X-Hermes-Quant-Key": "service-secret"},
    )

    assert resp.status_code == 200
    assert auth_calls == [("alice", "password123")]


@pytest.mark.unit
def test_wrong_internal_key_still_requires_captcha(fake_captcha, monkeypatch):
    monkeypatch.setenv("HERMES_QUANT_INTERNAL_KEY", "service-secret")
    auth_calls = []
    monkeypatch.setattr(
        auth_routes,
        "authenticate_user",
        lambda username, password: auth_calls.append(username) or None,
    )
    monkeypatch.setattr(auth_routes, "log_login_attempt", lambda **kwargs: None)
    client = TestClient(app)

    resp = client.post(
        "/api/auth/login",
        json={"username": "alice", "password": "password123"},
        headers={"X-Hermes-Quant-Key": "wrong-key"},
    )

    assert resp.status_code == 400
    assert "验证码" in resp.json()["detail"]
    assert auth_calls == []
