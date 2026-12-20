"""Unit tests for the DSH factor research (catalog / registry / backtest) tools."""

from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException

from routers.factor_backtest import CreateFactorBacktestJobRequest
from services import factor_research_tools as mod
from services import research_preparations


class _Cursor(list):
    def sort(self, field, direction=-1):
        reverse = direction == -1
        return _Cursor(
            sorted(
                self,
                key=lambda row: row.get(field) or "",
                reverse=reverse,
            )
        )

    def limit(self, n):
        return _Cursor(list(self)[:n])


class _Coll:
    def __init__(self, docs=None):
        self.docs = list(docs or [])

    def create_index(self, *args, **kwargs):
        return True

    def count_documents(self, query):
        return len([doc for doc in self.docs if _matches(doc, query)])

    def insert_one(self, doc):
        self.docs.append(dict(doc))

    def find(self, query=None, projection=None):
        return _Cursor([dict(doc) for doc in self.docs if _matches(doc, query or {})])

    def find_one(self, query=None, projection=None):
        for doc in self.docs:
            if _matches(doc, query or {}):
                return dict(doc)
        return None

    def find_one_and_update(self, query, update, return_document=None):
        for doc in self.docs:
            if _matches(doc, query):
                doc.update(update.get("$set", {}))
                return dict(doc)
        return None


class _Collections(dict):
    def __missing__(self, key):
        self[key] = _Coll()
        return self[key]


def _matches(doc, query):
    for key, expected in (query or {}).items():
        actual = doc.get(key)
        if isinstance(expected, dict):
            if "$in" in expected:
                if actual not in expected["$in"]:
                    return False
                continue
            if "$gt" in expected:
                if actual is None or actual <= expected["$gt"]:
                    return False
                continue
        if actual != expected:
            return False
    return True


def _catalog_docs():
    return [
        {
            "factor_set": "alpha8",
            "factor_count": 2,
            "factors": [
                {"name": "alpha1", "expression": "close/open"},
                {"name": "alpha2", "expression": "volume"},
            ],
            "updated_at": datetime(2026, 12, 20),
        },
        {
            "factor_set": "alpha158",
            "factor_count": 1,
            "factors": [{"name": "MA20", "expression": "Mean($close,20)"}],
        },
    ]


def _user(user_id="u1", username="tester"):
    return {"id": user_id, "username": username, "is_active": True}


def _request(**overrides):
    payload = {
        "name": "因子健康检查",
        "index_code": "csi1000",
        "start_date": "2024-01-01",
        "end_date": "2024-06-30",
        "factor_set": "alpha8",
        "factors": ["alpha1"],
        "horizons": [1, 5],
        "top_k": [20],
    }
    payload.update(overrides)
    return CreateFactorBacktestJobRequest(**payload)


@pytest.fixture
def wiring(monkeypatch):
    collections = _Collections()
    collections["factor_catalog"] = _Coll(_catalog_docs())
    collections["research_preparations"] = _Coll()
    monkeypatch.setattr(mod, "get_trading_db_collections", lambda: collections)
    monkeypatch.setattr(mod, "get_db_collections", lambda: {})
    monkeypatch.setattr(
        research_preparations, "get_trading_db_collections", lambda: collections
    )
    monkeypatch.setattr(mod, "require_module_quota", lambda user, key: None)
    monkeypatch.setattr(mod, "consume_module_quota", lambda user, key: None)
    monkeypatch.setattr(
        mod,
        "_quota_payload",
        lambda user: {"limit": 2, "period": "week", "subscribed": False, "remaining": 2},
    )
    return collections


def test_options_reports_catalog_and_quota(wiring):
    result = mod.factor_research_options(_user())

    assert result["success"] is True
    assert result["readonly"] is True
    assert {item["value"] for item in result["factor_sets"]} == {
        "alpha8",
        "alpha158",
        "alpha101",
    }
    alpha8 = next(item for item in result["factor_sets"] if item["value"] == "alpha8")
    assert alpha8["factor_count"] == 2
    assert alpha8["published"] is True
    assert result["quota"]["limit"] == 2


