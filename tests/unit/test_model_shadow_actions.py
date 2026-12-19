"""Unit tests for DSH admin-only model shadow profile registration."""

import hashlib
import json
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from services import model_shadow_actions as act


class _Collection:
    def __init__(self, docs=None):
        self.docs = list(docs or [])
        self.inserted = []
        self.updates = []

    def _match(self, doc, query):
        for key, value in (query or {}).items():
            actual = doc.get(key)
            if isinstance(value, dict):
                if "$ne" in value and actual == value["$ne"]:
                    return False
                if "$in" in value and actual not in value["$in"]:
                    return False
                continue
            if actual != value:
                return False
        return True

    def find_one(self, query, projection=None, sort=None):
        for doc in self.docs:
            if self._match(doc, query):
                return dict(doc)
        return None

    def find(self, query, projection=None):
        return _Cursor([dict(doc) for doc in self.docs if self._match(doc, query)])

    def insert_one(self, doc):
        if "_id" not in doc and doc.get("profile_id"):
            doc = {"_id": doc["profile_id"], **doc}
        self.docs.append(dict(doc))
        self.inserted.append(dict(doc))
        return SimpleNamespace(inserted_id=doc.get("_id"))

    def update_one(self, query, update):
        for doc in self.docs:
            if self._match(doc, query):
                payload = dict(update.get("$set") or {})
                doc.update(payload)
                self.updates.append((dict(query), payload))
                return SimpleNamespace(modified_count=1, matched_count=1)
        return SimpleNamespace(modified_count=0, matched_count=0)


class _Cursor:
    def __init__(self, rows):
        self.rows = rows

    def sort(self, *args, **kwargs):
        return self

    def limit(self, n):
        self.rows = self.rows[:n]
        return self

    def __iter__(self):
        return iter(self.rows)


MODEL_ID = "research-hs300-clean-raw5-20261219"


def _base_docs():
    model = {
        "_id": MODEL_ID,
        "model_id": MODEL_ID,
        "family_id": "hs300-clean-raw5",
        "index_code": "hs300",
        "state": "research",
        "latest_validation": {
            "protocol": "training_gate",
            "verdict": "pass",
            "metrics": {"fold_count": 114},
            "result_id": "r1",
        },
        "operational_gate": {"passed": True, "reason": "passed", "job_id": "j1"},
        "training_jobs": [{"job_id": "j1", "result_id": "r1"}],
        "shadow_profiles": [],
        "state_flags": {},
    }
    job = {
        "job_id": "j1",
        "user_id": "u1",
        "status": "completed",
        "result_id": "r1",
        "params": {
            "model_id": MODEL_ID,
            "index_code": "hs300",
            "model_kind": "lightgbm",
            "feature_names": ["momentum_20d", "volatility_20d"],
            "model_params": {"num_leaves": 15},
            "label_col": "label_fwd_20d",
            "data_source": "production_scores",
            "start_date": "20240101",
            "end_date": "20261218",
            "parquet_path": "/old/snapshot.parquet",
            "snapshot_id": "old-snap",
            "train_days": 500,
            "test_days": 20,
            "purge_days": 60,
        },
    }
    result = {
        "result_id": "r1",
        "artifact_uri": "/data/quant_ml/parquet/artifacts/r1.joblib",
        "artifact_hash": "abc123",
        "snapshot_id": "old-snap",
        "parquet_path": "/old/snapshot.parquet",
        "model_kind": "lightgbm",
        "permutation_p": 0.02,
    }
    manifest = {
        "snapshot_id": "hs300-current",
        "index_code": "hs300",
        "channel": "production_current",
        "parquet_path": "/data/quant_ml/parquet/snapshots/hs300_current.parquet",
        "end_date": "20261218",
    }
    return {
        "models": _Collection([model]),
        "model_training_jobs": _Collection([job]),
        "model_training_results": _Collection([result]),
        "model_shadow_profiles": _Collection(),
        "prediction_sets": _Collection(),
        "dataset_manifests": _Collection([manifest]),
    }


def _effective(passed=True):
    return {
        "effective": {
            "passed": passed,
            "reason": "passed" if passed else "insufficient_universes",
            "scope": "group",
            "index_code": "hs300",
            "single_pool_passed": True,
            "group_passed": passed,
            "passed_pool_count": 2 if passed else 1,
            "required_pools": 2,
        },
        "single_pool": {"passed": True, "reason": "passed"},
        "group": {"passed": passed},
    }


