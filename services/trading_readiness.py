"""End-to-end readiness for a securities account's live trading.

``live_trading_enabled`` is only a permission bit.  A user can enable it before
the admin has configured the executor mapping, or while the QMT strategy /
container is down, and live signals would then queue forever.  This module
combines the permission, the mapping and fresh heartbeats into one status that
both the API and the dashboard can show and enforce.

Two executor transports exist (2026-12-26):

* ``qmt_bridge_file`` (legacy): quantTrader runs in a Docker container and
  talks to QMT over a bqbox file mailbox -> mapping needs QMT account id,
  mailbox root and trader client id.
* ``qmt_shm`` (Windows-native): quantTrader runs as a Windows process next to
  the QMT terminal on a specific Windows node and talks over named shared
  memory (tag prefix) -> mapping needs QMT account id, the shm tag prefix and
  the owning node (``executor_node_id``).  When the node has reported a
  heartbeat to ``finance.qmt_nodes`` and it is stale, readiness becomes
  ``node_down``.  A node doc without a heartbeat yet (rollout / before first
  supervisor run) is treated as unknown, never as down.  Channel health is
  judged from the broker's last successful snapshot
  (``last_broker_ok_at``), not from the process heartbeat alone (the loop keeps
  heartbeating while broker calls time out).
"""

from __future__ import annotations

import time
from typing import Any, Dict, Optional

from fastapi import HTTPException

READY_STALE_SECONDS = 180
NODE_STALE_SECONDS = 120

EXECUTOR_TRANSPORT_FILE = "qmt_bridge_file"
EXECUTOR_TRANSPORT_SHM = "qmt_shm"
EXECUTOR_TRANSPORTS = (EXECUTOR_TRANSPORT_FILE, EXECUTOR_TRANSPORT_SHM)


def _age_seconds(value: Any, now_ts: float) -> Optional[float]:
    if isinstance(value, (int, float)):
        return max(0.0, now_ts - float(value))
    return None


def executor_transport(account: Dict[str, Any]) -> str:
    """Explicit ``executor_transport``; legacy docs without it infer from tag."""
    raw = str(account.get("executor_transport") or "").strip().lower()
    if raw in EXECUTOR_TRANSPORTS:
        return raw
    if account.get("qmt_shm_tag"):
        return EXECUTOR_TRANSPORT_SHM
    return EXECUTOR_TRANSPORT_FILE


def mapping_complete(account: Dict[str, Any]) -> bool:
    if executor_transport(account) == EXECUTOR_TRANSPORT_SHM:
        return bool(
            account.get("qmt_account_id")
            and account.get("qmt_shm_tag")
            and account.get("executor_node_id")
        )
    return bool(
        account.get("qmt_account_id")
        and account.get("qmt_mailbox_root")
        and account.get("trader_client_id")
    )


def mapping_reason(account: Dict[str, Any]) -> str:
    if executor_transport(account) == EXECUTOR_TRANSPORT_SHM:
        return "执行端点映射不完整（QMT 账户号 / shm tag / 节点）"
    return "执行端点映射不完整（QMT 账户号 / mailbox / client_id）"


def _latest_row(collection: Any, query: Dict[str, Any]) -> Dict[str, Any]:
    """Latest trader row; tolerant of limited test/legacy collection fakes."""
    try:
        return collection.find_one(query, sort=[("synced_at", -1)]) or {}
    except TypeError:
        pass
    try:
        rows = list(collection.find(query))
    except Exception:
        return collection.find_one(query) or {}
    if not rows:
        return {}
    return max(rows, key=lambda row: row.get("synced_at") or 0)


