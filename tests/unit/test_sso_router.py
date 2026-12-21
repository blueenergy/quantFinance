"""Unit tests for the DSH one-time SSO code endpoints."""

import hashlib
from datetime import datetime, timedelta

import jwt
from fastapi.testclient import TestClient

import main
from auth import (
    ALGORITHM,
    SECRET_KEY,
    get_current_active_user,
    require_hermes_quant_internal_key,
)
from routers import sso as mod


class _FakeSSO:
    def __init__(self):
        self.docs = []

    def create_index(self, *args, **kwargs):
        return None

    def insert_one(self, doc):
        self.docs.append(dict(doc))
        return type("Result", (), {"inserted_id": "x"})()

    def find_one_and_update(self, query, update):
        now = datetime.utcnow()
        for doc in self.docs:
            if doc.get("code_hash") != query.get("code_hash"):
                continue
            if doc.get("used_at") is not None:
                continue
            expires_at = doc.get("expires_at")
            if expires_at is not None and expires_at <= now:
                continue
            doc["used_at"] = update["$set"]["used_at"]
            return dict(doc)
        return None


def _client(monkeypatch):
    fake = _FakeSSO()
    monkeypatch.setattr(mod, "db", {"sso_codes": fake})
    main.app.dependency_overrides[get_current_active_user] = lambda: {
        "id": "u1",
        "username": "blue_energy",
    }
    main.app.dependency_overrides[require_hermes_quant_internal_key] = lambda: True
    return TestClient(main.app), fake


def test_code_is_single_use(monkeypatch):
    client, _ = _client(monkeypatch)
    try:
        created = client.post("/api/sso/dsh-code")
        assert created.status_code == 200
        code = created.json()["code"]
        assert code

        first = client.post("/api/sso/dsh-exchange", json={"code": code})
        assert first.status_code == 200
        assert first.json()["success"] is True
        assert first.json()["username"] == "blue_energy"

        second = client.post("/api/sso/dsh-exchange", json={"code": code})
        assert second.json()["success"] is False
    finally:
        main.app.dependency_overrides.clear()


def test_code_carries_prompt_and_user_token(monkeypatch):
    client, _ = _client(monkeypatch)
    try:
        created = client.post(
            "/api/sso/dsh-code",
            json={"prompt": "安恒信息 补涨：龙头格尔软件，中军用友网络"},
        )
        assert created.status_code == 200
        code = created.json()["code"]

        exchanged = client.post("/api/sso/dsh-exchange", json={"code": code})
        assert exchanged.status_code == 200
        body = exchanged.json()
        assert body["success"] is True
        assert body["prompt"] == "安恒信息 补涨：龙头格尔软件，中军用友网络"
        assert body["user_token"]
        payload = jwt.decode(body["user_token"], SECRET_KEY, algorithms=[ALGORITHM])
        assert payload["sub"] == "blue_energy"
    finally:
        main.app.dependency_overrides.clear()


def test_code_truncates_oversized_prompt(monkeypatch):
    client, _ = _client(monkeypatch)
    try:
        created = client.post(
            "/api/sso/dsh-code",
            json={"prompt": "x" * (mod.MAX_HANDOFF_PROMPT_CHARS + 10)},
        )
        assert created.status_code == 200
        code = created.json()["code"]

        exchanged = client.post("/api/sso/dsh-exchange", json={"code": code})
        assert len(exchanged.json()["prompt"]) == mod.MAX_HANDOFF_PROMPT_CHARS
    finally:
        main.app.dependency_overrides.clear()


def test_dsh_url_local_vs_remote(monkeypatch):
    client, _ = _client(monkeypatch)
    try:
        local = client.get("/api/system/dsh-url", headers={"host": "localhost"})
        assert local.status_code == 200
        assert local.json()["dsh_url"] == "http://127.0.0.1:3090/"

        remote = client.get("/api/system/dsh-url", headers={"host": "macbook.example"})
        assert remote.status_code == 200
        assert remote.json()["dsh_url"].startswith("https://")
        assert "127.0.0.1" not in remote.json()["dsh_url"]
    finally:
        main.app.dependency_overrides.clear()


def test_expired_and_unknown_codes_fail(monkeypatch):
    client, fake = _client(monkeypatch)
    try:
        fake.docs.append(
            {
                "code_hash": hashlib.sha256(b"expired").hexdigest(),
                "username": "blue_energy",
                "user_id": "u1",
                "expires_at": datetime.utcnow() - timedelta(seconds=1),
                "used_at": None,
            }
        )
        expired = client.post("/api/sso/dsh-exchange", json={"code": "expired"})
        assert expired.json()["success"] is False

        unknown = client.post("/api/sso/dsh-exchange", json={"code": "unknown"})
        assert unknown.json()["success"] is False
    finally:
        main.app.dependency_overrides.clear()
