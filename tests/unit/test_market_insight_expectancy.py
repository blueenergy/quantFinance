import pytest

from services import market_insight_expectancy as exp


class FakeCursor(list):
    def sort(self, key_or_list, direction=None):
        if isinstance(key_or_list, list):
            keys = key_or_list
        else:
            keys = [(key_or_list, direction)]
        rows = list(self)
        for key, direction in reversed(keys):
            rows.sort(key=lambda item: item.get(key) or "", reverse=direction == -1)
        return FakeCursor(rows)

    def limit(self, n):
        return FakeCursor(list(self)[:n])


class FakeCollection:
    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self.upserts = []
        self.indexes = []

    def find(self, query=None, projection=None):
        query = query or {}
        rows = []
        for row in self.rows:
            if self._match(row, query):
                rows.append({k: v for k, v in row.items() if not projection or projection.get(k, 1)})
        return FakeCursor(rows)

    def find_one(self, query=None, projection=None, sort=None):
        rows = self.find(query or {}, projection)
        if sort:
            rows = rows.sort(sort)
        return rows[0] if rows else None

    def update_one(self, query, update, upsert=False):
        self.upserts.append((query, update, upsert))

    def create_index(self, *args, **kwargs):
        self.indexes.append((args, kwargs))

    def _match(self, row, query):
        for key, value in query.items():
            current = row.get(key)
            if isinstance(value, dict):
                if "$gte" in value and not (current >= value["$gte"]):
                    return False
                if "$lte" in value and not (current <= value["$lte"]):
                    return False
                if "$in" in value and current not in value["$in"]:
                    return False
            elif current != value:
                return False
        return True


def _sw_bars():
    dates = ["20260511", "20260512", "20260513", "20260514", "20260515", "20260518"]
    a = [
        (10.0, 10.2),
        (10.5, 11.0),
        (11.1, 11.2),
        (11.3, 11.5),
        (11.6, 11.8),
        (11.9, 12.0),
    ]
    b = [
        (20.0, 20.2),
        (20.5, 20.8),
        (20.9, 21.0),
        (21.1, 21.2),
        (21.3, 21.4),
        (21.5, 21.6),
    ]
    rows = []
    for index, date in enumerate(dates):
        rows.append({"ts_code": "801010.SI", "trade_date": date, "open": a[index][0], "close": a[index][1]})
        rows.append({"ts_code": "801020.SI", "trade_date": date, "open": b[index][0], "close": b[index][1]})
    return rows


@pytest.mark.unit
def test_build_event_returns_dedupes_and_computes_relative_returns(monkeypatch):
    events = FakeCollection(
        [
            {
                "trade_date": "20260511",
                "snapshot_time": "202605111000",
                "event_type": "SECTOR_DIFFUSION",
                "level": "L2",
                "subject_code": "801010.SI",
                "subject_name": "银行",
                "subject_type": "sector",
                "confidence": 80.0,
            },
            {
                "trade_date": "20260511",
                "snapshot_time": "202605111030",
                "event_type": "SECTOR_DIFFUSION",
                "level": "L2",
                "subject_code": "801010.SI",
                "subject_name": "银行",
                "subject_type": "sector",
                "confidence": 95.0,
            },
            {
                "trade_date": "20260511",
                "snapshot_time": "202605111000",
                "event_type": "SECTOR_FADE",
                "level": "L2",
                "subject_code": "801020.SI",
                "subject_name": "券商",
                "subject_type": "sector",
                "confidence": 80.0,
            },
            {
                "trade_date": "20260518",
                "snapshot_time": "202605181000",
                "event_type": "SECTOR_DIFFUSION",
                "level": "L2",
                "subject_code": "801010.SI",
                "subject_name": "银行",
                "subject_type": "sector",
                "confidence": 80.0,
            },
            {
                "trade_date": "20260511",
                "snapshot_time": "202605111000",
                "event_type": "MARKET_BREADTH_RECOVERY",
                "level": "L2",
                "subject_code": "all",
                "subject_name": "全市场",
                "subject_type": "market",
                "confidence": 80.0,
            },
        ]
    )
    returns = FakeCollection([])
    expectancy = FakeCollection([])
    finance = {
        "market_insight_events": events,
        "market_insight_event_returns": returns,
        "market_insight_expectancy": expectancy,
    }
    data = {
        "sw_daily": FakeCollection(_sw_bars()),
        "sw_index_classify": FakeCollection(
            [
                {"index_code": "801010.SI", "level": "L2"},
                {"index_code": "801020.SI", "level": "L2"},
            ]
        ),
    }
    monkeypatch.setattr(exp, "get_db_collections", lambda: finance)
    monkeypatch.setattr(exp, "get_data_db", lambda: data)

    result = exp.build_event_returns("20260511", "20260518", apply=True)

    assert result["episodes"] == 3
    assert result["computed"] == 2
    assert result["written"] == 2
    doc = next(d for d in result["docs"] if d["subject_code"] == "801010.SI")
    assert doc["snapshot_time"] == "202605111000"
    assert doc["entry_date"] == "20260512"
    assert doc["rel_ret_1d"] == pytest.approx(0.0164925, abs=1e-6)
    assert doc["rel_ret_3d"] == pytest.approx(0.030546, abs=1e-6)
    assert doc["rel_ret_5d"] == pytest.approx(0.044599, abs=1e-6)


