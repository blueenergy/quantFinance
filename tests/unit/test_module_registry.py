"""模块授权注册表与模块申请路由的单元测试（2026-12-02）。

模型：没有等级，只有模块。状态 default/quota/subscribable/closed 存在
finance.modules；用户额外开通记在 users.entitlements。
"""

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from auth import get_current_active_user, get_current_admin_user
from main import app
from routers import module_entitlements as module_router_module
from services import module_registry as mr


@pytest.fixture(autouse=True)
def _fresh_cache():
    mr.invalidate_cache()
    yield
    mr.invalidate_cache()


# ── 目录与生效集合 ────────────────────────────────────────────────────

def test_catalog_has_expected_counts():
    modules = mr.load_modules()
    counts = {}
    for doc in modules.values():
        counts[doc["state"]] = counts.get(doc["state"], 0) + 1
    assert counts == {"default": 15, "quota": 5, "subscribable": 39, "closed": 6}


def test_default_and_quota_are_visible_without_entitlements():
    user = {"username": "u", "entitlements": []}
    effective = mr.effective_module_keys(user)
    assert "market-events" in effective          # default
    assert "strategy-lab" in effective           # quota
    assert "national-team" not in effective      # subscribable
    assert "chat" not in effective               # closed


def test_entitlements_unlock_subscribable_only():
    user = {"username": "u", "entitlements": ["national-team", "chat"]}
    effective = mr.effective_module_keys(user)
    assert "national-team" in effective
    assert "chat" not in effective               # closed 授权也不生效


def test_admin_sees_everything_but_closed():
    effective = mr.effective_module_keys({"is_admin": True})
    assert "national-team" in effective
    assert "chat" not in effective


def test_missing_entitlements_field_is_safe():
    assert mr.effective_module_keys({"username": "legacy"}) == mr.effective_module_keys(
        {"username": "legacy", "entitlements": []}
    )


def test_catalog_for_user_hides_closed():
    catalog = mr.catalog_for_user({"entitlements": []})
    assert all(item["key"] not in {"chat", "x-influencer-voices", "backtest"} for item in catalog)
    assert len(catalog) == 59                    # 65 - 6 closed


# ── 策略闸门 ──────────────────────────────────────────────────────────

def test_restricted_strategies_need_strategy_pool():
    with pytest.raises(HTTPException) as exc:
        mr.require_strategy_access({"entitlements": []}, ["hidden_dragon"])
    assert exc.value.status_code == 403

    mr.require_strategy_access({"entitlements": ["strategy-pool"]}, ["hidden_dragon", "single_yang"])


def test_unrestricted_strategies_pass_for_everyone():
    mr.require_strategy_access({"entitlements": []}, ["turtle", "grid", None])


def test_admin_passes_strategy_gate():
    mr.require_strategy_access({"is_admin": True}, ["hidden_dragon"])


# ── 配额 ──────────────────────────────────────────────────────────────

def test_quota_profile_default_and_subscribed():
    assert mr.quota_profile({"entitlements": []}, "strategy-lab")["limit"] == 2
    assert mr.quota_profile({"entitlements": ["strategy-lab"]}, "strategy-lab")["limit"] == 20
    # 非 quota 模块不受限
    assert mr.quota_profile({"entitlements": []}, "market-events")["limit"] == 0


def test_require_module_quota_uses_lock(monkeypatch):
    calls = {}

    class FakeManager:
        def __init__(self, db):
            pass

        def check_feature_weekly_quota(self, user_id, feature_key, limit):
            calls["args"] = (user_id, feature_key, limit)
            return False

    monkeypatch.setattr("services.quota_manager.QuotaManager", FakeManager)
    with pytest.raises(HTTPException) as exc:
        mr.require_module_quota({"id": "uid1", "entitlements": []}, "factor-backtest")
    assert exc.value.status_code == 429
    assert calls["args"] == ("uid1", "module:factor-backtest", 2)


# ── 管理端配置可覆盖内置目录 ──────────────────────────────────────────

def test_db_state_overrides_builtin(monkeypatch):
    monkeypatch.delenv("USE_IN_MEMORY_DB", raising=False)

    class FakeCol:
        def find(self, query=None):
            return [{"key": "market-events", "state": "subscribable"}]

    monkeypatch.setattr("db.get_db_collections", lambda: {"modules": FakeCol()})
    modules = mr.load_modules(force=True)
    assert modules["market-events"]["state"] == "subscribable"
    # 只覆盖了库里有的一行，其余仍来自内置目录
    assert modules["strategy-lab"]["state"] == "quota"


