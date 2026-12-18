"""Unit tests for the read-only Data Catalog router (P0)."""

from datetime import datetime, timezone

import pytest
from bson import ObjectId
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routers.data_catalog as data_catalog
from auth import get_current_active_user

_ORIGINAL_LATEST_SNAPSHOT = data_catalog._latest_snapshot


@pytest.fixture(autouse=True)
def _no_mongo(monkeypatch):
    monkeypatch.setattr(data_catalog, "_latest_snapshot", lambda key: None)
    monkeypatch.setattr(data_catalog, "_latest_snapshots", lambda keys: {})


def _client(user):
    app = FastAPI()
    app.include_router(data_catalog.router, prefix="/api")
    app.dependency_overrides[get_current_active_user] = lambda: user
    return TestClient(app)


def _admin():
    return {"username": "admin", "is_admin": True, "entitlements": []}


def test_admin_can_list_and_filter(monkeypatch):
    monkeypatch.setattr(data_catalog, "_latest_snapshot", lambda key: None)
    client = _client(_admin())

    body = client.get("/api/data-catalog", params={"database": "quant_ml"}).json()
    assert body["success"] is True
    assert body["total"] == 9
    assert {item["database"] for item in body["items"]} == {"quant_ml"}

    body = client.get("/api/data-catalog", params={"status": "active", "q": "volume_price"}).json()
    assert body["total"] >= 1
    assert any(item["key"] == "quant_data.volume_price" for item in body["items"])


def test_list_attaches_runtime_summary(monkeypatch):
    monkeypatch.setattr(
        data_catalog,
        "_latest_snapshots",
        lambda keys: {
            "quant_data.volume_price": {
                "captured_at": "2026-12-11T18:30:00Z",
                "doc_count": 123,
                "data_size_bytes": 456,
                "earliest_date": "20180102",
                "latest_date": "20261211",
                "drift_status": "ok",
            }
        },
    )
    client = _client(_admin())
    body = client.get("/api/data-catalog", params={"q": "volume_price"}).json()
    item = next(row for row in body["items"] if row["key"] == "quant_data.volume_price")
    assert item["runtime"]["doc_count"] == 123
    assert item["runtime"]["earliest_date"] == "20180102"
    assert item["runtime"]["latest_date"] == "20261211"
    assert body["meta"]["runtime_available"] is True


def test_detail_resolves_catalog_entry_and_pipelines(monkeypatch):
    client = _client(_admin())

    body = client.get("/api/data-catalog/quant_data/volume_price").json()
    assert body["success"] is True
    assert body["entry"]["key"] == "quant_data.volume_price"
    assert any(row["id"] == "stock_daily" for row in body["pipelines"])


class _FakeSnapshotCollection:
    def __init__(self, doc):
        self.doc = doc

    def find_one(self, query, projection=None, **kwargs):
        doc = dict(self.doc)
        if isinstance(projection, dict) and projection.get("_id") == 0:
            doc.pop("_id", None)
        return doc


def test_detail_serializes_snapshot_without_object_id(monkeypatch):
    monkeypatch.setattr(data_catalog, "_latest_snapshot", _ORIGINAL_LATEST_SNAPSHOT)
    doc = {
        "_id": ObjectId(),
        "key": "quant_data.volume_price",
        "captured_at": datetime(2026, 12, 18, 4, 0, tzinfo=timezone.utc),
        "doc_count": 10,
        "drift_status": "ok",
    }
    fake = _FakeSnapshotCollection(doc)
    monkeypatch.setattr(
        data_catalog,
        "finance_db",
        {data_catalog.SNAPSHOT_COLLECTION: fake},
    )
    client = _client(_admin())

    response = client.get("/api/data-catalog/quant_data/volume_price")
    assert response.status_code == 200
    runtime = response.json()["runtime"]
    assert runtime["doc_count"] == 10
    assert "_id" not in runtime


def test_unknown_collection_returns_404(monkeypatch):
    monkeypatch.setattr(data_catalog, "_latest_snapshot", lambda key: None)
    client = _client(_admin())

    response = client.get("/api/data-catalog/quant_data/not_a_collection")
    assert response.status_code == 404


def test_database_summary_includes_experiment_database():
    client = _client(_admin())
    body = client.get("/api/data-catalog/databases").json()
    assert [row["key"] for row in body["databases"]] == [
        "quant_data",
        "quant_realtime",
        "quant_ml",
    ]
    assert body["experiment_database"]["key"] == "quant_experiment"


def test_non_admin_without_entitlement_is_forbidden(monkeypatch):
    monkeypatch.setattr(data_catalog, "_latest_snapshot", lambda key: None)
    client = _client({"username": "user", "is_admin": False, "entitlements": []})

    response = client.get("/api/data-catalog")
    assert response.status_code == 403
    assert "data-catalog" in response.json()["detail"]


def test_non_admin_with_entitlement_can_list(monkeypatch):
    monkeypatch.setattr(data_catalog, "_latest_snapshot", lambda key: None)
    client = _client({"username": "user", "is_admin": False, "entitlements": ["data-catalog"]})

    response = client.get("/api/data-catalog")
    assert response.status_code == 200
    assert response.json()["success"] is True
