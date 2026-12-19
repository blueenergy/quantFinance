"""Unit tests for deleting model training jobs."""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from routers import model_training


class _Collection:
    def __init__(self, docs=None):
        self.docs = list(docs or [])

    def _match(self, doc, query):
        for key, expected in (query or {}).items():
            if key == "$or":
                if not any(self._match(doc, clause) for clause in expected):
                    return False
                continue
            if isinstance(expected, dict):
                if "$in" in expected and doc.get(key) not in expected["$in"]:
                    return False
                continue
            if doc.get(key) != expected:
                return False
        return True

    def find_one(self, query, projection=None):
        for doc in self.docs:
            if self._match(doc, query):
                return dict(doc)
        return None

    def delete_one(self, query):
        for i, doc in enumerate(self.docs):
            if self._match(doc, query):
                self.docs.pop(i)
                return SimpleNamespace(deleted_count=1)
        return SimpleNamespace(deleted_count=0)

    def delete_many(self, query):
        kept = [doc for doc in self.docs if not self._match(doc, query)]
        deleted = len(self.docs) - len(kept)
        self.docs = kept
        return SimpleNamespace(deleted_count=deleted)


def _setup(monkeypatch, *, jobs, results=None, schedules=None):
    collections = {
        "model_training_jobs": _Collection(jobs),
        "model_training_results": _Collection(results or []),
    }
    if schedules is not None:
        collections["model_retrain_schedules"] = _Collection(schedules)
    monkeypatch.setattr(model_training, "get_ml_db_collections", lambda: collections)
    return collections


def test_delete_completed_job_removes_job_and_result(monkeypatch):
    collections = _setup(
        monkeypatch,
        jobs=[
            {
                "job_id": "j1",
                "user_id": "u1",
                "status": "completed",
                "result_id": "r1",
                "params": {"model_id": "m1"},
            }
        ],
        results=[
            {"result_id": "r1", "job_id": "j1", "fold_reports": []},
            {"result_id": "r2", "job_id": "j2", "fold_reports": []},
        ],
        schedules=[],
    )

    response = model_training.delete_model_training_job("j1", current_user={"id": "u1"})

    assert response["data"]["deleted_jobs"] == 1
    assert response["data"]["deleted_results"] == 1
    assert response["data"]["preserved_model_id"] == "m1"
    assert collections["model_training_jobs"].docs == []
    assert [row["result_id"] for row in collections["model_training_results"].docs] == ["r2"]


def test_delete_failed_job_without_result_id(monkeypatch):
    collections = _setup(
        monkeypatch,
        jobs=[
            {"job_id": "j1", "user_id": "u1", "status": "failed", "error_message": "boom"}
        ],
        results=[{"result_id": "r-other", "job_id": "j-other"}],
    )

    response = model_training.delete_model_training_job("j1", current_user={"id": "u1"})

    assert response["data"]["deleted_jobs"] == 1
    assert response["data"]["deleted_results"] == 0
    assert collections["model_training_results"].docs == [
        {"result_id": "r-other", "job_id": "j-other"}
    ]


def test_delete_rejects_pending_or_running_job(monkeypatch):
    for status in ("pending", "running"):
        _setup(
            monkeypatch,
            jobs=[{"job_id": "j1", "user_id": "u1", "status": status}],
        )
        with pytest.raises(HTTPException) as exc:
            model_training.delete_model_training_job("j1", current_user={"id": "u1"})
        assert exc.value.status_code == 409
        assert status in str(exc.value.detail)


def test_delete_rejects_job_referenced_by_schedule(monkeypatch):
    collections = _setup(
        monkeypatch,
        jobs=[{"job_id": "j1", "user_id": "u1", "status": "completed", "result_id": "r1"}],
        results=[{"result_id": "r1", "job_id": "j1"}],
        schedules=[{"schedule_id": "sched-1", "source_job_id": "j1"}],
    )

    with pytest.raises(HTTPException) as exc:
        model_training.delete_model_training_job("j1", current_user={"id": "u1"})

    assert exc.value.status_code == 409
    assert "sched-1" in str(exc.value.detail)
    assert len(collections["model_training_jobs"].docs) == 1
    assert len(collections["model_training_results"].docs) == 1


def test_delete_is_user_scoped(monkeypatch):
    collections = _setup(
        monkeypatch,
        jobs=[{"job_id": "j1", "user_id": "u2", "status": "completed"}],
    )
    with pytest.raises(HTTPException) as exc:
        model_training.delete_model_training_job("j1", current_user={"id": "u1"})
    assert exc.value.status_code == 404
    assert len(collections["model_training_jobs"].docs) == 1
