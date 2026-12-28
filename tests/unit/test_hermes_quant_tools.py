from datetime import datetime, timedelta

import pytest

from routers.hermes_quant_tools import (
    _foreign_top10_floatholders_payload,
    _stock_earnings_consensus_payload,
    _stock_industry_comparison_payload,
    _stock_valuation_metrics_payload,
)


def _days_ago(days: int) -> str:
    """相对日期，供 earnings_report_rc fixture 使用。

    研报日期不能写死：查询按 ``now - lookback_days``（默认 180 天）滚动过滤，
    写死 ``20260601`` 的用例会在 2026-11-28 之后静默漂出窗口，
    表现为 forward_growth 变 None、data_quality 从 ok 掉成 partial。
    """
    return (datetime.now() - timedelta(days=days)).strftime("%Y%m%d")


class _Collection:
    def __init__(self, docs=None):
        self.docs = list(docs or [])
        self.find_calls = 0

    def find(self, query=None, projection=None, sort=None, limit=0):
        self.find_calls += 1
        rows = [dict(doc) for doc in self.docs if self._matches(doc, query or {})]
        if sort:
            for field, direction in reversed(sort):
                rows.sort(key=lambda row: row.get(field) or "", reverse=direction < 0)
        if limit:
            rows = rows[:limit]
        if projection:
            include_keys = {key for key, value in projection.items() if value}
            exclude_id = projection.get("_id") == 0
            if include_keys:
                rows = [{key: row.get(key) for key in include_keys if key in row} for row in rows]
            if exclude_id:
                rows = [{key: value for key, value in row.items() if key != "_id"} for row in rows]
        return rows

    def distinct(self, key, query=None):
        return sorted({doc.get(key) for doc in self.docs if self._matches(doc, query or {}) and doc.get(key)})

    def _matches(self, doc, query):
        for key, expected in query.items():
            if key == "$or":
                if not any(self._matches(doc, clause) for clause in expected):
                    return False
                continue
            value = doc.get(key)
            if isinstance(expected, dict):
                if "$in" in expected and value not in expected["$in"]:
                    return False
                if "$lt" in expected and not (value < expected["$lt"]):
                    return False
                if "$gte" in expected and not (value >= expected["$gte"]):
                    return False
                if "$lte" in expected and not (value <= expected["$lte"]):
                    return False
                continue
            if value != expected:
                return False
        return True


class _NoBoolData(dict):
    def __bool__(self):
        raise NotImplementedError("Database objects do not implement truth value testing")


def _dq_item(payload, metric):
    for item in payload["data_quality"]["items"]:
        if item["metric"] == metric:
            return item
    raise AssertionError(f"data_quality missing metric: {metric}")


def test_stock_valuation_metrics_builds_tech_fields_from_existing_collections():
    data = {
        "financial_daily_basic": _Collection(
            [
                {
                    "ts_code": "688001.SH",
                    "trade_date": "20260619",
                    "close": 44.33,
                    "pe_ttm": 35.0,
                    "pb": 4.2,
                    "ps_ttm": 8.5,
                    "total_mv": 1_000_000.0,
                    "circ_mv": 800_000.0,
                }
            ]
        ),
        "financial_indicator": _Collection(
            [
                {
                    "ts_code": "688001.SH",
                    "end_date": "20260331",
                    "rd_exp": 120_000_000.0,
                    "grossprofit_margin": 62.5,
                    "netprofit_margin": 18.0,
                    "fcff": 80_000_000.0,
                    "fcfe": 70_000_000.0,
                    "ocfps": 0.8,
                    "roe": 12.0,
                    "roic": 10.0,
                    "tr_yoy": 28.0,
                    "netprofit_yoy": 30.0,
                    "debt_to_assets": 32.0,
                    "q_netprofit_margin": 17.5,
                    "dtprofit_to_profit": 98.5,
                    "opincome_of_ebt": 95.0,
                    "investincome_of_ebt": 2.0,
                    "salescash_to_or": 1.05,
                    "ocf_to_or": 0.35,
                    "ocf_yoy": 12.0,
                    "fixed_assets": 500_000_000.0,
                    "total_fa_trun": 2.5,
                    "capitalized_to_da": 0.8,
                    "roic_yearly": 11.0,
                }
            ]
        ),
        "financial_income": _Collection(
            [
                {
                    "ts_code": "688001.SH",
                    "end_date": "20260331",
                    "revenue": 1_000_000_000.0,
                    "n_income_attr_p": 180_000_000.0,
                }
            ]
        ),
        "stock_info": _Collection(
            [
                {
                    "ts_code": "688001.SH",
                    "symbol": "688001.SH",
                    "name": "科技样本",
                    "industry": "软件开发",
                    "sw_l1": "计算机",
                    "sw_l2": "软件开发",
                }
            ]
        ),
        "financial_mainbz": _Collection(
            [
                {"ts_code": "688001.SH", "end_date": "20260331", "bz_type": "P", "bz_item": "软件", "bz_sales": 1_000.0},
            ]
        ),
    }

    payload = _stock_valuation_metrics_payload("688001.SH", data_collections=data)

    assert payload["success"] is True
    assert payload["resolved_symbol"] == "688001.SH"
    assert payload["name"] == "科技样本"
    assert payload["segments"]["by_type"]["P"]["items"][0]["share_pct"] == pytest.approx(100.0)
    assert payload["market"]["ps_ttm"] == pytest.approx(8.5)
    assert payload["financial"]["revenue_growth_pct"] == pytest.approx(28.0)
    assert payload["derived"]["rd_intensity_pct"] == pytest.approx(12.0)
    assert payload["derived"]["fcff_margin_pct"] == pytest.approx(8.0)
    assert payload["derived"]["rule_of_40_net_margin"] == pytest.approx(46.0)
    assert payload["derived"]["rule_of_40_fcff_margin"] == pytest.approx(36.0)
    assert payload["quality"]["profit_quality"]["q_netprofit_margin"] == pytest.approx(17.5)
    assert payload["quality"]["cash_flow_quality"]["ocf_to_or"] == pytest.approx(0.35)
    assert payload["quality"]["asset_efficiency"]["roic_yearly"] == pytest.approx(11.0)
    assert payload["quality_notes"]
    assert payload["missing"] == []
    assert payload["missing_notes"] == {}
    assert payload["series"][0]["period"] == "20260331"
    assert payload["series"][0]["revenue_growth_pct"] == pytest.approx(28.0)
    assert payload["series"][0]["fcff_margin_pct"] == pytest.approx(8.0)
    assert payload["series"][0]["rd_intensity_pct"] == pytest.approx(12.0)
    assert payload["derived"]["fcff_positive_periods"] == 1
    assert payload["derived"]["fcff_sample_periods"] == 1
    # 只有 1 个交易日样本，分位不足 30 应为 None
    assert payload["valuation_percentiles"]["ps_ttm"] is None
    assert payload["samples"]["daily_count"] == 1
    hist_item = _dq_item(payload, "valuation_percentiles.ps_ttm")
    assert hist_item["status"] == "insufficient_history"
    assert hist_item["must_fix"] is True
    assert "run_stock_daily" in hist_item["repair_command"]


def test_stock_valuation_metrics_builds_segments_from_mainbz():
    data = {
        "financial_daily_basic": _Collection(
            [{"ts_code": "688001.SH", "trade_date": "20260619", "ps_ttm": 8.0}]
        ),
        "financial_indicator": _Collection(
            [{"ts_code": "688001.SH", "end_date": "20260331", "tr_yoy": 20.0}]
        ),
        "financial_income": _Collection(
            [{"ts_code": "688001.SH", "end_date": "20260331", "revenue": 1_000.0}]
        ),
        "stock_info": _Collection([{"ts_code": "688001.SH", "name": "分部样本"}]),
        "financial_mainbz": _Collection(
            [
                # 旧一期，应被忽略
                {"ts_code": "688001.SH", "end_date": "20251231", "bz_type": "P", "bz_item": "旧品", "bz_sales": 50.0},
                # 最新一期 按产品
                {"ts_code": "688001.SH", "end_date": "20260331", "bz_type": "P", "bz_item": "芯片", "bz_sales": 600.0, "bz_profit": 120.0},
                {"ts_code": "688001.SH", "end_date": "20260331", "bz_type": "P", "bz_item": "模组", "bz_sales": 400.0, "bz_profit": 40.0},
                # 最新一期 按地区
                {"ts_code": "688001.SH", "end_date": "20260331", "bz_type": "D", "bz_item": "境内", "bz_sales": 700.0},
                {"ts_code": "688001.SH", "end_date": "20260331", "bz_type": "D", "bz_item": "境外", "bz_sales": 300.0},
            ]
        ),
    }

    payload = _stock_valuation_metrics_payload("688001.SH", data_collections=data)

    segments = payload["segments"]
    assert segments["period"] == "20260331"
    assert set(segments["by_type"].keys()) == {"P", "D"}
    product = segments["by_type"]["P"]
    assert product["item_count"] == 2
    assert product["total_sales_yuan"] == pytest.approx(1000.0)
    # 排序后第一项为占比最大的芯片
    assert product["items"][0]["bz_item"] == "芯片"
    assert product["items"][0]["share_pct"] == pytest.approx(60.0)
    assert product["items"][1]["share_pct"] == pytest.approx(40.0)
    assert "financial_mainbz" not in payload["missing"]


def test_stock_valuation_metrics_marks_missing_mainbz():
    data = {
        "financial_daily_basic": _Collection(
            [{"ts_code": "688009.SH", "trade_date": "20260619", "ps_ttm": 8.0}]
        ),
        "financial_indicator": _Collection(
            [{"ts_code": "688009.SH", "end_date": "20260331", "tr_yoy": 20.0}]
        ),
        "financial_income": _Collection(
            [{"ts_code": "688009.SH", "end_date": "20260331", "revenue": 1_000.0}]
        ),
        "stock_info": _Collection([{"ts_code": "688009.SH", "name": "无分部样本"}]),
        "financial_mainbz": _Collection([]),
    }

    payload = _stock_valuation_metrics_payload("688009.SH", data_collections=data)

    assert payload["segments"]["by_type"] == {}
    assert "financial_mainbz" in payload["missing"]
    assert "financial_mainbz" in payload["missing_notes"]


