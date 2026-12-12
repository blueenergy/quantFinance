"""Unit tests for the DSH prepare/submit hand-off store."""

from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException

from services import research_preparations as mod


class _Coll:
    def __init__(self, docs=None):
        self.docs = list(docs or [])

    def create_index(self, *args, **kwargs):
        return True

    def insert_one(self, doc):
        self.docs.append(dict(doc))

    def find_one(self, query):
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


def _matches(doc, query):
    for key, expected in query.items():
        actual = doc.get(key)
        if isinstance(expected, dict):
            if "$gt" in expected:
                if actual is None or actual <= expected["$gt"]:
                    return False
                continue
            if "$in" in expected:
                if actual not in expected["$in"]:
                    return False
                continue
        if actual != expected:
            return False
    return True


@pytest.fixture
def store(monkeypatch):
    coll = _Coll()
    monkeypatch.setattr(
        mod, "get_trading_db_collections", lambda: {"research_preparations": coll}
    )
    return coll


def test_create_and_get_preparation(store):
    doc = mod.create_preparation(
        user_id="u1",
        kind="portfolio_research",
        spec={"start_date": "20250101", "top_n_values": [10, 20]},
    )
    assert doc["prepare_id"]
    assert doc["spec_hash"] == mod.compute_spec_hash(doc["spec"])
    assert doc["used_at"] is None

    loaded = mod.get_preparation(
        prepare_id=doc["prepare_id"], user_id="u1", kind="portfolio_research"
    )
    assert loaded["spec"]["top_n_values"] == [10, 20]


def test_consume_is_single_use(store):
    doc = mod.create_preparation(user_id="u1", kind="k", spec={"a": 1})
    consumed = mod.consume_preparation(
        prepare_id=doc["prepare_id"], user_id="u1", kind="k"
    )
    assert consumed["used_at"] is not None

    with pytest.raises(HTTPException) as exc:
        mod.consume_preparation(prepare_id=doc["prepare_id"], user_id="u1", kind="k")
    assert exc.value.status_code == 409


def test_wrong_user_cannot_consume(store):
    doc = mod.create_preparation(user_id="u1", kind="k", spec={"a": 1})
    with pytest.raises(HTTPException) as exc:
        mod.consume_preparation(prepare_id=doc["prepare_id"], user_id="u2", kind="k")
    assert exc.value.status_code == 409


def test_expired_preparation_is_rejected(store):
    doc = mod.create_preparation(user_id="u1", kind="k", spec={"a": 1})
    store.docs[0]["expires_at"] = datetime.utcnow() - timedelta(seconds=1)
    with pytest.raises(HTTPException) as exc:
        mod.get_preparation(prepare_id=doc["prepare_id"], user_id="u1", kind="k")
    assert exc.value.status_code == 409


def test_spec_hash_is_order_independent():
    assert mod.compute_spec_hash({"a": 1, "b": [2, 3]}) == mod.compute_spec_hash(
        {"b": [2, 3], "a": 1}
    )
