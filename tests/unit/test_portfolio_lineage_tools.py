import pytest
from fastapi import HTTPException

from services.portfolio_lineage_tools import (
    get_portfolio_lineage_detail,
    list_portfolio_lineages,
)


class _Cursor(list):
    def sort(self, field, direction=None):
        keys = field if isinstance(field, list) else [(field, direction)]
        rows = list(self)
        for sort_field, sort_dir in reversed(keys):
            rows = sorted(
                rows,
                key=lambda row, f=sort_field: row.get(f) or "",
                reverse=sort_dir == -1,
            )
        return _Cursor(rows)

    def limit(self, n):
        return _Cursor(list(self)[:n])


class _Collection:
    def __init__(self, docs=None):
        self.docs = list(docs or [])

    def find(self, query=None, projection=None, sort=None, limit=0):
        rows = _Cursor([dict(doc) for doc in self.docs if self._matches(doc, query or {})])
        if sort:
            rows = rows.sort(sort)
        if limit:
            rows = rows.limit(limit)
        if projection:
            include = {key for key, value in projection.items() if value}
            exclude_id = projection.get("_id") == 0
            projected = []
            for row in rows:
                if include:
                    projected.append({key: row.get(key) for key in include if key in row})
                else:
                    projected.append(row)
            if exclude_id:
                for row in projected:
                    row.pop("_id", None)
            return _Cursor(projected)
        return rows

    def find_one(self, query=None, projection=None, sort=None):
        rows = self.find(query, projection, sort=sort)
        return rows[0] if rows else None

    def distinct(self, key, query=None):
        values = []
        for doc in self.docs:
            if not self._matches(doc, query or {}):
                continue
            value = doc.get(key)
            if value is not None and value not in values:
                values.append(value)
        return values

    def _matches(self, doc, query):
        for key, expected in query.items():
            if key == "$or":
                if not any(self._matches(doc, branch) for branch in expected):
                    return False
                continue
            value = doc.get(key)
            if isinstance(expected, dict):
                if "$in" in expected and value not in expected["$in"]:
                    return False
                if "$nin" in expected and value in expected["$nin"]:
                    return False
                if "$gte" in expected and not (
                    value is not None and value >= expected["$gte"]
                ):
                    return False
                if "$lte" in expected and not (
                    value is not None and value <= expected["$lte"]
                ):
                    return False
                if "$exists" in expected:
                    has_key = value is not None
                    if expected["$exists"] and not has_key:
                        return False
                    if not expected["$exists"] and has_key:
                        return False
                continue
            if value != expected:
                return False
        return True