def test_stock_valuation_metrics_excludes_mainbz_total_and_subtotal_rows():
    data = {
        "financial_daily_basic": _Collection(
            [{"ts_code": "002415.SZ", "trade_date": "20260619", "ps_ttm": 3.0}]
        ),
        "financial_indicator": _Collection(
            [{"ts_code": "002415.SZ", "end_date": "20251231", "tr_yoy": 10.0}]
        ),
        "financial_income": _Collection(
            [{"ts_code": "002415.SZ", "end_date": "20251231", "revenue": 1000.0}]
        ),
        "stock_info": _Collection([{"ts_code": "002415.SZ", "name": "合计行样本"}]),
        "financial_mainbz": _Collection(
            [
                # 去年同期的明细行，用于 YoY
                {"ts_code": "002415.SZ", "end_date": "20241231", "bz_type": "P", "bz_item": "创新业务：热成像", "bz_sales": 200.0},
                {"ts_code": "002415.SZ", "end_date": "20241231", "bz_type": "P", "bz_item": "创新业务：汽车", "bz_sales": 150.0},
                {"ts_code": "002415.SZ", "end_date": "20241231", "bz_type": "P", "bz_item": "创新业务", "bz_sales": 350.0},
                {"ts_code": "002415.SZ", "end_date": "20241231", "bz_type": "P", "bz_item": "主业产品及服务", "bz_sales": 500.0},
                {"ts_code": "002415.SZ", "end_date": "20241231", "bz_type": "P", "bz_item": "产品", "bz_sales": 850.0},
                # 最新一期：明细 + 小计 + 合计同时存在，占比分母不能重复计数
                {"ts_code": "002415.SZ", "end_date": "20251231", "bz_type": "P", "bz_item": "创新业务：热成像", "bz_sales": 250.0},
                {"ts_code": "002415.SZ", "end_date": "20251231", "bz_type": "P", "bz_item": "创新业务：汽车", "bz_sales": 150.0},
                {"ts_code": "002415.SZ", "end_date": "20251231", "bz_type": "P", "bz_item": "创新业务", "bz_sales": 400.0},
                {"ts_code": "002415.SZ", "end_date": "20251231", "bz_type": "P", "bz_item": "主业产品及服务", "bz_sales": 600.0},
                {"ts_code": "002415.SZ", "end_date": "20251231", "bz_type": "P", "bz_item": "产品", "bz_sales": 1000.0},
                {"ts_code": "002415.SZ", "end_date": "20251231", "bz_type": "D", "bz_item": "境内", "bz_sales": 700.0},
                {"ts_code": "002415.SZ", "end_date": "20251231", "bz_type": "D", "bz_item": "境外", "bz_sales": 300.0},
                {"ts_code": "002415.SZ", "end_date": "20251231", "bz_type": "D", "bz_item": "地区", "bz_sales": 1000.0},
                {"ts_code": "002415.SZ", "end_date": "20251231", "bz_type": "I", "bz_item": "智能物联产品及服务", "bz_sales": 1000.0},
                {"ts_code": "002415.SZ", "end_date": "20251231", "bz_type": "I", "bz_item": "行业", "bz_sales": 1000.0},
            ]
        ),
    }

    payload = _stock_valuation_metrics_payload("002415.SZ", data_collections=data)

    product = payload["segments"]["by_type"]["P"]
    assert product["item_count"] == 3
    assert product["total_sales_yuan"] == pytest.approx(1000.0)
    shares = {item["bz_item"]: item["share_pct"] for item in product["items"]}
    assert shares["主业产品及服务"] == pytest.approx(60.0)
    assert shares["创新业务：热成像"] == pytest.approx(25.0)
    assert shares["创新业务：汽车"] == pytest.approx(15.0)
    assert "创新业务" not in shares and "产品" not in shares

    region = payload["segments"]["by_type"]["D"]
    assert region["item_count"] == 2
    assert region["total_sales_yuan"] == pytest.approx(1000.0)
    assert "地区" not in {item["bz_item"] for item in region["items"]}

    industry = payload["segments"]["by_type"]["I"]
    assert industry["item_count"] == 1
    assert industry["items"][0]["share_pct"] == pytest.approx(100.0)

    series_items = {
        item["bz_item"]: item
        for item in payload["segments_series"]["by_type"]["P"]["items"]
    }
    assert set(series_items) == {"创新业务：热成像", "创新业务：汽车", "主业产品及服务"}
    assert series_items["创新业务：热成像"]["yoy_pct"] == pytest.approx(25.0)
    assert series_items["主业产品及服务"]["yoy_pct"] == pytest.approx(20.0)


def test_stock_valuation_metrics_computes_history_percentiles():
    daily = []
    for idx in range(40):
        day = 40 - idx
        daily.append(
            {
                "ts_code": "688004.SH",
                "trade_date": f"202605{day:02d}",
                "close": 30.0,
                "pe_ttm": 20.0 + idx,
                "pb": 3.0 + idx * 0.05,
                "ps_ttm": 5.0 + idx * 0.1,
                "total_mv": 500_000.0,
            }
        )
    data = {
        "financial_daily_basic": _Collection(daily),
        "financial_indicator": _Collection(
            [
                {"ts_code": "688004.SH", "end_date": "20260331", "fcff": 50_000_000.0, "tr_yoy": 25.0, "netprofit_margin": 12.0},
                {"ts_code": "688004.SH", "end_date": "20251231", "fcff": -10_000_000.0, "tr_yoy": 20.0, "netprofit_margin": 8.0},
            ]
        ),
        "financial_income": _Collection(
            [
                {"ts_code": "688004.SH", "end_date": "20260331", "revenue": 1_000_000_000.0},
                {"ts_code": "688004.SH", "end_date": "20251231", "revenue": 900_000_000.0},
            ]
        ),
        "stock_info": _Collection([{"ts_code": "688004.SH", "name": "历史分位样本"}]),
    }

    payload = _stock_valuation_metrics_payload("688004.SH", data_collections=data)

    # 最新交易日(20260540)对应 idx=0，是样本里最低的 pe_ttm/ps_ttm，分位应接近最低
    assert payload["valuation_percentiles"]["pe_ttm"] == pytest.approx(2.5)
    assert payload["valuation_percentiles"]["ps_ttm"] == pytest.approx(2.5)
    assert len(payload["series"]) == 2
    assert payload["derived"]["fcff_positive_periods"] == 1
    assert payload["derived"]["fcff_sample_periods"] == 2


def test_stock_valuation_metrics_marks_missing_quality_fields():
    data = {
        "financial_daily_basic": _Collection(
            [{"ts_code": "688010.SH", "trade_date": "20260619", "ps_ttm": 7.0}]
        ),
        "financial_indicator": _Collection(
            [{"ts_code": "688010.SH", "end_date": "20260331", "netprofit_margin": 15.0, "tr_yoy": 10.0}]
        ),
        "financial_income": _Collection(
            [{"ts_code": "688010.SH", "end_date": "20260331", "revenue": 1_000.0}]
        ),
        "stock_info": _Collection([{"ts_code": "688010.SH", "name": "质量缺字段"}]),
        "financial_mainbz": _Collection(
            [{"ts_code": "688010.SH", "end_date": "20260331", "bz_type": "P", "bz_item": "软件", "bz_sales": 1_000.0}]
        ),
    }

    payload = _stock_valuation_metrics_payload("688010.SH", data_collections=data)

    assert payload["success"] is True
    assert payload["quality"]["profit_quality"]["q_netprofit_margin"] is None
    assert "financial_indicator.q_netprofit_margin" in payload["missing"]
    assert "financial_indicator.ocf_to_or" in payload["missing"]
    assert "financial_indicator.fixed_assets" in payload["missing"]
    assert payload["missing_notes"]["financial_indicator.q_netprofit_margin"]
    gross_item = _dq_item(payload, "financial_indicator.grossprofit_margin")
    assert gross_item["status"] == "missing_field"
    assert gross_item["source_collection"] == "financial_indicator"
    assert "run_financial_sync" in gross_item["repair_command"]
    # 利润质量字段缺失时，profit_quality_alert 不应被误标为 not_triggered，
    # 而应交由对应 missing_field 覆盖，避免“缺数据”与“已评估未触发”冲突。
    alert_metrics = [
        item for item in payload["data_quality"]["items"]
        if item["metric"] == "derived.profit_quality_alert"
    ]
    assert alert_metrics == []
    pq_item = _dq_item(payload, "financial_indicator.q_netprofit_margin")
    assert pq_item["status"] == "missing_field"


def test_stock_valuation_metrics_degrades_with_missing_fields():
    data = {
        "financial_daily_basic": _Collection(
            [{"symbol": "688002.SH", "trade_date": "20260619", "pb": 3.0}]
        ),
        "financial_indicator": _Collection(
            [{"symbol": "688002.SH", "end_date": "20260331", "tr_yoy": 12.0}]
        ),
        "financial_income": _Collection([]),
        "stock_info": _Collection([{"symbol": "688002.SH", "name": "缺字段样本"}]),
    }

    payload = _stock_valuation_metrics_payload("688002.SH", data_collections=data)

    assert payload["success"] is True
    assert payload["market"]["pb"] == pytest.approx(3.0)
    assert payload["market"]["ps_ttm"] is None
    assert payload["derived"]["rd_intensity_pct"] is None
    assert "financial_daily_basic.ps_ttm" in payload["missing"]
    assert "financial_indicator.rd_exp" in payload["missing"]
    assert "financial_income" in payload["missing"]


def test_stock_valuation_metrics_data_quality_marks_insufficient_consensus():
    data = {
        "financial_daily_basic": _Collection(
            [{"ts_code": "688012.SH", "trade_date": "20260619", "pe_ttm": 40.0, "pb": 4.0, "ps_ttm": 8.0, "total_mv": 100_000.0}]
        ),
        "financial_indicator": _Collection(
            [
                {
                    "ts_code": "688012.SH",
                    "end_date": "20260331",
                    "rd_exp": 100.0,
                    "grossprofit_margin": 60.0,
                    "netprofit_margin": 15.0,
                    "fcff": 50.0,
                    "tr_yoy": 20.0,
                    "netprofit_yoy": 20.0,
                    "q_netprofit_margin": 14.0,
                    "dtprofit_to_profit": 95.0,
                    "opincome_of_ebt": 96.0,
                    "investincome_of_ebt": 3.0,
                    "salescash_to_or": 1.0,
                    "ocf_to_or": 0.3,
                    "ocf_yoy": 10.0,
                    "fixed_assets": 1000.0,
                    "total_fa_trun": 2.0,
                    "capitalized_to_da": 0.5,
                    "roic_yearly": 12.0,
                }
            ]
        ),
        "financial_income": _Collection(
            [
                {"ts_code": "688012.SH", "end_date": "20260331", "revenue": 1_000.0, "n_income_attr_p": 100.0, "invest_income": 1.0},
                {"ts_code": "688012.SH", "end_date": "20251231", "n_income_attr_p": 300.0},
                {"ts_code": "688012.SH", "end_date": "20250331", "n_income_attr_p": 80.0},
            ]
        ),
        "financial_mainbz": _Collection(
            [{"ts_code": "688012.SH", "end_date": "20260331", "bz_type": "P", "bz_item": "软件", "bz_sales": 1000.0}]
        ),
        "earnings_report_rc": _Collection(
            [
                {
                    "ts_code": "688012.SH",
                    "report_date": _days_ago(20),
                    "org_name": "机构A",
                    "quarter": "2025Q4",
                    "np": 5_000.0,
                }
            ]
        ),
        "stock_info": _Collection([{"ts_code": "688012.SH", "name": "一致预期不足"}]),
    }

    payload = _stock_valuation_metrics_payload("688012.SH", data_collections=data)

    item = _dq_item(payload, "derived.forward_peg")
    assert item["status"] == "insufficient_consensus"
    assert item["must_fix"] is True
    assert "run_earnings_sync --days 365" in item["repair_command"]


