"""End-to-end readiness for live trading (permission + mapping + heartbeats)."""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from services.trading_readiness import (
    account_trading_readiness,
    require_trading_ready,
)
from tests.unit.test_market_insight_engine import FakeCollection

NOW = 1_000_000


def _account(**overrides):
    row = {
        "_id": "sec-a",
        "user_id": "u1",
        "live_trading_enabled": True,
        "qmt_account_id": "8885156549",
        "qmt_mailbox_root": "/mnt/d/qmt/bqbox",
        "trader_client_id": "quant-trader-live",
    }
    row.update(overrides)
    return row


def _collections(*, worker_age=30, sync_age=60, worker=True, account=True):
    return {
        "worker_status": FakeCollection(
            [
                {
                    "user_id": "u1",
                    "worker_id": "quantTrader:sec-a",
                    "last_seen_at": NOW - worker_age,
                }
            ]
            if worker
            else []
        ),
        "trader_accounts": FakeCollection(
            [
                {
                    "user_id": "u1",
                    "securities_account_id": "sec-a",
                    "synced_at": NOW - sync_age,
                }
            ]
            if account
            else []
        ),
    }


@pytest.mark.unit
def test_not_live_is_not_ready():
    result = account_trading_readiness(
        _collections(), _account(live_trading_enabled=False), now_ts=NOW
    )
    assert result["trading_ready"] is False
    assert result["trading_status"] == "not_live"


@pytest.mark.unit
def test_missing_mapping_blocks_readiness():
    result = account_trading_readiness(
        _collections(), _account(qmt_mailbox_root=None), now_ts=NOW
    )
    assert result["trading_ready"] is False
    assert result["trading_status"] == "no_mapping"


@pytest.mark.unit
def test_missing_instance_blocks_readiness():
    result = account_trading_readiness(
        _collections(worker=False), _account(), now_ts=NOW
    )
    assert result["trading_ready"] is False
    assert result["trading_status"] == "instance_down"


@pytest.mark.unit
def test_stale_sync_blocks_readiness():
    result = account_trading_readiness(
        _collections(sync_age=600), _account(), now_ts=NOW
    )
    assert result["trading_ready"] is False
    assert result["trading_status"] == "sync_stale"


@pytest.mark.unit
def test_ready_when_permission_mapping_instance_and_sync_are_fresh():
    result = account_trading_readiness(_collections(), _account(), now_ts=NOW)
    assert result["trading_ready"] is True
    assert result["trading_status"] == "ready"
    assert result["mapping_complete"] is True


@pytest.mark.unit
def test_require_raises_with_reason():
    with pytest.raises(HTTPException) as exc:
        require_trading_ready(_collections(), _account(qmt_account_id=None))
    assert exc.value.status_code == 400
    assert "未就绪" in exc.value.detail


def _shm_account(**overrides):
    row = {
        "_id": "sec-a",
        "user_id": "u1",
        "live_trading_enabled": True,
        "executor_transport": "qmt_shm",
        "executor_node_id": "quantworks",
        "qmt_account_id": "330030210437",
        "qmt_shm_tag": "QMTEV_GS_",
    }
    row.update(overrides)
    return row


def _shm_collections(
    *, broker_ok_at=None, include_broker_field=True, node_doc=None, **kwargs
):
    cols = _collections(**kwargs)
    rows = cols["worker_status"].rows
    if rows:
        rows[0]["broker"] = "QmtShmBroker"
        if include_broker_field:
            rows[0]["last_broker_ok_at"] = broker_ok_at
    if node_doc is not None:
        cols["qmt_nodes"] = FakeCollection([node_doc])
    return cols


@pytest.mark.unit
def test_shm_mapping_needs_tag_not_mailbox():
    result = account_trading_readiness(
        _shm_collections(broker_ok_at=NOW - 10),
        _shm_account(),
        now_ts=NOW,
    )
    assert result["mapping_complete"] is True
    assert result["executor_transport"] == "qmt_shm"
    assert result["trading_status"] == "ready"
    assert result["broker_ok_at"] == NOW - 10


@pytest.mark.unit
def test_shm_mapping_blocks_when_tag_missing():
    result = account_trading_readiness(
        _shm_collections(broker_ok_at=NOW - 10),
        _shm_account(qmt_shm_tag=None),
        now_ts=NOW,
    )
    assert result["trading_ready"] is False
    assert result["trading_status"] == "no_mapping"


@pytest.mark.unit
def test_shm_gateway_down_when_last_broker_ok_stale():
    result = account_trading_readiness(
        _shm_collections(broker_ok_at=NOW - 600),
        _shm_account(),
        now_ts=NOW,
    )
    assert result["trading_ready"] is False
    assert result["trading_status"] == "gateway_down"


@pytest.mark.unit
def test_shm_gateway_down_when_broker_never_answered():
    result = account_trading_readiness(
        _shm_collections(broker_ok_at=0),
        _shm_account(),
        now_ts=NOW,
    )
    assert result["trading_status"] == "gateway_down"


@pytest.mark.unit
def test_shm_legacy_worker_without_broker_field_falls_back_to_heartbeat():
    result = account_trading_readiness(
        _shm_collections(include_broker_field=False),
        _shm_account(),
        now_ts=NOW,
    )
    assert result["trading_ready"] is True
    assert result["trading_status"] == "ready"


@pytest.mark.unit
def test_shm_mapping_requires_executor_node_id():
    result = account_trading_readiness(
        _shm_collections(broker_ok_at=NOW - 10),
        _shm_account(executor_node_id=None),
        now_ts=NOW,
    )
    assert result["trading_ready"] is False
    assert result["trading_status"] == "no_mapping"


@pytest.mark.unit
def test_shm_node_down_when_node_heartbeat_stale():
    result = account_trading_readiness(
        _shm_collections(
            broker_ok_at=NOW - 10,
            node_doc={"node_id": "quantworks", "last_seen_at": NOW - 300},
        ),
        _shm_account(),
        now_ts=NOW,
    )
    assert result["trading_ready"] is False
    assert result["trading_status"] == "node_down"
    assert result["node_online"] is False
    assert result["node_seen_at"] == NOW - 300


@pytest.mark.unit
def test_shm_node_fresh_when_heartbeat_recent():
    result = account_trading_readiness(
        _shm_collections(
            broker_ok_at=NOW - 10,
            node_doc={"node_id": "quantworks", "last_seen_at": NOW - 30},
        ),
        _shm_account(),
        now_ts=NOW,
    )
    assert result["trading_ready"] is True
    assert result["trading_status"] == "ready"
    assert result["node_online"] is True


@pytest.mark.unit
def test_shm_node_without_heartbeat_is_unknown_not_down():
    result = account_trading_readiness(
        _shm_collections(
            broker_ok_at=NOW - 10,
            node_doc={"node_id": "quantworks", "created_at": NOW - 10},
        ),
        _shm_account(),
        now_ts=NOW,
    )
    assert result["trading_ready"] is True
    assert result["node_online"] is None