# ── 路由：越权与审批 ──────────────────────────────────────────────────

class FakeCol:
    def __init__(self, docs=None):
        self.docs = docs or []

    def find(self, query=None, projection=None):
        return list(self.docs)

    def find_one(self, query):
        for doc in self.docs:
            if all(doc.get(k) == v for k, v in (query or {}).items()):
                return doc
        return None

    def insert_one(self, doc):
        class R:
            inserted_id = "oid1"
        self.docs.append(doc)
        return R()

    def update_one(self, query, update):
        class R:
            matched_count = 1
            modified_count = 1
            upserted_id = None
        for doc in self.docs:
            if all(doc.get(k) == v for k, v in (query or {}).items()):
                doc.update(update.get("$set") or {})
                for k, v in (update.get("$addToSet") or {}).items():
                    doc.setdefault(k, []).append(v) if v not in doc.get(k, []) else None
        return R()


def _client(user):
    client = TestClient(app)
    client.app.dependency_overrides[get_current_active_user] = lambda: user
    client.app.dependency_overrides[get_current_admin_user] = lambda: user
    return client


def test_user_cannot_request_a_default_module(monkeypatch):
    modules, requests, users = FakeCol(), FakeCol(), FakeCol()
    monkeypatch.setattr(module_router_module, "get_db_collections", lambda: {
        "modules": modules, "module_requests": requests, "users": users,
    })
    client = _client({"username": "u", "entitlements": []})
    resp = client.post("/api/entitlements/request", json={"module_key": "market-events"})
    assert resp.status_code == 400
    client.app.dependency_overrides.clear()


def test_user_cannot_request_a_closed_module(monkeypatch):
    modules, requests, users = FakeCol(), FakeCol(), FakeCol()
    monkeypatch.setattr(module_router_module, "get_db_collections", lambda: {
        "modules": modules, "module_requests": requests, "users": users,
    })
    client = _client({"username": "u", "entitlements": []})
    resp = client.post("/api/entitlements/request", json={"module_key": "chat"})
    assert resp.status_code == 404
    client.app.dependency_overrides.clear()


def test_user_can_request_a_subscribable_module(monkeypatch):
    modules, requests, users = FakeCol(), FakeCol(), FakeCol()
    monkeypatch.setattr(module_router_module, "get_db_collections", lambda: {
        "modules": modules, "module_requests": requests, "users": users,
    })
    client = _client({"username": "u", "entitlements": []})
    resp = client.post("/api/entitlements/request", json={"module_key": "national-team"})
    assert resp.status_code == 200
    assert requests.docs and requests.docs[0]["module_key"] == "national-team"
    client.app.dependency_overrides.clear()


def test_non_admin_cannot_approve(monkeypatch):
    from auth import get_current_active_user as gcu, get_current_admin_user as gca

    def _deny(_=None):
        raise HTTPException(status_code=403, detail="Admin access required")

    modules, requests, users = FakeCol(), FakeCol([{"_id": "x"}]), FakeCol()
    monkeypatch.setattr(module_router_module, "get_db_collections", lambda: {
        "modules": modules, "module_requests": requests, "users": users,
    })
    client = TestClient(app)
    client.app.dependency_overrides[gcu] = lambda: {"username": "u"}
    client.app.dependency_overrides[gca] = _deny
    resp = client.put("/api/admin/module-requests/abc", json={"status": "approved"})
    assert resp.status_code == 403
    client.app.dependency_overrides.clear()


def test_approving_assistant_module_keeps_service_level(monkeypatch):
    from bson import ObjectId
    monkeypatch.setattr(module_router_module, "log_admin_action", lambda *a, **k: None)

    rid = ObjectId()
    modules = FakeCol()
    requests = FakeCol([{"_id": rid, "username": "u", "module_key": "assistant", "status": "pending"}])
    users = FakeCol([{"username": "u", "service_level": "free", "entitlements": []}])
    monkeypatch.setattr(module_router_module, "get_db_collections", lambda: {
        "modules": modules, "module_requests": requests, "users": users,
    })
    client = _client({"id": "admin1", "username": "admin", "is_admin": True})
    resp = client.put(f"/api/admin/module-requests/{rid}", json={"status": "approved"})
    assert resp.status_code == 200
    user = users.find_one({"username": "u"})
    assert "assistant" in user["entitlements"]
    # 模块授权不再改等级；额度由模块档提供（见 hermes_quant_tools 的配额测试）。
    assert user["service_level"] == "free"
    client.app.dependency_overrides.clear()