def test_stock_valuation_metrics_data_quality_overall_ok_with_info_items():
    daily = [
        {
            "ts_code": "688013.SH",
            "trade_date": f"202605{40 - idx:02d}",
            "pe_ttm": 30.0 + idx,
            "pb": 3.0 + idx * 0.01,
            "ps_ttm": 8.0 + idx * 0.05,
            "total_mv": 100_000.0,
        }
        for idx in range(40)
    ]
    data = {
        "financial_daily_basic": _Collection(daily),
        "financial_indicator": _Collection(
            [
                {
                    "ts_code": "688013.SH",
                    "end_date": "20260331",
                    "rd_exp": 120.0,
                    "grossprofit_margin": 65.0,
                    "netprofit_margin": 20.0,
                    "fcff": 80.0,
                    "tr_yoy": 25.0,
                    "netprofit_yoy": 30.0,
                    "q_netprofit_margin": 19.0,
                    "dtprofit_to_profit": 98.0,
                    "opincome_of_ebt": 95.0,
                    "investincome_of_ebt": 2.0,
                    "salescash_to_or": 1.1,
                    "ocf_to_or": 0.35,
                    "ocf_yoy": 12.0,
                    "fixed_assets": 1000.0,
                    "total_fa_trun": 2.5,
                    "capitalized_to_da": 0.5,
                    "roic_yearly": 14.0,
                }
            ]
        ),
        "financial_income": _Collection(
            [
                {"ts_code": "688013.SH", "end_date": "20260331", "revenue": 1_000.0, "n_income_attr_p": 100.0, "invest_income": 1.0},
                {"ts_code": "688013.SH", "end_date": "20251231", "n_income_attr_p": 300.0},
                {"ts_code": "688013.SH", "end_date": "20250331", "n_income_attr_p": 80.0},
            ]
        ),
        "financial_mainbz": _Collection(
            [
                {"ts_code": "688013.SH", "end_date": "20250331", "bz_type": "P", "bz_item": "软件", "bz_sales": 800.0},
                {"ts_code": "688013.SH", "end_date": "20260331", "bz_type": "P", "bz_item": "软件", "bz_sales": 1000.0},
            ]
        ),
        "earnings_report_rc": _Collection(
            [
                {"ts_code": "688013.SH", "report_date": _days_ago(20), "org_name": "机构A", "quarter": "2025Q4", "np": 5_000.0},
                {"ts_code": "688013.SH", "report_date": _days_ago(20), "org_name": "机构A", "quarter": "2026Q4", "np": 6_000.0},
            ]
        ),
        "financial_cashflow": _Collection(
            [
                {
                    "ts_code": "688013.SH",
                    "end_date": "20260331",
                    "report_type": 1,
                    "n_cashflow_act": 120.0,
                    "c_pay_acq_const_fiolta": 40.0,
                    "free_cashflow": 80.0,
                    "net_profit": 100.0,
                    "decr_oper_payable": -10.0,
                }
            ]
        ),
        "stock_info": _Collection([{"ts_code": "688013.SH", "name": "质量正常"}]),
    }

    payload = _stock_valuation_metrics_payload("688013.SH", data_collections=data)

    assert payload["data_quality"]["overall"] == "ok"
    assert payload["data_quality"]["summary"]["must_fix_count"] == 0
    alert = _dq_item(payload, "derived.profit_quality_alert")
    assert alert["status"] == "not_triggered"
    assert alert["must_fix"] is False


def test_stock_valuation_metrics_accepts_non_truthy_testable_database_object():
    data = _NoBoolData(
        {
            "financial_daily_basic": _Collection(
                [{"ts_code": "300655.SZ", "trade_date": "20260619", "pe_ttm": 30.0, "ps_ttm": 6.0, "pb": 4.0}]
            ),
            "financial_indicator": _Collection(
                [{"ts_code": "300655.SZ", "end_date": "20260331", "tr_yoy": 20.0}]
            ),
            "financial_income": _Collection(
                [{"ts_code": "300655.SZ", "end_date": "20260331", "revenue": 1_000.0}]
            ),
            "financial_mainbz": _Collection([]),
            "earnings_report_rc": _Collection([]),
            "stock_info": _Collection([{"ts_code": "300655.SZ", "name": "非 bool DB"}]),
        }
    )

    payload = _stock_valuation_metrics_payload("300655.SZ", data_collections=data)

    assert payload["success"] is True
    assert payload["resolved_symbol"] == "300655.SZ"
    assert _dq_item(payload, "derived.forward_peg")["status"] == "insufficient_consensus"


def test_stock_valuation_metrics_matches_symbol_variants():
    data = {
        "financial_daily_basic": _Collection(
            [{"ts_code": "688003.SH", "trade_date": "20260619", "ps_ttm": 6.0}]
        ),
        "financial_indicator": _Collection([]),
        "financial_income": _Collection([]),
        "stock_info": _Collection([{"ts_code": "688003.SH", "name": "变体样本"}]),
    }

    payload = _stock_valuation_metrics_payload("688003", data_collections=data)

    assert payload["success"] is True
    assert payload["resolved_symbol"] == "688003.SH"
    assert payload["market"]["ps_ttm"] == pytest.approx(6.0)


def test_stock_valuation_metrics_computes_normalized_pe_and_profit_alert():
    data = {
        "financial_daily_basic": _Collection(
            [
                {
                    "ts_code": "688111.SH",
                    "trade_date": "20260619",
                    "pe_ttm": 29.0,
                    "total_mv": 3_500.0,
                }
            ]
        ),
        "financial_indicator": _Collection(
            [
                {
                    "ts_code": "688111.SH",
                    "end_date": "20260331",
                    "netprofit_margin": 30.0,
                    "q_netprofit_margin": 136.0,
                    "investincome_of_ebt": 80.5,
                    "dtprofit_to_profit": 98.9,
                    "tr_yoy": 24.0,
                    "fcff": -18_400_000.0,
                },
                {
                    "ts_code": "688111.SH",
                    "end_date": "20251231",
                    "fcff": 500_000_000.0,
                },
            ]
        ),
        "financial_income": _Collection(
            [
                {"ts_code": "688111.SH", "end_date": "20260331", "revenue": 1_000.0, "n_income_attr_p": 100.0},
                {"ts_code": "688111.SH", "end_date": "20251231", "n_income_attr_p": 300.0},
                {"ts_code": "688111.SH", "end_date": "20250331", "n_income_attr_p": 50.0},
            ]
        ),
        "stock_info": _Collection([{"ts_code": "688111.SH", "name": "金山样本"}]),
        "financial_mainbz": _Collection([]),
    }

    payload = _stock_valuation_metrics_payload("688111.SH", data_collections=data)

    assert payload["derived"]["ttm_net_income_yuan"] == pytest.approx(350.0)
    assert payload["derived"]["normalized_pe_ttm"] == pytest.approx(100_000.0)
    assert payload["derived"]["normalized_pe_method"] == "ttm_from_cumulative_income"
    assert payload["derived"]["profit_quality_alert"] is not None
    assert "投资收益" in payload["derived"]["profit_quality_alert"]
    # Q1 累计口径文案应避免说“全年”，并提示归一化 PE
    assert "年内累计" in payload["derived"]["profit_quality_alert"]
    assert "normalized_pe_ttm" in payload["derived"]["profit_quality_alert"]
    assert payload["derived"]["fcff_seasonality_note"] is not None
    assert "Q1" in payload["derived"]["fcff_seasonality_note"]


def test_profit_quality_alert_annual_caliber_wording():
    from routers.hermes_quant_tools import _profit_quality_alert

    annual = _profit_quality_alert(
        {"end_date": "20251231", "investincome_of_ebt": 70.0, "netprofit_margin": 30.0}
    )
    assert annual is not None
    assert "全年" in annual
    # 投资亏损主导也应触发
    loss = _profit_quality_alert(
        {"end_date": "20251231", "investincome_of_ebt": -80.0, "netprofit_margin": 10.0}
    )
    assert loss is not None
    assert "拖累" in loss


def test_stock_valuation_metrics_exposes_invest_income_and_segments_series():
    data = {
        "financial_daily_basic": _Collection(
            [{"ts_code": "688111.SH", "trade_date": "20260619", "ps_ttm": 7.0}]
        ),
        "financial_indicator": _Collection(
            [{"ts_code": "688111.SH", "end_date": "20260331", "tr_yoy": 24.0}]
        ),
        "financial_income": _Collection(
            [
                {
                    "ts_code": "688111.SH",
                    "end_date": "20260331",
                    "revenue": 1_000.0,
                    "invest_income": 200.0,
                }
            ]
        ),
        "stock_info": _Collection([{"ts_code": "688111.SH", "name": "分部增速"}]),
        "financial_mainbz": _Collection(
            [
                {"ts_code": "688111.SH", "end_date": "20250331", "bz_type": "P", "bz_item": "WPS", "bz_sales": 400.0},
                {"ts_code": "688111.SH", "end_date": "20260331", "bz_type": "P", "bz_item": "WPS", "bz_sales": 500.0},
            ]
        ),
    }

    payload = _stock_valuation_metrics_payload("688111.SH", data_collections=data)

    assert payload["financial"]["invest_income_yuan"] == pytest.approx(200.0)
    assert payload["financial"]["invest_income_to_revenue_pct"] == pytest.approx(20.0)
    wps = payload["segments_series"]["by_type"]["P"]["items"][0]
    assert wps["bz_item"] == "WPS"
    assert wps["yoy_pct"] == pytest.approx(25.0)


