"""Read-only MCP helpers for live/paper portfolio lineages.

A portfolio lineage is identified by ``(strategy_template_id, params_hash)``
and is *not* a ``portfolio_research_jobs`` sweep job. These helpers expose the
paper ledger already used by ``quant-api`` (equity curve, position snapshots,
paper executions, plan history, lineage narrative) to DSH read-only MCP tools.

All reads are scoped to ``user_id``; no writes and no background work happen
here.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException

# Fields shown for the resolved plan. This keeps the MCP payload compact while
# preserving the knobs an attribution/review agent actually needs.
_PARAM_KEYS = (
    "model_id",
    "score_type",
    "score_column",
    "universe_index",
    "index_benchmark_symbol",
    "top_n",
    "rebalance_days",
    "construction_mode",
    "max_industry_weight",
    "holding_buffer_n",
    "trailing_stop_pct",
    "initial_capital",
    "execution_price",
    "transaction_cost",
    "cash_buffer",
    "candidate_pool_enabled",
    "regime_cash",
    "capital_basis",
    "paper_execution_mode",
)

_POSITION_KEYS = (
    "symbol",
    "name",
    "industry",
    "shares",
    "cost_basis",
    "mark_price",
    "market_value",
    "price_trade_date",
    "price_source",
)

_EXECUTION_KEYS = (
    "execution_id",
    "plan_id",
    "symbol",
    "name",
    "action",
    "quantity",
    "price",
    "amount",
    "blocker",
    "execute_date",
    "price_source",
    "price_trade_date",
    "created_at",
)

_PLAN_KEYS = (
    "plan_id",
    "base_date",
    "execute_date",
    "plan_type",
    "status",
    "is_rebalance_day",
    "next_rebalance_date",
    "rebalance_days",
    "strategy_name",
    "record_kind",
    "created_at",
)


def _iso(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _to_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _normalize_date(value: Optional[str], field: str) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip().replace("-", "")
    if not text:
        return None
    if len(text) != 8 or not text.isdigit():
        raise HTTPException(status_code=400, detail=f"{field} must be YYYYMMDD")
    return text


def _portfolio_summary(row: Dict[str, Any]) -> Dict[str, Any]:
    narrative = row.get("narrative") or None
    title = (narrative or {}).get("title") if isinstance(narrative, dict) else None
    return {
        "strategy_template_id": row.get("strategy_template_id"),
        "params_hash": row.get("params_hash"),
        "params_hash_short": row.get("params_hash_short"),
        "name": title or row.get("strategy_name") or row.get("param_summary") or "",
        "strategy_name": row.get("strategy_name"),
        "execution_venue": row.get("execution_venue"),
        "paused": bool(row.get("paused")),
        "excluded_symbols": row.get("excluded_symbols") or [],
        "narrative": narrative,
        "latest_plan_id": row.get("latest_plan_id"),
        "latest_plan_status": row.get("latest_plan_status"),
        "latest_plan_type": row.get("latest_plan_type"),
        "model_id": row.get("model_id"),
        "universe_index": row.get("universe_index"),
        "top_n": row.get("top_n"),
        "rebalance_days": row.get("rebalance_days"),
        "construction_mode": row.get("construction_mode"),
        "holding_buffer_n": row.get("holding_buffer_n"),
        "param_summary": row.get("param_summary"),
        "initial_capital": row.get("initial_capital"),
        "plan_count": row.get("plan_count"),
        "first_base_date": row.get("first_base_date"),
        "last_base_date": row.get("last_base_date"),
    }


def list_portfolio_lineages(
    trading_collections: Dict[str, Any],
    finance_collections: Dict[str, Any],
    user_id: str,
) -> Dict[str, Any]:
    """List the user's live and paper portfolio lineages."""

    from routers.portfolio_plans import _list_portfolios_payload

    rows = _list_portfolios_payload(trading_collections, finance_collections, user_id)
    portfolios = [_portfolio_summary(row) for row in rows]
    return {
        "success": True,
        "count": len(portfolios),
        "portfolios": portfolios,
        "note": (
            "params_hash identifies a live/paper portfolio lineage. "
            "For parameter sweep jobs use portfolio_research_jobs instead."
        ),
    }