def test_approving_other_module_keeps_service_level(monkeypatch):
    from bson import ObjectId
    monkeypatch.setattr(module_router_module, "log_admin_action", lambda *a, **k: None)

    rid = ObjectId()
    modules = FakeCol()
    requests = FakeCol([{"_id": rid, "username": "u", "module_key": "national-team", "status": "pending"}])
    users = FakeCol([{"username": "u", "service_level": "free", "entitlements": []}])
    monkeypatch.setattr(module_router_module, "get_db_collections", lambda: {
        "modules": modules, "module_requests": requests, "users": users,
    })
    client = _client({"id": "admin1", "username": "admin", "is_admin": True})
    resp = client.put(f"/api/admin/module-requests/{rid}", json={"status": "approved"})
    assert resp.status_code == 200
    assert users.find_one({"username": "u"})["service_level"] == "free"
    client.app.dependency_overrides.clear()


def test_manual_grant_of_assistant_keeps_service_level(monkeypatch):
    """手工开通同样只给模块，不改 service_level。"""
    monkeypatch.setattr(module_router_module, "log_admin_action", lambda *a, **k: None)
    modules, requests, users = FakeCol(), FakeCol(), FakeCol(
        [{"username": "u", "service_level": "free", "entitlements": []}])
    monkeypatch.setattr(module_router_module, "get_db_collections", lambda: {
        "modules": modules, "module_requests": requests, "users": users,
    })
    client = _client({"id": "admin1", "username": "admin", "is_admin": True})
    resp = client.put("/api/admin/entitlements/user/u",
                      json={"module_key": "assistant", "granted": True})
    assert resp.status_code == 200
    user = users.find_one({"username": "u"})
    assert "assistant" in user["entitlements"]
    assert user["service_level"] == "free"
    client.app.dependency_overrides.clear()


def test_manual_grant_keeps_higher_tier(monkeypatch):
    monkeypatch.setattr(module_router_module, "log_admin_action", lambda *a, **k: None)
    modules, requests, users = FakeCol(), FakeCol(), FakeCol(
        [{"username": "v", "service_level": "vip", "entitlements": []}])
    monkeypatch.setattr(module_router_module, "get_db_collections", lambda: {
        "modules": modules, "module_requests": requests, "users": users,
    })
    client = _client({"id": "admin1", "username": "admin", "is_admin": True})
    resp = client.put("/api/admin/entitlements/user/v",
                      json={"module_key": "assistant", "granted": True})
    assert resp.status_code == 200
    assert users.find_one({"username": "v"})["service_level"] == "vip"
    client.app.dependency_overrides.clear()


def test_manual_grant_of_other_module_keeps_service_level(monkeypatch):
    monkeypatch.setattr(module_router_module, "log_admin_action", lambda *a, **k: None)
    modules, requests, users = FakeCol(), FakeCol(), FakeCol(
        [{"username": "u", "service_level": "free", "entitlements": []}])
    monkeypatch.setattr(module_router_module, "get_db_collections", lambda: {
        "modules": modules, "module_requests": requests, "users": users,
    })
    client = _client({"id": "admin1", "username": "admin", "is_admin": True})
    resp = client.put("/api/admin/entitlements/user/u",
                      json={"module_key": "national-team", "granted": True})
    assert resp.status_code == 200
    assert users.find_one({"username": "u"})["service_level"] == "free"
    client.app.dependency_overrides.clear()


# ── 路由：管理员用户权限总览 ────────────────────────────────────────

class _Cursor:
    def __init__(self, docs):
        self.docs = docs
        self._skip = 0
        self._limit = None

    def sort(self, *a, **k):
        return self

    def skip(self, n):
        self._skip = n
        return self

    def limit(self, n):
        self._limit = n
        return self

    def __iter__(self):
        docs = self.docs[self._skip:]
        if self._limit is not None:
            docs = docs[:self._limit]
        return iter(docs)


class UserCol(FakeCol):
    def find(self, query=None, projection=None):
        docs = []
        for doc in self.docs:
            if "is_active" in (query or {}) and doc.get("is_active") is False:
                continue
            if "username" in (query or {}) and query["username"] != doc.get("username"):
                continue
            if "$or" in (query or {}) and doc.get("entitlements"):
                continue
            docs.append(doc)
        return _Cursor(docs)

    def count_documents(self, query):
        return len(list(self.find(query)))


