"""服务级别闸门的单元测试。

背景：前端 `canUseProFeature` 只是把控件 disable 掉，HTTP 层从来没校验过等级，
free 用户直接调 `/api/backtest/tasks` 或 `/api/watchlist/strategy` 就能跑 VIP
策略。旧实现只有 `user_watchlist.py` 里一段硬编码 `hidden_dragon` 的检查，
而且用 `!= "vip"` 的等值比较，把 premium 用户也误拒了。

对应 vault：projects/trading/ops/115-user-migration-20261202.md
"""

import pytest
from fastapi import HTTPException

from services.service_level_guard import (
    BUILTIN_MIN_SERVICE_LEVEL,
    DEFAULT_MIN_SERVICE_LEVEL,
    SERVICE_LEVELS,
    level_rank,
    load_min_service_level_map,
    require_min_service_level,
    required_level_for,
    user_level_rank,
)


class FakeCursor(list):
    def sort(self, *args, **kwargs):
        return self


class FakeCollection:
    def __init__(self, docs=None):
        self.docs = docs or []

    def find(self, query=None, projection=None):
        return FakeCursor(self.docs)


class BrokenCollection:
    def find(self, query=None, projection=None):
        raise RuntimeError("metadata unreadable")


def _collections(metadata_docs=None, broken=False):
    if broken:
        return {"strategy_metadata": BrokenCollection()}
    if metadata_docs is None:
        return {}
    return {"strategy_metadata": FakeCollection(metadata_docs)}


def _user(level=None, **extra):
    user = {}
    if level is not None:
        user["service_level"] = level
    user.update(extra)
    return user


# ── 等级映射 ──────────────────────────────────────────────────────────

def test_levels_are_ordered():
    assert SERVICE_LEVELS == ("free", "basic", "vip", "premium")
    assert level_rank("free") < level_rank("basic") < level_rank("vip") < level_rank("premium")


def test_unknown_or_missing_level_is_free():
    assert level_rank(None) == level_rank("free")
    assert level_rank("") == level_rank("free")
    assert level_rank("diamond") == level_rank("free")


def test_admin_bypasses_every_level():
    assert user_level_rank({"is_admin": True}) == len(SERVICE_LEVELS) - 1
    assert user_level_rank({"is_admin": True, "service_level": "free"}) == len(SERVICE_LEVELS) - 1


def test_is_vip_flag_is_honoured():
    assert user_level_rank({"is_vip": True}) == level_rank("vip")
    # 显式 service_level 优先于 is_vip
    assert user_level_rank({"is_vip": True, "service_level": "free"}) == level_rank("free")


# ── 等级映射来源 ───────────────────────────────────────────────────────

def test_builtin_map_covers_the_vip_strategies():
    assert BUILTIN_MIN_SERVICE_LEVEL["hidden_dragon"] == "vip"
    assert BUILTIN_MIN_SERVICE_LEVEL["single_yang"] == "vip"


def test_metadata_without_the_field_keeps_builtin_defaults():
    """这就是 2026-12-02 之前线上 strategy_metadata 的状态：17 条全没有该字段。"""
    mapping = load_min_service_level_map(_collections([{"key": "hidden_dragon", "name": "潜龙低吸"}]))
    assert required_level_for("hidden_dragon", mapping) == "vip"
    assert required_level_for("turtle", mapping) == DEFAULT_MIN_SERVICE_LEVEL


def test_metadata_explicit_value_overrides_builtin():
    mapping = load_min_service_level_map(
        _collections([
            {"key": "hidden_dragon", "min_service_level": "free"},
            {"key": "turtle", "min_service_level": "basic"},
        ])
    )
    assert required_level_for("hidden_dragon", mapping) == "free"
    assert required_level_for("turtle", mapping) == "basic"


def test_invalid_metadata_value_is_ignored():
    mapping = load_min_service_level_map(
        _collections([{"key": "hidden_dragon", "min_service_level": "platinum"}])
    )
    assert required_level_for("hidden_dragon", mapping) == "vip"


def test_unreadable_metadata_still_blocks_vip():
    """读不到集合时退回内置映射，而不是退回「全部 free」。"""
    mapping = load_min_service_level_map(_collections(broken=True))
    assert required_level_for("hidden_dragon", mapping) == "vip"


def test_missing_collection_still_blocks_vip():
    mapping = load_min_service_level_map({})
    assert required_level_for("hidden_dragon", mapping) == "vip"


# ── 闸门行为 ──────────────────────────────────────────────────────────

def test_free_user_is_blocked_from_a_vip_strategy():
    with pytest.raises(HTTPException) as exc:
        require_min_service_level(_user("free"), _collections(), ["hidden_dragon"])
    assert exc.value.status_code == 403
    assert "hidden_dragon" in exc.value.detail


def test_missing_service_level_is_treated_as_free():
    with pytest.raises(HTTPException) as exc:
        require_min_service_level(_user(), _collections(), ["hidden_dragon"])
    assert exc.value.status_code == 403


def test_vip_and_premium_users_pass():
    require_min_service_level(_user("vip"), _collections(), ["hidden_dragon"])
    # 旧实现用 `!= "vip"`，premium 会被误拒 —— 这条用例锁住那个修复
    require_min_service_level(_user("premium"), _collections(), ["hidden_dragon"])


def test_admin_passes_without_a_level():
    require_min_service_level({"is_admin": True}, _collections(), ["hidden_dragon"])


def test_free_strategy_is_open_to_everyone():
    require_min_service_level(_user("free"), _collections(), ["turtle"])
    require_min_service_level(_user(), _collections(), ["unknown_strategy"])


def test_empty_key_list_is_a_no_op():
    require_min_service_level(_user("free"), _collections(), [])
    require_min_service_level(_user("free"), _collections(), [None, ""])


def test_first_failing_key_wins():
    with pytest.raises(HTTPException) as exc:
        require_min_service_level(_user("free"), _collections(), ["turtle", "single_yang"])
    assert exc.value.status_code == 403
    assert "single_yang" in exc.value.detail