def _resolve_lineage(
    trading_collections: Dict[str, Any],
    finance_collections: Dict[str, Any],
    user_id: str,
    *,
    params_hash: Optional[str],
    plan_id: Optional[str],
    strategy_template_id: Optional[str],
) -> Tuple[Dict[str, Any], Dict[str, Any], str, str]:
    from routers.portfolio_plans import (
        _list_portfolios_payload,
        _require_plan,
    )

    portfolios = _list_portfolios_payload(trading_collections, finance_collections, user_id)
    if plan_id:
        plan = _require_plan(trading_collections, plan_id, {"id": user_id})
        stid = str(plan.get("strategy_template_id") or "")
        phash = str(plan.get("params_hash") or "")
        lineage = next(
            (
                row
                for row in portfolios
                if str(row.get("strategy_template_id") or "") == stid
                and str(row.get("params_hash") or "") == phash
            ),
            None,
        )
        if lineage is None:
            raise HTTPException(status_code=404, detail="portfolio lineage not found")
        return lineage, plan, stid, phash

    if not params_hash:
        raise HTTPException(status_code=400, detail="params_hash or plan_id is required")
    matches = [
        row for row in portfolios if str(row.get("params_hash") or "") == params_hash
    ]
    if strategy_template_id:
        matches = [
            row
            for row in matches
            if str(row.get("strategy_template_id") or "") == strategy_template_id
        ]
    if not matches:
        raise HTTPException(status_code=404, detail="portfolio lineage not found")
    if len(matches) > 1:
        candidates = [
            {
                "strategy_template_id": row.get("strategy_template_id"),
                "params_hash": row.get("params_hash"),
                "name": row.get("strategy_name") or row.get("param_summary"),
            }
            for row in matches
        ]
        raise HTTPException(
            status_code=400,
            detail={
                "message": "multiple lineages match params_hash; pass strategy_template_id or plan_id",
                "candidates": candidates,
            },
        )
    lineage = matches[0]
    latest_plan_id = str(lineage.get("latest_plan_id") or "")
    if not latest_plan_id:
        raise HTTPException(status_code=404, detail="portfolio lineage has no plan")
    plan = _require_plan(trading_collections, latest_plan_id, {"id": user_id})
    return (
        lineage,
        plan,
        str(lineage.get("strategy_template_id") or ""),
        str(lineage.get("params_hash") or ""),
    )