def _overview_client(monkeypatch, users):
    modules, requests = FakeCol(), FakeCol()
    monkeypatch.setattr(module_router_module, "get_db_collections", lambda: {
        "modules": modules, "module_requests": requests, "users": UserCol(users),
    })
    return _client({"username": "admin", "is_admin": True})


def test_admin_user_overview_lists_granted_and_effective(monkeypatch):
    client = _overview_client(monkeypatch, [
        {"username": "alice", "entitlements": ["national-team", "chat"]},
        {"username": "bob", "entitlements": []},
        {"username": "root", "is_admin": True},
    ])
    resp = client.get("/api/admin/entitlements/users")
    assert resp.status_code == 200
    data = resp.json()
    assert data["pagination"]["total"] == 3
    rows = {u["username"]: u for u in data["users"]}

    alice = rows["alice"]
    assert [m["key"] for m in alice["granted"]] == ["chat", "national-team"]
    # chat 是 closed，显式开通也不生效
    assert "chat" not in {m["key"] for m in alice["effective"]}
    assert "national-team" in {m["key"] for m in alice["effective"]}
    via = {m["key"]: m["via"] for m in alice["effective"]}
    assert via["national-team"] == "granted"
    assert via["market-events"] == "default"

    bob = rows["bob"]
    assert bob["granted_count"] == 0
    assert {m["state"] for m in bob["effective"]} == {"default", "quota"}

    root = rows["root"]
    assert root["is_admin"] is True
    assert all(m["state"] != "closed" for m in root["effective"])
    client.app.dependency_overrides.clear()


def test_admin_user_overview_base_only_filter(monkeypatch):
    client = _overview_client(monkeypatch, [
        {"username": "alice", "entitlements": ["national-team"]},
        {"username": "bob", "entitlements": []},
        {"username": "carol"},
    ])
    resp = client.get("/api/admin/entitlements/users", params={"base_only": True})
    assert resp.status_code == 200
    names = [u["username"] for u in resp.json()["users"]]
    assert names == ["bob", "carol"]
    client.app.dependency_overrides.clear()


def test_admin_user_overview_requires_admin(monkeypatch):
    modules, requests = FakeCol(), FakeCol()
    monkeypatch.setattr(module_router_module, "get_db_collections", lambda: {
        "modules": modules, "module_requests": requests, "users": UserCol([]),
    })

    def _deny(_=None):
        raise HTTPException(status_code=403, detail="Admin access required")

    client = TestClient(app)
    client.app.dependency_overrides[get_current_admin_user] = _deny
    resp = client.get("/api/admin/entitlements/users")
    assert resp.status_code == 403
    client.app.dependency_overrides.clear()


def test_admin_entitlements_matrix_three_states(monkeypatch):
    client = _overview_client(monkeypatch, [
        {"username": "alice", "entitlements": ["national-team", "strategy-lab"]},
        {"username": "root", "is_admin": True},
    ])
    resp = client.get("/api/admin/entitlements/matrix")
    assert resp.status_code == 200
    data = resp.json()
    cols = {c["key"]: c for c in data["columns"]}
    # default/quota 列恒在；national-team 有人显式开通；closed 无人开通的 chat 不出现
    assert "market-events" in cols and cols["market-events"]["state"] == "default"
    assert cols["strategy-lab"]["state"] == "quota"
    assert cols["strategy-lab"]["explicit_users"] == 1
    assert "national-team" in cols
    assert "chat" not in cols

    rows = {r["username"]: r for r in data["rows"]}
    alice = rows["alice"]["cells"]
    assert alice["national-team"]["mark"] == "granted"
    assert alice["strategy-lab"]["mark"] == "quota"  # 基线优先于显式开通
    assert alice["market-events"]["mark"] == "default"
    assert "etf" not in alice

    root = rows["root"]["cells"]
    assert root["market-events"]["mark"] == "admin"
    assert "chat" not in root  # closed 管理员也没有
    client.app.dependency_overrides.clear()


def test_admin_entitlements_matrix_include_closed(monkeypatch):
    client = _overview_client(monkeypatch, [{"username": "bob", "entitlements": []}])
    resp = client.get("/api/admin/entitlements/matrix", params={"include_closed": True})
    assert resp.status_code == 200
    keys = {c["key"] for c in resp.json()["columns"]}
    assert "chat" in keys
    client.app.dependency_overrides.clear()