def test_stock_earnings_consensus_aggregates_forecasts_by_quarter():
    data = {
        "earnings_report_rc": _Collection(
            [
                {
                    "ts_code": "688111.SH",
                    "report_date": _days_ago(20),
                    "org_name": "中信建投",
                    "quarter": "2025Q4",
                    "np": 300_000.0,
                    "op_rt": 1_000_000.0,
                    "eps": 6.5,
                    "rating": "买入",
                },
                {
                    "ts_code": "688111.SH",
                    "report_date": _days_ago(32),
                    "org_name": "华泰证券",
                    "quarter": "2025Q4",
                    "np": 310_000.0,
                    "op_rt": 1_050_000.0,
                    "eps": 6.8,
                    "rating": "增持",
                },
                {
                    "ts_code": "688111.SH",
                    "report_date": _days_ago(11),
                    "org_name": "中信建投",
                    "quarter": "2026Q4",
                    "np": 350_000.0,
                    "op_rt": 1_200_000.0,
                    "eps": 7.2,
                    "rating": "买入",
                },
            ]
        )
    }

    payload = _stock_earnings_consensus_payload("688111.SH", data_collections=data, lookback_days=365)

    assert payload["success"] is True
    assert payload["org_count"] == 2
    q4 = payload["forecasts_by_quarter"]["2025Q4"]
    assert q4["np_median_wan"] == pytest.approx(305_000.0)
    assert q4["sample_count"] == 2
    assert q4["np_sample_count"] == 2
    assert q4["revenue_sample_count"] == 2
    assert payload["rating_distribution"]["买入"] == 2
    assert payload["rating_distribution"]["增持"] == 1
    assert payload["missing"] == []


def test_stock_earnings_consensus_partial_metric_sample_count():
    data = {
        "earnings_report_rc": _Collection(
            [
                {
                    "ts_code": "688111.SH",
                    "report_date": _days_ago(20),
                    "org_name": "机构A",
                    "quarter": "2025Q4",
                    "np": 300_000.0,
                    "eps": 6.5,
                    "rating": "买入",
                },
                {
                    "ts_code": "688111.SH",
                    "report_date": _days_ago(32),
                    "org_name": "机构B",
                    "quarter": "2025Q4",
                    "eps": 6.8,
                    "rating": "买入",
                },
            ]
        )
    }

    payload = _stock_earnings_consensus_payload("688111.SH", data_collections=data, lookback_days=365)
    q4 = payload["forecasts_by_quarter"]["2025Q4"]
    assert q4["sample_count"] == 2
    assert q4["np_sample_count"] == 1
    assert q4["eps_sample_count"] == 2
    assert q4["np_median_wan"] == pytest.approx(300_000.0)


def test_stock_earnings_consensus_degrades_when_empty():
    data = {"earnings_report_rc": _Collection([])}

    payload = _stock_earnings_consensus_payload("688111.SH", data_collections=data)

    assert payload["success"] is True
    assert payload["report_count"] == 0
    # 空响应与正常响应 schema 对齐
    assert payload["deduped_report_count"] == 0
    assert payload["org_count"] == 0
    assert "note" in payload
    assert "earnings_report_rc" in payload["missing"]
    assert payload["missing_notes"]["earnings_report_rc"]


def test_stock_industry_comparison_computes_peer_percentiles():
    symbols = [f"68800{i}.SH" for i in range(1, 6)]
    data = {
        "stock_info": _Collection(
            [
                {
                    "ts_code": ts_code,
                    "name": f"软件{i}",
                    "industry": "软件开发",
                    "sw_l1": "计算机",
                    "sw_l2": "软件开发",
                }
                for i, ts_code in enumerate(symbols, start=1)
            ]
        ),
        "financial_daily_basic": _Collection(
            [
                {
                    "ts_code": ts_code,
                    "trade_date": "20260619",
                    "pe_ttm": 20 + i,
                    "pb": 2 + i,
                    "ps_ttm": 3 + i,
                    "total_mv": 100_000 + i * 10_000,
                }
                for i, ts_code in enumerate(symbols)
            ]
        ),
        "financial_indicator": _Collection(
            [
                {
                    "ts_code": ts_code,
                    "end_date": "20260331",
                    "roe": 8 + i,
                    "netprofit_margin": 10 + i,
                    "grossprofit_margin": 45 + i,
                    "tr_yoy": 15 + i,
                }
                for i, ts_code in enumerate(symbols)
            ]
        ),
    }

    payload = _stock_industry_comparison_payload("688003.SH", data_collections=data)

    assert payload["success"] is True
    assert payload["resolved_symbol"] == "688003.SH"
    assert payload["peer_level"] == "sw_l2"
    assert payload["peer_count"] == 5
    assert payload["as_of"]["market_trade_date"] == "20260619"
    assert payload["metrics"]["market"]["ps_ttm"]["value"] == pytest.approx(5.0)
    assert payload["metrics"]["market"]["ps_ttm"]["peer_median"] == pytest.approx(5.0)
    assert payload["metrics"]["market"]["ps_ttm"]["peer_percentile"] == pytest.approx(60.0)
    assert payload["metrics"]["financial"]["revenue_growth_pct"]["peer_percentile"] == pytest.approx(60.0)


def test_stock_industry_comparison_includes_negative_financials():
    symbols = [f"68820{i}.SH" for i in range(1, 6)]
    margins = [-8, -3, 5, 12, 20]
    data = {
        "stock_info": _Collection(
            [
                {
                    "ts_code": ts_code,
                    "name": f"亏损样本{i}",
                    "industry": "软件开发",
                    "sw_l1": "计算机",
                    "sw_l2": "软件开发",
                }
                for i, ts_code in enumerate(symbols, start=1)
            ]
        ),
        "financial_daily_basic": _Collection(
            [{"ts_code": ts_code, "trade_date": "20260619", "ps_ttm": 5.0} for ts_code in symbols]
        ),
        "financial_indicator": _Collection(
            [
                {"ts_code": ts_code, "end_date": "20260331", "netprofit_margin": margins[i]}
                for i, ts_code in enumerate(symbols)
            ]
        ),
    }

    payload = _stock_industry_comparison_payload("688201.SH", data_collections=data)

    net_margin = payload["metrics"]["financial"]["net_margin_pct"]
    # 5 个样本含 2 个负值，不应被丢弃
    assert net_margin["sample_count"] == 5
    assert net_margin["value"] == pytest.approx(-8.0)
    assert net_margin["peer_median"] == pytest.approx(5.0)
    # 目标自身为最小值，分位应为 1/5 = 20%
    assert net_margin["peer_percentile"] == pytest.approx(20.0)


def test_stock_industry_comparison_falls_back_to_sw_l1_when_l2_missing():
    symbols = [f"30000{i}.SZ" for i in range(1, 6)]
    data = {
        "stock_info": _Collection(
            [
                {
                    "ts_code": ts_code,
                    "name": f"硬件{i}",
                    "industry": "电子设备",
                    "sw_l1": "电子",
                    "sw_l2": None,
                }
                for i, ts_code in enumerate(symbols, start=1)
            ]
        ),
        "financial_daily_basic": _Collection(
            [{"ts_code": ts_code, "trade_date": "20260619", "pb": 2 + i} for i, ts_code in enumerate(symbols)]
        ),
        "financial_indicator": _Collection(
            [{"ts_code": ts_code, "end_date": "20260331", "roe": 5 + i} for i, ts_code in enumerate(symbols)]
        ),
    }

    payload = _stock_industry_comparison_payload("300003.SZ", data_collections=data, level="sw_l2")

    assert payload["success"] is True
    assert payload["requested_level"] == "sw_l2"
    assert payload["peer_level"] == "sw_l1"
    assert payload["peer_value"] == "电子"
    assert payload["metrics"]["market"]["pb"]["sample_count"] == 5


def test_stock_industry_comparison_returns_null_when_peer_sample_is_small():
    symbols = [f"68810{i}.SH" for i in range(1, 4)]
    data = {
        "stock_info": _Collection(
            [
                {
                    "ts_code": ts_code,
                    "name": f"小样本{i}",
                    "industry": "软件开发",
                    "sw_l1": "计算机",
                    "sw_l2": "软件开发",
                }
                for i, ts_code in enumerate(symbols, start=1)
            ]
        ),
        "financial_daily_basic": _Collection(
            [{"ts_code": ts_code, "trade_date": "20260619", "ps_ttm": 4 + i} for i, ts_code in enumerate(symbols)]
        ),
        "financial_indicator": _Collection([]),
    }

    payload = _stock_industry_comparison_payload("688101.SH", data_collections=data)

    assert payload["success"] is True
    assert payload["peer_count"] == 3
    assert payload["metrics"]["market"]["ps_ttm"]["value"] == pytest.approx(4.0)
    assert payload["metrics"]["market"]["ps_ttm"]["peer_median"] is None
    assert payload["metrics"]["market"]["ps_ttm"]["peer_percentile"] is None
    assert payload["metrics"]["market"]["ps_ttm"]["sample_count"] == 3
    assert "同业股票数少于 5" in payload["notes"][0]

    # 放宽 min_peer_count 后，3 个样本即可算出中位数与分位
    relaxed = _stock_industry_comparison_payload(
        "688101.SH", data_collections=data, min_peer_count=3
    )
    assert relaxed["metrics"]["market"]["ps_ttm"]["peer_median"] is not None
    assert relaxed["metrics"]["market"]["ps_ttm"]["peer_percentile"] is not None
    assert relaxed["notes"][0:1] != ["同业股票数少于 5，分位与中位数返回 null"]