def _collections():
    plan_base = {
        "record_kind": "trade_plan",
        "strategy_template_id": "growth_cycle_index_enhanced",
        "user_id": "user-1",
        "params_hash": "ba63f7d7df87",
        "strategy_name": "CSI1000 模型评分 Top20 40日",
        "params_snapshot": {
            "model_id": "research-csi1000-clean-raw5",
            "universe_index": "csi1000",
            "index_benchmark_symbol": "000852.SH",
            "top_n": 20,
            "rebalance_days": 40,
            "construction_mode": "industry_neutral",
            "trailing_stop_pct": None,
            "initial_capital": 1000000.0,
        },
    }
    trading = {
        "portfolio_trade_plans": _Collection(
            [
                {
                    **plan_base,
                    "plan_id": "plan-reb",
                    "base_date": "20261123",
                    "execute_date": "20261124",
                    "plan_type": "rebalance",
                    "status": "executed_paper",
                    "is_rebalance_day": True,
                    "next_rebalance_date": "20270119",
                },
                {
                    **plan_base,
                    "plan_id": "plan-mon",
                    "base_date": "20261223",
                    "plan_type": "monitor",
                    "status": "generated",
                    "next_rebalance_date": "20270119",
                },
                {
                    **plan_base,
                    "plan_id": "plan-other-user",
                    "user_id": "user-2",
                    "base_date": "20261223",
                    "plan_type": "monitor",
                    "status": "generated",
                },
            ]
        ),
        "portfolio_lineage_controls": _Collection(
            [
                {
                    "user_id": "user-1",
                    "strategy_template_id": "growth_cycle_index_enhanced",
                    "params_hash": "ba63f7d7df87",
                    "execution_venue": "paper",
                    "paused": False,
                    "narrative": {
                        "title": "raw5 40 日 cadence 对照（纸面）",
                        "status": "paper，2026-11-24 建立。",
                    },
                },
                {
                    "user_id": "user-2",
                    "strategy_template_id": "growth_cycle_index_enhanced",
                    "params_hash": "ba63f7d7df87",
                    "execution_venue": "paper",
                    "paused": False,
                    "narrative": {"title": "other user"},
                },
            ]
        ),
        "portfolio_paper_equity": _Collection(
            [
                {"user_id": "user-1", "strategy_template_id": "growth_cycle_index_enhanced", "params_hash": "ba63f7d7df87", "date": "20261124", "equity": 941360.49, "cash": 1037.4, "market_value": 940323.09, "plan_id": "plan-reb", "updated_at": "2026-11-24T10:50:01"},
                {"user_id": "user-1", "strategy_template_id": "growth_cycle_index_enhanced", "params_hash": "ba63f7d7df87", "date": "20261125", "equity": 904427.51, "cash": 1037.4, "market_value": 903390.11, "plan_id": "plan-reb", "updated_at": "2026-11-25T10:50:02"},
                {"user_id": "user-1", "strategy_template_id": "growth_cycle_index_enhanced", "params_hash": "ba63f7d7df87", "date": "20261125", "equity": 999999.0, "cash": 0.0, "market_value": 0.0, "plan_id": "plan-reb", "updated_at": "2026-11-24T10:00:00"},
                {"user_id": "user-1", "strategy_template_id": "growth_cycle_index_enhanced", "params_hash": "ba63f7d7df87", "date": "20261223", "equity": 952031.02, "cash": 1037.4, "market_value": 950993.62, "plan_id": "plan-reb", "updated_at": "2026-12-23T10:50:00"},
                {"user_id": "user-2", "strategy_template_id": "growth_cycle_index_enhanced", "params_hash": "ba63f7d7df87", "date": "20261223", "equity": 1.0, "cash": 1.0, "market_value": 0.0, "plan_id": "plan-other-user", "updated_at": "2026-12-23T10:50:00"},
            ]
        ),
        "portfolio_paper_positions": _Collection(
            [
                {
                    "user_id": "user-1",
                    "strategy_template_id": "growth_cycle_index_enhanced",
                    "params_hash": "ba63f7d7df87",
                    "as_of_date": "20261223",
                    "plan_id": "plan-reb",
                    "equity": 952031.02,
                    "cash": 1037.4,
                    "market_value": 950993.62,
                    "positions": [
                        {"symbol": "688627.SH", "name": "精智达", "industry": "专用机械", "shares": 252, "cost_basis": 205.75, "mark_price": 184.61, "market_value": 46521.72, "price_trade_date": "20261223", "price_source": "close"},
                        {"symbol": "002507.SZ", "name": "涪陵榨菜", "industry": "食品", "shares": 4200, "cost_basis": 11.5, "mark_price": 12.25, "market_value": 51450.0, "price_trade_date": "20261223", "price_source": "close"},
                    ],
                    "updated_at": "2026-12-23T10:50:00",
                }
            ]
        ),
        "portfolio_paper_executions": _Collection(
            [
                {"execution_id": "e1", "user_id": "user-1", "plan_id": "plan-reb", "symbol": "002046.SZ", "name": "国机精工", "action": "buy", "quantity": 1500, "price": 32.51, "amount": 48765.0, "execute_date": "20261124", "created_at": "2026-11-24T01:00:01"},
                {"execution_id": "e2", "user_id": "user-1", "plan_id": "plan-reb", "symbol": "688627.SH", "name": "精智达", "action": "buy", "quantity": 252, "price": 205.75, "amount": 51849.0, "execute_date": "20261124", "created_at": "2026-11-24T01:00:02"},
                {"execution_id": "e3", "user_id": "user-2", "plan_id": "plan-other-user", "symbol": "000001.SZ", "action": "buy", "quantity": 100, "price": 1.0, "amount": 100.0, "execute_date": "20261124"},
            ]
        ),
    }
    finance = {
        "trade_signals": _Collection([]),
        "trade_executions": _Collection([]),
    }
    return trading, finance