def test_catalog_returns_published_metadata(wiring):
    result = mod.factor_catalog(_user(), "alpha8")

    assert result["success"] is True
    assert len(result["data"]) == 1
    assert result["data"][0]["factors"][0]["name"] == "alpha1"


def test_catalog_empty_raises(wiring):
    wiring["factor_catalog"] = _Coll()

    with pytest.raises(HTTPException) as exc:
        mod.factor_catalog(_user())

    assert exc.value.status_code == 503


def test_prepare_does_not_create_job_and_warns_for_whole_set(wiring):
    result = mod.prepare_factor_backtest(_user(), _request(factors=None))

    assert result["success"] is True
    assert result["prepare_id"]
    assert result["factor_count"] == 2
    assert result["spec"]["start_date"] == "20240101"
    assert any("整个 alpha8" in item for item in result["warnings"])
    assert wiring["factor_backtest_jobs"].docs == []
    assert len(wiring["research_preparations"].docs) == 1


def test_submit_consumes_prepare_and_enqueues_job(wiring):
    prepared = mod.prepare_factor_backtest(_user(), _request())
    result = mod.submit_factor_backtest(_user(), prepared["prepare_id"], True)

    assert result["success"] is True
    assert result["job_id"]
    jobs = wiring["factor_backtest_jobs"].docs
    assert len(jobs) == 1
    job = jobs[0]
    assert job["status"] == "pending"
    assert job["source"] == "dsh"
    assert job["requested_via"] == "dsh"
    assert job["prepare_id"] == prepared["prepare_id"]
    assert job["spec_hash"] == prepared["spec_hash"]
    assert job["params"]["source"] == "mongo"
    assert job["params"]["horizons"] == [1, 5]
    assert job["params"]["top_k"] == [20]

    with pytest.raises(HTTPException) as exc:
        mod.submit_factor_backtest(_user(), prepared["prepare_id"], True)
    assert exc.value.status_code == 409


def test_submit_requires_explicit_confirmation(wiring):
    prepared = mod.prepare_factor_backtest(_user(), _request())

    with pytest.raises(HTTPException) as exc:
        mod.submit_factor_backtest(_user(), prepared["prepare_id"], False)

    assert exc.value.status_code == 400
    assert wiring["factor_backtest_jobs"].docs == []


def test_prepare_rejects_unknown_factor(wiring):
    with pytest.raises(HTTPException) as exc:
        mod.prepare_factor_backtest(_user(), _request(factor_set="alpha158", factors=["NOPE"]))

    assert exc.value.status_code == 400
    assert "NOPE" in exc.value.detail


def test_prepare_rejects_running_job(wiring):
    wiring["factor_backtest_jobs"].docs.append(
        {"job_id": "j1", "user_id": "u1", "status": "running"}
    )

    with pytest.raises(HTTPException) as exc:
        mod.prepare_factor_backtest(_user(), _request())

    assert exc.value.status_code == 429


def test_prepare_rejects_span_over_limit(wiring):
    with pytest.raises(HTTPException) as exc:
        mod.prepare_factor_backtest(
            _user(),
            _request(start_date="20100101", end_date="20250101"),
        )

    assert exc.value.status_code == 422


