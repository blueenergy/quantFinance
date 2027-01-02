import pandas as pd
import pytest

from services import stock_rise_expectancy as exp


class FakeCursor(list):
    def sort(self, key_or_list, direction=None):
        return FakeCursor(self)

    def limit(self, n):
        return FakeCursor(list(self)[:n])


class FakeCollection:
    def __init__(self, rows=None):
        self.rows = list(rows or [])

    def find(self, query=None, projection=None):
        query = query or {}
        rows = []
        for row in self.rows:
            if self._match(row, query):
                rows.append(row)
        return FakeCursor(rows)

    def _match(self, row, query):
        for key, value in query.items():
            current = row.get(key)
            if isinstance(value, dict):
                if "$in" in value and current not in value["$in"]:
                    return False
                if "$gte" in value and not (current >= value["$gte"]):
                    return False
                if "$lte" in value and not (current <= value["$lte"]):
                    return False
            elif current != value:
                return False
        return True


def _frame():
    rows = []
    for index in range(100):
        rows.append(
            {
                "rise_bucket": "3-5",
                "role_bucket": "leader",
                "sector_state": "strong",
                "market_state": "strong",
                "trend_state": "up",
                "ret_1": 0.003,
                "rel_1": 0.003,
                "ret_3": 0.004,
                "rel_3": 0.004,
                "ret_5": 0.005,
                "rel_5": 0.005,
            }
        )
    for index in range(100):
        rows.append(
            {
                "rise_bucket": "3-5",
                "role_bucket": "laggard",
                "sector_state": "strong",
                "market_state": "strong",
                "trend_state": "up",
                "ret_1": -0.003,
                "rel_1": -0.003,
                "ret_3": -0.004,
                "rel_3": -0.004,
                "ret_5": -0.005,
                "rel_5": -0.005,
            }
        )
    return pd.DataFrame(rows)


@pytest.mark.unit
def test_aggregate_builds_dimensions_and_directions():
    results = exp._aggregate(_frame())
    by_key = {item["dimension_key"]: item for item in results}

    full = by_key["rise=3-5|role=leader|sector=strong|market=strong|trend=up"]
    assert full["dimension"] == "full"
    assert full["n"] == 100
    assert full["metrics"]["1"]["net_rel"] == pytest.approx(0.0015)
    assert full["direction"] == "opportunity"

    laggard = by_key["rise=3-5|role=laggard|sector=strong|market=strong|trend=up"]
    assert laggard["metrics"]["1"]["net_rel"] == pytest.approx(-0.0045)
    assert laggard["direction"] == "risk"

    assert "rise=3-5|role=leader|sector=strong|market=strong" in by_key
    assert "rise=3-5|role=leader" in by_key


@pytest.mark.unit
def test_get_stock_rise_edge_falls_back_to_coarser_cell(monkeypatch):
    features = {
        "rise_bucket": "3-5",
        "role_bucket": "leader",
        "sector_state": "strong",
        "market_state": "strong",
        "trend_state": "up",
    }
    keys = exp._cell_keys(features)
    collection = FakeCollection(
        [
            {
                "dimension_key": keys["full"],
                "n": 50,
                "score": 0.001,
                "direction": "opportunity",
                "metrics": {"1": {"net_rel": 0.001}},
            },
            {
                "dimension_key": keys["no_trend"],
                "n": 200,
                "score": 0.0008,
                "direction": "neutral",
                "metrics": {"1": {"net_rel": 0.0008}},
            },
        ]
    )
    monkeypatch.setattr(exp, "get_db_collections", lambda: {"market_stock_rise_expectancy": collection})

    edge = exp.get_stock_rise_edge(features)

    assert edge["dimension"] == "no_trend"
    assert edge["n"] == 200


@pytest.mark.unit
def test_apply_keeps_rows_written_in_same_build(monkeypatch):
    class WriteCollection:
        def __init__(self):
            self.docs = {}
            self.deleted = []

        def update_one(self, query, update, upsert=False):
            self.docs[query["dimension_key"]] = update["$set"]

        def delete_many(self, query):
            threshold = query["updated_at"]["$lt"]
            stale = [key for key, doc in self.docs.items() if doc["updated_at"] < threshold]
            self.deleted.extend(stale)
            for key in stale:
                self.docs.pop(key, None)

        def create_index(self, *args, **kwargs):
            return None

    collection = WriteCollection()
    collection.docs["old"] = {"dimension_key": "old", "updated_at": 1.0}
    monkeypatch.setattr(exp, "get_db_collections", lambda: {"market_stock_rise_expectancy": collection})
    monkeypatch.setattr(exp, "_build_frame", lambda start, end: pd.DataFrame({"x": [1]}))
    monkeypatch.setattr(
        exp,
        "_aggregate",
        lambda frame: [{"dimension_key": "new", "updated_at": __import__("time").time() + 1}],
    )

    result = exp.build_stock_rise_expectancy("20260801", "20261231", apply=True)

    assert result["written"] == 1
    assert "new" in collection.docs
    assert collection.deleted == ["old"]


@pytest.mark.unit
def test_bucket_helpers():
    assert exp._rise_bucket(None) == "unknown"
    assert exp._rise_bucket(-1) == "<0"
    assert exp._rise_bucket(3.2) == "3-5"
    assert exp._rise_bucket(8) == ">=7"
    assert exp._state(float("nan")) == "unknown"
    assert exp._state(0.6) == "strong"
    assert exp._state(0.4) == "mixed"
    assert exp._state(0.2) == "weak"
