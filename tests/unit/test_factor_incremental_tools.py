"""Unit tests for the DSH factor incremental A/B surface."""

from datetime import datetime

import pytest
from fastapi import HTTPException

from services import factor_incremental_tools as mod
from services import research_preparations


class _Cursor(list):
    def sort(self, field, direction=-1):
        return _Cursor(
            sorted(self, key=lambda row: row.get(field) or "", reverse=direction == -1)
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


def _user(user_id="u1", username="tester"):
    return {"id": user_id, "username": username, "is_active": True}


def _plan(**overrides):
    payload = {
        "name": "test incremental",
        "index_code": "csi1000",
        "start_date": "2020-01-01",
        "end_date": "2024-12-31",
        "candidate_features": ["cyq_conc"],
    }
    payload.update(overrides)
    return mod.FactorIncrementalPlan(**payload)


@pytest.fixture
def wiring(monkeypatch):
    ml = _Collections()
    ml["factor_incremental_jobs"] = _Coll()
    ml["factor_incremental_results"] = _Coll()
    trading = _Collections()
    trading["research_preparations"] = _Coll()
    monkeypatch.setattr(mod, "get_ml_db_collections", lambda: ml)
    monkeypatch.setattr(mod, "get_db_collections", lambda: {})
    monkeypatch.setattr(
        research_preparations, "get_trading_db_collections", lambda: trading
    )
    monkeypatch.setattr(mod, "require_module_quota", lambda user, key: None)
    monkeypatch.setattr(mod, "consume_module_quota", lambda user, key: None)
    monkeypatch.setattr(
        mod,
        "_quota_payload",
        lambda user: {"limit": 2, "period": "week", "subscribed": False, "remaining": 2},
    )
    monkeypatch.setattr(mod, "_count_open_days", lambda start, end: 1200)
    return ml, trading


def test_options_lists_raw_features_and_limits(wiring):
    result = mod.factor_incremental_options(_user())

    assert result["success"] is True
    assert result["readonly"] is True
    raw = result["feature_sets"][0]
    assert raw["value"] == "raw"
    assert "cyq_conc" in raw["features"]
    assert "analyst_rev_60d" in result["candidate_suggestions"]
    assert result["limits"]["max_candidates"] == 20
    assert result["quota"]["limit"] == 2
    assert result["supported"]["feature_snapshot"] is False


def test_prepare_stores_spec_without_creating_job(wiring):
    ml, trading = wiring

    result = mod.prepare_factor_incremental(_user(), _plan())

    assert result["success"] is True
    assert result["prepare_id"]
    assert result["estimated_open_days"] == 1200
    assert result["estimated_folds"] == 32
    assert result["spec"]["start_date"] == "20200101"
    assert result["spec"]["candidate_features"] == ["cyq_conc"]
    assert ml["factor_incremental_jobs"].docs == []
    assert len(trading["research_preparations"].docs) == 1


def test_prepare_rejects_bad_feature_sets():
    with pytest.raises(Exception):
        _plan(candidate_features=["not_a_feature"])
    with pytest.raises(Exception):
        _plan(candidate_features=["momentum_20d"])
    with pytest.raises(Exception):
        _plan(baseline_features=["cyq_conc"], candidate_features=["cyq_conc"])


def test_prepare_rejects_short_date_range():
    with pytest.raises(Exception):
        _plan(start_date="20240101", end_date="20240131")


def test_prepare_rejects_insufficient_open_days(wiring, monkeypatch):
    monkeypatch.setattr(mod, "_count_open_days", lambda start, end: 100)

    with pytest.raises(HTTPException) as exc:
        mod.prepare_factor_incremental(_user(), _plan())

    assert exc.value.status_code == 422
    assert "100 SSE open days" in exc.value.detail


def test_prepare_rejects_running_job(wiring):
    ml, _ = wiring
    ml["factor_incremental_jobs"].docs.append(
        {"job_id": "j1", "user_id": "u1", "status": "running"}
    )

    with pytest.raises(HTTPException) as exc:
        mod.prepare_factor_incremental(_user(), _plan())

    assert exc.value.status_code == 429


def test_submit_consumes_prepare_and_enqueues_job(wiring):
    ml, _ = wiring
    prepared = mod.prepare_factor_incremental(_user(), _plan())

    result = mod.submit_factor_incremental(_user(), prepared["prepare_id"], True)

    assert result["success"] is True
    assert result["job_id"]
    jobs = ml["factor_incremental_jobs"].docs
    assert len(jobs) == 1
    job = jobs[0]
    assert job["status"] == "pending"
    assert job["source"] == "dsh"
    assert job["requested_via"] == "dsh"
    assert job["prepare_id"] == prepared["prepare_id"]
    assert job["spec_hash"] == prepared["spec_hash"]
    assert job["params"]["candidate_features"] == ["cyq_conc"]
    assert job["params"]["start_date"] == "20200101"

    with pytest.raises(HTTPException) as exc:
        mod.submit_factor_incremental(_user(), prepared["prepare_id"], True)
    assert exc.value.status_code == 409


def test_submit_requires_explicit_confirmation(wiring):
    ml, _ = wiring
    prepared = mod.prepare_factor_incremental(_user(), _plan())

    with pytest.raises(HTTPException) as exc:
        mod.submit_factor_incremental(_user(), prepared["prepare_id"], False)

    assert exc.value.status_code == 400
    assert ml["factor_incremental_jobs"].docs == []


def test_status_and_result_are_user_scoped(wiring):
    ml, _ = wiring
    ml["factor_incremental_jobs"].docs.append(
        {
            "job_id": "j1",
            "user_id": "u1",
            "status": "completed",
            "result_id": "r1",
            "created_at": datetime(2026, 12, 20),
        }
    )
    ml["factor_incremental_results"].docs.append(
        {
            "result_id": "r1",
            "job_id": "j1",
            "index_code": "csi1000",
            "feature_set": "raw",
            "baseline_features": ["momentum_20d"],
            "candidate_features": ["cyq_conc"],
            "meta": {"folds": 10},
            "aggregate": [{"set_name": "treatment", "verdict": "INCONCLUSIVE"}],
            "verdicts": [{"set_name": "treatment", "verdict": "INCONCLUSIVE"}],
            "per_fold": [{"fold_id": 0}],
        }
    )

    status = mod.factor_incremental_status(_user(), "j1")
    assert status["result_summary"]["folds"] == 10

    compact = mod.factor_incremental_result(_user(), "j1")
    assert compact["result"]["aggregate"][0]["verdict"] == "INCONCLUSIVE"
    assert "per_fold" not in compact["result"]

    full = mod.factor_incremental_result(_user(), "j1", include_per_fold=True)
    assert full["result"]["per_fold"] == [{"fold_id": 0}]

    with pytest.raises(HTTPException) as exc:
        mod.factor_incremental_status(_user("other"), "j1")
    assert exc.value.status_code == 404

    with pytest.raises(HTTPException) as exc:
        mod.factor_incremental_result(_user("other"), "j1")
    assert exc.value.status_code == 404


def test_jobs_lists_only_current_user(wiring):
    ml, _ = wiring
    ml["factor_incremental_jobs"].docs.extend(
        [
            {"job_id": "j1", "user_id": "u1", "status": "completed", "created_at": datetime(2026, 12, 19)},
            {"job_id": "j2", "user_id": "u2", "status": "completed", "created_at": datetime(2026, 12, 20)},
        ]
    )

    result = mod.factor_incremental_jobs(_user())

    assert result["total"] == 1
    assert result["jobs"][0]["job_id"] == "j1"
