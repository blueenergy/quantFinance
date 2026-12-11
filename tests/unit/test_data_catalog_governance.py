"""Unit tests for cleanup-candidate heuristics."""

from bson import ObjectId

from services.data_catalog_governance import build_cleanup_candidates


class FakeCollection:
    def __init__(self, docs_count, *, size=0, last_id=False):
        self.docs_count = docs_count
        self.size = size
        self.last_id = ObjectId() if last_id else None

    def estimated_document_count(self):
        return self.docs_count

    def stats(self):
        return {"size": self.size}

    def find_one(self, query, projection=None, sort=None):
        return {"_id": self.last_id} if self.last_id else None


class FakeDatabase:
    def __init__(self, collections):
        self.collections = collections

    def list_collection_names(self):
        return list(self.collections)

    def __getitem__(self, name):
        return self.collections[name]


CATALOG = [
    {"key": "quant_data.normal", "status": "active"},
    {"key": "quant_data.cleanup", "status": "cleanup_candidate"},
    {"key": "quant_data.tiny", "status": "active"},
    {"key": "quant_data.empty", "status": "active"},
]


def _db():
    return FakeDatabase(
        {
            "normal": FakeCollection(1000, size=10_000, last_id=True),
            "cleanup": FakeCollection(500, size=5_000, last_id=True),
            "tiny": FakeCollection(5, size=100),
            "empty": FakeCollection(0, size=0),
            "probe_topic": FakeCollection(50, size=500),
            "unknown_normal": FakeCollection(5000, size=50_000),
        }
    )


def test_candidates_include_empty_tiny_suspicious_and_catalog_status():
    payload = build_cleanup_candidates(
        databases={"quant_data": _db()},
        catalog_entries=CATALOG,
    )

    keys = {row["collection"] for row in payload["candidates"]}
    assert keys == {"empty", "tiny", "probe_topic", "cleanup"}
    assert "normal" not in keys
    assert "unknown_normal" not in keys

    empty = next(row for row in payload["candidates"] if row["collection"] == "empty")
    assert empty["confidence"] == "high"
    assert "empty" in empty["reasons"]

    probe = next(row for row in payload["candidates"] if row["collection"] == "probe_topic")
    assert "suspicious_name" in probe["reasons"]
    assert probe["in_catalog"] is False


def test_last_write_time_uses_object_id():
    payload = build_cleanup_candidates(
        databases={"quant_data": _db()},
        catalog_entries=CATALOG,
    )
    cleanup = next(row for row in payload["candidates"] if row["collection"] == "cleanup")
    assert cleanup["last_write_at"] is not None
    assert cleanup["last_write_at"].endswith("Z")


def test_max_items_truncates_but_keeps_total():
    payload = build_cleanup_candidates(
        databases={"quant_data": _db()},
        catalog_entries=CATALOG,
        max_items=2,
    )
    assert payload["total"] == 4
    assert len(payload["candidates"]) == 2
    assert payload["truncated"] is True