def test_stock_valuation_metrics_computes_peg_and_forward_peg():
    data = {
        "financial_daily_basic": _Collection(
            [{"ts_code": "688111.SH", "trade_date": "20260619", "pe_ttm": 40.0, "total_mv": 100_000.0}]
        ),
        "financial_indicator": _Collection(
            [{"ts_code": "688111.SH", "end_date": "20260331", "netprofit_yoy": 20.0, "tr_yoy": 24.0}]
        ),
        "financial_income": _Collection(
            [{"ts_code": "688111.SH", "end_date": "20260331", "revenue": 1_000.0}]
        ),
        "stock_info": _Collection([{"ts_code": "688111.SH", "name": "PEG样本"}]),
        "financial_mainbz": _Collection([]),
        "earnings_report_rc": _Collection(
            [
                {
                    "ts_code": "688111.SH",
                    "report_date": _days_ago(20),
                    "org_name": "机构A",
                    "quarter": "2024Q4",
                    "np": 4_000.0,
                },
                {
                    "ts_code": "688111.SH",
                    "report_date": _days_ago(20),
                    "org_name": "机构A",
                    "quarter": "2025Q4",
                    "np": 5_000.0,
                },
                {
                    "ts_code": "688111.SH",
                    "report_date": _days_ago(20),
                    "org_name": "机构A",
                    "quarter": "2026Q4",
                    "np": 6_000.0,
                },
            ]
        ),
    }

    payload = _stock_valuation_metrics_payload("688111.SH", data_collections=data)

    # peg_hist = pe_ttm / netprofit_yoy = 40 / 20
    assert payload["derived"]["peg_hist"] == pytest.approx(2.0)
    # forward_pe = 总市值(万) / 最近预测财年一致净利(万) = 100000 / 5000
    assert payload["derived"]["forward_growth"]["cur_year"] == "2025Q4"
    assert payload["derived"]["forward_growth"]["next_year"] == "2026Q4"
    assert payload["derived"]["forward_growth"]["growth_pct"] == pytest.approx(20.0)
    assert payload["derived"]["forward_pe"] == pytest.approx(20.0)
    assert payload["derived"]["forward_peg"] == pytest.approx(1.0)


def test_stock_industry_comparison_computes_peg_and_named_peers():
    symbols = [f"68830{i}.SH" for i in range(1, 6)]
    data = {
        "stock_info": _Collection(
            [
                {
                    "ts_code": ts_code,
                    "name": f"软件{i}",
                    "industry": "软件开发",
                    "sw_l1": "计算机",
                    "sw_l2": "软件开发",
                }
                for i, ts_code in enumerate(symbols, start=1)
            ]
        ),
        "financial_daily_basic": _Collection(
            [
                {
                    "ts_code": ts_code,
                    "trade_date": "20260619",
                    "pe_ttm": 20 + i,
                    "ps_ttm": 3 + i,
                    "total_mv": 100_000 + i * 10_000,
                }
                for i, ts_code in enumerate(symbols)
            ]
        ),
        "financial_indicator": _Collection(
            [
                {
                    "ts_code": ts_code,
                    "end_date": "20260331",
                    "netprofit_yoy": 10.0,
                    "netprofit_margin": 12 + i,
                    "tr_yoy": 15 + i,
                }
                for i, ts_code in enumerate(symbols)
            ]
        ),
    }

    payload = _stock_industry_comparison_payload("688303.SH", data_collections=data)

    # 目标 688303 → pe_ttm 22, netprofit_yoy 10 → peg 2.2；同业 peg 中位数 2.2
    assert payload["metrics"]["market"]["peg"]["value"] == pytest.approx(2.2)
    assert payload["metrics"]["market"]["peg"]["peer_median"] == pytest.approx(2.2)
    # 默认点名取市值 Top N，排除目标自身，共 4 个，市值最大者在前
    assert payload["named_peers_source"] == "top_market_cap"
    assert len(payload["named_peers"]) == 4
    top = payload["named_peers"][0]
    assert top["symbol"] == "688305.SH"
    assert top["ps_ttm"] == pytest.approx(7.0)
    assert top["peg"] == pytest.approx(2.4)
    assert all(p["symbol"] != "688303.SH" for p in payload["named_peers"])


def test_stock_industry_comparison_named_peers_by_explicit_symbols():
    symbols = [f"68830{i}.SH" for i in range(1, 6)]
    data = {
        "stock_info": _Collection(
            [
                {
                    "ts_code": ts_code,
                    "name": f"软件{i}",
                    "industry": "软件开发",
                    "sw_l1": "计算机",
                    "sw_l2": "软件开发",
                }
                for i, ts_code in enumerate(symbols, start=1)
            ]
        ),
        "financial_daily_basic": _Collection(
            [
                {
                    "ts_code": ts_code,
                    "trade_date": "20260620" if ts_code == "688305.SH" else "20260618",
                    "pe_ttm": 20 + i,
                    "ps_ttm": 3 + i,
                    "total_mv": 100_000 + i * 10_000,
                }
                for i, ts_code in enumerate(symbols)
            ]
        ),
        "financial_indicator": _Collection(
            [
                {
                    "ts_code": ts_code,
                    "end_date": "20251231" if ts_code == "688301.SH" else "20260331",
                    "netprofit_yoy": 10.0,
                }
                for ts_code in symbols
            ]
        ),
    }

    payload = _stock_industry_comparison_payload(
        "688303.SH", data_collections=data, peer_symbols=["688305.SH", "688301.SH"]
    )

    assert payload["named_peers_source"] == "peer_symbols"
    named = {p["symbol"]: p for p in payload["named_peers"]}
    assert set(named) == {"688305.SH", "688301.SH"}
    assert named["688305.SH"]["peg"] == pytest.approx(2.4)
    assert named["688305.SH"]["trade_date"] == "20260620"
    assert named["688305.SH"]["end_date"] == "20260331"
    assert named["688301.SH"]["peg"] == pytest.approx(2.0)
    assert named["688301.SH"]["trade_date"] == "20260618"
    assert named["688301.SH"]["end_date"] == "20251231"


def test_foreign_top10_floatholders_matches_default_banks(monkeypatch):
    collection = _Collection(
        [
            {
                "ts_code": "000001.SZ",
                "end_date": "20260331",
                "ann_date": "20260420",
                "holder_name": "GOLDMAN SACHS INTERNATIONAL",
                "holder_rank": 7,
                "raw": {"hold_amount": 1200000, "hold_ratio": 0.8},
            },
            {
                "ts_code": "000002.SZ",
                "end_date": "20260331",
                "ann_date": "20260421",
                "holder_name": "UBS AG",
                "holder_rank": 9,
                "hold_amount": 800000,
                "hold_ratio": 0.5,
            },
            {
                "ts_code": "000003.SZ",
                "end_date": "20260331",
                "holder_name": "香港中央结算有限公司",
                "holder_rank": 1,
            },
        ]
    )
    monkeypatch.setattr(
        "routers.hermes_quant_tools._stock_info_map",
        lambda symbols: {
            "000001.SZ": {"name": "平安银行", "industry": "银行"},
            "000002.SZ": {"name": "万科A", "industry": "房地产"},
        },
    )

    payload = _foreign_top10_floatholders_payload(period="20260331", collection=collection)

    assert payload["success"] is True
    assert payload["matched_count"] == 2
    assert payload["by_holder"] == {"高盛": 1, "瑞银/UBS": 1}
    assert payload["results"][0]["ts_code"] == "000001.SZ"
    assert payload["results"][0]["name"] == "平安银行"
    assert payload["results"][0]["hold_amount"] == pytest.approx(1200000)
    assert payload["results"][0]["hold_ratio_pct"] == pytest.approx(0.8)
    assert payload["results"][0]["hold_ratio_display"] == "0.80%"
    assert payload["results"][1]["norm_key"] == "UBS"


def test_foreign_top10_floatholders_filters_aliases_and_new_entries(monkeypatch):
    collection = _Collection(
        [
            {
                "ts_code": "300750.SZ",
                "end_date": "20251231",
                "holder_name": "MORGAN STANLEY & CO. INTERNATIONAL PLC",
            },
            {
                "ts_code": "300750.SZ",
                "end_date": "20260331",
                "holder_name": "摩根斯坦利国际股份有限公司",
                "holder_rank": 8,
            },
            {
                "ts_code": "600519.SH",
                "end_date": "20260331",
                "holder_name": "BARCARLY BANK PLC",
                "holder_rank": 10,
            },
        ]
    )
    monkeypatch.setattr("routers.hermes_quant_tools._stock_info_map", lambda symbols: {})

    payload = _foreign_top10_floatholders_payload(
        period="20260331",
        holders="摩根斯坦利,Barcarly",
        new_only=True,
        collection=collection,
    )

    assert payload["previous_period"] == "20251231"
    assert payload["matched_count"] == 1
    assert payload["results"][0]["ts_code"] == "600519.SH"
    assert payload["results"][0]["norm_key"] == "Barclays"


def test_foreign_top10_floatholders_filters_by_range_return(monkeypatch):
    holders = _Collection(
        [
            {
                "ts_code": "000001.SZ",
                "end_date": "20260331",
                "holder_name": "高盛国际",
                "holder_rank": 8,
            },
            {
                "ts_code": "000002.SZ",
                "end_date": "20260331",
                "holder_name": "瑞银集团",
                "holder_rank": 9,
            },
        ]
    )
    prices = _Collection(
        [
            {"symbol": "000001", "trade_date": "20260102", "close": 10.0},
            {"symbol": "000001", "trade_date": "20260615", "close": 12.5},
            {"symbol": "000002", "trade_date": "20260102", "close": 10.0},
            {"symbol": "000002", "trade_date": "20260615", "close": 14.0},
        ]
    )
    monkeypatch.setattr("routers.hermes_quant_tools._stock_info_map", lambda symbols: {})

    payload = _foreign_top10_floatholders_payload(
        period="20260331",
        return_start="20260101",
        return_end="20260615",
        max_return_pct=30,
        collection=holders,
        price_collection=prices,
    )

    assert payload["matched_count"] == 1
    assert payload["return_filter"]["max_return_pct"] == 30
    assert payload["results"][0]["ts_code"] == "000001.SZ"
    assert payload["results"][0]["return_pct"] == pytest.approx(25.0)
    assert payload["results"][0]["return_pct_display"] == "25.00%"
    assert payload["results"][0]["max_return_pct"] == 30
    assert payload["results"][0]["return_start_trade_date"] == "20260102"
    assert payload["results"][0]["return_end_trade_date"] == "20260615"
    assert payload["results"][0]["range_return"]["return_pct"] == pytest.approx(25.0)
    assert prices.find_calls == 1


