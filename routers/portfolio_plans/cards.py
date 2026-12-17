"""Read-only portfolio board cards.

One batched payload for the overview board so the page does not fan out to the
per-plan detail endpoints for every portfolio. Performance metrics are computed
in the browser from the compact daily equity series, using the same
``portfolioPerformance`` helper as the cycle-tab chart, so card and detail
numbers cannot drift apart.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends

from auth import get_current_user

import routers.portfolio_plans as _pp
from . import _offload
from ._shared import _int_value, _jsonable, _optional_float


logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/portfolio-cards")
@_offload
def list_portfolio_cards(current_user: dict = Depends(get_current_user)):
    """Cross-lineage cards: venue, identity, latest snapshot and daily equity."""

    trading_collections = _pp.get_trading_db_collections()
    finance_collections = _pp.get_db_collections()
    data_collections = _pp.get_data_db()
    user_id = _pp._current_user_id(current_user)
    cards = _build_portfolio_cards(
        trading_collections, finance_collections, data_collections, user_id
    )
    return {"success": True, "data": _jsonable({"cards": cards})}


def _build_portfolio_cards(
    trading_collections: Dict[str, Any],
    finance_collections: Dict[str, Any],
    data_collections: Dict[str, Any],
    user_id: str,
) -> List[Dict[str, Any]]:
    portfolios = _pp._list_portfolios_payload(
        trading_collections, finance_collections, user_id
    )
    if not portfolios:
        return []

    plan_docs = _load_latest_plan_docs(trading_collections, user_id, portfolios)
    paper_series = _load_paper_equity_series(trading_collections, user_id, portfolios)

    cards: List[Dict[str, Any]] = []
    for portfolio in portfolios:
        card = dict(portfolio)
        strategy_template_id = str(portfolio.get("strategy_template_id") or "")
        params_hash = str(portfolio.get("params_hash") or "")
        latest_plan_id = str(portfolio.get("latest_plan_id") or "")
        plan = plan_docs.get(latest_plan_id)
        card["initial_capital"] = _card_initial_capital(plan, portfolio)
        card.update(_card_cycle_fields(plan, portfolio.get("rebalance_days")))

        try:
            if str(portfolio.get("execution_venue") or "") == "live":
                card.update(
                    _live_card_enrichment(
                        trading_collections,
                        finance_collections,
                        data_collections,
                        user_id,
                        plan,
                        latest_plan_id,
                        strategy_template_id,
                        params_hash,
                    )
                )
            else:
                card.update(
                    _paper_card_enrichment(
                        trading_collections,
                        user_id,
                        paper_series.get((strategy_template_id, params_hash), []),
                        strategy_template_id,
                        params_hash,
                    )
                )
        except Exception:  # one broken lineage must not blank the whole board
            logger.exception(
                "portfolio card enrichment failed for %s:%s",
                strategy_template_id,
                params_hash,
            )
            card.update(_empty_card_enrichment())
        cards.append(card)
    return cards


def _empty_card_enrichment() -> Dict[str, Any]:
    return {
        "as_of_date": "",
        "equity": None,
        "cash": None,
        "market_value": None,
        "holding_count": None,
        "equity_source": "error",
        "equity_rows": [],
    }


def _load_latest_plan_docs(
    trading_collections: Dict[str, Any],
    user_id: str,
    portfolios: List[Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    plan_ids = sorted(
        {
            str(row.get("latest_plan_id"))
            for row in portfolios
            if row.get("latest_plan_id")
        }
    )
    if not plan_ids:
        return {}
    docs = trading_collections["portfolio_trade_plans"].find(
        {"user_id": user_id, "plan_id": {"$in": plan_ids}},
        {
            "_id": 0,
            "plan_id": 1,
            "strategy_template_id": 1,
            "params_hash": 1,
            "base_date": 1,
            "params_snapshot": 1,
            "summary": 1,
            "capital_basis": 1,
            "initial_capital": 1,
            "next_rebalance_date": 1,
            "elapsed_trading_days_since_rebalance": 1,
        },
    )
    return {
        str(doc.get("plan_id")): doc
        for doc in docs
        if doc.get("plan_id")
    }


def _card_initial_capital(
    plan: Optional[Dict[str, Any]], portfolio: Dict[str, Any]
) -> Optional[float]:
    if plan:
        return _pp._lineage_initial_capital(plan)
    return _optional_float(portfolio.get("initial_capital"))


def _optional_int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _card_cycle_fields(
    plan: Optional[Dict[str, Any]], fallback_rebalance_days: Any
) -> Dict[str, Any]:
    """Rebalance countdown fields taken from the latest plan on the lineage."""

    params = (plan or {}).get("params_snapshot") or {}
    rebalance_days = _optional_int(params.get("rebalance_days"))
    if rebalance_days is None:
        rebalance_days = _optional_int(fallback_rebalance_days)
    elapsed = _optional_int((plan or {}).get("elapsed_trading_days_since_rebalance"))
    remaining = None
    if rebalance_days is not None and elapsed is not None:
        remaining = max(0, rebalance_days - elapsed)
    return {
        "rebalance_days": rebalance_days,
        "elapsed_trading_days": elapsed,
        "remaining_trading_days": remaining,
        "next_rebalance_date": str((plan or {}).get("next_rebalance_date") or ""),
    }


def _load_paper_equity_series(
    trading_collections: Dict[str, Any],
    user_id: str,
    portfolios: List[Dict[str, Any]],
) -> Dict[Tuple[str, str], List[Dict[str, Any]]]:
    """Daily paper equity rows grouped by lineage, deduped by date.

    Legacy rows that predate ``params_hash`` are mapped back through their
    ``plan_id`` so they still join the right lineage.
    """

    wanted = {
        (str(row.get("strategy_template_id") or ""), str(row.get("params_hash") or ""))
        for row in portfolios
        if str(row.get("execution_venue") or "") == "paper"
    }
    if not wanted:
        return {}

    strategy_ids = sorted({key[0] for key in wanted})
    plan_key_map: Dict[str, Tuple[str, str]] = {}
    for plan in trading_collections["portfolio_trade_plans"].find(
        {
            "user_id": user_id,
            "strategy_template_id": {"$in": strategy_ids},
        },
        {"_id": 0, "plan_id": 1, "strategy_template_id": 1, "params_hash": 1},
    ):
        plan_id = str(plan.get("plan_id") or "")
        params_hash = str(plan.get("params_hash") or "")
        if plan_id and params_hash:
            plan_key_map[plan_id] = (
                str(plan.get("strategy_template_id") or ""),
                params_hash,
            )

    rows = trading_collections["portfolio_paper_equity"].find(
        {"user_id": user_id, "strategy_template_id": {"$in": strategy_ids}}
    )

    rows_by_key: Dict[Tuple[str, str], Dict[str, Dict[str, Any]]] = {}
    for row in rows:
        key = (
            str(row.get("strategy_template_id") or ""),
            str(row.get("params_hash") or ""),
        )
        if key not in wanted:
            key = plan_key_map.get(str(row.get("plan_id") or ""), key)
        if key not in wanted:
            continue
        date = str(row.get("date") or "")
        if not date:
            continue
        by_date = rows_by_key.setdefault(key, {})
        existing = by_date.get(date)
        if existing is None or str(row.get("updated_at") or "") >= str(
            existing.get("updated_at") or ""
        ):
            by_date[date] = row

    return {
        key: [by_date[date] for date in sorted(by_date)]
        for key, by_date in rows_by_key.items()
    }


def _paper_card_enrichment(
    trading_collections: Dict[str, Any],
    user_id: str,
    series_rows: List[Dict[str, Any]],
    strategy_template_id: str,
    params_hash: str,
) -> Dict[str, Any]:
    latest = series_rows[-1] if series_rows else {}
    source = "portfolio_paper_equity"
    equity_rows = _compact_equity_rows(series_rows)

    if not latest:
        latest = _latest_paper_position_doc(
            trading_collections, user_id, strategy_template_id, params_hash
        )
        source = "paper_position_snapshot"
        equity = _optional_float(latest.get("equity"))
        if equity is not None and latest.get("as_of_date"):
            equity_rows = [
                {"date": str(latest.get("as_of_date")), "equity": equity}
            ]

    latest_positions = _paper_positions_for_latest_row(
        trading_collections, user_id, latest, strategy_template_id, params_hash
    )
    return {
        "as_of_date": str(latest.get("date") or latest.get("as_of_date") or ""),
        "equity": _optional_float(latest.get("equity")),
        "cash": _optional_float(latest.get("cash")),
        "market_value": _optional_float(latest.get("market_value")),
        "holding_count": _holding_count(latest_positions),
        "equity_source": source,
        "equity_rows": equity_rows,
    }


def _live_card_enrichment(
    trading_collections: Dict[str, Any],
    finance_collections: Dict[str, Any],
    data_collections: Dict[str, Any],
    user_id: str,
    plan: Optional[Dict[str, Any]],
    plan_id: str,
    strategy_template_id: str,
    params_hash: str,
) -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    source = ""
    caveat = ""
    if plan and plan_id:
        chart = _pp._build_lineage_live_equity_chart(
            trading_collections,
            finance_collections,
            data_collections,
            plan,
            user_id,
            plan_id,
        )
        rows = chart.get("rows") or []
        source = str(chart.get("row_source") or "")
        caveat = str(chart.get("caveat") or "")

    latest = rows[-1] if rows else {}
    snapshot = trading_collections["portfolio_live_snapshots"].find_one(
        {
            "user_id": user_id,
            "strategy_template_id": strategy_template_id,
            "params_hash": params_hash,
        },
        {"_id": 0, "positions": 1},
    )
    return {
        "as_of_date": str(latest.get("date") or ""),
        "equity": _optional_float(latest.get("equity")),
        "cash": _optional_float(latest.get("cash")),
        "market_value": _optional_float(latest.get("market_value")),
        "holding_count": _holding_count(snapshot),
        "equity_source": source or "portfolio_live_equity",
        "equity_caveat": caveat,
        "equity_rows": _compact_equity_rows(rows),
    }


def _compact_equity_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    compact: List[Dict[str, Any]] = []
    for row in rows:
        date = str(row.get("date") or "")
        equity = _optional_float(row.get("equity"))
        if date and equity is not None:
            compact.append({"date": date, "equity": equity})
    return compact


def _holding_count(doc: Optional[Dict[str, Any]]) -> Optional[int]:
    if not doc:
        return None
    return sum(
        1
        for position in (doc.get("positions") or [])
        if _int_value(position.get("shares")) > 0
    )


def _latest_paper_position_doc(
    trading_collections: Dict[str, Any],
    user_id: str,
    strategy_template_id: str,
    params_hash: str,
) -> Dict[str, Any]:
    doc = trading_collections["portfolio_paper_positions"].find_one(
        {
            "user_id": user_id,
            "strategy_template_id": strategy_template_id,
            "params_hash": params_hash,
        },
        {
            "_id": 0,
            "plan_id": 1,
            "as_of_date": 1,
            "equity": 1,
            "cash": 1,
            "market_value": 1,
            "positions": 1,
        },
        sort=[("as_of_date", -1)],
    )
    return doc or {}


def _paper_positions_for_latest_row(
    trading_collections: Dict[str, Any],
    user_id: str,
    latest: Dict[str, Any],
    strategy_template_id: str,
    params_hash: str,
) -> Optional[Dict[str, Any]]:
    plan_id = str(latest.get("plan_id") or "")
    as_of_date = str(latest.get("date") or latest.get("as_of_date") or "")
    if plan_id and as_of_date:
        doc = trading_collections["portfolio_paper_positions"].find_one(
            {"user_id": user_id, "plan_id": plan_id, "as_of_date": as_of_date},
            {"_id": 0, "positions": 1},
        )
        if doc:
            return doc
    return _latest_paper_position_doc(
        trading_collections, user_id, strategy_template_id, params_hash
    ) or None