@pytest.fixture
def env(monkeypatch):
    collections = _base_docs()
    preps = {}
    data_db = {"volume_price": _Collection([{"trade_date": "20261218"}])}
    state = {"promotion_passed": True}

    monkeypatch.setattr(act, "get_ml_db_collections", lambda: collections)
    monkeypatch.setattr(act, "get_data_db", lambda: data_db)
    monkeypatch.setattr(
        act,
        "promotion_context_for_model_doc",
        lambda cols, doc: _effective(state["promotion_passed"]),
    )

    def create_preparation(*, user_id, kind, spec, ttl_seconds=None):
        pid = uuid.uuid4().hex
        doc = {
            "prepare_id": pid,
            "user_id": str(user_id),
            "kind": kind,
            "spec": dict(spec),
            "spec_hash": hashlib.sha256(
                json.dumps(spec, sort_keys=True, separators=(",", ":"), default=str).encode()
            ).hexdigest(),
            "expires_at": datetime.utcnow() + timedelta(seconds=600),
            "used_at": None,
        }
        preps[pid] = doc
        return doc

    def get_preparation(*, prepare_id, user_id, kind):
        doc = preps.get(prepare_id)
        if (
            not doc
            or doc["used_at"] is not None
            or doc["user_id"] != str(user_id)
            or doc["kind"] != kind
        ):
            raise HTTPException(status_code=409, detail="prepare 已过期、已使用或不属于当前用户")
        return dict(doc)

    def consume_preparation(*, prepare_id, user_id, kind):
        doc = get_preparation(prepare_id=prepare_id, user_id=user_id, kind=kind)
        preps[prepare_id]["used_at"] = "now"
        return doc

    monkeypatch.setattr(act, "create_preparation", create_preparation)
    monkeypatch.setattr(act, "get_preparation", get_preparation)
    monkeypatch.setattr(act, "consume_preparation", consume_preparation)
    monkeypatch.setattr(
        act,
        "compute_spec_hash",
        lambda spec: hashlib.sha256(
            json.dumps(spec, sort_keys=True, separators=(",", ":"), default=str).encode()
        ).hexdigest(),
    )
    return collections, preps, state


ADMIN = {"id": "admin1", "username": "admin", "is_admin": True}
USER = {"id": "u1", "username": "blue_energy", "is_admin": False}


def test_prepare_requires_admin(env):
    collections, preps, _ = env
    with pytest.raises(HTTPException) as exc:
        act.prepare_model_shadow_profile(
            USER, act.ModelShadowProfilePlan(model_id=MODEL_ID)
        )
    assert exc.value.status_code == 403
    assert "admin" in str(exc.value.detail)
    assert preps == {}
    assert collections["model_shadow_profiles"].inserted == []


def test_prepare_builds_preview_without_writing(env):
    collections, preps, _ = env
    result = act.prepare_model_shadow_profile(
        ADMIN, act.ModelShadowProfilePlan(model_id=MODEL_ID)
    )
    preview = result["preview"]
    assert result["admin_only"] is True
    assert preview["profile"]["profile_id"] == "hs300-clean-raw5-20261219"
    assert preview["profile"]["action"] == "create"
    assert preview["prediction_set"]["prediction_set_id"] == (
        "ps-shadow-research-hs300-clean-raw5-20261219"
    )
    assert preview["prediction_set"]["action"] == "create"
    assert preview["source_job_id"] == "j1"
    assert preview["state_after"] == "shadow"
    assert [t["to"] for t in preview["transitions"]] == ["validated", "shadow"]
    params = preview["shadow_params"]
    assert params["model_id"] == MODEL_ID
    assert params["source_job_id"] == "j1"
    assert params["artifact_uri"] == "/data/quant_ml/parquet/artifacts/r1.joblib"
    assert params["parquet_path"].endswith("/hs300_current.parquet")
    assert params["snapshot_id"] == "hs300-current"
    assert params["use_saved_artifact"] is True
    assert preview["effective_promotion"]["passed"] is True

    assert collections["model_shadow_profiles"].inserted == []
    assert collections["prediction_sets"].inserted == []
    assert collections["models"].updates == []
    assert len(preps) == 1