def test_foreign_top10_floatholders_reports_period_changes(monkeypatch):
    collection = _Collection(
        [
            {
                "ts_code": "000001.SZ",
                "end_date": "20251231",
                "holder_name": "GOLDMAN SACHS",
                "hold_amount": 100,
                "hold_ratio": 0.5,
            },
            {
                "ts_code": "000001.SZ",
                "end_date": "20260331",
                "holder_name": "GOLDMAN SACHS",
                "hold_amount": 140,
                "hold_ratio": 0.7,
            },
            {
                "ts_code": "000002.SZ",
                "end_date": "20251231",
                "holder_name": "UBS AG",
                "hold_amount": 200,
                "hold_ratio": 1.2,
            },
            {
                "ts_code": "000002.SZ",
                "end_date": "20260331",
                "holder_name": "UBS AG",
                "hold_amount": 150,
                "hold_ratio": 0.8,
            },
            {
                "ts_code": "000003.SZ",
                "end_date": "20260331",
                "holder_name": "BARCLAYS BANK PLC",
                "hold_amount": 90,
                "hold_ratio": 0.3,
            },
            {
                "ts_code": "000004.SZ",
                "end_date": "20251231",
                "holder_name": "MORGAN STANLEY",
                "hold_amount": 80,
                "hold_ratio": 0.25,
            },
        ]
    )
    monkeypatch.setattr("routers.hermes_quant_tools._stock_info_map", lambda symbols: {})

    payload = _foreign_top10_floatholders_payload(period="20260331", collection=collection)
    changes = {(row["ts_code"], row["norm_key"]): row for row in payload["changes"]}

    assert payload["previous_period"] == "20251231"
    assert payload["change_summary"] == {"increased": 1, "decreased": 1, "new": 1, "exited": 1}
    assert changes[("000001.SZ", "GoldmanSachs")]["change_type"] == "increased"
    assert changes[("000001.SZ", "GoldmanSachs")]["hold_amount_chg"] == pytest.approx(40)
    assert changes[("000001.SZ", "GoldmanSachs")]["hold_ratio_chg_display"] == "0.20%"
    assert changes[("000002.SZ", "UBS")]["change_type"] == "decreased"
    assert changes[("000003.SZ", "Barclays")]["change_type"] == "new"
    assert changes[("000004.SZ", "MorganStanley")]["change_type"] == "exited"


def test_stock_valuation_metrics_cash_flow_bridge_attribution():
    # 长海股份(300196.SZ) 2025 年报口径，验证多口径桥接与负 FCF 归因不误判恶化。
    data = {
        "financial_daily_basic": _Collection(
            [{"ts_code": "300196.SZ", "trade_date": "20251231", "pe_ttm": 18.0, "total_mv": 595091.0}]
        ),
        "financial_indicator": _Collection(
            [
                {
                    "ts_code": "300196.SZ",
                    "end_date": "20251231",
                    "ebitda": 717_121_000.0,
                    "daa": 338_948_202.97,
                    "ocfps": 0.3416,
                    "fcff_ps": -0.3793,
                    "fcfe_ps": 0.3327,
                    "cfps": -0.3766,
                    "fcff": -155_021_209.50,
                }
            ]
        ),
        "financial_cashflow": _Collection(
            [
                {
                    "ts_code": "300196.SZ",
                    "end_date": "20251231",
                    "report_type": 1,
                    "n_cashflow_act": 139_632_834.31,
                    "c_pay_acq_const_fiolta": 362_724_649.75,
                    "free_cashflow": -155_021_209.50,
                    "net_profit": 325_577_664.9,
                    "depr_fa_coga_dpba": 302_124_233.42,
                    "amort_intang_assets": 12_057_059.03,
                    "decr_inventories": -47_839_464.03,
                    "decr_oper_payable": -472_665_691.73,
                    "incr_oper_payable": -54_307_864.11,
                    "c_fr_oth_operate_a": 1_193_195_533.34,
                    "oth_cash_pay_oper_act": 1_472_354_758.48,
                    "oth_pay_ral_inv_act": 428_005_000.0,
                    "oth_recp_ral_inv_act": 388_201_610.54,
                }
            ]
        ),
        "financial_income": _Collection(
            [{"ts_code": "300196.SZ", "end_date": "20251231", "revenue": 2_500_000_000.0}]
        ),
        "stock_info": _Collection([{"ts_code": "300196.SZ", "name": "长海股份"}]),
        "financial_mainbz": _Collection([]),
    }

    payload = _stock_valuation_metrics_payload("300196.SZ", data_collections=data)
    cf = payload["cash_flow"]

    assert cf["available"] is True
    # 每股口径直接取 Tushare，不可混用
    assert cf["per_share"]["ocfps"] == pytest.approx(0.3416)
    assert cf["per_share"]["fcff_ps"] == pytest.approx(-0.3793)
    # 三口径绝对额(亿元)
    assert cf["absolute_yi"]["ebitda"] == pytest.approx(7.1712, abs=1e-3)
    assert cf["absolute_yi"]["ocf"] == pytest.approx(1.3963, abs=1e-3)
    assert cf["absolute_yi"]["capex"] == pytest.approx(3.6272, abs=1e-3)
    assert cf["absolute_yi"]["fcf_strict"] == pytest.approx(-2.2309, abs=1e-3)
    assert cf["absolute_yi"]["working_capital_change"] == pytest.approx(-5.7481, abs=1e-3)
    # 理财/定存在投资活动，归因勿张冠李戴
    assert cf["absolute_yi"]["invest_wealth_mgmt_pay"] == pytest.approx(4.2801, abs=1e-3)
    # 桥接恒等式：末步 = fcf_strict
    last_step = cf["bridge"][-1]
    assert last_step["value_yi"] == pytest.approx(-2.2309, abs=1e-3)
    # 负 FCF 但 EBITDA 为正：必须归因为占用，禁止判定盈利恶化
    assert "不得据此判定盈利恶化" in cf["note"]
    assert "营运资本占用" in cf["note"]
    assert "资本开支" in cf["note"]


def test_stock_valuation_metrics_cash_flow_note_handles_missing_ebitda():
    # 季度口径常缺 EBITDA：负 FCF 不得被判定为盈利恶化。
    data = {
        "financial_daily_basic": _Collection(
            [{"ts_code": "300196.SZ", "trade_date": "20260331", "pe_ttm": 18.0, "total_mv": 595091.0}]
        ),
        "financial_indicator": _Collection(
            [
                {
                    "ts_code": "300196.SZ",
                    "end_date": "20260331",
                    "ocfps": -0.163,
                    "fcff_ps": -0.5447,
                    "ebitda": None,
                    "daa": None,
                }
            ]
        ),
        "financial_cashflow": _Collection(
            [
                {
                    "ts_code": "300196.SZ",
                    "end_date": "20260331",
                    "report_type": 1,
                    "n_cashflow_act": -66_632_030.92,
                    "c_pay_acq_const_fiolta": 30_846_845.85,
                    "free_cashflow": -222_608_480.35,
                }
            ]
        ),
        "financial_income": _Collection(
            [{"ts_code": "300196.SZ", "end_date": "20260331", "revenue": 600_000_000.0}]
        ),
        "stock_info": _Collection([{"ts_code": "300196.SZ", "name": "长海股份"}]),
        "financial_mainbz": _Collection([]),
    }

    payload = _stock_valuation_metrics_payload("300196.SZ", data_collections=data)
    note = payload["cash_flow"]["note"]

    assert note is not None
    assert "缺 EBITDA" in note
    assert "DCF 应降权" not in note  # 不得因缺 EBITDA 误判恶化


def test_stock_valuation_metrics_cash_flow_missing_collection_flagged():
    data = {
        "financial_daily_basic": _Collection(
            [{"ts_code": "688111.SH", "trade_date": "20251231", "pe_ttm": 30.0, "total_mv": 3500.0}]
        ),
        "financial_indicator": _Collection(
            [{"ts_code": "688111.SH", "end_date": "20251231", "ocfps": 1.2}]
        ),
        "financial_income": _Collection(
            [{"ts_code": "688111.SH", "end_date": "20251231", "revenue": 1000.0}]
        ),
        "stock_info": _Collection([{"ts_code": "688111.SH", "name": "样本"}]),
        "financial_mainbz": _Collection([]),
    }

    payload = _stock_valuation_metrics_payload("688111.SH", data_collections=data)

    assert payload["cash_flow"]["available"] is False
    cash_flow_items = [it for it in payload["data_quality"]["items"] if it["metric"] == "cash_flow"]
    assert cash_flow_items and cash_flow_items[0]["status"] == "missing_collection"


@pytest.mark.unit
def test_require_mcp_user_token_rejects_missing():
    from fastapi import HTTPException

    from routers.hermes_quant_tools import _require_mcp_user_token

    with pytest.raises(HTTPException) as exc:
        _require_mcp_user_token(None)
    assert exc.value.status_code == 401


@pytest.mark.unit
def test_require_mcp_user_token_rejects_hermes_system():
    from fastapi import HTTPException
    from unittest.mock import patch

    from routers.hermes_quant_tools import _require_mcp_user_token

    with patch(
        "routers.hermes_quant_tools.get_user_from_header_token",
        return_value={"id": "hermes-system", "username": "hermes-system"},
    ):
        with pytest.raises(HTTPException) as exc:
            _require_mcp_user_token("token")
    assert exc.value.status_code == 401


@pytest.mark.unit
def test_require_mcp_user_token_accepts_real_user():
    from unittest.mock import patch

    from routers.hermes_quant_tools import _require_mcp_user_token

    user = {"id": "user-1", "username": "alice", "service_level": "vip"}
    with patch("routers.hermes_quant_tools.get_user_from_header_token", return_value=user):
        assert _require_mcp_user_token("token") == user


# ---------------------------------------------------------------------------
# 组合研究按轴归因（_effective_axes / _axis_marginals / _pairwise_axis_effects）
# ---------------------------------------------------------------------------


def _attr_row(**kwargs):
    row = {
        "index_excess_cumulative_return": 0.0,
        "cumulative_return": 0.0,
        "max_drawdown": -0.1,
    }
    row.update(kwargs)
    return row


@pytest.mark.unit
def test_axis_token_groups_none_and_zero_together():
    from routers.hermes_quant_tools import _axis_token

    assert _axis_token(None) == _axis_token(0.0) == _axis_token(0) == "0"
    assert _axis_token(10) == _axis_token(10.0)


@pytest.mark.unit
def test_effective_axes_surfaces_dimensions_missing_from_sweep_view():
    """sweep_view.sweep_axes 会漏掉真正被扫描的维度，漏掉的必须补上并标 derived。"""
    from routers.hermes_quant_tools import _effective_axes

    rows = [_attr_row(variant="va", top_n=10), _attr_row(variant="vb", top_n=20)]
    axes = {axis["key"]: axis for axis in _effective_axes(rows, [{"key": "top_n", "values": [10, 20]}])}
    assert axes["top_n"].get("source") is None  # 声明轴
    assert axes["variant"]["source"] == "derived"
    assert sorted(axes["variant"]["values"]) == ["va", "vb"]


