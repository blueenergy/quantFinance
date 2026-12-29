"""
Manual trading operations API
- Retry failed trade signals
- Manually create trade signals
"""

from fastapi import APIRouter, HTTPException, Depends, Query
from pydantic import BaseModel, Field
from typing import Dict, Any, Optional
from datetime import datetime, timezone
from bson import ObjectId
from bson.errors import InvalidId
from db import get_db_collections, get_data_db
from auth import get_current_active_user
from services.live_trade_signals import default_valid_until
from services.trading_readiness import require_trading_ready
from services.trader_signal_reprice import resolve_market_reference_price
from services.position_quotes import resolve_position_quotes, SHANGHAI_TZ
from utils.stock_utils import serialize_doc
from utils.symbol_utils import normalize_symbol
import time
import uuid

router = APIRouter()

_TERMINAL_RETRY_STATUSES = frozenset({"cancelled", "canceled", "partial_cancelled"})


class ManualExecutionRequest(BaseModel):
    """A broker-side fill the user already executed outside the system."""

    securities_account_id: str
    symbol: str
    action: str
    filled_size: int = Field(gt=0, description="成交数量（股）")
    filled_price: float = Field(gt=0, description="成交价格")
    fee: float = Field(default=0.0, ge=0, description="佣金/印花税等合计费用")
    traded_at: Optional[str] = Field(
        default=None,
        description="成交时间，ISO 格式（YYYY-MM-DDTHH:MM:SS）；缺省为当前时间",
    )
    note: str = ""
    client_order_id: Optional[str] = Field(
        default=None,
        description="幂等键：同一笔重复提交时只记一次",
    )
    subaccount_id: Optional[str] = Field(
        default=None,
        description="可选：这笔手工成交归属的子账户（portfolio_subaccounts.subaccount_id）；不填=未归属",
    )

_TERMINAL_RETRY_UNSET_FIELDS = {
    "qmt_order_id": "",
    "broker_order_id": "",
    "cancel_requested_at": "",
    "submitted_at": "",
    "filled_qty": "",
    "avg_price": "",
    "chase_suggestion": "",
    "broker_status": "",
    "broker_status_msg": "",
    "remaining_size": "",
}


def _parse_optional_datetime(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    return None


def _retry_valid_until(signal: Dict[str, Any]) -> datetime:
    """Fresh expiry window for a manual retry, anchored to now (or future activate_after)."""
    now = datetime.now(timezone.utc)
    activate_after = _parse_optional_datetime(signal.get("activate_after"))
    if activate_after is not None and activate_after > now:
        return default_valid_until(now, activate_after)
    return default_valid_until(now, now)


def _load_user_securities_account(
    securities_accounts_coll,
    *,
    user_id: str,
    securities_account_id: str,
) -> Dict[str, Any]:
    if not securities_account_id:
        raise HTTPException(status_code=400, detail="请选择证券账户")

    query_ids = [securities_account_id]
    try:
        query_ids.insert(0, ObjectId(securities_account_id))
    except (InvalidId, TypeError):
        pass

    for query_id in query_ids:
        account = securities_accounts_coll.find_one({"_id": query_id, "user_id": user_id})
        if account:
            return account

    raise HTTPException(status_code=404, detail="证券账户不存在或无权访问")


def _parse_traded_at(value: Optional[str]) -> datetime:
    """Parse the fill timestamp; a naive value is Shanghai wall-clock time."""
    if not value:
        return datetime.now(SHANGHAI_TZ)
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            raise HTTPException(status_code=400, detail="成交时间格式无效，应为 YYYY-MM-DDTHH:MM:SS")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=SHANGHAI_TZ)
    return parsed.astimezone(SHANGHAI_TZ)


def _position_value(pos: Dict[str, Any], quote: Dict[str, Any]) -> float:
    price = float(quote.get("price") or pos.get("last_price") or 0)
    quantity = float(pos.get("qty") or 0)
    if price <= 0 or quantity <= 0:
        return float(pos.get("market_value") or 0)
    return price * quantity


def _manual_position_query(user_id: str, securities_account_id: str, symbol: str) -> Dict[str, Any]:
    base_symbol = symbol.split(".", 1)[0]
    return {
        "user_id": user_id,
        "securities_account_id": securities_account_id,
        "symbol": {"$in": [symbol, base_symbol]},
    }


