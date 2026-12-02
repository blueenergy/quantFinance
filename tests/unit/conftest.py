"""Pytest configuration for the unit-test lane.

CI runs ``pytest -q tests/unit -m unit``. Historically the ``unit`` marker was
applied per test via ``@pytest.mark.unit``, so any file that forgot the
decorator (most router/service suites) silently dropped out of the CI lane.

Mark every test collected from this directory as ``unit`` so the CI lane always
matches the directory contents and the coverage gap cannot recur. Adding the
marker is idempotent, so files that already decorate their tests are unaffected.
"""

import os

import pytest

_UNIT_DIR = os.path.dirname(os.path.abspath(__file__))


class _EmptyInternalLedger:
    def get_active_for_symbols(self, symbols):
        return {symbol: [] for symbol in symbols}


@pytest.fixture(autouse=True)
def _mock_internal_swot_ledgers(monkeypatch):
    monkeypatch.setattr(
        "services.portfolio_symbol_risk.get_symbol_strength_ledger",
        lambda db=None: _EmptyInternalLedger(),
    )
    monkeypatch.setattr(
        "services.portfolio_symbol_risk.get_symbol_weakness_ledger",
        lambda db=None: _EmptyInternalLedger(),
    )


def pytest_collection_modifyitems(config, items):
    for item in items:
        item_path = getattr(item, "fspath", None)
        if item_path is None:
            continue
        if str(item_path).startswith(_UNIT_DIR):
            item.add_marker(pytest.mark.unit)


class _NoopQuotaManager:
    """单元测试里的配额替身：不读真实 quota_usage，也不计数。

    配额逻辑本身由 tests/unit/test_module_registry.py 显式注入假 QuotaManager 覆盖；
    其余路由测试只关心流程，不该依赖真实库的用量状态。
    """

    def __init__(self, db=None):
        pass

    def check_feature_weekly_quota(self, user_id, feature_key, limit):
        return True

    def consume_feature_weekly_quota(self, user_id, feature_key):
        return None

    def check_quota(self, user_id, user_level="free"):
        return True

    def consume_quota(self, user_id, user_level="free"):
        return None


@pytest.fixture(autouse=True)
def _noop_quota_manager(monkeypatch):
    monkeypatch.setattr(
        "services.quota_manager.QuotaManager",
        _NoopQuotaManager,
    )
