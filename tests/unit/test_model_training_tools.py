"""Unit tests for the DSH model-training read-only tools."""

from datetime import datetime

import pytest
from fastapi import HTTPException

from services import model_training_tools as mod


class _Cursor:
    def __init__(self, rows):
        self._rows = list(rows)

    def sort(self, key, direction=-1):
        def _value(doc):
            cur = doc
            for part in str(key).split("."):
                if not isinstance(cur, dict):
                    return None
                cur = cur.get(part)
            return cur

        self._rows.sort(
            key=lambda d: (str(_value(d) or ""), str(d.get("job_id") or d.get("result_id") or "")),
            reverse=direction < 0,
        )
        return self

    def limit(self, n):
        self._rows = self._rows[:n]
        return self

    def __iter__(self):
        return iter(self._rows)


def _get_path(doc, key):
    cur = doc
    for part in str(key).split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None, False
        cur = cur[part]
    return cur, True


def _matches(doc, query):
    for key, expected in (query or {}).items():
        actual, present = _get_path(doc, key)
        if isinstance(expected, dict):
            if "$exists" in expected and present != bool(expected["$exists"]):
                return False
            if "$ne" in expected and (present and actual == expected["$ne"]):
                return False
            if "$in" in expected and actual not in expected["$in"]:
                return False
            if "$nin" in expected and actual in expected["$nin"]:
                return False
            continue
        if not present or actual != expected:
            return False
    return True


class _Coll:
    def __init__(self, docs=None):
        self.docs = list(docs or [])

    def find(self, query=None, projection=None):
        rows = []
        for doc in self.docs:
            if _matches(doc, query):
                copy = dict(doc)
                copy.pop("_id", None)
                rows.append(copy)
        return _Cursor(rows)

    def find_one(self, query, projection=None):
        for doc in self.docs:
            if _matches(doc, query):
                copy = dict(doc)
                copy.pop("_id", None)
                return copy
        return None


def _collections(**overrides):
    data = {
        "model_training_jobs": _Coll(),
        "model_training_results": _Coll(),
        "models": _Coll(),
        "dataset_manifests": _Coll(),
    }
    data.update(overrides)
    return data


def _fold(fold_id, model_ic, baseline_ic):
    return {
        "fold_id": fold_id,
        "model": {"mean_ic": model_ic, "ic_ir": 0.5, "n_days": 20, "avg_turnover": 0.4, "slippage_cost": 0.0008},
        "baseline": {"mean_ic": baseline_ic, "ic_ir": 0.2, "n_days": 20, "avg_turnover": 0.5, "slippage_cost": 0.001},
    }


def test_build_options_payload_exposes_gates_and_quota(monkeypatch):
    class _QuotaManager:
        def __init__(self, db):
            pass

        def get_remaining_feature_weekly_quota(self, user_id, feature_key, limit):
            assert feature_key == "module:model-training"
            return limit - 1

    monkeypatch.setattr(
        mod,
        "quota_profile",
        lambda user, key: {"limit": 2, "period": "week", "subscribed": False},
    )
    monkeypatch.setattr(mod, "QuotaManager", _QuotaManager)
    monkeypatch.setattr(mod, "get_db_collections", lambda: {})

    payload = mod.build_options_payload({"id": "u1", "username": "tester"})

    assert payload["success"] is True
    assert payload["readonly"] is True
    assert payload["quota"]["remaining"] == 1
    assert payload["quota"]["used"] == 1
    assert payload["gates"]["min_walk_forward_folds"] == 3
    assert payload["gates"]["min_universes"] == 2
    assert payload["gates"]["min_effective_purge_days"] == 21
    assert "momentum_20d" in payload["feature_sets"]["legacy"]
    assert "growth_score" not in payload["feature_sets"]["raw"]
    assert payload["allowed_labels"] == ["label_fwd_20d"]
    assert payload["dsh_creation"]["supported"] is True
    assert payload["dsh_creation"]["default_data_source"] == "production_scores"
    assert payload["dsh_creation"]["synthetic_accepted"] is False
    assert payload["dsh_creation"]["max_running_jobs"] == 2
    assert payload["promotion_contract"]["authoritative_field"] == "promotion_context.effective"