@pytest.mark.unit
def test_aggregate_expectancy_direction_and_score():
    def make_docs(event_type, count, r1, r3, r5, level="L3"):
        return [
            {
                "event_type": event_type,
                "level": level,
                "rel_ret_1d": r1,
                "rel_ret_3d": r3,
                "rel_ret_5d": r5,
            }
            for _ in range(count)
        ]

    docs = (
        make_docs("COUNTER_TREND_SECTOR_STRENGTH", 100, 0.002, 0.002, 0.002)
        + make_docs("SECTOR_FALSE_STRENGTH", 100, -0.001, -0.004, -0.002)
        + make_docs("SECTOR_FADE", 100, 0.0005, 0.0005, 0.0005)
    )
    results = exp._aggregate_expectancy(docs, apply=False)
    by_key = {item["dimension_key"]: item for item in results}

    counter = by_key["event_type:COUNTER_TREND_SECTOR_STRENGTH"]
    assert counter["direction"] == "opportunity"
    assert counter["score"] == pytest.approx(0.001333, abs=1e-6)
    assert counter["metrics"]["1"]["n"] == 100

    false_strength = by_key["event_type:SECTOR_FALSE_STRENGTH"]
    assert false_strength["direction"] == "risk"
    assert false_strength["score"] == pytest.approx(-0.000667, abs=1e-6)

    fade = by_key["event_type:SECTOR_FADE"]
    assert fade["direction"] == "neutral"

    assert "event_type_level:COUNTER_TREND_SECTOR_STRENGTH|L3" in by_key


@pytest.mark.unit
def test_expectancy_for_event_prefers_level_bucket_and_falls_back():
    context = {
        "event_type_level:SECTOR_DIFFUSION|L3": {
            "dimension": "event_type_level",
            "dimension_key": "event_type_level:SECTOR_DIFFUSION|L3",
            "n": 50,
            "score": 0.001,
            "direction": "opportunity",
            "horizon": 1,
            "metrics": {},
        },
        "event_type:SECTOR_DIFFUSION": {
            "dimension": "event_type",
            "dimension_key": "event_type:SECTOR_DIFFUSION",
            "n": 500,
            "score": 0.0,
            "direction": "neutral",
            "horizon": 1,
            "metrics": {},
        },
        "event_type_level:SECTOR_FADE|L3": {
            "dimension": "event_type_level",
            "dimension_key": "event_type_level:SECTOR_FADE|L3",
            "n": 10,
            "score": -0.001,
            "direction": "risk",
            "horizon": 1,
            "metrics": {},
        },
    }

    event = {"event_type": "SECTOR_DIFFUSION", "level": "L3"}
    result = exp.expectancy_for_event(event, context)
    assert result["dimension"] == "event_type_level"
    assert result["score"] == 0.001

    fade_event = {"event_type": "SECTOR_FADE", "level": "L3"}
    assert exp.expectancy_for_event(fade_event, context) is None