def _apply_manual_fill_to_positions(
    positions_coll,
    *,
    user_id: str,
    securities_account_id: str,
    symbol: str,
    account: Dict[str, Any],
    action: str,
    filled_size: int,
    filled_price: float,
) -> Optional[Dict[str, Any]]:
    """Adjust one position row; returns the resulting doc (None when flat)."""
    query = _manual_position_query(user_id, securities_account_id, symbol)
    pos = positions_coll.find_one(query)
    today = datetime.now(SHANGHAI_TZ).strftime("%Y%m%d")
    updated_ts = time.time()

    if action == "buy":
        old_qty = float((pos or {}).get("qty") or 0)
        old_cost = float((pos or {}).get("avg_price") or (pos or {}).get("cost_price") or 0)
        new_qty = old_qty + filled_size
        new_cost = (old_cost * old_qty + filled_price * filled_size) / new_qty
        if pos:
            positions_coll.update_one(
                {"_id": pos["_id"]},
                {
                    "$set": {
                        "qty": new_qty,
                        "avg_price": new_cost,
                        "can_use_volume": new_qty,
                        "updated_at": updated_ts,
                        "manual_updated_at": updated_ts,
                        "as_of_date": today,
                        "source": pos.get("source") or "manual",
                    }
                },
            )
            return {**pos, "qty": new_qty, "avg_price": new_cost, "updated_at": updated_ts}
        row = {
            "user_id": user_id,
            "securities_account_id": securities_account_id,
            "account_id": account.get("account_id"),
            "broker": account.get("broker"),
            "symbol": symbol,
            "qty": new_qty,
            "avg_price": filled_price,
            "can_use_volume": new_qty,
            "frozen_volume": 0,
            "last_price": filled_price,
            "market_value": round(filled_price * new_qty, 2),
            "source": "manual",
            "as_of_date": today,
            "updated_at": updated_ts,
            "manual_updated_at": updated_ts,
        }
        result = positions_coll.insert_one(row)
        row["_id"] = result.inserted_id
        return row

    if not pos:
        raise HTTPException(status_code=400, detail="该账户没有这只股票的持仓，无法登记卖出")
    old_qty = float(pos.get("qty") or 0)
    if old_qty < filled_size:
        raise HTTPException(
            status_code=400,
            detail=f"卖出数量 {filled_size} 超过持仓 {old_qty:.0f} 股",
        )
    new_qty = old_qty - filled_size
    if new_qty <= 0:
        positions_coll.delete_one({"_id": pos["_id"]})
        return None
    can_use = float(pos.get("can_use_volume") or 0)
    positions_coll.update_one(
        {"_id": pos["_id"]},
        {
            "$set": {
                "qty": new_qty,
                "can_use_volume": min(can_use, new_qty),
                "updated_at": updated_ts,
                "manual_updated_at": updated_ts,
                "as_of_date": today,
                "source": pos.get("source") or "manual",
            }
        },
    )
    return {**pos, "qty": new_qty, "updated_at": updated_ts}