def account_trading_readiness(
    collections: Dict[str, Any],
    account: Dict[str, Any],
    *,
    now_ts: Optional[float] = None,
    stale_seconds: int = READY_STALE_SECONDS,
) -> Dict[str, Any]:
    """Return readiness fields for one ``securities_accounts`` document."""
    now = now_ts if now_ts is not None else time.time()
    user_id = str(account.get("user_id") or "")
    sec_id = str(account.get("_id") or account.get("securities_account_id") or "")
    transport = executor_transport(account)
    is_shm = transport == EXECUTOR_TRANSPORT_SHM

    live = bool(account.get("live_trading_enabled"))
    mapped = mapping_complete(account)
    executor_node_id = str(account.get("executor_node_id") or "").strip()

    worker_coll = collections.get("worker_status")
    account_coll = collections.get("trader_accounts")
    if worker_coll is None or account_coll is None:
        # Limited collection maps (tests / old deployments): do not gate.
        return {
            "trading_ready": True,
            "trading_status": "unknown",
            "trading_status_reason": "",
            "mapping_complete": mapped,
            "executor_transport": transport,
            "executor_node_id": executor_node_id or None,
            "node_seen_at": None,
            "node_online": None,
            "instance_state": "unknown",
            "worker_seen_at": None,
            "broker_ok_at": None,
            "account_synced_at": None,
            "trading_ready_age_seconds": None,
        }

    worker = worker_coll.find_one(
        {"user_id": user_id, "worker_id": f"quantTrader:{sec_id}"}
    ) or {}
    worker_age = _age_seconds(worker.get("last_seen_at"), now)

    account_row = _latest_row(
        account_coll, {"user_id": user_id, "securities_account_id": sec_id}
    )
    synced_at = account_row.get("synced_at")
    sync_age = _age_seconds(synced_at, now)

    instance_ok = worker_age is not None and worker_age <= stale_seconds
    sync_ok = sync_age is not None and sync_age <= stale_seconds

    node_online = None
    node_seen_at = None
    node_down = False
    node_coll = collections.get("qmt_nodes")
    if is_shm and executor_node_id and node_coll is not None:
        try:
            node_doc = node_coll.find_one({"node_id": executor_node_id}) or {}
        except Exception:  # noqa: BLE001 - limited fakes must not break readiness
            node_doc = {}
        node_seen_at = node_doc.get("last_seen_at")
        node_age = _age_seconds(node_seen_at, now)
        if node_age is not None:
            node_online = node_age <= NODE_STALE_SECONDS
            node_down = not node_online

    broker_ok_at = worker.get("last_broker_ok_at")
    broker_age = _age_seconds(broker_ok_at, now)
    # Older traders do not report broker health; then heartbeat is all we have.
    broker_checked = is_shm and ("last_broker_ok_at" in worker)
    channel_ok = True
    if broker_checked:
        channel_ok = (
            isinstance(broker_ok_at, (int, float))
            and broker_ok_at > 0
            and broker_age is not None
            and broker_age <= stale_seconds
        )

    if not live:
        status = "not_live"
        reason = "未开启实盘交易信号"
    elif not mapped:
        status = "no_mapping"
        reason = mapping_reason(account)
    elif node_down:
        status = "node_down"
        reason = f"Windows QMT 节点 {executor_node_id} 心跳过期"
    elif not instance_ok:
        status = "instance_down"
        reason = "执行实例未运行或心跳过期"
    elif is_shm and broker_checked and not channel_ok:
        status = "gateway_down"
        reason = "QMT 网关无应答（共享内存通道超时）"
    elif not sync_ok:
        status = "sync_stale"
        reason = "账户同步过期（QMT 策略可能未运行）"
    else:
        status = "ready"
        reason = ""

    ready = status == "ready"
    return {
        "trading_ready": ready,
        "trading_status": status,
        "trading_status_reason": reason,
        "mapping_complete": mapped,
        "executor_transport": transport,
        "executor_node_id": executor_node_id or None,
        "node_seen_at": node_seen_at,
        "node_online": node_online,
        "instance_state": "running" if instance_ok else ("stale" if worker_age is not None else "missing"),
        "worker_seen_at": worker.get("last_seen_at"),
        "broker_ok_at": broker_ok_at,
        "account_synced_at": synced_at,
        "trading_ready_age_seconds": None if sync_age is None else round(sync_age, 1),
    }


def require_trading_ready(collections: Dict[str, Any], account: Dict[str, Any]) -> Dict[str, Any]:
    """Raise 400 when the account cannot actually execute live signals."""
    readiness = account_trading_readiness(collections, account)
    if not readiness["trading_ready"]:
        raise HTTPException(
            status_code=400,
            detail=f"证券账户未就绪：{readiness['trading_status_reason']}",
        )
    return readiness