def test_result_compact_surfaces_health_and_filters(wiring):
    report = {
        "source": {"kind": "mongo", "factor_set": "alpha8", "index_code": "csi1000"},
        "params": {"horizons": [1, 5]},
        "rows": 1000,
        "distinct_dates": 100,
        "symbols": 500,
        "score_date_range": ["20240101", "20240628"],
        "factors": {
            "alpha1": {
                "1": {
                    "ic": {
                        "observations": 100,
                        "ic_mean": 0.03,
                        "ic_ir": 0.4,
                        "t_stat": 2.1,
                        "positive_ratio": 0.6,
                        "avg_names": 480,
                    },
                    "nonoverlap": {"mde80": 0.02, "t_stat": 3.0},
                    "quantiles": {"top_minus_bottom_spread": 0.01},
                    "per_year": {"2024": {"ic_mean": 0.03}},
                },
                "5": {"ic": {"ic_mean": 0.04}, "nonoverlap": None, "quantiles": {}},
            },
            "alpha2": {"1": {"ic": {"ic_mean": -0.01}, "quantiles": {}}},
        },
        "factor_meta": {"alpha1": {"family": "kline"}, "alpha2": {"family": "volume"}},
        "screen": {"horizon": 1, "ranked": [
            {"factor": "alpha1", "ic_mean": 0.03},
            {"factor": "alpha2", "ic_mean": -0.01},
        ]},
        "net_returns": [{"horizon": 1, "top_k": 20, "long_excess_net": 0.01}],
    }
    wiring["factor_backtest_jobs"].docs.append(
        {
            "job_id": "j1",
            "user_id": "u1",
            "name": "test",
            "status": "completed",
            "result_id": "r1",
            "created_at": datetime(2026, 12, 20),
        }
    )
    wiring["factor_backtest_results"].docs.append(
        {
            "result_id": "r1",
            "job_id": "j1",
            "user_id": "u1",
            "created_at": datetime(2026, 12, 20),
            "report": report,
        }
    )

    result = mod.factor_backtest_result(_user(), "j1", factors="alpha1")

    rows = result["factor_health"]
    assert [row["horizon"] for row in rows] == [1, 5]
    assert rows[0]["factor"] == "alpha1"
    assert rows[0]["ic"]["ic_mean"] == 0.03
    assert rows[0]["nonoverlap"]["mde80"] == 0.02
    assert rows[0]["quantiles"]["top_minus_bottom_spread"] == 0.01
    assert "per_year" not in rows[0]
    assert result["factor_count"] == 1
    assert result["unknown_factors"] == []
    assert result["factor_meta"] == {"alpha1": {"family": "kline"}}
    assert [row["factor"] for row in result["screen"]["ranked"]] == ["alpha1"]
    assert "report" not in result


def test_result_can_return_full_report(wiring):
    wiring["factor_backtest_jobs"].docs.append(
        {"job_id": "j1", "user_id": "u1", "status": "completed", "result_id": "r1"}
    )
    wiring["factor_backtest_results"].docs.append(
        {"result_id": "r1", "job_id": "j1", "user_id": "u1", "report": {"factors": {}}}
    )

    result = mod.factor_backtest_result(_user(), "j1", include_full_report=True)

    assert result["result"]["report"] == {"factors": {}}


def test_status_and_result_404_for_other_user(wiring):
    wiring["factor_backtest_jobs"].docs.append(
        {"job_id": "j1", "user_id": "other", "status": "completed"}
    )

    with pytest.raises(HTTPException) as exc:
        mod.factor_backtest_status(_user(), "j1")
    assert exc.value.status_code == 404

    with pytest.raises(HTTPException) as exc:
        mod.factor_backtest_result(_user(), "j1")
    assert exc.value.status_code == 404


def test_registry_wrappers_delegate(monkeypatch):
    calls = {}

    def fake_summary(current_user):
        calls["summary"] = current_user
        return {"total": 1}

    def fake_list(**kwargs):
        calls["list"] = kwargs
        return {"total": 1, "rows": []}

    def fake_detail(factor_id, current_user):
        calls["detail"] = (factor_id, current_user)
        return {"registry": {"_id": factor_id}}

    monkeypatch.setattr(mod.factor_registry_router, "factor_registry_summary", fake_summary)
    monkeypatch.setattr(mod.factor_registry_router, "list_factors", fake_list)
    monkeypatch.setattr(mod.factor_registry_router, "factor_detail", fake_detail)

    user = _user()
    assert mod.factor_registry_summary(user)["total"] == 1
    assert mod.factor_registry_list(user, status="confirmed", limit=10)["total"] == 1
    assert mod.factor_registry_detail(user, "f1")["registry"]["_id"] == "f1"
    assert calls["summary"]["id"] == "u1"
    assert calls["list"]["status"] == "confirmed"
    assert calls["detail"][0] == "f1"
