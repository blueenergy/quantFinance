"""Unit tests for the chain interpretation task creation endpoint."""

import pytest

from services.chain_simulation import propagate_impacts

NODES = [
    {"node_id": "ore", "name": "铜矿", "layer": 0, "stage": "miner"},
    {"node_id": "anode", "name": "粗铜", "layer": 1, "stage": "smelter"},
    {"node_id": "wire", "name": "铜线", "layer": 2, "stage": "fabricator"},
]
EDGES = [
    {"from_node": "ore", "to_node": "anode", "weight": 1.0},
    {"from_node": "anode", "to_node": "wire", "weight": 0.5},
]
EVENT = {
    "event_id": "2023-11-28",
    "name": "Cobre Panama 停产",
    "date": "2023-11-28",
    "shocked_node": "ore",
    "shock_type": "supply",
    "shock": 0.0146,
    "realized_by_stage": {"miner": 4.03, "smelter": -2.63, "fabricator": 0.33},
    "realized_n": {"miner": 4, "smelter": 6, "fabricator": 19},
    "realized_source": "reports/copper_multievent_did_manual.md",
}


def test_simulation_payload_keeps_model_directions():
    result = propagate_impacts(NODES, EDGES, "ore", 0.01, shock_type="supply")
    assert result["by_stage"]["miner"] > 0
    assert result["by_stage"]["smelter"] < 0


class _FakeCursor(list):
    def sort(self, *args, **kwargs):
        return self


class _FakeCollection:
    def __init__(self, docs=None):
        self.docs = docs or []
        self.inserted = []

    def find(self, query=None, projection=None):
        rows = [
            doc
            for doc in self.docs
            if all(doc.get(key) == value for key, value in (query or {}).items())
        ]
        return _FakeCursor(rows)

    def find_one(self, query=None, sort=None, projection=None):
        for doc in self.docs:
            if all(doc.get(key) == value for key, value in (query or {}).items()):
                return doc
        return None

    def insert_one(self, doc):
        self.inserted.append(doc)

        class _Inserted:
            inserted_id = "task-1"

        return _Inserted()


class _FakeData:
    def __init__(self):
        self.collections = {
            "chain_node": _FakeCollection(
                [{**node, "chain": "copper", "chain_version": "v0"} for node in NODES]
            ),
            "chain_edge": _FakeCollection(
                [{**edge, "chain": "copper", "chain_version": "v0"} for edge in EDGES]
            ),
            "chain_event": _FakeCollection(
                [{**EVENT, "chain": "copper", "chain_version": "v0"}]
            ),
        }

    def __getitem__(self, name):
        return self.collections[name]


class _FakeFinanceCollections:
    def __init__(self, tasks):
        self._tasks = tasks

    def __getitem__(self, name):
        if name == "analysis_tasks":
            return self._tasks
        raise KeyError(name)


def _client(monkeypatch, data, tasks):
    from fastapi.testclient import TestClient
    from auth import get_current_active_user
    from main import app
    from routers import industry_chain as mod

    monkeypatch.setattr(mod, "get_data_db", lambda: data)
    monkeypatch.setattr(
        mod, "get_db_collections", lambda: _FakeFinanceCollections(tasks)
    )
    app.dependency_overrides[get_current_active_user] = lambda: {
        "id": "000000000000000000000001",
        "username": "tester",
    }
    return TestClient(app), app, get_current_active_user


def test_interpret_endpoint_creates_analyzer_task(monkeypatch):
    data = _FakeData()
    tasks = _FakeCollection()
    client, app, dep = _client(monkeypatch, data, tasks)
    try:
        response = client.post(
            "/api/chain/copper/interpret",
            json={
                "node_id": "ore",
                "shock": 0.01,
                "shock_type": "supply",
                "event_id": EVENT["event_id"],
            },
        )
    finally:
        app.dependency_overrides.pop(dep, None)

    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["task_id"] == "task-1"
    assert payload["status"] == "pending"
    assert payload["task_type"] == "chain_interpret"

    assert len(tasks.inserted) == 1
    doc = tasks.inserted[0]
    assert doc["task_type"] == "chain_interpret"
    assert doc["source"] == "industry_chain_simulator"
    assert doc["created_by_user_id"] == "000000000000000000000001"
    params = doc["params"]
    assert params["chain"] == "copper"
    assert params["simulation"]["by_stage"]["miner"] > 0
    assert params["simulation"]["by_stage"]["smelter"] < 0
    assert len(params["simulation"]["top_impacts"]) == 3
    assert params["event"]["event_id"] == EVENT["event_id"]
    assert params["event"]["realized_by_stage"]["miner"] == 4.03


def test_interpret_endpoint_rejects_unknown_event(monkeypatch):
    data = _FakeData()
    tasks = _FakeCollection()
    client, app, dep = _client(monkeypatch, data, tasks)
    try:
        response = client.post(
            "/api/chain/copper/interpret",
            json={"node_id": "ore", "shock": 0.01, "event_id": "1999-01-01"},
        )
    finally:
        app.dependency_overrides.pop(dep, None)

    assert response.status_code == 404
    assert tasks.inserted == []
