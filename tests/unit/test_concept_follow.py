"""概念跟涨 T+1 预测/验证规则基线单测。"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List

import pytest

from services import concept_follow as cf


class _Cursor(list):
    def sort(self, *args, **kwargs):  # noqa: ANN002, ANN003
        spec = args[0] if len(args) == 1 and isinstance(args[0], list) else None
        if spec is None and args:
            field = args[0]
            direction = args[1] if len(args) > 1 else 1
            spec = [(field, direction)]
        if spec is None and kwargs.get("sort"):
            spec = kwargs["sort"]
        rows = list(self)
        if spec:
            for field, direction in reversed(spec):
                rows.sort(key=lambda d: (d.get(field) is None, d.get(field)), reverse=direction < 0)
        return _Cursor(rows)

    def limit(self, n: int):
        return _Cursor(list(self)[:n])


class _Coll:
    def __init__(self, docs: List[Dict[str, Any]] | None = None):
        self.docs = list(docs or [])

    def _match(self, doc: Dict[str, Any], query: Dict[str, Any]) -> bool:
        for k, v in (query or {}).items():
            val = doc.get(k)
            if isinstance(v, dict):
                if "$in" in v and val not in v["$in"]:
                    return False
                if "$gt" in v and not (val is not None and val > v["$gt"]):
                    return False
                if "$lt" in v and not (val is not None and val < v["$lt"]):
                    return False
                if "$lte" in v and not (val is not None and val <= v["$lte"]):
                    return False
                if "$gte" in v and not (val is not None and val >= v["$gte"]):
                    return False
                if "$ne" in v and val == v["$ne"]:
                    return False
                if "$exists" in v and (val is not None) != bool(v["$exists"]):
                    return False
            elif val != v:
                return False
        return True

    def find(self, query=None, projection=None, sort=None):  # noqa: ANN001
        rows = [d for d in self.docs if self._match(d, query or {})]
        cur = _Cursor(rows)
        if sort:
            cur = cur.sort(sort)
        return cur

    def find_one(self, query=None, projection=None, sort=None):  # noqa: ANN001
        cur = self.find(query or {}, sort=sort)
        return cur[0] if cur else None

    def replace_one(self, key, doc, upsert=False):  # noqa: ANN001
        for i, existing in enumerate(self.docs):
            if all(existing.get(k) == v for k, v in key.items()):
                self.docs[i] = dict(doc)
                return
        if upsert:
            self.docs.append(dict(doc))

    def distinct(self, field, query=None):  # noqa: ANN001
        return sorted({d.get(field) for d in self.docs if self._match(d, query or {})})


class _DB(dict):
    def __getitem__(self, key: str):
        return self.setdefault(key, _Coll())

    def get(self, key: str, default=None):  # noqa: ANN001
        return self.setdefault(key, _Coll())


def _calendar(days: List[str]) -> _Coll:
    return _Coll([
        {"exchange": "SSE", "trade_date": d, "is_open": "1"} for d in days
    ])


def _tree():
    return {
        "generated_at": "2026-12-24T15:00:00",
        "snapshot_minute": "1500",
        "meta": {
            "mode": "concept_intraday",
            "quotes_available": True,
            "data_updated_at": "2026-12-24T15:00:01",
        },
        "branches": [
            {
                "name": "农林牧渔",
                "children": [
                    {
                        "name": "水产概念",
                        "heat": 25.0,
                        "limit_up_count": 2,
                        "max_streak": 2,
                        "pct_change": 3.0,
                        "net_amount": 2.0,
                        "leader": {"symbol": "002696.SZ", "name": "百洋股份", "streak": 2},
                        "hit_symbols": ["002086.SZ", "002696.SZ"],
                        "hit_details": [
                            {"symbol": "002086.SZ", "name": "东方海洋", "streak": 1, "verified": True},
                            {"symbol": "002696.SZ", "name": "百洋股份", "streak": 2, "verified": True},
                        ],
                    }
                ],
            }
        ],
    }


def _prices():
    return {
        "002086.SZ": {"open": 9.5, "high": 10.45, "low": 9.4, "close": 10.45, "pre_close": 9.5, "pct_chg": 10.0, "amount": 200000, "volume": 10000, "source": "miniqmt"},
        "002696.SZ": {"open": 9.0, "high": 9.9, "low": 8.9, "close": 9.9, "pre_close": 9.0, "pct_chg": 10.0, "amount": 150000, "volume": 8000, "source": "miniqmt"},
        "000001.SZ": {"open": 10.0, "high": 10.2, "low": 9.9, "close": 10.05, "pre_close": 10.0, "pct_chg": 0.5, "amount": 500000, "volume": 50000, "source": "miniqmt"},
        "000002.SZ": {"open": 10.0, "high": 10.9, "low": 10.0, "close": 10.85, "pre_close": 10.0, "pct_chg": 8.5, "amount": 300000, "volume": 30000, "source": "miniqmt"},
        "000003.SZ": {"open": 5.0, "high": 5.2, "low": 4.9, "close": 5.05, "pre_close": 5.0, "pct_chg": 1.0, "amount": 100000, "volume": 20000, "source": "miniqmt"},
        "000004.SZ": {"open": 5.0, "high": 5.0, "low": 5.0, "close": 5.0, "pre_close": 5.0, "pct_chg": 0.0, "amount": 0, "volume": 0, "source": "miniqmt"},
    }


def _stock_meta():
    return {
        "002086.SZ": {"name": "东方海洋"},
        "002696.SZ": {"name": "百洋股份"},
        "000001.SZ": {"name": "甲股份"},
        "000002.SZ": {"name": "乙股份"},
        "000003.SZ": {"name": "ST丙"},
        "000004.SZ": {"name": "停牌丁"},
        "000005.SZ": {"name": "无价戊"},
    }


def _data_with_snapshot():
    data = _DB()
    data["concept_board_intraday"] = _Coll([
        {
            "date": "20261224",
            "snapshot_at": datetime(2026, 12, 24, 15, 0),
            "catalog_date": "20261223",
            "boards": [{"code": "BK004", "name": "水产概念"}],
        }
    ])
    data["concept_board_catalog"] = _Coll([
        {"catalog_date": "20261223", "concepts": [{"code": "BK004", "name": "水产概念"}]}
    ])
    return data


@pytest.mark.unit
def test_tushare_concept_code_appends_dc_suffix():
    assert cf._tushare_concept_code("BK1100") == "BK1100.DC"
    assert cf._tushare_concept_code("BK1100.DC") == "BK1100.DC"
    assert cf._tushare_concept_code("") == ""


@pytest.mark.unit
def test_components_are_bounded_and_limit_up_lag_is_zero():
    assert cf.concept_heat_component(2, 2, 3.0, 2.0) == pytest.approx(22.4)
    assert 0 <= cf.concept_heat_component(20, 10, 30, 100) <= 40
    assert 0 <= cf.concept_heat_component(-1, -1, -5, -5) <= 40
    assert cf.lag_component(10.0, 7.0, True) == 0
    assert cf.lag_component(0.5, 7.25, False) == pytest.approx(28.5)
    assert cf.lag_component(9.0, 4.0, False) < cf.lag_component(3.0, 4.0, False)
    assert cf.lag_component(-8.0, 0.0, False) < cf.lag_component(-2.0, 0.0, False)


@pytest.mark.unit
def test_build_prediction_doc_uses_all_members_and_scores():
    data = _data_with_snapshot()
    doc = cf.build_prediction_doc(
        "20261224",
        _tree(),
        data,
        price_map=_prices(),
        stock_meta=_stock_meta(),
        members_by_code={"BK004": [
            "002086.SZ", "002696.SZ", "000001.SZ", "000002.SZ",
            "000003.SZ", "000004.SZ", "000005.SZ",
        ]},
        now=datetime(2026, 12, 24, 15, 20),
    )
    assert doc is not None
    assert doc["pred_date"] == "20261224"
    assert doc["rule_version"] == cf.RULE_VERSION
    assert doc["source_mode"] == "concept_intraday"
    assert doc["catalog_date"] == "20261223"
    assert doc["membership_dates"] == ["20261224"]

    concept = doc["concepts"][0]
    assert concept["code"] == "BK004"
    assert concept["member_count"] == 7
    assert concept["eligible_count"] == 4          # 剔除 ST / 停牌 / 无价
    assert concept["member_avg_pct_chg"] == pytest.approx(7.25)
    assert doc["excluded"] == {"st": 1, "no_price": 1, "suspended": 1, "no_member": 0}

    syms = [c["symbol"] for c in doc["candidates"]]
    assert set(syms) == {"002086.SZ", "002696.SZ", "000001.SZ", "000002.SZ"}
    assert doc["candidate_count"] == 4

    ranked = [c["symbol"] for c in doc["candidates"]]
    assert ranked[0] == "000001.SZ"                # 滞后 + 流动性最好
    top = doc["candidates"][0]
    assert top["rank"] == 1
    assert top["score"] == pytest.approx(sum(top["score_components"].values()))
    assert top["score_components"]["lag"] == pytest.approx(28.5)
    assert top["score_components"]["liquidity"] == pytest.approx(20.0)
    assert any("低于概念成员均值" in r for r in top["reasoning"])

    limit_cand = next(c for c in doc["candidates"] if c["symbol"] == "002696.SZ")
    assert limit_cand["features"]["was_limit_up_t"] is True
    assert limit_cand["score_components"]["lag"] == 0.0
    assert limit_cand["score_components"]["role"] == pytest.approx(10.0)
    assert any("T日已涨停" in r for r in limit_cand["reasoning"])


@pytest.mark.unit
def test_validation_doc_outcomes_excess_and_topk(monkeypatch):
    monkeypatch.setattr(cf, "TOP_KS", (2,))
    prediction = {
        "pred_date": "20261224",
        "rule_version": cf.RULE_VERSION,
        "horizon": cf.HORIZON,
        "source_mode": "concept_intraday",
        "candidates": [
            {"rank": 1, "symbol": "000001.SZ", "name": "甲", "score": 80,
             "primary_concept": {"code": "BK1", "name": "概念1"},
             "concepts": [{"code": "BK1", "name": "概念1"}]},
            {"rank": 2, "symbol": "000002.SZ", "name": "乙", "score": 70,
             "primary_concept": {"code": "BK1", "name": "概念1"},
             "concepts": [{"code": "BK1", "name": "概念1"}]},
            {"rank": 3, "symbol": "000003.SZ", "name": "丙", "score": 60,
             "primary_concept": {"code": "BK2", "name": "概念2"},
             "concepts": [{"code": "BK1", "name": "概念1"}, {"code": "BK2", "name": "概念2"}]},
            {"rank": 4, "symbol": "000004.SZ", "name": "丁", "score": 50,
             "primary_concept": {"code": "BK2", "name": "概念2"},
             "concepts": [{"code": "BK2", "name": "概念2"}]},
            {"rank": 5, "symbol": "000005.SZ", "name": "缺", "score": 40,
             "primary_concept": {"code": "BK2", "name": "概念2"},
             "concepts": [{"code": "BK2", "name": "概念2"}]},
        ],
    }
    prices = {
        "000001.SZ": {"open": 10.0, "close": 11.0, "volume": 1},
        "000002.SZ": {"open": 10.0, "close": 10.2, "volume": 1},
        "000003.SZ": {"open": 10.0, "close": 9.8, "volume": 1},
        "000004.SZ": {"open": 10.0, "close": 10.5, "volume": 1},
        "999999.SZ": {"open": 10.0, "close": 10.1, "volume": 1},
    }
    doc = cf.build_validation_doc(
        prediction, "20261225", prices, now=datetime(2026, 12, 25, 20, 30)
    )
    assert doc["status"] == "complete"
    assert doc["target_date"] == "20261225"
    assert doc["market_avg_pct"] == pytest.approx(3.2)
    agg = doc["aggregate"]
    assert agg["total_candidates"] == 5
    assert agg["valid_count"] == 4
    assert agg["missing_count"] == 1
    assert agg["pool"]["avg_return_pct"] == pytest.approx(3.75)
    topk2 = agg["topk"]["2"]
    assert topk2["valid_count"] == 2
    assert topk2["avg_return_pct"] == pytest.approx(6.0)
    assert topk2["excess_vs_pool_pct"] == pytest.approx(2.25)
    assert agg["top10_beat_pool"] is True

    by_sym = {o["symbol"]: o for o in doc["outcomes"]}
    assert by_sym["000001.SZ"]["t1_open_to_close_pct"] == pytest.approx(10.0)
    assert by_sym["000001.SZ"]["concept_avg_pct"] == pytest.approx(10.0 / 3.0, abs=1e-3)
    assert by_sym["000001.SZ"]["concept_excess_pct"] == pytest.approx(10.0 - 10.0 / 3.0, abs=1e-3)
    assert by_sym["000001.SZ"]["market_excess_pct"] == pytest.approx(6.8)
    assert by_sym["000001.SZ"]["hit"] is True and by_sym["000001.SZ"]["beat_concept"] is True
    assert by_sym["000005.SZ"]["t1_open_to_close_pct"] is None


def _val_doc(pred_date: str, *, pool_ret: float, top_ret: float) -> Dict[str, Any]:
    return {
        "pred_date": pred_date,
        "target_date": "20990101",
        "status": "complete",
        "aggregate": {
            "valid_count": 100,
            "pool": {
                "valid_count": 100, "avg_return_pct": pool_ret, "hit_rate_pct": 50.0,
                "avg_excess_pct": 0.2, "excess_win_rate_pct": 45.0,
                "avg_market_excess_pct": 0.1,
            },
            "topk": {
                "10": {
                    "valid_count": 10, "avg_return_pct": top_ret, "hit_rate_pct": 60.0,
                    "avg_excess_pct": 1.2, "excess_win_rate_pct": 60.0,
                    "avg_market_excess_pct": 0.5,
                    "excess_vs_pool_pct": top_ret - pool_ret,
                }
            },
        },
    }


@pytest.mark.unit
def test_reliability_summary_marks_insufficient_sample_and_pools_weights():
    data = _DB()
    preds = [f"202611{d:02d}" for d in (2, 3)]
    vals = [
        _val_doc("20261102", pool_ret=1.0, top_ret=2.0),
        _val_doc("20261103", pool_ret=-1.0, top_ret=0.0),
    ]
    data["concept_follow_predictions"] = _Coll([
        {"pred_date": d, "rule_version": cf.RULE_VERSION, "generated_at": datetime(2026, 11, 1)}
        for d in preds
    ])
    data["concept_follow_validation"] = _Coll(vals)
    summary = cf.get_reliability_summary(data)
    assert summary["prediction_days"] == 2
    assert summary["validated_days"] == 2
    assert summary["stage"] == "insufficient"
    assert "样本不足" in summary["stage_label"]
    assert summary["pool"]["avg_return_pct"] == pytest.approx(0.0)
    assert summary["topk"]["10"]["avg_return_pct"] == pytest.approx(1.0)
    assert summary["topk"]["10"]["excess_vs_pool_pct"] == pytest.approx(1.0)
    assert summary["top10_day_win_rate_pct"] == pytest.approx(100.0)


@pytest.mark.unit
def test_reliability_summary_observing_then_preliminary():
    data = _DB()
    preds = [f"202610{d:02d}" for d in range(1, 6)]
    vals = [
        _val_doc(f"202610{d:02d}", pool_ret=0.0, top_ret=1.0) for d in range(1, 6)
    ]
    data["concept_follow_predictions"] = _Coll([
        {"pred_date": d, "rule_version": cf.RULE_VERSION} for d in preds
    ])
    data["concept_follow_validation"] = _Coll(vals)
    summary = cf.get_reliability_summary(data)
    assert summary["stage"] == "observing"

    data20 = _DB()
    preds20 = [f"202609{d:02d}" for d in range(1, 21)]
    vals20 = [
        _val_doc(f"202609{d:02d}", pool_ret=0.0, top_ret=1.0) for d in range(1, 21)
    ]
    data20["concept_follow_predictions"] = _Coll([
        {"pred_date": d, "rule_version": cf.RULE_VERSION} for d in preds20
    ])
    data20["concept_follow_validation"] = _Coll(vals20)
    summary20 = cf.get_reliability_summary(data20)
    assert summary20["stage"] == "preliminary"
    assert summary20["signal"] == "positive"


@pytest.mark.unit
def test_run_pending_validations_waits_for_tushare_eod_then_validates():
    data = _DB()
    data["trade_calendar"] = _calendar(["20261224", "20261225"])
    prediction = {
        "pred_date": "20261224",
        "rule_version": cf.RULE_VERSION,
        "horizon": cf.HORIZON,
        "source_mode": "concept_intraday",
        "candidates": [
            {"rank": 1, "symbol": "000001.SZ", "name": "甲", "score": 80,
             "primary_concept": {"code": "BK1", "name": "概念1"},
             "concepts": [{"code": "BK1", "name": "概念1"}]},
            {"rank": 2, "symbol": "000002.SZ", "name": "乙", "score": 70,
             "primary_concept": {"code": "BK1", "name": "概念1"},
             "concepts": [{"code": "BK1", "name": "概念1"}]},
        ],
    }
    data["concept_follow_predictions"] = _Coll([prediction])
    data["concept_follow_validation"] = _Coll()
    data["volume_price"] = _Coll([
        {"symbol": "000001.SZ", "trade_date": "20261225", "open": 10.0, "close": 10.5, "volume": 100, "source": "miniqmt"},
        {"symbol": "000002.SZ", "trade_date": "20261225", "open": 10.0, "close": 9.8, "volume": 100, "source": "miniqmt"},
    ])
    # 先跑：Tushare EOD 未就绪 → pending
    res = cf.run_pending_validations(data=data, as_of_date="20261225", now=datetime(2026, 12, 25, 20, 30), min_price_rows=2)
    assert res["validated"] == 0 and res["pending"] == 1
    assert not data["concept_follow_validation"].docs

    # 写入 Tushare EOD 后再跑 → complete
    data["volume_price"].docs.extend([
        {"symbol": "000001.SZ", "trade_date": "20261225", "open": 10.0, "close": 10.5, "volume": 100, "source": "tushare"},
        {"symbol": "000002.SZ", "trade_date": "20261225", "open": 10.0, "close": 9.8, "volume": 100, "source": "tushare"},
    ])
    res2 = cf.run_pending_validations(data=data, as_of_date="20261225", now=datetime(2026, 12, 25, 20, 31), min_price_rows=2)
    assert res2["validated"] == 1
    val = data["concept_follow_validation"].docs[0]
    assert val["status"] == "complete"
    assert val["target_date"] == "20261225"
    assert val["aggregate"]["valid_count"] == 2
    assert val["aggregate"]["topk"]["10"]["avg_return_pct"] == pytest.approx(1.5)

    # 已完成后幂等跳过
    res3 = cf.run_pending_validations(data=data, as_of_date="20261225", now=datetime(2026, 12, 25, 20, 32), min_price_rows=2)
    assert res3["validated"] == 0
    assert len(data["concept_follow_validation"].docs) == 1


@pytest.mark.unit
def test_run_daily_prediction_does_not_overwrite_frozen_prediction():
    data = _DB()
    data["trade_calendar"] = _calendar(["20261224"])
    existing = {
        "pred_date": "20261224",
        "rule_version": cf.RULE_VERSION,
        "generated_at": datetime(2026, 12, 24, 15, 20),
        "candidate_count": 1,
        "candidates": [{"symbol": "000001.SZ", "score": 1.0}],
    }
    data["concept_follow_predictions"] = _Coll([existing])
    res = cf.run_daily_prediction(
        "20261224", data=data, now=datetime(2026, 12, 24, 16, 30)
    )
    assert res["skipped"] == "already_exists"
    assert data["concept_follow_predictions"].docs[0]["candidates"] == existing["candidates"]