@router.post("/trade-executions/manual-entry", summary="登记一笔已成交的手工交易")
def create_manual_execution(
    payload: ManualExecutionRequest,
    current_user: dict = Depends(get_current_active_user),
):
    """Record a fill that already happened at the broker.

    The endpoint never places an order. It writes ``finance.trade_executions``
    (the ledger behind the workbench's 明细 and 交易记录), adjusts the manual
    book's ``trader_positions`` and recomputes the account cash / market value
    from the latest quotes. Accounts synced by QMT are overwritten by the next
    broker sync, but the execution record remains.
    """
    collections = get_db_collections()
    data_collections = get_data_db()
    user_id = str(current_user["id"])
    account = _load_user_securities_account(
        collections["securities_accounts"],
        user_id=user_id,
        securities_account_id=str(payload.securities_account_id or "").strip(),
    )
    securities_account_id = str(account["_id"])

    action = str(payload.action or "").strip().lower()
    if action not in {"buy", "sell"}:
        raise HTTPException(status_code=400, detail="操作类型必须是 'buy' 或 'sell'")

    symbol = normalize_symbol(str(payload.symbol or "").strip())
    if not symbol:
        raise HTTPException(status_code=400, detail="股票代码不能为空")
    size = int(payload.filled_size)
    price = float(payload.filled_price)
    fee = float(payload.fee or 0)
    amount = round(size * price, 2)
    traded_at = _parse_traded_at(payload.traded_at)
    traded_ts = traded_at.timestamp()
    # Quotes are resolved against the current session, not the backdated
    # trade date: the book's market value is today's, not the fill day's.
    today_key = datetime.now(SHANGHAI_TZ).strftime("%Y%m%d")

    executions = collections["trade_executions"]
    positions_coll = collections["trader_positions"]
    accounts_coll = collections["trader_accounts"]

    client_order_id = str(payload.client_order_id or "").strip() or None
    if client_order_id:
        existing = executions.find_one({"user_id": user_id, "client_order_id": client_order_id})
        if existing:
            return {
                "success": True,
                "already_recorded": True,
                "message": "该笔成交已登记过",
                "order_id": existing.get("order_id"),
                "execution": serialize_doc(existing),
            }

    account_doc = accounts_coll.find_one(
        {"user_id": user_id, "securities_account_id": securities_account_id}
    )
    cash_delta = (-amount - fee) if action == "buy" else (amount - fee)
    if action == "buy" and account_doc is not None:
        snapshot_cash = float(account_doc.get("cash") or 0)
        if snapshot_cash + cash_delta < -0.01:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"按最近快照可用资金 {snapshot_cash:.2f} 元不足以支付 "
                    f"{amount + fee:.2f} 元；请先记录出入金或核对现金"
                ),
            )

    # Validate the sell quantity before leaving an execution row behind.
    if action == "sell":
        pos = positions_coll.find_one(
            _manual_position_query(user_id, securities_account_id, symbol)
        )
        if not pos:
            raise HTTPException(status_code=400, detail="该账户没有这只股票的持仓，无法登记卖出")
        if float(pos.get("qty") or 0) < size:
            raise HTTPException(
                status_code=400,
                detail=f"卖出数量 {size} 超过持仓 {float(pos.get('qty') or 0):.0f} 股",
            )

    order_id = client_order_id or f"manual-entry-{int(traded_ts)}-{uuid.uuid4().hex[:8]}"
    now_text = datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")
    execution_doc = {
        "order_id": order_id,
        "client_order_id": client_order_id,
        "symbol": symbol,
        "action": action,
        "side": "BUY" if action == "buy" else "SELL",
        "size": size,
        "target_price": price,
        "filled_price": price,
        "filled_size": size,
        "filled_qty": size,
        "amount": amount,
        "commission": fee,
        "total_fee": fee,
        "status": "filled",
        "timestamp": traded_ts,
        "date": traded_at.strftime("%Y-%m-%d"),
        "datetime": traded_at.strftime("%Y-%m-%d %H:%M:%S"),
        "securities_account_id": securities_account_id,
        "account_id": account.get("account_id"),
        "broker": account.get("broker"),
        "user_id": user_id,
        "mode": "manual",
        "strategy": "manual",
        "source": "manual_entry",
        "note": str(payload.note or ""),
        "ingested_at": time.time(),
        "ingest_source": "manual_entry",
        "raw_status": "manual_entry",
        "created_at": now_text,
        "updated_at": now_text,
        "position_applied": False,
        "account_applied": False,
    }
    if payload.subaccount_id:
        execution_doc["subaccount_id"] = str(payload.subaccount_id).strip()
    executions.insert_one(execution_doc)

    updated_position = _apply_manual_fill_to_positions(
        positions_coll,
        user_id=user_id,
        securities_account_id=securities_account_id,
        symbol=symbol,
        account=account,
        action=action,
        filled_size=size,
        filled_price=price,
    )
    executions.update_one(
        {"order_id": order_id, "user_id": user_id},
        {"$set": {"position_applied": True, "updated_at": now_text}},
    )

    # Refresh the traded row's price/market value, then revalue the whole book.
    positions = list(
        positions_coll.find(
            {"user_id": user_id, "securities_account_id": securities_account_id}
        )
    )
    quotes = resolve_position_quotes(data_collections, positions, today=today_key)
    for row in positions:
        quote = quotes.get(str(row.get("symbol") or "")) or {}
        quote_price = float(quote.get("price") or 0)
        if quote_price <= 0:
            continue
        market_value = round(quote_price * float(row.get("qty") or 0), 2)
        positions_coll.update_one(
            {"_id": row["_id"]},
            {"$set": {"last_price": quote_price, "market_value": market_value}},
        )
        row["last_price"] = quote_price
        row["market_value"] = market_value

    account_result = None
    if account_doc is not None:
        cash = round(float(account_doc.get("cash") or 0) + cash_delta, 2)
        available = round(
            float(account_doc.get("available_cash") or account_doc.get("cash") or 0)
            + cash_delta,
            2,
        )
        market_value = round(sum(_position_value(row, quotes.get(str(row.get("symbol") or "")) or {}) for row in positions), 2)
        total_asset = round(cash + market_value, 2)
        accounts_coll.update_one(
            {"_id": account_doc["_id"]},
            {
                "$set": {
                    "cash": cash,
                    "available_cash": available,
                    "buying_power": available,
                    "market_value": market_value,
                    "total_asset": total_asset,
                    "cash_known": True,
                    "manual_updated_at": time.time(),
                    "updated_at": time.time(),
                }
            },
        )
        account_result = {
            "cash": cash,
            "available_cash": available,
            "market_value": market_value,
            "total_asset": total_asset,
        }
    executions.update_one(
        {"order_id": order_id, "user_id": user_id},
        {"$set": {"account_applied": bool(account_result)}},
    )

    execution_doc.update(
        {
            "position_applied": True,
            "account_applied": bool(account_result),
            "updated_at": now_text,
        }
    )
    return {
        "success": True,
        "message": "手工成交已登记",
        "order_id": order_id,
        "execution": serialize_doc(execution_doc),
        "position": serialize_doc(updated_position) if updated_position else None,
        "account": account_result,
    }