def test_list_portfolio_lineages_scopes_to_user_and_exposes_narrative():
    trading, finance = _collections()
    payload = list_portfolio_lineages(trading, finance, "user-1")

    assert payload["success"] is True
    assert payload["count"] == 1
    item = payload["portfolios"][0]
    assert item["params_hash"] == "ba63f7d7df87"
    assert item["execution_venue"] == "paper"
    assert item["name"] == "raw5 40 日 cadence 对照（纸面）"
    assert item["model_id"] == "research-csi1000-clean-raw5"
    assert item["latest_plan_id"] == "plan-mon"
    assert item["rebalance_days"] == 40
    assert "portfolio_research_jobs" in payload["note"]


def test_lineage_detail_by_params_hash_returns_equity_positions_and_executions():
    trading, finance = _collections()
    payload = get_portfolio_lineage_detail(
        trading,
        finance,
        "user-1",
        params_hash="ba63f7d7df87",
    )

    assert payload["success"] is True
    assert payload["resolved_by"] == "params_hash"
    assert payload["portfolio"]["params_hash"] == "ba63f7d7df87"
    assert payload["current_plan"]["plan_id"] == "plan-mon"
    assert payload["current_plan"]["next_rebalance_date"] == "20270119"
    assert payload["params"]["model_id"] == "research-csi1000-clean-raw5"
    assert payload["params"]["rebalance_days"] == 40

    equity = payload["equity"]
    assert [row["date"] for row in equity["rows"]] == ["20261124", "20261125", "20261223"]
    # stale duplicate on 20261125 is discarded in favor of the latest updated_at
    assert equity["rows"][1]["equity"] == pytest.approx(904427.51)
    assert equity["total_rows"] == 3
    assert equity["truncated"] is False

    positions = payload["latest_positions"]
    assert positions["as_of_date"] == "20261223"
    assert positions["position_count"] == 2
    assert positions["industry_weights_pct"]["食品"] == pytest.approx(5.4, abs=0.1)
    assert positions["industry_weights_pct"]["专用机械"] == pytest.approx(4.89, abs=0.1)

    executions = payload["executions"]
    assert executions["total_rows"] == 2
    assert [row["execution_id"] for row in executions["rows"]] == ["e1", "e2"]
    assert executions["rows"][0]["quantity"] == 1500
    assert payload["plans"]["total_rows"] >= 2


def test_lineage_detail_by_plan_id_resolves_same_lineage_and_enforces_owner():
    trading, finance = _collections()
    payload = get_portfolio_lineage_detail(
        trading,
        finance,
        "user-1",
        plan_id="plan-reb",
    )
    assert payload["resolved_by"] == "plan_id"
    assert payload["portfolio"]["params_hash"] == "ba63f7d7df87"
    assert payload["current_plan"]["plan_id"] == "plan-reb"

    with pytest.raises(HTTPException) as exc:
        get_portfolio_lineage_detail(
            trading,
            finance,
            "user-1",
            plan_id="plan-other-user",
        )
    assert exc.value.status_code == 404


def test_lineage_detail_filters_dates_limits_equity_and_skips_optional_blocks():
    trading, finance = _collections()
    payload = get_portfolio_lineage_detail(
        trading,
        finance,
        "user-1",
        params_hash="ba63f7d7df87",
        start_date="2026-11-25",
        end_date="2026-12-23",
        equity_limit=1,
        include_positions=False,
        include_executions=False,
    )

    assert [row["date"] for row in payload["equity"]["rows"]] == ["20261223"]
    assert payload["equity"]["total_rows"] == 2
    assert payload["equity"]["truncated"] is True
    assert payload["latest_positions"] is None
    assert payload["executions"] is None


def test_lineage_detail_validates_date_range_and_missing_identifier():
    trading, finance = _collections()

    with pytest.raises(HTTPException) as exc:
        get_portfolio_lineage_detail(trading, finance, "user-1")
    assert exc.value.status_code == 400

    with pytest.raises(HTTPException) as exc:
        get_portfolio_lineage_detail(
            trading, finance, "user-1", params_hash="ba63f7d7df87", start_date="2026/11/24"
        )
    assert exc.value.status_code == 400

    with pytest.raises(HTTPException) as exc:
        get_portfolio_lineage_detail(
            trading,
            finance,
            "user-1",
            params_hash="ba63f7d7df87",
            start_date="20261223",
            end_date="20261124",
        )
    assert exc.value.status_code == 400


def test_lineage_detail_404s_unknown_params_hash():
    trading, finance = _collections()
    with pytest.raises(HTTPException) as exc:
        get_portfolio_lineage_detail(
            trading, finance, "user-1", params_hash="deadbeef0000"
        )
    assert exc.value.status_code == 404
