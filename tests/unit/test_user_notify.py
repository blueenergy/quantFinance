"""Notification binding endpoints: ownership, masking, validation."""

from types import SimpleNamespace

from bson import ObjectId
from fastapi.testclient import TestClient

from auth import get_current_active_user, get_current_admin_user
from main import app
from routers import user_notify

USER_ID = ObjectId("6a53593b2703714b7ba22732")
OTHER_ID = ObjectId("6a53593b2703714b7ba22733")
ADMIN_ID = ObjectId("6a53593b2703714b7ba22734")
OPEN_ID = "ou_7e3040c22ac136e945c854f4cccfa94c"
OTHER_OPEN_ID = "ou_0a40a19fb3e42e56746562ed6f6363c7"


def _match(doc, query):
    for key, value in query.items():
        if key == "_id":
            if str(doc.get(key)) != str(value):
                return False
        elif doc.get(key) != value:
            return False
    return True


class FakeCursor(list):
    def sort(self, *args, **kwargs):
        return self


class FakeBindings:
    def __init__(self, docs=None):
        self.docs = [dict(doc) for doc in docs or []]

    def find(self, query):
        return FakeCursor([doc for doc in self.docs if _match(doc, query)])

    def find_one(self, query, projection=None):
        for doc in self.docs:
            if _match(doc, query):
                return doc
        return None

    def update_one(self, query, update, upsert=False):
        for doc in self.docs:
            if _match(doc, query):
                doc.update(update.get("$set", {}))
                return SimpleNamespace(matched_count=1, modified_count=1)
        if upsert:
            doc = {key: value for key, value in query.items() if not isinstance(value, dict)}
            doc.update(update.get("$setOnInsert", {}))
            doc.update(update.get("$set", {}))
            doc.setdefault("_id", ObjectId())
            self.docs.append(doc)
            return SimpleNamespace(matched_count=0, modified_count=0, upserted_id=doc["_id"])
        return SimpleNamespace(matched_count=0, modified_count=0)


class FakeUsers:
    def __init__(self, docs=None):
        self.docs = docs or []

    def find_one(self, query, projection=None):
        for doc in self.docs:
            if _match(doc, query):
                return doc
        return None


def _patch(monkeypatch, bindings, users=None):
    monkeypatch.setattr(user_notify, "bindings_collection", bindings)
    monkeypatch.setattr(
        user_notify,
        "get_db_collections",
        lambda: {"users": FakeUsers(users or []), "user_notify_bindings": bindings},
    )


def _client(user):
    client = TestClient(app)
    client.app.dependency_overrides[get_current_active_user] = lambda: user
    client.app.dependency_overrides[get_current_admin_user] = lambda: user
    return client


def _user(user_id=USER_ID, username="blue_energy", is_admin=False):
    return {"id": str(user_id), "username": username, "is_admin": is_admin, "is_active": True}


def test_user_lists_only_own_binding_and_masks_open_id(monkeypatch):
    bindings = FakeBindings(
        [
            {"user_id": USER_ID, "username": "blue_energy", "channel": "feishu", "app_key": "advisor", "external_id": OPEN_ID, "status": "active"},
            {"user_id": OTHER_ID, "username": "other", "channel": "feishu", "app_key": "advisor", "external_id": OTHER_OPEN_ID, "status": "active"},
        ]
    )
    _patch(monkeypatch, bindings)

    response = _client(_user()).get("/api/user/notify-bindings")

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert len(body["bindings"]) == 1
    assert body["bindings"][0]["external_id"] == OPEN_ID[:8] + "…" + OPEN_ID[-4:]


def test_user_revokes_own_binding(monkeypatch):
    bindings = FakeBindings(
        [{"user_id": USER_ID, "username": "blue_energy", "channel": "feishu", "app_key": "advisor", "external_id": OPEN_ID, "status": "active"}]
    )
    _patch(monkeypatch, bindings)

    response = _client(_user()).delete("/api/user/notify-bindings/feishu/advisor")

    assert response.status_code == 200
    assert bindings.docs[0]["status"] == "revoked"
    assert bindings.docs[0]["revoked_by"] == "user:blue_energy"


def test_user_cannot_revoke_another_users_binding(monkeypatch):
    bindings = FakeBindings(
        [{"user_id": OTHER_ID, "username": "other", "channel": "feishu", "app_key": "advisor", "external_id": OTHER_OPEN_ID, "status": "active"}]
    )
    _patch(monkeypatch, bindings)

    response = _client(_user()).delete("/api/user/notify-bindings/feishu/advisor")

    assert response.status_code == 404
    assert bindings.docs[0]["status"] == "active"


def test_admin_rejects_non_open_id(monkeypatch):
    bindings = FakeBindings()
    _patch(monkeypatch, bindings, users=[{"_id": USER_ID, "username": "blue_energy"}])

    response = _client(_user(ADMIN_ID, "admin", True)).put(
        f"/api/admin/users/{USER_ID}/notify-bindings/feishu",
        json={"app_key": "advisor", "external_id": "not-an-open-id"},
    )

    assert response.status_code == 400