@pytest.mark.unit
def test_axis_effects_controls_dimensions_missing_from_sweep_axes():
    """未声明的维度也必须控制。

    variant 与 top_n 完全混杂时，控制 variant 后 top_n 没有可比配对（collinear），
    不能让它的差异冒充 top_n 的效应 —— 这正是没有控制 variant 时会犯的错。
    """
    from routers.hermes_quant_tools import _pairwise_axis_effects

    rows = []
    for variant, top_n in (("va", 10), ("vb", 20)):
        for rebalance in (10, 20):
            rows.append(
                _attr_row(
                    variant=variant,
                    top_n=top_n,
                    rebalance_interval_days=rebalance,
                    index_excess_cumulative_return=0.5 if variant == "va" else 0.1,
                )
            )
    sweep_axes = [
        {"key": "top_n", "values": [10, 20]},
        {"key": "rebalance_interval_days", "values": [10, 20]},
    ]
    effects = {entry["axis"]: entry for entry in _pairwise_axis_effects(rows, sweep_axes)}

    assert effects["top_n"]["pairs"] == []
    assert effects["top_n"]["unpaired_reason"] == "collinear_with_other_axes"
    # rebalance 与 variant 正交，配对正常
    assert effects["rebalance_interval_days"]["pairs"]


@pytest.mark.unit
def test_axis_effects_flags_ambiguous_groups_instead_of_picking_arbitrary_rows():
    """组内同轴取值出现两行 = 仍有未受控维度，该组不可比，丢弃而不是任取一行。"""
    from routers.hermes_quant_tools import _pairwise_axis_effects

    rows = []
    for top_n in (10, 20):
        for extra in ("x", "y"):
            rows.append(_attr_row(top_n=top_n, unmapped_dim=extra))
    sweep_axes = [{"key": "top_n", "values": [10, 20]}]

    effects = {entry["axis"]: entry for entry in _pairwise_axis_effects(rows, sweep_axes)}

    assert effects["top_n"]["pairs"] == []
    assert effects["top_n"]["unpaired_reason"] == "ambiguous_groups"


@pytest.mark.unit
def test_axis_effects_verdicts_treat_lower_drawdown_as_better():
    """回撤的 delta 同样是 a − b：delta < 0 表示 a 的回撤更负、即 a 更差。"""
    from routers.hermes_quant_tools import _pairwise_axis_effects

    rows = []
    for stop in (0.08, 0.15):
        for rebalance in (10, 20, 30):
            rows.append(
                _attr_row(
                    trailing_stop_pct=stop,
                    rebalance_interval_days=rebalance,
                    max_drawdown=-0.10 if stop == 0.08 else -0.30,
                    index_excess_cumulative_return=0.4,
                )
            )
    sweep_axes = [
        {"key": "trailing_stop_pct", "values": [0.08, 0.15]},
        {"key": "rebalance_interval_days", "values": [10, 20, 30]},
    ]
    pair = _pairwise_axis_effects(rows, sweep_axes)[0]["pairs"][0]

    assert pair["n_pairs"] == 3
    drawdown = pair["max_drawdown"]
    assert drawdown["a_worse_count"] == 0
    assert drawdown["median_delta"] == pytest.approx(0.2)
    assert drawdown["verdict"] == "a_dominates"
    # 收益两档逐对相同 → no_difference。不能因为 a_worse_count == 0 就说成 a 完胜。
    assert pair["index_excess_cumulative_return"]["verdict"] == "no_difference"
    assert pair["index_excess_cumulative_return"]["median_delta"] == pytest.approx(0.0)


@pytest.mark.unit
def test_axis_marginals_reports_observations_so_truncation_is_visible():
    """每档行数必须返回：截断后各档保留比例不均，均值有偏，先看得数再看均值。"""
    from routers.hermes_quant_tools import _axis_marginals

    rows = [
        _attr_row(top_n=10, index_excess_cumulative_return=0.5),
        _attr_row(top_n=10, index_excess_cumulative_return=0.3),
        _attr_row(top_n=20, index_excess_cumulative_return=0.1),
    ]
    marginal = _axis_marginals(rows, [{"key": "top_n", "values": [10, 20]}])[0]
    by_value = {str(entry["value"]): entry for entry in marginal["values"]}

    assert by_value["10"]["observations"] == 2
    assert by_value["10"]["avg_index_excess_return"] == pytest.approx(0.4)
    assert by_value["20"]["observations"] == 1
    # 按均值降序
    assert [entry["value"] for entry in marginal["values"]] == [10, 20]


class _ScoreCollection:
    """stock_scores / stock_info fake: array containment, find_one with sort, counts."""

    def __init__(self, docs=None):
        self.docs = list(docs or [])

    @staticmethod
    def _matches(doc, query):
        for key, expected in (query or {}).items():
            value = doc.get(key)
            if isinstance(expected, dict) and "$lt" in expected:
                if value is None or str(value) >= str(expected["$lt"]):
                    return False
            elif isinstance(expected, dict) and "$in" in expected:
                if value not in expected["$in"]:
                    return False
            elif isinstance(value, list):
                if expected not in value:
                    return False
            elif value != expected:
                return False
        return True

    def find_one(self, query=None, projection=None, sort=None):
        rows = [dict(d) for d in self.docs if self._matches(d, query)]
        for field, direction in reversed(sort or []):
            rows.sort(key=lambda r: str(r.get(field) or ""), reverse=direction < 0)
        if not rows:
            return None
        doc = rows[0]
        if projection:
            keep = {k for k, v in projection.items() if v}
            return {k: doc.get(k) for k in keep if k in doc}
        return doc

    def find(self, query=None, projection=None):
        rows = [dict(d) for d in self.docs if self._matches(d, query)]
        if projection:
            keep = {k for k, v in projection.items() if v}
            rows = [{k: r.get(k) for k in keep if k in r} for r in rows]
        return rows

    def count_documents(self, query=None):
        return len([d for d in self.docs if self._matches(d, query)])


def test_stock_ranking_ranks_a_single_score_date():
    """One date for the whole ranking — a stale row must not be mixed in."""
    from routers.hermes_quant_tools import _stock_ranking_payload

    # csi1000's floor is 800 rows, so the fresh day has to be a full
    # cross-section for it to be picked at all.
    scores = _ScoreCollection([
        {"symbol": f"S{i:03d}.SH", "index_codes": ["csi1000"], "score_date": "20261124",
         "composite_score": {"balanced": 50 + i}}
        for i in range(800)
    ])
    # AAA also has an older row that scores higher — it belongs to the
    # previous cross-section, not to this one.
    scores.docs.append({"symbol": "AAA.SH", "index_codes": ["csi1000"], "score_date": "20261123",
                         "composite_score": {"balanced": 99}})
    info = _ScoreCollection([])

    payload = _stock_ranking_payload(scores, info, "csi1000", 10, "balanced")
    assert payload["success"] is True
    assert {row["score_date"] for row in payload["ranking"]} == {"20261124"}
    # the top of the ranking comes from the pinned day, not from the stale row
    assert payload["ranking"][0]["symbol"] == "S799.SH"
    assert payload["count"] == 10


def test_stock_ranking_skips_a_partial_cross_section():
    """A day that re-scored only part of an index is not that index's cross-section.

    a500 shares 41 members with csi1000, so those 41 are re-scored every day
    while the rest of a500 stops moving. Ranking a500 on the fresh day would
    silently drop the other 459 members.
    """
    from routers.hermes_quant_tools import _stock_ranking_payload

    docs = [
        {"symbol": f"NEW{i:03d}.SH", "index_codes": ["a500", "csi1000"], "score_date": "20261124",
         "composite_score": {"balanced": 100 - i}}
        for i in range(41)
    ]
    docs += [
        {"symbol": f"OLD{i:03d}.SH", "index_codes": ["a500"], "score_date": "20261123",
         "composite_score": {"balanced": 50 - i}}
        for i in range(400)
    ]
    scores = _ScoreCollection(docs)
    info = _ScoreCollection([])

    payload = _stock_ranking_payload(scores, info, "a500", 100, "balanced")
    assert payload["success"] is True
    assert {row["score_date"] for row in payload["ranking"]} == {"20261123"}
    # the 41 members re-scored on the fresh day are not the ranking
    assert all(row["symbol"].startswith("OLD") for row in payload["ranking"])
    assert payload["count"] == 100


def test_stock_ranking_rejects_an_unknown_index():
    from routers.hermes_quant_tools import _stock_ranking_payload

    payload = _stock_ranking_payload(_ScoreCollection([]), _ScoreCollection([]), "nasdaq100", 10, "balanced")
    assert payload["success"] is False
    assert "不支持" in payload["error"]


# ---------------------------------------------------------------------------
# 指标口径注册表（metric_definition）
# ---------------------------------------------------------------------------

def test_metric_definition_returns_full_index_without_name():
    from routers.hermes_quant_tools import _metric_definition_payload

    payload = _metric_definition_payload(None)
    assert payload["success"] is True
    assert payload["count"] >= 10
    names = {item["name"] for item in payload["metrics"]}
    assert "stock_composite_score" in names
    assert "northbound_turnover" in names
    assert payload["registry"]["schema_version"] == 1


def test_metric_definition_resolves_canonical_name():
    from routers.hermes_quant_tools import _metric_definition_payload

    payload = _metric_definition_payload("margin_balance")
    assert payload["success"] is True
    assert payload["matched_by"] == "name"
    metric = payload["metric"]
    assert metric["name"] == "margin_balance"
    assert "北交所" in metric["definition"]
    assert metric["constraints"]["additive"] is True


def test_metric_definition_resolves_alias():
    from routers.hermes_quant_tools import _metric_definition_payload

    payload = _metric_definition_payload("综合评分")
    assert payload["success"] is True
    assert payload["matched_by"] == "alias"
    assert payload["metric"]["name"] == "stock_composite_score"


def test_metric_definition_rejects_deprecated_alias():
    """北向净流入 必须被拒绝，不能静默返回成交额口径。"""
    from routers.hermes_quant_tools import _metric_definition_payload

    payload = _metric_definition_payload("北向净流入")
    assert payload["success"] is False
    assert "deprecated alias" in payload["error"]
    assert "northbound_turnover" in payload["error"]
    assert "available_metrics" in payload


# ── shenwan PE/PB percentile windows ─────────────────────────────────────────
class _SortedCursor(list):
    def sort(self, field, direction=1):
        return _SortedCursor(
            sorted(self, key=lambda row: row.get(field) or "", reverse=direction < 0)
        )


