"""Unit tests for the P1 data-catalog snapshot job."""

from datetime import datetime, timezone

import services.data_catalog_snapshot as snapshot


class FakeCursor(list):
    def sort(self, spec):
        for field, direction in reversed(spec):
            super().sort(
                key=lambda doc: str(doc.get(field) or ""),
                reverse=direction < 0,
            )
        return self


class FakeCollection:
    def __init__(self, docs=None, indexes=None):
        self.docs = list(docs or [])
        self.indexes = indexes or {"_id_": {"key": {"_id": 1}}}

    def find(self, filter=None, projection=None, limit=0):
        rows = FakeCursor(self.docs)
        return FakeCursor(rows[:limit] if limit else rows)

    def find_one(self, filter=None, projection=None, sort=None):
        rows = list(self.docs)
        if sort:
            for field, direction in reversed(sort):
                rows.sort(
                    key=lambda doc: str(doc.get(field) or ""),
                    reverse=direction < 0,
                )
        return rows[0] if rows else None

    def index_information(self):
        return self.indexes


class FakeDatabase:
    def __init__(self, collections, stats):
        self.collections = collections
        self.stats = stats

    def command(self, name, collection):
        if name != "collStats":
            raise ValueError(name)
        return self.stats[collection]

    def __getitem__(self, name):
        return self.collections[name]


class FakeSnapshots:
    def __init__(self):
        self.docs = []

    def create_index(self, *args, **kwargs):
        return "ok"

    def insert_one(self, doc):
        self.docs.append(dict(doc))


ENTRY = {
    "key": "quant_data.fake_collection",
    "database": "quant_data",
    "collection": "fake_collection",
    "date_field": "trade_date",
    "date_kind": "date_string",
    "fields": [
        {"name": "ts_code", "type": "string", "meaning": "代码"},
        {"name": "trade_date", "type": "string", "meaning": "交易日"},
        {"name": "close", "type": "number", "meaning": "收盘价"},
    ],
    "indexes": [
        {"fields": ["ts_code", "trade_date"]},
        {"fields": ["trade_date"]},
    ],
    "retention": {"kind": "permanent"},
    "status": "active",
    "reviewed": {"by": "agent", "at": "2026-12-11"},
}

DOCS = [
    {"ts_code": "000001.SZ", "trade_date": "20261209", "close": 10.0},
    {"ts_code": "000001.SZ", "trade_date": "20261210", "close": 10.1},
    {"ts_code": "000001.SZ", "trade_date": "20261211", "close": 10.2},
]

INDEXES = {
    "_id_": {"key": {"_id": 1}},
    "ts_code_trade_date": {"key": {"ts_code": 1, "trade_date": -1}},
    "trade_date_idx": {"key": {"trade_date": -1}},
}

STATS = {
    "fake_collection": {
        "count": 3,
        "size": 300,
        "storageSize": 200,
        "nindexes": 3,
        "totalIndexSize": 30,
        "avgObjSize": 100,
    }
}


def _run(monkeypatch, entry=None):
    monkeypatch.setattr(snapshot, "load_collections_catalog", lambda: [entry or ENTRY])
    db = FakeDatabase({"fake_collection": FakeCollection(DOCS, INDEXES)}, STATS)
    snapshots = FakeSnapshots()
    return snapshot.run_snapshot(
        dry_run=False,
        keys=["quant_data.fake_collection"],
        databases={"quant_data": db},
        snapshots=snapshots,
    ), snapshots


def test_snapshot_records_stats_and_sample(monkeypatch):
    result, snapshots = _run(monkeypatch)
    assert result["total"] == 1
    assert result["ok"] == 1
    assert len(snapshots.docs) == 1

    doc = snapshots.docs[0]
    assert doc["doc_count"] == 3
    assert doc["data_size_bytes"] == 300
    assert doc["earliest_date"] == "20261209"
    assert doc["latest_date"] == "20261211"
    assert doc["sample_strategy"] == "recent_by_date_index"
    assert doc["sampled_docs"] == 3
    assert doc["missing_declared_fields"] == []
    assert doc["drift_status"] == "ok"
    assert doc["field_presence"]["close"] == 1.0