@router.post("/trade-signals/manual-retry/{order_id}", summary="手动重试失败的交易信号")
def manual_retry_failed_signal(
    order_id: str,
    current_user: dict = Depends(get_current_active_user)
):
    """手动重试一个失败的交易信号，将其状态重置为pending以便重新执行"""
    try:
        collections = get_db_collections()
        signals_coll = collections["trade_signals"]
        
        user_id = current_user["id"]
        
        # 查找指定的信号
        signal = signals_coll.find_one({
            "order_id": order_id,
            "user_id": user_id
        })
        
        if not signal:
            raise HTTPException(status_code=404, detail=f"交易信号不存在: {order_id}")
        
        current_status = signal.get("status", "unknown")

        # 检查是否为可以重试的状态
        retryable_statuses = ["failed", "rejected", "retry_pending", "cancelled", "canceled", "partial_cancelled"]
        if current_status not in retryable_statuses:
            raise HTTPException(
                status_code=400,
                detail=f"信号状态为 {current_status}，无法重试。仅支持 {', '.join(retryable_statuses)} 状态的信号。"
            )

        is_terminal_retry = current_status in _TERMINAL_RETRY_STATUSES

        # 重置状态为 pending，重置重试次数；重算 valid_until 避免沿用已过期窗口
        update_doc = {
            "$set": {
                "status": "pending",
                "retry_count": 0,
                "last_error": None,
                "updated_at": time.time(),
                "retried_at": time.time(),  # 记录重试时间
                "retried_by": user_id,  # 记录重试用户
                "valid_until": _retry_valid_until(signal),
            }
        }
        # For terminal states, clear old QMT tracking fields so the trader
        # doesn't re-claim the cancelled QMT order by order_remark.
        if is_terminal_retry:
            update_doc["$unset"] = dict(_TERMINAL_RETRY_UNSET_FIELDS)

        update_result = signals_coll.update_one(
            {"order_id": order_id, "user_id": user_id},
            update_doc
        )
        
        if update_result.modified_count == 0:
            raise HTTPException(status_code=500, detail="更新信号状态失败")
        
        return {
            "success": True,
            "message": f"信号 {order_id} 已重置为待执行状态",
            "order_id": order_id,
            "previous_status": current_status,
            "new_status": "pending"
        }
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"重试信号失败: {str(e)}")