def test_list_training_jobs_is_user_scoped_and_summarizes_promotion():
    params = {"index_code": "hs300", "model_kind": "ridge", "train_days": 60, "test_days": 20, "purge_days": 60}
    collections = _collections(
        model_training_jobs=_Coll(
            [
                {"job_id": "j1", "user_id": "u1", "name": "mine", "status": "completed", "result_id": "r1", "params": params},
                {"job_id": "j2", "user_id": "u2", "name": "other", "status": "completed", "result_id": "r2", "params": params},
                {"job_id": "j3", "user_id": "u1", "name": "pending", "status": "pending", "params": {"index_code": "csi1000"}},
            ]
        ),
        model_training_results=_Coll(
            [
                {
                    "result_id": "r1",
                    "fold_reports": [_fold(0, 0.05, 0.01), _fold(1, 0.04, 0.01), _fold(2, 0.06, 0.02)],
                    "permutation_p": 0.01,
                    "baseline_ic": {"mean_ic": 0.013},
                    "promotion": {"passed": True},
                }
            ]
        ),
    )

    payload = mod.list_training_jobs(collections, "u1")

    assert payload["total"] == 2
    assert {row["job_id"] for row in payload["jobs"]} == {"j1", "j3"}
    j1 = next(row for row in payload["jobs"] if row["job_id"] == "j1")
    assert j1["promotion"]["passed"] is True
    assert j1["promotion"]["model_mean_ic"] == pytest.approx(0.05)
    assert j1["promotion"]["baseline_mean_ic"] == pytest.approx(0.013)

    filtered = mod.list_training_jobs(collections, "u1", index_code="hs300")
    assert [row["job_id"] for row in filtered["jobs"]] == ["j1"]


def test_get_training_result_includes_folds_context_and_registry():
    params = {
        "index_code": "hs300",
        "model_kind": "ridge",
        "train_days": 60,
        "test_days": 20,
        "purge_days": 60,
        "model_id": "model-a",
    }
    result = {
        "result_id": "r1",
        "code_version": "0.1.0",
        "model_kind": "ridge",
        "fold_reports": [_fold(0, 0.05, 0.01), _fold(1, 0.04, 0.01), _fold(2, 0.06, 0.02)],
        "permutation_p": 0.01,
        "baseline_ic": {"mean_ic": 0.013},
        "promotion": {"passed": True},
    }
    collections = _collections(
        model_training_jobs=_Coll(
            [
                {"job_id": "j1", "user_id": "u1", "name": "mine", "status": "completed", "result_id": "r1", "params": params},
                {"job_id": "j2", "user_id": "u2", "name": "other", "status": "completed", "result_id": "r2", "params": params},
            ]
        ),
        model_training_results=_Coll([result]),
        models=_Coll(
            [
                {
                    "_id": "model-a",
                    "model_id": "model-a",
                    "state": "research",
                    "accepted": False,
                    "latest_validation": {"protocol": "training_gate", "verdict": "pass"},
                    "recipe": {"model_kind": "ridge"},
                    "validation_runs": [{"validation_id": "v1"}],
                }
            ]
        ),
    )

    payload = mod.get_training_result(collections, "u1", "j1")

    assert payload["job"]["job_id"] == "j1"
    assert payload["job"]["params"]["model_id"] == "model-a"
    assert len(payload["result"]["fold_reports"]) == 3
    assert payload["promotion_context"]["single_pool"]["passed"] is True
    assert payload["promotion_context"]["group"]["passed_pool_count"] == 1
    assert payload["promotion_context"]["effective"]["passed"] is False
    assert payload["promotion_context"]["effective"]["reason"] == "insufficient_universes"
    assert payload["promotion_context"]["effective"]["scope"] == "group"
    assert payload["registry"]["model_id"] == "model-a"
    assert payload["registry"]["state"] == "research"
    assert "_id" not in payload["registry"]

    compact = mod.get_training_result(collections, "u1", "j1", include_folds=False)
    assert "fold_reports" not in compact["result"]
    assert compact["result"]["fold_count"] == 3

    with pytest.raises(HTTPException) as exc_info:
        mod.get_training_result(collections, "u1", "j2")
    assert exc_info.value.status_code == 404


def test_get_registry_entry_requires_owned_job():
    collections = _collections(
        model_training_jobs=_Coll(
            [
                {"job_id": "j1", "user_id": "u1", "params": {"model_id": "model-a"}},
                {"job_id": "j2", "user_id": "u2", "params": {"model_id": "model-b"}},
            ]
        ),
        models=_Coll(
            [
                {
                    "model_id": "model-a",
                    "state": "research",
                    "owner_user_id": "u1",
                    "visibility": "private",
                },
                {
                    "model_id": "model-b",
                    "state": "shadow",
                    "owner_user_id": "u2",
                    "visibility": "private",
                },
            ]
        ),
    )

    payload = mod.get_registry_entry(collections, "u1", "model-a")
    assert payload["model"]["model_id"] == "model-a"

    with pytest.raises(HTTPException) as exc_info:
        mod.get_registry_entry(collections, "u1", "model-b")
    assert exc_info.value.status_code == 404

    # A public model is readable by everyone, regardless of ownership.
    payload_public = mod.get_registry_entry(
        collections, "u1", "model-a"
    )
    assert payload_public["model"]["model_id"] == "model-a"

    admin_payload = mod.get_registry_entry(
        collections, "admin1", "model-b", is_admin=True
    )
    assert admin_payload["model"]["model_id"] == "model-b"

    with pytest.raises(HTTPException) as exc_info:
        mod.get_registry_entry(collections, "u1", "missing")
    assert exc_info.value.status_code == 404