def test_missing_declared_field_is_a_warning(monkeypatch):
    entry = dict(ENTRY)
    entry["fields"] = list(ENTRY["fields"]) + [{"name": "missing_field", "meaning": "x"}]
    result, snapshots = _run(monkeypatch, entry=entry)

    doc = snapshots.docs[0]
    assert "missing_field" in doc["missing_declared_fields"]
    assert "declared_field_not_in_sample" in doc["drift_reasons"]
    assert doc["drift_status"] == "warn"
    assert result["warn"] == 1


def test_unindexed_large_collection_skips_date_bounds(monkeypatch):
    monkeypatch.setattr(snapshot, "load_collections_catalog", lambda: [ENTRY])
    indexes = {"_id_": {"key": {"_id": 1}}}
    stats = {"fake_collection": {**STATS["fake_collection"], "count": 20000}}
    db = FakeDatabase({"fake_collection": FakeCollection(DOCS, indexes)}, stats)
    snapshots = FakeSnapshots()

    snapshot.run_snapshot(
        dry_run=False,
        keys=["quant_data.fake_collection"],
        databases={"quant_data": db},
        snapshots=snapshots,
    )

    doc = snapshots.docs[0]
    assert doc["earliest_date"] is None
    assert doc["latest_date"] is None
    assert doc["missing_date_index"] is True
    assert "missing_date_index" in doc["drift_reasons"]


def test_ttl_index_conflicts_with_permanent_retention(monkeypatch):
    indexes = dict(INDEXES)
    indexes["ttl_trade_date"] = {
        "key": {"trade_date": 1},
        "expireAfterSeconds": 3600,
    }
    monkeypatch.setattr(snapshot, "load_collections_catalog", lambda: [ENTRY])
    db = FakeDatabase(
        {"fake_collection": FakeCollection(DOCS, indexes)},
        STATS,
    )
    snapshots = FakeSnapshots()
    snapshot.run_snapshot(
        dry_run=False,
        keys=["quant_data.fake_collection"],
        databases={"quant_data": db},
        snapshots=snapshots,
    )

    doc = snapshots.docs[0]
    assert doc["index_drift"]["retention_conflict"] is True
    assert "retention_ttl_conflict" in doc["drift_reasons"]


def test_dry_run_does_not_write(monkeypatch):
    monkeypatch.setattr(snapshot, "load_collections_catalog", lambda: [ENTRY])
    db = FakeDatabase({"fake_collection": FakeCollection(DOCS, INDEXES)}, STATS)
    snapshots = FakeSnapshots()
    result = snapshot.run_snapshot(
        dry_run=True,
        keys=["quant_data.fake_collection"],
        databases={"quant_data": db},
        snapshots=snapshots,
    )

    assert result["dry_run"] is True
    assert snapshots.docs == []


def test_parse_date_value_accepts_trade_date_strings():
    parsed = snapshot._parse_date_value("20261211")
    assert parsed is not None
    local = parsed.astimezone(snapshot.SHANGHAI_TZ)
    assert local.year == 2026
    assert local.month == 12
    assert local.day == 11

    parsed_dt = snapshot._parse_date_value(datetime(2026, 12, 11))
    assert parsed_dt.tzinfo == timezone.utc


def test_sample_fields_presence_ratio():
    sample = snapshot._sample_fields(
        [{"a": 1, "b": None}, {"a": 2}, {"a": 3, "b": "x"}]
    )
    assert sample["sampled_docs"] == 3
    assert sample["field_presence"]["a"] == 1.0
    assert sample["field_presence"]["b"] == 0.667
    assert sample["sample_fields"]["a"] == "number"
    assert sample["sample_fields"]["b"] == "string"
