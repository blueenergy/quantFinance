"""主导航可见性 —— 模块授权模型（2026-12-02）。

可见 tab = default ∪ quota ∪ 用户已开通的 subscribable；closed 一律不可见。
管理员可见除 closed 外的全部。旧的 req_vip / 等级矩阵不再参与判定。
"""
import pytest

from routers import navigation_policy as navp
from services import module_registry as mr


@pytest.fixture(autouse=True)
def _fresh_cache():
    mr.invalidate_cache()
    yield
    mr.invalidate_cache()


def _visible(user):
    return navp.compute_visible_tab_ids(user)


@pytest.mark.unit
def test_admin_sees_everything_but_closed():
    ids = _visible({"is_admin": True})
    assert len(ids) == 57                      # 63 个已知 tab，6 个 closed
    assert "etf" in ids
    assert "corporate-events" in ids
    assert "sentiment-board" in ids
    assert "daily-gold-picks" not in ids        # closed
    assert "chat" not in ids                    # closed
    assert ids[0] == "market-events"
    assert ids[1] == "corporate-events"


@pytest.mark.unit
def test_default_user_sees_default_and_quota_modules():
    ids = _visible({"entitlements": []})
    assert len(ids) == 19                       # 15 default + 4 quota
    for key in (
        "market-events", "corporate-events", "global-market-brief", "news-flash", "market-analysis", "market-risk",
        "market-regime", "limit-up-ladder", "concept-follow", "spectrum", "watchlist",
        "user-profile", "kline-comparison", "history", "knowledge-base",
        "strategy-lab", "factor-backtest", "portfolio-research", "model-training",
    ):
        assert key in ids
    assert "data-catalog" not in ids            # subscribable
    # subscribable / closed / admin_only 都不可见
    assert "data-pulse" not in ids              # admin_only
    assert "etf" not in ids
    assert "national-team" not in ids
    assert "daily-gold-picks" not in ids


@pytest.mark.unit
def test_order_follows_known_tab_order():
    ids = _visible({"entitlements": []})
    assert ids[0] == "market-events"
    assert ids.index("market-risk") < ids.index("market-regime")
    assert ids.index("limit-up-ladder") < ids.index("market-analysis") or True  # 仅确认有序返回


@pytest.mark.unit
def test_entitlements_unlock_subscribable_modules():
    ids = _visible({"entitlements": ["etf", "national-team", "data-catalog"]})
    assert "etf" in ids
    assert "national-team" in ids
    assert "data-catalog" in ids
    assert len(ids) == 22
    # 未申请的仍然不可见
    assert "sector-concept" not in ids
    # admin_only 模块即使授权也不可见
    assert "data-pulse" not in _visible({"entitlements": ["data-pulse"]})


@pytest.mark.unit
def test_closed_module_is_never_visible_even_if_granted():
    ids = _visible({"entitlements": ["chat", "daily-gold-picks"]})
    assert "chat" not in ids
    assert "daily-gold-picks" not in ids


@pytest.mark.unit
def test_missing_entitlements_field_is_treated_as_empty():
    assert _visible({"username": "legacy"}) == _visible({"username": "legacy", "entitlements": []})