class _MonthlyCollection:
    def __init__(self, docs):
        self.docs = list(docs)

    def find(self, query=None, projection=None):
        rows = [dict(d) for d in self.docs if d.get("ts_code") == (query or {}).get("ts_code")]
        if projection and projection.get("_id") == 0:
            keep = {k for k, v in projection.items() if v and k != "_id"}
            rows = [{k: r.get(k) for k in keep} for r in rows]
        return _SortedCursor(rows)


def test_years_before_clamps_leap_day():
    from routers.hermes_quant_tools import _years_before

    assert _years_before("20261214", 5) == "20211214"
    assert _years_before("20240229", 5) == "20190228"
    assert _years_before("20200101", 10) == "20100101"
    assert _years_before("", 5) == "00000000"


def test_shenwan_pe_pb_uses_date_windows_not_row_counts(monkeypatch):
    """A sparse monthly series must not stretch rows[-60:] over a decade."""
    import asyncio

    from routers import hermes_quant_tools as hq

    dates = [
        "20160129", "20170131", "20180131", "20190131", "20200131",
        "20210129", "20220131", "20230131", "20240131", "20250131",
        "20251231", "20261214",
    ]
    docs = [
        {"ts_code": "801012.SI", "trade_date": d, "pe": 10.0 + i, "pb": 1.0 + i / 10}
        for i, d in enumerate(dates)
    ]
    monkeypatch.setattr(hq, "data_db", {"sw_monthly": _MonthlyCollection(docs)})

    payload = asyncio.run(hq.shenwan_pe_pb(ts_code="801012.SI", _=True))

    # 5y cutoff = 20211214 => 2022..2026 year-end bars (6), not all 12 rows.
    assert payload["pe_stats"]["5y"]["count"] == 6
    # 10y cutoff = 20161214 => 2017..2026 bars (11 of the 12 rows).
    assert payload["pe_stats"]["10y"]["count"] == 11
    assert payload["pe_stats"]["5y"]["count"] < payload["sample_months"]


# ---------------------------------------------------------------------------
# dsh LLM token 额度（_dsh_usage / dsh-limits / dsh-quota/consume）
# ---------------------------------------------------------------------------


class _QuotaUsageCollection:
    """quota_usage 的内存替身，只实现 find_one / update_one。"""

    def __init__(self):
        self.docs = []

    def find_one(self, query):
        for doc in self.docs:
            if all(doc.get(k) == v for k, v in query.items()):
                return dict(doc)
        return None

    def update_one(self, query, update, upsert=False):
        target = None
        for doc in self.docs:
            if all(doc.get(k) == v for k, v in query.items()):
                target = doc
                break
        if target is None and upsert:
            target = dict(query)
            target.update(update.get("$setOnInsert") or {})
            self.docs.append(target)
        if target is None:
            return
        for key, value in (update.get("$inc") or {}).items():
            target[key] = target.get(key, 0) + value
        target.update(update.get("$set") or {})


def _install_dsh_stubs(monkeypatch, service_level="free"):
    from routers import hermes_quant_tools as hq

    quota = _QuotaUsageCollection()
    user = {"id": "user-1", "username": "alice", "service_level": service_level}
    monkeypatch.setattr(hq, "get_user", lambda name: dict(user) if name == "alice" else None)
    monkeypatch.setattr(hq, "db", {"quota_usage": quota})
    return hq, quota


def _dsh_endpoint(hq, name):
    for route in hq.internal_router.routes:
        if getattr(route, "endpoint", None).__name__ == name:
            return route.endpoint
    raise AssertionError(name)


@pytest.mark.unit
def test_dsh_limits_exposes_token_limit():
    from routers import hermes_quant_tools as hq

    assert hq.DSH_LIMITS["free"]["llm_tokens"] == 5_000_000
    assert hq.DSH_LIMITS["basic"]["llm_tokens"] == 50_000_000
    assert hq.DSH_LIMITS["vip"]["llm_tokens"] == 200_000_000
    assert hq.DSH_LIMITS["premium"]["llm_tokens"] == 500_000_000


@pytest.mark.unit
def test_dsh_usage_gates_on_tokens_not_count(monkeypatch):
    hq, _ = _install_dsh_stubs(monkeypatch)
    monkeypatch.setattr(hq, "db", {"quota_usage": _QuotaUsageCollection()})

    # count 打满但 tokens 还没动 -> 仍 allowed（闸门只看 tokens）
    status = hq._dsh_usage("alice")
    assert status["allowed"] is True
    assert status["tokens_used"] == 0
    assert status["tokens_limit"] == 5_000_000
    assert status["tokens_remaining"] == 5_000_000
    assert status["used"] == 0 and status["limit"] == 100


@pytest.mark.unit
def test_dsh_consume_tokens_accumulates(monkeypatch):
    hq, quota = _install_dsh_stubs(monkeypatch)
    consume = _dsh_endpoint(hq, "dsh_quota_consume")

    status = consume(username="alice", payload={"tokens": 1200}, _=True)
    assert status["tokens_used"] == 1200
    assert status["used"] == 0  # token 调用不动 count
    status = consume(username="alice", payload={"tokens": 800}, _=True)
    assert status["tokens_used"] == 2000
    assert status["tokens_remaining"] == 5_000_000 - 2000
    assert len(quota.docs) == 1


@pytest.mark.unit
def test_dsh_consume_zero_is_noop(monkeypatch):
    hq, quota = _install_dsh_stubs(monkeypatch)
    consume = _dsh_endpoint(hq, "dsh_quota_consume")

    status = consume(username="alice", payload={"tokens": 0}, _=True)
    assert status["tokens_used"] == 0
    assert status["used"] == 0
    assert quota.docs == []


@pytest.mark.unit
def test_dsh_consume_negative_rejected(monkeypatch):
    from fastapi import HTTPException

    hq, quota = _install_dsh_stubs(monkeypatch)
    consume = _dsh_endpoint(hq, "dsh_quota_consume")

    with pytest.raises(HTTPException) as exc:
        consume(username="alice", payload={"tokens": -1}, _=True)
    assert exc.value.status_code == 400
    assert quota.docs == []


@pytest.mark.unit
def test_dsh_consume_clamps_large_tokens(monkeypatch):
    hq, _ = _install_dsh_stubs(monkeypatch)
    consume = _dsh_endpoint(hq, "dsh_quota_consume")

    status = consume(username="alice", payload={"tokens": 10**12}, _=True)
    assert status["tokens_used"] == hq.DSH_MAX_TOKENS_PER_CALL


@pytest.mark.unit
@pytest.mark.parametrize("payload", [None, {}, {"tokens": None}, {"tokens": "abc"}, {"tokens": True}])
def test_dsh_consume_legacy_fallback_increments_count(monkeypatch, payload):
    hq, _ = _install_dsh_stubs(monkeypatch)
    consume = _dsh_endpoint(hq, "dsh_quota_consume")

    status = consume(username="alice", payload=payload, _=True)
    assert status["used"] == 1
    assert status["tokens_used"] == 0


@pytest.mark.unit
def test_dsh_consume_unknown_user(monkeypatch):
    hq, _ = _install_dsh_stubs(monkeypatch)
    consume = _dsh_endpoint(hq, "dsh_quota_consume")

    assert consume(username="bob", payload={"tokens": 10}, _=True) == {
        "success": False,
        "error": "user not found",
    }


@pytest.mark.unit
def test_dsh_consume_accepts_empty_body_no_422(monkeypatch):
    """未升级的 orchestrator：POST 无 body + ?username=，不能 422。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from auth import require_hermes_quant_internal_key
    from routers.hermes_quant_tools import internal_router

    app = FastAPI()
    app.include_router(internal_router, prefix="/api")
    app.dependency_overrides[require_hermes_quant_internal_key] = lambda: True
    client = TestClient(app)

    hq, _ = _install_dsh_stubs(monkeypatch)
    _dsh_endpoint(hq, "dsh_quota_consume")  # 路由已注册到同一个模块

    resp = client.post("/api/hermes-tools/user/dsh-quota/consume?username=alice")
    assert resp.status_code == 200, resp.text
    assert resp.json()["used"] == 1

    resp = client.post(
        "/api/hermes-tools/user/dsh-quota/consume?username=alice", json={"tokens": 500}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["tokens_used"] == 500


# ---------------------------------------------------------------------------
# dsh 配额与等级解耦：开通 assistant 模块 -> 模块档（不依赖 service_level）
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_dsh_quota_tier_uses_module_tier_for_assistant(monkeypatch):
    from services import module_registry as mr

    hq, _ = _install_dsh_stubs(monkeypatch)
    monkeypatch.setattr(mr, "load_modules", lambda force=False: {
        "assistant": {"key": "assistant", "state": "subscribable"},
    })
    # free 用户开通了 assistant：等级仍是 free，但额度按模块档
    tier, cfg = hq._dsh_quota_tier({"username": "alice", "service_level": "free",
                                     "entitlements": ["assistant"]})
    assert tier == "module:assistant"
    assert cfg is hq.DSH_MODULE_TIERS["assistant"]


@pytest.mark.unit
def test_dsh_quota_tier_falls_back_to_service_level(monkeypatch):
    from services import module_registry as mr

    hq, _ = _install_dsh_stubs(monkeypatch, service_level="vip")
    monkeypatch.setattr(mr, "load_modules", lambda force=False: {
        "assistant": {"key": "assistant", "state": "subscribable"},
    })
    tier, cfg = hq._dsh_quota_tier({"username": "bob", "service_level": "vip", "entitlements": []})
    assert tier == "vip"
    assert cfg is hq.DSH_LIMITS["vip"]


@pytest.mark.unit
def test_dsh_usage_reports_module_tier_without_changing_level(monkeypatch):
    from services import module_registry as mr

    hq, quota = _install_dsh_stubs(monkeypatch)
    monkeypatch.setattr(mr, "load_modules", lambda force=False: {
        "assistant": {"key": "assistant", "state": "subscribable"},
    })
    user = {"id": "user-1", "username": "alice", "service_level": "free",
            "entitlements": ["assistant"]}
    monkeypatch.setattr(hq, "get_user", lambda name: dict(user) if name == "alice" else None)

    status = hq._dsh_usage("alice")
    assert status["service_level"] == "free"          # 等级不被模块改写
    assert status["quota_tier"] == "module:assistant"  # 额度走模块档
    assert status["tokens_limit"] == hq.DSH_MODULE_TIERS["assistant"]["llm_tokens"]