def _equity_rows(
    trading_collections: Dict[str, Any],
    query: Dict[str, Any],
    start_date: Optional[str],
    end_date: Optional[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    coll = trading_collections.get("portfolio_paper_equity")
    if coll is None:
        return [], []
    q = dict(query)
    date_filter: Dict[str, Any] = {}
    if start_date:
        date_filter["$gte"] = start_date
    if end_date:
        date_filter["$lte"] = end_date
    if date_filter:
        q["date"] = date_filter
    raw = list(
        coll.find(
            q,
            {
                "_id": 0,
                "date": 1,
                "equity": 1,
                "cash": 1,
                "market_value": 1,
                "plan_id": 1,
                "updated_at": 1,
            },
            sort=[("date", 1)],
        )
    )
    by_date: Dict[str, Dict[str, Any]] = {}
    for row in raw:
        date = str(row.get("date") or "")
        if not date:
            continue
        existing = by_date.get(date)
        if existing is None or str(row.get("updated_at") or "") >= str(
            existing.get("updated_at") or ""
        ):
            by_date[date] = row
    ordered = [by_date[key] for key in sorted(by_date)]
    rows = [
        {
            "date": str(row.get("date") or ""),
            "equity": _to_float(row.get("equity")),
            "cash": _to_float(row.get("cash")),
            "market_value": _to_float(row.get("market_value")),
            "plan_id": row.get("plan_id"),
            "updated_at": _iso(row.get("updated_at")),
        }
        for row in ordered
    ]
    return rows, ordered


def _latest_positions_payload(
    trading_collections: Dict[str, Any],
    query: Dict[str, Any],
) -> Dict[str, Any]:
    coll = trading_collections.get("portfolio_paper_positions")
    if coll is None:
        return {}
    return (
        coll.find_one(
            query,
            {"_id": 0},
            sort=[("as_of_date", -1), ("updated_at", -1)],
        )
        or {}
    )


def _position_rows(snapshot: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for raw in snapshot.get("positions") or []:
        if not isinstance(raw, dict):
            continue
        row = {key: raw.get(key) for key in _POSITION_KEYS if raw.get(key) is not None}
        row["shares"] = _to_int(raw.get("shares"))
        for key in ("cost_basis", "mark_price", "market_value"):
            if key in raw:
                row[key] = _to_float(raw.get(key))
        rows.append(row)
    return rows


def _industry_weights(rows: List[Dict[str, Any]], equity: Optional[float]) -> Dict[str, float]:
    total = equity if equity and equity > 0 else sum(
        (_to_float(row.get("market_value")) or 0.0) for row in rows
    )
    if total <= 0:
        return {}
    totals: Dict[str, float] = {}
    for row in rows:
        industry = str(row.get("industry") or "未知")
        totals[industry] = totals.get(industry, 0.0) + (
            _to_float(row.get("market_value")) or 0.0
        )
    return {
        key: round(value / total * 100.0, 2)
        for key, value in sorted(totals.items(), key=lambda item: (-item[1], item[0]))
    }


def _execution_rows(
    trading_collections: Dict[str, Any],
    plan_ids: List[str],
    user_id: str,
    limit: int,
) -> Tuple[List[Dict[str, Any]], int]:
    coll = trading_collections.get("portfolio_paper_executions")
    if coll is None or not plan_ids:
        return [], 0
    query = {"user_id": user_id, "plan_id": {"$in": plan_ids}}
    all_rows = list(
        coll.find(
            query,
            {"_id": 0, **{key: 1 for key in _EXECUTION_KEYS}},
            sort=[("execute_date", -1), ("created_at", -1)],
        )
    )
    total = len(all_rows)
    selected = all_rows[:limit]
    selected.reverse()
    rows = []
    for raw in selected:
        row = {key: raw.get(key) for key in _EXECUTION_KEYS if raw.get(key) is not None}
        row["quantity"] = _to_int(raw.get("quantity"))
        for key in ("price", "amount"):
            if key in raw:
                row[key] = _to_float(raw.get(key))
        row["created_at"] = _iso(raw.get("created_at"))
        rows.append(row)
    return rows, total


def _plan_history(
    trading_collections: Dict[str, Any],
    query: Dict[str, Any],
    limit: int = 40,
) -> Tuple[List[Dict[str, Any]], int]:
    coll = trading_collections.get("portfolio_trade_plans")
    if coll is None:
        return [], 0
    raw = list(
        coll.find(
            query,
            {"_id": 0, **{key: 1 for key in _PLAN_KEYS}},
            sort=[("base_date", -1), ("created_at", -1)],
        )
    )
    total = len(raw)
    rows = []
    for row in raw[:limit]:
        item = {key: row.get(key) for key in _PLAN_KEYS if row.get(key) is not None}
        item["created_at"] = _iso(row.get("created_at"))
        rows.append(item)
    return rows, total


def _resolve_params(plan: Dict[str, Any]) -> Dict[str, Any]:
    merged: Dict[str, Any] = {}
    for key in _PARAM_KEYS:
        if key in (plan.get("params_snapshot") or {}):
            merged[key] = (plan.get("params_snapshot") or {}).get(key)
        elif key in (plan.get("params_override") or {}):
            merged[key] = (plan.get("params_override") or {}).get(key)
    return merged


def get_portfolio_lineage_detail(
    trading_collections: Dict[str, Any],
    finance_collections: Dict[str, Any],
    user_id: str,
    *,
    params_hash: Optional[str] = None,
    plan_id: Optional[str] = None,
    strategy_template_id: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    equity_limit: int = 120,
    include_positions: bool = True,
    include_executions: bool = True,
    execution_limit: int = 100,
) -> Dict[str, Any]:
    """Return paper ledger detail for one portfolio lineage."""

    from routers.portfolio_plans import _lineage_query_for_plan

    start = _normalize_date(start_date, "start_date")
    end = _normalize_date(end_date, "end_date")
    if start and end and start > end:
        raise HTTPException(status_code=400, detail="start_date must be <= end_date")
    limit = max(1, min(int(equity_limit or 120), 240))
    exec_limit = max(1, min(int(execution_limit or 100), 300))

    lineage, plan, stid, phash = _resolve_lineage(
        trading_collections,
        finance_collections,
        user_id,
        params_hash=(params_hash or "").strip() or None,
        plan_id=(plan_id or "").strip() or None,
        strategy_template_id=(strategy_template_id or "").strip() or None,
    )
    query = _lineage_query_for_plan(trading_collections, plan, user_id)
    all_equity, _ = _equity_rows(trading_collections, query, start, end)
    total_equity = len(all_equity)
    equity_rows = all_equity[-limit:]
    equity_truncated = total_equity > len(equity_rows)

    positions_payload: Optional[Dict[str, Any]] = None
    if include_positions:
        snapshot = _latest_positions_payload(trading_collections, query)
        position_rows = _position_rows(snapshot)
        equity = _to_float(snapshot.get("equity"))
        positions_payload = {
            "as_of_date": snapshot.get("as_of_date"),
            "plan_id": snapshot.get("plan_id"),
            "equity": equity,
            "cash": _to_float(snapshot.get("cash")),
            "market_value": _to_float(snapshot.get("market_value")),
            "position_count": len(position_rows),
            "industry_weights_pct": _industry_weights(position_rows, equity),
            "positions": position_rows,
            "updated_at": _iso(snapshot.get("updated_at")),
        }

    executions_payload: Optional[Dict[str, Any]] = None
    if include_executions:
        trade_plans_coll = trading_collections.get("portfolio_trade_plans")
        plan_ids = (
            [str(pid) for pid in trade_plans_coll.distinct("plan_id", query) if pid]
            if trade_plans_coll is not None
            else []
        )
        exec_rows, exec_total = _execution_rows(
            trading_collections, plan_ids, user_id, exec_limit
        )
        executions_payload = {
            "rows": exec_rows,
            "total_rows": exec_total,
            "returned_rows": len(exec_rows),
            "truncated": exec_total > len(exec_rows),
            "first_execute_date": exec_rows[0].get("execute_date") if exec_rows else None,
            "last_execute_date": exec_rows[-1].get("execute_date") if exec_rows else None,
        }

    plan_rows, plan_total = _plan_history(trading_collections, query)
    notes: List[str] = []
    if total_equity == 0:
        notes.append(
            "no paper equity rows for this lineage/date range; "
            "live venue holdings are available via portfolio_snapshot"
        )
    if lineage.get("execution_venue") == "live":
        notes.append(
            "execution_venue=live; this view only includes paper ledger rows "
            "when present, use portfolio_snapshot for brokerage account data"
        )
    if lineage.get("paused"):
        notes.append("lineage is paused")

    return {
        "success": True,
        "portfolio": _portfolio_summary(lineage),
        "resolved_by": "plan_id" if plan_id else "params_hash",
        "current_plan": {
            "plan_id": plan.get("plan_id"),
            "base_date": plan.get("base_date"),
            "score_date": plan.get("score_date"),
            "execute_date": plan.get("execute_date"),
            "plan_type": plan.get("plan_type"),
            "status": plan.get("status"),
            "is_rebalance_day": plan.get("is_rebalance_day"),
            "next_rebalance_date": plan.get("next_rebalance_date"),
            "rebalance_days": plan.get("rebalance_days"),
            "strategy_name": plan.get("strategy_name"),
            "created_at": _iso(plan.get("created_at")),
        },
        "params": _resolve_params(plan),
        "equity": {
            "rows": equity_rows,
            "total_rows": total_equity,
            "returned_rows": len(equity_rows),
            "truncated": equity_truncated,
            "start_date": start,
            "end_date": end,
            "first_date": equity_rows[0]["date"] if equity_rows else None,
            "last_date": equity_rows[-1]["date"] if equity_rows else None,
        },
        "latest_positions": positions_payload,
        "executions": executions_payload,
        "plans": {
            "rows": plan_rows,
            "total_rows": plan_total,
            "returned_rows": len(plan_rows),
            "truncated": plan_total > len(plan_rows),
        },
        "data_quality": {"notes": notes},
    }
