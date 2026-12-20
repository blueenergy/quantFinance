"""Unit tests for the DSH portfolio-research prepare/submit surface."""

from datetime import datetime

import pytest
from fastapi import HTTPException

from routers.portfolio_research import CreateResearchJobRequest
from services import portfolio_research_tools as mod
from services import research_preparations


class _Coll:
    def __init__(self, docs=None):
        self.docs = list(docs or [])

    def create_index(self, *args, **kwargs):
        return True

    def count_documents(self, query):
        return len([doc for doc in self.docs if _matches(doc, query)])

    def insert_one(self, doc):
        self.docs.append(dict(doc))

    def find_one(self, query, projection=None):
        for doc in self.docs:
            if _matches(doc, query):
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
    for key, expected in query.items():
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


@pytest.fixture
def wiring(monkeypatch):
    collections = _Collections()
    collections["research_preparations"] = _Coll()
    monkeypatch.setattr(mod, "get_trading_db_collections", lambda: collections)
    monkeypatch.setattr(mod, "get_ml_db_collections", lambda: {})
    monkeypatch.setattr(
        research_preparations, "get_trading_db_collections", lambda: collections
    )
    monkeypatch.setattr(mod, "require_module", lambda user, key: None)
    monkeypatch.setattr(mod, "require_module_quota", lambda user, key: None)
    monkeypatch.setattr(mod, "consume_module_quota", lambda user, key: None)
    monkeypatch.setattr(
        mod,
        "_quota_payload",
        lambda user: {"limit": 2, "period": "week", "subscribed": False, "remaining": 2},
    )
    return collections


def _user(user_id="u1", username="tester"):
    return {"id": user_id, "username": username}


def _plan(**overrides):
    values = {
        "start_date": "2025-01-01",
        "end_date": "2025-06-30",
        "name": "test grid",
    }
    values.update(overrides)
    return mod.PortfolioResearchPlan(**values)


def test_prepare_does_not_create_job(wiring):
    result = mod.prepare_portfolio_research(_user(), _plan())
    assert result["success"] is True
    assert result["prepare_id"]
    assert result["estimated_rows"] == 12
    assert result["estimated_runtime_class"] == "small"
    assert result["quota"]["limit"] == 2
    assert len(wiring["research_preparations"].docs) == 1
    assert wiring["portfolio_research_jobs"].docs == []


def test_submit_consumes_prepare_and_writes_audit(wiring):
    prepared = mod.prepare_portfolio_research(_user(), _plan())
    result = mod.submit_portfolio_research(_user(), prepared["prepare_id"], True)

    assert result["success"] is True
    assert result["job_id"]
    jobs = wiring["portfolio_research_jobs"].docs
    assert len(jobs) == 1
    job = jobs[0]
    assert job["source"] == "dsh"
    assert job["requested_via"] == "dsh"
    assert job["prepare_id"] == prepared["prepare_id"]
    assert job["spec_hash"] == prepared["spec_hash"]
    assert job["status"] == "pending"
    assert job["params"]["start_date"] == "20250101"

    with pytest.raises(HTTPException) as exc:
        mod.submit_portfolio_research(_user(), prepared["prepare_id"], True)
    assert exc.value.status_code == 409


def test_submit_requires_explicit_confirmation(wiring):
    prepared = mod.prepare_portfolio_research(_user(), _plan())
    with pytest.raises(HTTPException) as exc:
        mod.submit_portfolio_research(_user(), prepared["prepare_id"], False)
    assert exc.value.status_code == 400
    assert wiring["portfolio_research_jobs"].docs == []


def test_prepare_rejects_oversized_grid(wiring):
    plan = _plan(top_n_values=list(range(1, 52)))
    with pytest.raises(HTTPException) as exc:
        mod.prepare_portfolio_research(_user(), plan)
    assert exc.value.status_code == 422
    assert "超过" in exc.value.detail
    assert wiring["research_preparations"].docs == []


def test_prepare_rejects_running_job(wiring):
    wiring["portfolio_research_jobs"].docs.append(
        {"job_id": "j1", "user_id": "u1", "status": "running"}
    )
    with pytest.raises(HTTPException) as exc:
        mod.prepare_portfolio_research(_user(), _plan())
    assert exc.value.status_code == 429


def test_validate_create_request_allows_model_flow_and_rejects_force():
    request = CreateResearchJobRequest(
        start_date="20250101",
        end_date="20250131",
        model_id="model-1",
        score_column="model_score",
    )
    mod._validate_create_request(request)

    with pytest.raises(HTTPException) as exc:
        mod._validate_create_request(
            CreateResearchJobRequest(
                start_date="20250101",
                end_date="20250131",
                score_specs=[{"mode": "column", "column": "value_score"}],
            )
        )
    assert exc.value.status_code == 422

    forced = CreateResearchJobRequest(
        start_date="20250101",
        end_date="20250131",
        force=True,
    )
    with pytest.raises(HTTPException) as exc:
        mod._validate_create_request(forced)
    assert exc.value.status_code == 422