@router.post("/trade-signals/manual-create", summary="手动创建交易信号")
def manual_create_signal(
    request: Dict[str, Any],
    current_user: dict = Depends(get_current_active_user)
):
    """手动创建一个交易信号，模拟手动下单"""
    try:
        collections = get_db_collections()
        signals_coll = collections["trade_signals"]
        
        user_id = current_user["id"]
        
        # 从请求体获取参数
        symbol = request.get("symbol")
        action = request.get("action")
        size = request.get("size")
        price = request.get("price")
        strategy = request.get("strategy", "manual")
        securities_account_id = str(request.get("securities_account_id") or "").strip()
        
        if not symbol:
            raise HTTPException(status_code=400, detail="股票代码不能为空")
        
        if not action:
            raise HTTPException(status_code=400, detail="操作类型不能为空")
        
        if not size:
            raise HTTPException(status_code=400, detail="交易数量不能为空")
        
        # 规范化股票代码
        normalized_symbol = normalize_symbol(symbol)
        
        # 验证参数
        if action.lower() not in ["buy", "sell"]:
            raise HTTPException(status_code=400, detail="操作类型必须是 'buy' 或 'sell'")
        
        if size <= 0:
            raise HTTPException(status_code=400, detail="交易数量必须大于0")
        
        # 手动交易必须显式选择证券账户，避免多账户场景下误下到第一个账户。
        securities_accounts_coll = collections["securities_accounts"]
        user_account = _load_user_securities_account(
            securities_accounts_coll,
            user_id=user_id,
            securities_account_id=securities_account_id,
        )
        require_trading_ready(collections, user_account)
        securities_account_id = str(user_account["_id"])

        # 市价单（未带价格）在 quantTrader 的买入资金闸门里算不出预计金额，
        # 会被永久打成 retry_pending（missing_buy_price_for_cash_check）。
        # 这里先解析一个参考价写进信号，闸门和费率/风控估算才有依据。
        try:
            limit_price = float(price) if price not in (None, "") else None
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="价格格式不正确")
        if limit_price is not None and limit_price <= 0:
            raise HTTPException(status_code=400, detail="价格必须大于0")

        reference_price = None
        reference_price_source = None
        if limit_price is None:
            resolved_price, resolved_source = resolve_market_reference_price(normalized_symbol)
            if not resolved_price or resolved_price <= 0:
                raise HTTPException(
                    status_code=400,
                    detail="暂时取不到该标的的参考行情价，请改用限价单",
                )
            reference_price = float(resolved_price)
            reference_price_source = resolved_source

        # 生成订单ID
        order_id = f"manual_{int(time.time())}_{str(uuid.uuid4())[:8]}"

        # 创建信号文档
        signal_doc = {
            "order_id": order_id,
            "symbol": normalized_symbol,
            "action": action.lower(),
            "size": size,
            "price": limit_price,
            "reference_price": reference_price,
            "reference_price_source": reference_price_source,
            "strategy": strategy,
            "user_id": user_id,
            "securities_account_id": securities_account_id,  # 关联证券账户
            "broker": user_account.get("broker", ""),
            "account_id": user_account.get("account_id", ""),
            "status": "pending",  # 新建信号为待执行状态
            "retry_count": 0,
            "timestamp": time.time(),
            "date": datetime.now().strftime("%Y-%m-%d"),
            "datetime": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "is_executable": True,  # 标记为可执行
            "mode": "live",  # 实盘模式
            "source": "manual",  # 标记为手动创建
            "created_by": user_id,
            "manual_entry": True  # 标记为手动输入
        }
        
        # 插入信号
        result = signals_coll.insert_one(signal_doc)
        
        return {
            "success": True,
            "message": "手动交易信号创建成功",
            "order_id": order_id,
            "signal": serialize_doc(signal_doc)
        }
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"创建信号失败: {str(e)}")


@router.get("/trade-signals/failed", summary="获取失败的交易信号")
def get_failed_signals(
    limit: int = Query(100, description="返回记录数量限制"),
    current_user: dict = Depends(get_current_active_user)
):
    """获取当前用户失败的交易信号列表"""
    try:
        collections = get_db_collections()
        signals_coll = collections["trade_signals"]
        
        user_id = current_user["id"]
        
        # 查询失败的信号
        failed_signals = list(signals_coll.find({
            "user_id": user_id,
            "status": {"$in": ["failed", "rejected"]}
        }).sort("timestamp", -1).limit(limit))
        
        signals = [serialize_doc(doc) for doc in failed_signals]
        
        return {
            "success": True,
            "data": signals,
            "count": len(signals)
        }
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"查询失败信号失败: {str(e)}")


@router.get("/trade-signals/manual", summary="获取手动创建的交易信号")
def get_manual_signals(
    limit: int = Query(100, description="返回记录数量限制"),
    current_user: dict = Depends(get_current_active_user)
):
    """获取当前用户手动创建的交易信号列表"""
    try:
        collections = get_db_collections()
        signals_coll = collections["trade_signals"]
        
        user_id = current_user["id"]
        
        # 查询手动创建的信号
        manual_signals = list(signals_coll.find({
            "user_id": user_id,
            "$or": [
                {"source": "manual"},
                {"manual_entry": True}
            ]
        }).sort("timestamp", -1).limit(limit))
        
        signals = [serialize_doc(doc) for doc in manual_signals]
        
        return {
            "success": True,
            "data": signals,
            "count": len(signals)
        }
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"查询手动信号失败: {str(e)}")