def test_prepare_rejects_unpassed_effective_gate(env):
    collections, _, state = env
    state["promotion_passed"] = False
    with pytest.raises(HTTPException) as exc:
        act.prepare_model_shadow_profile(
            ADMIN, act.ModelShadowProfilePlan(model_id=MODEL_ID)
        )
    assert exc.value.status_code == 409
    detail = exc.value.detail
    assert detail["effective_promotion"]["passed"] is False
    assert collections["model_shadow_profiles"].inserted == []


def test_prepare_rejects_existing_enabled_profile(env):
    collections, _, _ = env
    collections["model_shadow_profiles"].docs.append(
        {
            "profile_id": "other-profile",
            "model_id": MODEL_ID,
            "source_job_id": "j1",
            "enabled": True,
        }
    )
    with pytest.raises(HTTPException) as exc:
        act.prepare_model_shadow_profile(
            ADMIN, act.ModelShadowProfilePlan(model_id=MODEL_ID)
        )
    assert exc.value.status_code == 409
    assert exc.value.detail["profile_id"] == "other-profile"


def test_submit_requires_confirmation_and_is_single_use(env):
    collections, preps, _ = env
    prepared = act.prepare_model_shadow_profile(
        ADMIN, act.ModelShadowProfilePlan(model_id=MODEL_ID, reason="group gate passed")
    )
    pid = prepared["prepare_id"]

    with pytest.raises(HTTPException) as exc:
        act.submit_model_shadow_profile(ADMIN, pid, False)
    assert exc.value.status_code == 400
    assert preps[pid]["used_at"] is None
    assert collections["model_shadow_profiles"].inserted == []

    submitted = act.submit_model_shadow_profile(ADMIN, pid, True)
    assert submitted["state"] == "shadow"
    assert submitted["profile_id"] == "hs300-clean-raw5-20261219"
    assert submitted["actions"]["transitions"] == [
        {"from": "research", "to": "validated"},
        {"from": "validated", "to": "shadow"},
    ]

    assert len(collections["prediction_sets"].inserted) == 1
    set_doc = collections["prediction_sets"].inserted[0]
    assert set_doc["kind"] == "shadow"
    assert set_doc["status"] == "active"
    assert set_doc["model_id"] == MODEL_ID

    assert len(collections["model_shadow_profiles"].inserted) == 1
    profile = collections["model_shadow_profiles"].inserted[0]
    assert profile["enabled"] is True
    assert profile["source_job_id"] == "j1"
    assert profile["params"]["parquet_path"].endswith("/hs300_current.parquet")
    assert profile["registered_by"] == "admin"

    model = collections["models"].find_one({"model_id": MODEL_ID})
    assert model["state"] == "shadow"
    assert model["accepted"] is True
    assert model["accepted_reasons"] == ["shadow"]
    assert model["shadow_profiles"][0]["profile_id"] == "hs300-clean-raw5-20261219"
    assert model["prediction_sets"][0]["prediction_set_id"] == (
        "ps-shadow-research-hs300-clean-raw5-20261219"
    )
    assert model["prediction_sets"][0]["status"] == "active"
    assert model["state_flags"]["shadow_enabled"] is True
    assert model["state_flags"]["shadow_profile_any"] is True
    history = model["state_history"]
    assert [(h["from"], h["to"]) for h in history] == [
        ("research", "validated"),
        ("validated", "shadow"),
    ]
    assert all(h["actor"] == "dsh:admin" for h in history)
    assert history[0]["evidence"]["result_id"] == "r1"
    assert history[1]["evidence"]["profile_id"] == "hs300-clean-raw5-20261219"

    with pytest.raises(HTTPException) as exc:
        act.submit_model_shadow_profile(ADMIN, pid, True)
    assert exc.value.status_code == 409
    assert len(collections["model_shadow_profiles"].inserted) == 1


def test_prepare_rejects_stale_canonical_snapshot(env):
    collections, _, _ = env
    collections["dataset_manifests"].docs[0]["end_date"] = "20261201"
    with pytest.raises(HTTPException) as exc:
        act.prepare_model_shadow_profile(
            ADMIN, act.ModelShadowProfilePlan(model_id=MODEL_ID)
        )
    assert exc.value.status_code == 409
    assert "behind latest volume_price" in str(exc.value.detail)