def test_status_is_user_scoped_and_includes_result_summary(wiring):
    wiring["portfolio_research_jobs"].docs.append(
        {
            "job_id": "j1",
            "user_id": "u1",
            "name": "job",
            "status": "completed",
            "result_id": "r1",
            "created_at": datetime(2026, 12, 12),
        }
    )
    wiring["portfolio_research_results"].docs.append(
        {
            "job_id": "j1",
            "user_id": "u1",
            "result_id": "r1",
            "row_count_total": 12,
            "data_watermark": {"backtest_score_max_date": "20251231"},
        }
    )

    result = mod.portfolio_research_status(_user(), "j1")
    assert result["success"] is True
    assert result["job"]["status"] == "completed"
    assert result["result_summary"]["row_count_total"] == 12

    with pytest.raises(HTTPException) as exc:
        mod.portfolio_research_status(_user("u2"), "j1")
    assert exc.value.status_code == 404


def test_options_expose_v11_limits(wiring):
    options = mod.build_portfolio_research_options(_user())
    assert "model_score" in options["score_columns"]
    assert options["limits"]["max_rows"] == mod.MAX_ROWS
    assert options["supported"]["model_id"] is True
    assert options["models"] == []
    assert {item["key"] for item in options["universes"]} == {
        "csi1000",
        "csi2000",
        "hs300",
        "a500",
    }


class _ModelColl:
    def __init__(self, docs):
        self.docs = list(docs)

    @staticmethod
    def _match(doc, query):
        for key, expected in (query or {}).items():
            if key == "$or":
                if not any(_ModelColl._match(doc, item) for item in expected):
                    return False
                continue
            value = doc.get(key)
            if isinstance(expected, dict):
                if "$in" in expected and value not in expected["$in"]:
                    return False
                if "$gte" in expected and str(value or "") < str(expected["$gte"]):
                    return False
                if "$lte" in expected and str(value or "") > str(expected["$lte"]):
                    return False
                if "$exists" in expected:
                    continue
                continue
            if value != expected:
                return False
        return True

    def find(self, query=None, projection=None):
        return [dict(doc) for doc in self.docs if self._match(doc, query)]

    def find_one(self, query=None, projection=None, sort=None):
        rows = self.find(query, projection)
        if sort:
            for field, direction in reversed(sort):
                rows.sort(key=lambda doc: str(doc.get(field) or ""), reverse=direction < 0)
        return rows[0] if rows else None


def _model_ml():
    return {
        "models": _ModelColl(
            [
                {
                    "model_id": "m-private",
                    "state": "research",
                    "owner_user_id": "u1",
                    "visibility": "private",
                    "accepted": False,
                },
                {
                    "model_id": "m-public",
                    "state": "research",
                    "owner_user_id": "u9",
                    "visibility": "public",
                    "accepted": False,
                },
            ]
        ),
        "prediction_sets": _ModelColl(
            [
                {
                    "_id": "ps-research-m-private",
                    "prediction_set_id": "ps-research-m-private",
                    "model_id": "m-private",
                    "kind": "research",
                    "status": "active",
                    "owner_user_id": "u1",
                    "visibility": "private",
                    "first_trade_date": "20250102",
                    "last_trade_date": "20250131",
                    "date_count": 2,
                    "prediction_count": 2,
                }
            ]
        ),
        "model_predictions": _ModelColl(
            [
                {
                    "model_id": "m-private",
                    "prediction_set_id": "ps-research-m-private",
                    "trade_date": "20250102",
                    "ts_code": "000001.SZ",
                    "score": 0.1,
                },
                {
                    "model_id": "m-private",
                    "prediction_set_id": "ps-research-m-private",
                    "trade_date": "20250131",
                    "ts_code": "000001.SZ",
                    "score": 0.2,
                },
            ]
        ),
    }


def test_prepare_and_submit_support_private_owner_model(wiring, monkeypatch):
    from routers import portfolio_research as pr

    ml = _model_ml()
    monkeypatch.setattr(mod, "get_ml_db_collections", lambda: ml)
    monkeypatch.setattr(pr, "get_ml_db_collections", lambda: ml)

    prepared = mod.prepare_portfolio_research(
        _user("u1"), _plan(model_id="m-private")
    )
    assert prepared["spec"]["score_column"] == "model_score"
    assert prepared["spec"]["model_id"] == "m-private"
    assert prepared["spec"]["prediction_set_id"] == "ps-research-m-private"

    submitted = mod.submit_portfolio_research(_user("u1"), prepared["prepare_id"], True)
    job = wiring["portfolio_research_jobs"].docs[0]
    assert submitted["success"] is True
    assert job["params"]["model_id"] == "m-private"
    assert job["params"]["prediction_set_id"] == "ps-research-m-private"
    assert job["params"]["score_column"] == "model_score"
    assert "score_specs" not in job["params"]

    with pytest.raises(HTTPException) as exc:
        mod.prepare_portfolio_research(_user("u2"), _plan(model_id="m-private"))
    assert exc.value.status_code == 404


def test_options_list_own_private_and_public_models_only(wiring, monkeypatch):
    ml = _model_ml()
    monkeypatch.setattr(mod, "get_ml_db_collections", lambda: ml)

    owner_options = mod.build_portfolio_research_options(_user("u1"))
    assert {row["model_id"] for row in owner_options["models"]} == {
        "m-private",
        "m-public",
    }
    private_row = next(
        row for row in owner_options["models"] if row["model_id"] == "m-private"
    )
    assert private_row["visibility"] == "private"
    assert [
        item["prediction_set_id"] for item in private_row["prediction_sets"]
    ] == ["ps-research-m-private"]

    other_options = mod.build_portfolio_research_options(_user("u2"))
    assert {row["model_id"] for row in other_options["models"]} == {"m-public"}