def test_list_dataset_snapshots_filters_and_requires_parquet_path():
    collections = _collections(
        dataset_manifests=_Coll(
            [
                {
                    "snapshot_id": "s1",
                    "index_code": "hs300",
                    "parquet_path": "s3://bucket/hs300/s1.parquet",
                    "start_date": "20200101",
                    "end_date": "20251231",
                    "row_count": 100,
                    "created_at": datetime(2026, 1, 2),
                },
                {
                    "snapshot_id": "s2",
                    "index_code": "hs300",
                    "parquet_path": "",
                    "created_at": datetime(2026, 1, 3),
                },
                {
                    "snapshot_id": "s3",
                    "index_code": "csi1000",
                    "parquet_uri": "s3://bucket/csi1000/s3.parquet",
                    "created_at": datetime(2026, 1, 4),
                },
            ]
        )
    )

    payload = mod.list_dataset_snapshots_payload(collections, index_code="hs300", limit=10)
    assert [row["snapshot_id"] for row in payload["snapshots"]] == ["s1"]
    assert payload["snapshots"][0]["parquet_path"].endswith("s1.parquet")


def test_normalize_feature_names_and_model_params():
    assert mod.normalize_feature_names(["momentum_20d", "alpha101_12"]) == [
        "momentum_20d",
        "alpha101_12",
    ]
    assert mod.normalize_feature_names(None) is None
    for bad in ([], ["bad-name"], ["x", "x"]):
        with pytest.raises(ValueError):
            mod.normalize_feature_names(bad)

    assert mod.normalize_model_params("ridge", {"alpha": 2}) == {"alpha": 2.0}
    assert mod.normalize_model_params("lightgbm", {"num_leaves": 15, "learning_rate": 0.05}) == {
        "num_leaves": 15,
        "learning_rate": 0.05,
    }
    assert mod.normalize_model_params("rule_baseline", None) is None
    with pytest.raises(ValueError):
        mod.normalize_model_params("ridge", {"num_leaves": 15})
    with pytest.raises(ValueError):
        mod.normalize_model_params("ridge", {"alpha": -1})
    with pytest.raises(ValueError):
        mod.normalize_model_params("lightgbm", {"learning_rate": 2})
    with pytest.raises(ValueError):
        mod.normalize_model_params("rule_baseline", {"alpha": 1})


def test_get_registry_entry_exposes_effective_promotion():
    params = {
        "index_code": "hs300",
        "model_kind": "ridge",
        "train_days": 60,
        "test_days": 20,
        "purge_days": 60,
        "model_id": "research-hs300-ridge",
    }
    result = {
        "result_id": "r1",
        "code_version": "0.1.0",
        "fold_reports": [_fold(0, 0.05, 0.01), _fold(1, 0.04, 0.01), _fold(2, 0.06, 0.02)],
        "permutation_p": 0.01,
        "baseline_ic": {"mean_ic": 0.013},
    }
    collections = _collections(
        model_training_jobs=_Coll(
            [
                {
                    "job_id": "j1",
                    "user_id": "u1",
                    "name": "hs300",
                    "status": "completed",
                    "result_id": "r1",
                    "params": params,
                }
            ]
        ),
        model_training_results=_Coll([result]),
        models=_Coll(
            [
                {
                    "model_id": "research-hs300-ridge",
                    "state": "research",
                    "owner_user_ids": ["u1"],
                    "training_jobs": [{"job_id": "j1"}],
                    "operational_gate": {
                        "passed": False,
                        "reason": "insufficient_universes",
                        "job_id": "j1",
                    },
                }
            ]
        ),
    )

    payload = mod.get_registry_entry(collections, "u1", "research-hs300-ridge")
    model = payload["model"]
    assert model["effective_promotion"]["passed"] is False
    assert model["effective_promotion"]["reason"] == "insufficient_universes"
    assert model["effective_promotion"]["single_pool_passed"] is True
    assert model["promotion_context"]["single_pool"]["passed"] is True
