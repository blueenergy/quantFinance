"""Unit tests for strategy metadata endpoints (module-based, 2026-12-02)."""
import pytest

from auth import get_current_user
from services import module_registry as mr


@pytest.fixture(autouse=True)
def _fresh_cache():
    mr.invalidate_cache()
    yield
    mr.invalidate_cache()


def _user(with_module: bool):
    base = {"id": "u1", "username": "u1"}
    if with_module:
        base["entitlements"] = ["strategy-pool"]
    return base


@pytest.mark.unit
def test_list_strategies_fallback_unlocks_with_strategy_pool(client, monkeypatch):
    """受限策略在开通 strategy-pool 模块后 can_use=True。"""
    from routers import strategy

    client.app.dependency_overrides[get_current_user] = lambda: _user(with_module=True)
    monkeypatch.setattr(strategy, "get_db_collections", lambda: {})

    response = client.get("/api/strategy/strategies")

    assert response.status_code == 200
    by_key = {item["key"]: item for item in response.json()["strategies"]}
    assert by_key["hidden_dragon"]["can_use"] is True
    assert by_key["single_yang"]["can_use"] is True
    assert by_key["hidden_dragon"]["requires_module"] == "strategy-pool"


@pytest.mark.unit
def test_list_strategies_fallback_locks_without_module(client, monkeypatch):
    """没开通 strategy-pool 的用户看到 can_use=False，其余策略不受影响。"""
    from routers import strategy

    client.app.dependency_overrides[get_current_user] = lambda: _user(with_module=False)
    monkeypatch.setattr(strategy, "get_db_collections", lambda: {})

    response = client.get("/api/strategy/strategies")

    assert response.status_code == 200
    by_key = {item["key"]: item for item in response.json()["strategies"]}
    assert by_key["hidden_dragon"]["can_use"] is False
    assert by_key["hidden_dragon"]["vip_only"] is True
    free_key = next(k for k, v in by_key.items() if v["requires_module"] is None)
    assert by_key[free_key]["can_use"] is True


@pytest.mark.unit
def test_list_strategies_empty_collection_fallback_same_rule(client, monkeypatch):
    """空 strategy_metadata 走 fallback，模块规则一致。"""
    from routers import strategy

    class EmptyCollection:
        def find(self, *_args, **_kwargs):
            return []

    client.app.dependency_overrides[get_current_user] = lambda: _user(with_module=True)
    monkeypatch.setattr(
        strategy, "get_db_collections",
        lambda: {"strategy_metadata": EmptyCollection()},
    )

    response = client.get("/api/strategy/strategies")

    assert response.status_code == 200
    by_key = {item["key"]: item for item in response.json()["strategies"]}
    assert by_key["hidden_dragon"]["can_use"] is True
