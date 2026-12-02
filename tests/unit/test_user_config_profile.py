"""`/api/user/profile` 的序列化回归测试。

2026-12-02：`active_llm_config_id` 在库里被存成 BSON ObjectId（LLM 配置功能
支持 ObjectId / str 两种存法，见 `_llm_config_ids_equal`），而 profile 端点
原样把它放进响应，FastAPI 的 jsonable_encoder 抛
`TypeError: 'ObjectId' object is not iterable`，整个 /profile 变 500。
表现是「登录成功但前端跳不进去」—— 登录本身返回 200，失败发生在紧随其后
的 profile 请求上。
"""

from bson import ObjectId

from fastapi.testclient import TestClient

from auth import get_current_active_user
from main import app

_OID = ObjectId("6a53593b2703714b7ba22732")


def _client_with(user):
    client = TestClient(app)
    client.app.dependency_overrides[get_current_active_user] = lambda: user
    return client


def test_profile_serializes_objectid_config_id():
    client = _client_with({
        "id": "abc",
        "username": "shuyolin",
        "email": "x@example.com",
        "is_active": True,
        "is_admin": True,
        "service_level": "vip",
        "active_llm_config_id": _OID,
    })

    response = client.get("/api/user/profile")

    assert response.status_code == 200
    assert response.json()["user"]["active_llm_config_id"] == str(_OID)
    client.app.dependency_overrides.clear()


def test_profile_keeps_string_config_id():
    client = _client_with({
        "id": "abc",
        "username": "freeuser",
        "is_active": True,
        "service_level": "free",
        "active_llm_config_id": str(_OID),
    })

    response = client.get("/api/user/profile")

    assert response.status_code == 200
    assert response.json()["user"]["active_llm_config_id"] == str(_OID)
    client.app.dependency_overrides.clear()


def test_profile_returns_null_when_no_config_is_active():
    client = _client_with({
        "id": "abc",
        "username": "freeuser",
        "is_active": True,
        "service_level": "free",
    })

    response = client.get("/api/user/profile")

    assert response.status_code == 200
    assert response.json()["user"]["active_llm_config_id"] is None
    client.app.dependency_overrides.clear()
