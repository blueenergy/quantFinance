"""Unit tests for DSH model-training create (prepare/submit)."""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from services import model_training_actions as act


class _Collection:
    def __init__(self, docs=None):
        self.docs = list(docs or [])
        self.inserted = []

    def find_one(self, query, projection=None, sort=None):
        for doc in self.docs:
            if all(doc.get(k) == v for k, v in (query or {}).items()):
                return dict(doc)
        return None

    def insert_one(self, doc):
        self.docs.append(dict(doc))
        self.inserted.append(dict(doc))
        return SimpleNamespace(inserted_id=doc.get("job_id"))

    def count_documents(self, query):
        return sum(
            1
            for doc in self.docs
            if doc.get("user_id") == query.get("user_id")
            and doc.get("status") in (query.get("status") or {}).get("$in", [])
        )


def _collections(**overrides):
    data = {
        "model_training_jobs": _Collection(),
        "model_training_results": _Collection(),
        "models": _Collection(),
        "dataset_manifests": _Collection(),
    }
    data.update(overrides)
    return data


@pytest.fixture
def store(monkeypatch):
    preps = {}
    state = {"quota_checks": 0}

    def create_preparation(*, user_id, kind, spec, ttl_seconds=None):
        import uuid
        from datetime import datetime, timedelta

        pid = uuid.uuid4().hex
        import hashlib
        import json

        doc = {
            "prepare_id": pid,
            "user_id": str(user_id),
            "kind": kind,
            "spec": dict(spec),
            "spec_hash": hashlib.sha256(
                json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest(),
            "expires_at": datetime.utcnow() + timedelta(seconds=600),
            "used_at": None,
        }
        preps[pid] = doc
        return doc

    def get_preparation(*, prepare_id, user_id, kind):
        doc = preps.get(prepare_id)
        if not doc or doc["used_at"] is not None or doc["user_id"] != str(user_id) or doc["kind"] != kind:
            raise HTTPException(status_code=409, detail="prepare 已过期、已使用或不属于当前用户")
        return dict(doc)

    def consume_preparation(*, prepare_id, user_id, kind):
        doc = get_preparation(prepare_id=prepare_id, user_id=user_id, kind=kind)
        preps[prepare_id]["used_at"] = "now"
        return doc

    monkeypatch.setattr(act, "create_preparation", create_preparation)
    monkeypatch.setattr(act, "get_preparation", get_preparation)
    monkeypatch.setattr(act, "consume_preparation", consume_preparation)
    import hashlib
    import json

    monkeypatch.setattr(
        act,
        "compute_spec_hash",
        lambda spec: hashlib.sha256(
            json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
    )
    monkeypatch.setattr(act, "require_module_quota", lambda user, key: state.__setitem__("quota_checks", state["quota_checks"] + 1))
    monkeypatch.setattr(act, "consume_module_quota", lambda user, key: None)
    monkeypatch.setattr(act, "_quota_state", lambda user: {"limit": 2, "period": "week", "remaining": 2})
    monkeypatch.setattr(
        act,
        "production_data_availability",
        lambda: {
            "available": True,
            "latest_trade_date": "20261218",
            "calendar_start_date": "20150105",
            "calendar_end_date": "20261231",
        },
    )
    return preps, state


def _patch_env(monkeypatch, collections, *, open_days=200):
    monkeypatch.setattr(act, "get_ml_db_collections", lambda: collections)
    monkeypatch.setattr(act, "_count_open_days", lambda start, end: open_days)


def test_prepare_rejects_synthetic(store, monkeypatch):
    collections = _collections()
    _patch_env(monkeypatch, collections)
    plan = act.ModelTrainingPlan(data_source="synthetic", start_date="20250101", end_date="20251231")
    with pytest.raises(HTTPException) as exc:
        act.prepare_model_training_job({"id": "u1"}, plan)
    assert exc.value.status_code == 422
    assert "synthetic" in str(exc.value.detail)
    assert collections["model_training_jobs"].inserted == []


def test_prepare_rejects_short_date_range(store, monkeypatch):
    collections = _collections()
    # defaults: 60 + effective purge 60 + 3*20 = 180 required; 100 is too short
    _patch_env(monkeypatch, collections, open_days=100)
    plan = act.ModelTrainingPlan(start_date="20250601", end_date="20251219")
    with pytest.raises(HTTPException) as exc:
        act.prepare_model_training_job({"id": "u1"}, plan)
    assert exc.value.status_code == 422
    assert "180" in str(exc.value.detail)
    assert collections["model_training_jobs"].inserted == []


def test_prepare_production_scores_returns_spec_without_creating_job(store, monkeypatch):
    collections = _collections()
    _patch_env(monkeypatch, collections, open_days=200)
    plan = act.ModelTrainingPlan(
        index_code="csi1000",
        model_kind="ridge",
        start_date="2025-01-02",
        end_date="2025-12-19",
        feature_names=["momentum_20d", "volatility_20d"],
        model_params={"alpha": 2},
        model_id="csi1000-ridge-202512",
    )
    result = act.prepare_model_training_job({"id": "u1"}, plan)

    assert result["prepare_id"]
    spec = result["spec"]
    assert spec["start_date"] == "20250102"
    assert spec["end_date"] == "20251219"
    assert spec["data_source"] == "production_scores"
    assert spec["feature_names"] == ["momentum_20d", "volatility_20d"]
    assert spec["model_params"] == {"alpha": 2.0}
    assert spec["label_col"] == "label_fwd_20d"
    assert result["feasibility"]["estimated_folds"] == 4
    assert result["feasibility"]["structurally_feasible"] is True
    assert collections["model_training_jobs"].inserted == []


def test_prepare_resolves_snapshot_and_warns_on_window(store, monkeypatch):
    collections = _collections(
        dataset_manifests=_Collection(
            [
                {
                    "snapshot_id": "snap-hs300",
                    "index_code": "hs300",
                    "start_date": "20240102",
                    "end_date": "20251231",
                    "parquet_path": "s3://bucket/hs300/snap.parquet",
                }
            ]
        )
    )
    _patch_env(monkeypatch, collections, open_days=300)
    plan = act.ModelTrainingPlan(snapshot_id="snap-hs300")
    result = act.prepare_model_training_job({"id": "u1"}, plan)
    spec = result["spec"]
    assert spec["index_code"] == "hs300"
    assert spec["snapshot_id"] == "snap-hs300"
    assert spec["parquet_path"] == "s3://bucket/hs300/snap.parquet"
    assert spec["start_date"] == "20240102"
    assert spec["end_date"] == "20251231"
    assert any("overridden by snapshot coverage" in w for w in result["warnings"]) is False


def test_prepare_rejects_snapshot_index_mismatch(store, monkeypatch):
    collections = _collections(
        dataset_manifests=_Collection(
            [
                {
                    "snapshot_id": "snap-hs300",
                    "index_code": "hs300",
                    "start_date": "20240102",
                    "end_date": "20251231",
                    "parquet_path": "s3://bucket/hs300/snap.parquet",
                }
            ]
        )
    )
    _patch_env(monkeypatch, collections)
    plan = act.ModelTrainingPlan(snapshot_id="snap-hs300", index_code="csi1000")
    with pytest.raises(HTTPException) as exc:
        act.prepare_model_training_job({"id": "u1"}, plan)
    assert exc.value.status_code == 422
    assert "hs300" in str(exc.value.detail)


def test_prepare_rejects_existing_model_id(store, monkeypatch):
    collections = _collections(
        models=_Collection([{"model_id": "m-existing", "state": "live"}])
    )
    _patch_env(monkeypatch, collections)
    plan = act.ModelTrainingPlan(
        start_date="20250101", end_date="20251231", model_id="m-existing"
    )
    with pytest.raises(HTTPException) as exc:
        act.prepare_model_training_job({"id": "u1"}, plan)
    assert exc.value.status_code == 409


def test_prepare_checks_active_jobs_limit(store, monkeypatch):
    collections = _collections(
        model_training_jobs=_Collection(
            [
                {"job_id": "j1", "user_id": "u1", "status": "pending"},
                {"job_id": "j2", "user_id": "u1", "status": "running"},
            ]
        )
    )
    _patch_env(monkeypatch, collections)
    plan = act.ModelTrainingPlan(start_date="20250101", end_date="20251231")
    with pytest.raises(HTTPException) as exc:
        act.prepare_model_training_job({"id": "u1"}, plan)
    assert exc.value.status_code == 429


def test_submit_requires_confirmation_and_is_single_use(store, monkeypatch):
    preps, state = store
    collections = _collections()
    _patch_env(monkeypatch, collections, open_days=200)
    plan = act.ModelTrainingPlan(start_date="20250101", end_date="20251231")
    prepared = act.prepare_model_training_job({"id": "u1"}, plan)
    pid = prepared["prepare_id"]

    with pytest.raises(HTTPException) as exc:
        act.submit_model_training_job({"id": "u1"}, pid, False)
    assert exc.value.status_code == 400
    assert preps[pid]["used_at"] is None

    submitted = act.submit_model_training_job({"id": "u1"}, pid, True)
    assert submitted["status"] == "pending"
    job = collections["model_training_jobs"].inserted[0]
    assert job["user_id"] == "u1"
    assert job["source"] == "dsh"
    assert job["prepare_id"] == pid
    assert job["params"]["data_source"] == "production_scores"
    assert job["params"]["train_days"] == 60
    assert state["quota_checks"] >= 2

    with pytest.raises(HTTPException) as exc:
        act.submit_model_training_job({"id": "u1"}, pid, True)
    assert exc.value.status_code == 409
    assert len(collections["model_training_jobs"].inserted) == 1


def test_submit_conflict_does_not_consume_preparation(store, monkeypatch):
    preps, _ = store
    collections = _collections()
    _patch_env(monkeypatch, collections, open_days=200)
    plan = act.ModelTrainingPlan(
        start_date="20250101", end_date="20251231", model_id="m-new"
    )
    prepared = act.prepare_model_training_job({"id": "u1"}, plan)
    pid = prepared["prepare_id"]

    # Model appears between prepare and submit.
    collections["models"].docs.append({"model_id": "m-new"})
    with pytest.raises(HTTPException) as exc:
        act.submit_model_training_job({"id": "u1"}, pid, True)
    assert exc.value.status_code == 409
    assert preps[pid]["used_at"] is None
    assert collections["model_training_jobs"].inserted == []


def test_submit_is_user_scoped(store, monkeypatch):
    preps, _ = store
    collections = _collections()
    _patch_env(monkeypatch, collections, open_days=200)
    prepared = act.prepare_model_training_job(
        {"id": "u1"}, act.ModelTrainingPlan(start_date="20250101", end_date="20251231")
    )
    with pytest.raises(HTTPException) as exc:
        act.submit_model_training_job({"id": "u2"}, prepared["prepare_id"], True)
    assert exc.value.status_code == 409


def test_prepare_warns_when_model_id_or_family_id_lacks_index(store, monkeypatch):
    collections = _collections()
    _patch_env(monkeypatch, collections, open_days=200)
    plan = act.ModelTrainingPlan(
        index_code="hs300",
        model_kind="lightgbm",
        start_date="20250102",
        end_date="20251219",
        model_id="research-clean-raw5-20261219",
        family_id="clean-raw5",
    )
    result = act.prepare_model_training_job({"id": "u1"}, plan)
    joined = " ".join(result["warnings"])
    assert "model_id=research-clean-raw5-20261219 does not include index_code=hs300" in joined
    assert "family_id=clean-raw5 does not include index_code=hs300" in joined