def test_admin_upsert_creates_and_updates_binding(monkeypatch):
    bindings = FakeBindings()
    _patch(monkeypatch, bindings, users=[{"_id": USER_ID, "username": "blue_energy"}])
    client = _client(_user(ADMIN_ID, "shuyolin", True))

    first = client.put(
        f"/api/admin/users/{USER_ID}/notify-bindings/feishu",
        json={"app_key": "advisor", "external_id": OPEN_ID},
    )
    assert first.status_code == 200, first.text
    assert len(bindings.docs) == 1
    assert bindings.docs[0]["username"] == "blue_energy"
    assert bindings.docs[0]["external_id"] == OPEN_ID
    assert bindings.docs[0]["status"] == "active"
    assert bindings.docs[0]["bound_by"] == "admin:shuyolin"

    second = client.put(
        f"/api/admin/users/{USER_ID}/notify-bindings/feishu",
        json={"app_key": "advisor", "external_id": OTHER_OPEN_ID, "method": "dm"},
    )
    assert second.status_code == 200, second.text
    assert len(bindings.docs) == 1
    assert bindings.docs[0]["external_id"] == OTHER_OPEN_ID
    assert bindings.docs[0]["method"] == "dm"


def test_admin_lists_full_open_id(monkeypatch):
    bindings = FakeBindings(
        [{"user_id": USER_ID, "username": "blue_energy", "channel": "feishu", "app_key": "advisor", "external_id": OPEN_ID, "status": "active"}]
    )
    _patch(monkeypatch, bindings)

    response = _client(_user(ADMIN_ID, "admin", True)).get(f"/api/admin/users/{USER_ID}/notify-bindings")

    assert response.status_code == 200
    assert response.json()["bindings"][0]["external_id"] == OPEN_ID


def test_admin_revokes_binding(monkeypatch):
    bindings = FakeBindings(
        [{"user_id": USER_ID, "username": "blue_energy", "channel": "feishu", "app_key": "advisor", "external_id": OPEN_ID, "status": "active"}]
    )
    _patch(monkeypatch, bindings)

    response = _client(_user(ADMIN_ID, "admin", True)).delete(
        f"/api/admin/users/{USER_ID}/notify-bindings/feishu/advisor"
    )

    assert response.status_code == 200
    assert bindings.docs[0]["status"] == "revoked"
    assert bindings.docs[0]["revoked_by"] == "admin:admin"


def test_admin_upsert_email_binding(monkeypatch):
    bindings = FakeBindings()
    _patch(monkeypatch, bindings, users=[{"_id": USER_ID, "username": "blue_energy"}])
    client = _client(_user(ADMIN_ID, "shuyolin", True))

    response = client.put(
        f"/api/admin/users/{USER_ID}/notify-bindings/email",
        json={"app_key": "smtp", "external_id": "Blue_Energy@163.com"},
    )

    assert response.status_code == 200, response.text
    assert len(bindings.docs) == 1
    assert bindings.docs[0]["channel"] == "email"
    assert bindings.docs[0]["app_key"] == "smtp"
    assert bindings.docs[0]["external_id"] == "blue_energy@163.com"
    assert bindings.docs[0]["status"] == "active"


def test_admin_email_binding_defaults_app_key(monkeypatch):
    bindings = FakeBindings()
    _patch(monkeypatch, bindings, users=[{"_id": USER_ID, "username": "blue_energy"}])

    response = _client(_user(ADMIN_ID, "shuyolin", True)).put(
        f"/api/admin/users/{USER_ID}/notify-bindings/email",
        json={"external_id": "blue_energy@163.com"},
    )

    assert response.status_code == 200, response.text
    assert bindings.docs[0]["app_key"] == "smtp"


def test_admin_rejects_invalid_email(monkeypatch):
    bindings = FakeBindings()
    _patch(monkeypatch, bindings, users=[{"_id": USER_ID, "username": "blue_energy"}])

    response = _client(_user(ADMIN_ID, "admin", True)).put(
        f"/api/admin/users/{USER_ID}/notify-bindings/email",
        json={"external_id": "not-an-email"},
    )

    assert response.status_code == 400


def test_user_lists_email_binding_masked(monkeypatch):
    bindings = FakeBindings(
        [
            {
                "user_id": USER_ID,
                "username": "blue_energy",
                "channel": "email",
                "app_key": "smtp",
                "external_id": "blue_energy@163.com",
                "status": "active",
            }
        ]
    )
    _patch(monkeypatch, bindings)

    response = _client(_user()).get("/api/user/notify-bindings")

    assert response.status_code == 200
    body = response.json()
    assert body["bindings"][0]["channel"] == "email"
    assert body["bindings"][0]["app_name"] == "邮件"
    assert body["bindings"][0]["external_id"] == "bl***@163.com"