@router.post("/trade-signals/batch-retry", summary="批量重试失败的交易信号")
def batch_retry_failed_signals(
    status_filter: str = Query("failed", description="状态筛选: failed, rejected, retry_pending, cancelled, all_failed"),
    limit: int = Query(10, description="最大重试数量"),
    current_user: dict = Depends(get_current_active_user)
):
    """批量重试失败的交易信号"""
    try:
        collections = get_db_collections()
        signals_coll = collections["trade_signals"]

        user_id = current_user["id"]

        # 确定要重试的状态
        valid_statuses = {
            "failed": ["failed"],
            "rejected": ["rejected"],
            "retry_pending": ["retry_pending"],
            "cancelled": ["cancelled", "canceled", "partial_cancelled"],
            "all_failed": ["failed", "rejected", "retry_pending", "cancelled", "canceled", "partial_cancelled"],
        }

        status_list = valid_statuses.get(status_filter, ["failed"])

        # 查询符合条件的信号
        signals_to_retry = list(signals_coll.find({
            "user_id": user_id,
            "status": {"$in": status_list}
        }).sort("timestamp", -1).limit(limit))

        if not signals_to_retry:
            return {
                "success": True,
                "message": f"没有找到状态为 {status_filter} 的信号",
                "retry_count": 0
            }

        # 批量更新：每个信号单独 update_one（支持 $unset）
        retried_count = 0
        retried_order_ids = []
        for signal_doc in signals_to_retry:
            order_id = signal_doc["order_id"]
            status = signal_doc.get("status", "")
            update_doc: Dict[str, Any] = {
                "$set": {
                    "status": "pending",
                    "retry_count": 0,
                    "last_error": None,
                    "updated_at": time.time(),
                    "retried_at": time.time(),
                    "retried_by": user_id,
                    "valid_until": _retry_valid_until(signal_doc),
                }
            }
            if status in _TERMINAL_RETRY_STATUSES:
                update_doc["$unset"] = dict(_TERMINAL_RETRY_UNSET_FIELDS)
            result = signals_coll.update_one(
                {"order_id": order_id, "user_id": user_id},
                update_doc,
            )
            if result.modified_count:
                retried_count += 1
                retried_order_ids.append(order_id)

        return {
            "success": True,
            "message": f"成功重试 {retried_count} 个信号",
            "retry_count": retried_count,
            "order_ids": retried_order_ids,
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"批量重试失败: {str(e)}")


@router.get("/trade-signals/retry-pending", summary="获取待重试的交易信号")
def get_retry_pending_signals(
    limit: int = Query(100, description="返回记录数量限制"),
    current_user: dict = Depends(get_current_active_user)
):
    """获取当前用户待重试的交易信号列表"""
    try:
        collections = get_db_collections()
        signals_coll = collections["trade_signals"]
        
        user_id = current_user["id"]
        
        # 查询待重试的信号
        retry_pending_signals = list(signals_coll.find({
            "user_id": user_id,
            "status": "retry_pending"
        }).sort("timestamp", -1).limit(limit))
        
        signals = [serialize_doc(doc) for doc in retry_pending_signals]
        
        return {
            "success": True,
            "data": signals,
            "count": len(signals)
        }
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"查询待重试信号失败: {str(e)}")


@router.get("/trade-signals/status-summary", summary="获取交易信号状态摘要")
def get_trade_signals_status_summary(
    current_user: dict = Depends(get_current_active_user)
):
    """获取交易信号状态摘要统计"""
    try:
        collections = get_db_collections()
        signals_coll = collections["trade_signals"]
        
        user_id = current_user["id"]
        
        # 统计各种状态的信号数量
        status_counts = {}
        for status in ["pending", "retry_pending", "submitted", "filled", "partial_filled", "rejected", "failed"]:
            count = signals_coll.count_documents({
                "user_id": user_id,
                "status": status
            })
            status_counts[status] = count
        
        # 总数
        total = sum(status_counts.values())
        
        return {
            "success": True,
            "summary": status_counts,
            "total": total
        }
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"查询信号状态摘要失败: {str(e)}")
