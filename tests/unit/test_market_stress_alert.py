"""Unit tests for services.market_stress_alert (no Mongo, no network)."""

from datetime import datetime

from services import market_stress_alert as msa


class FakeState:
    """Minimal stand-in for a pymongo collection ($set + upsert only)."""

    def __init__(self):
        self.docs = {}

    def find_one(self, query, *args, **kwargs):
        return self.docs.get(query.get("_id"))

    def update_one(self, query, update, upsert=False):
        key = query.get("_id")
        doc = dict(self.docs.get(key) or {})
        doc.update(update.get("$set") or {})
        self.docs[key] = doc


def _snapshot(level=2, key_pct=-3.5, as_of="202612041058", trade_date="20261204",
              stale=False):
    return {
        "trade_date": trade_date,
        "as_of": as_of,
        "as_of_hm": f"{as_of[8:10]}:{as_of[10:12]}",
        "level": level,
        "key": {
            "code": "399006.SZ",
            "name": "创业板指",
            "pct": key_pct,
            "reason": "当日 ≤ P95（-3.03%）",
        },
        "yin": 0.85,
        "down5": 1081,
        "down7": 200,
        "limit_down": 21,
        "limit_up": 38,
        "turnover_yi": 14700.0,
        "external": {
            "NQ=F": {"price": 27055.5, "change_pct": -2.17, "delta_60m": -1.10},
            "ES=F": {"price": 7335.0, "change_pct": -1.09, "delta_60m": None},
            "^VIX": {"price": 18.46, "change_pct": 0.43, "delta_60m": None},
        },
        "stale": stale,
    }


def _collector(ok=True):
    calls = []

    def send(title, lines):
        calls.append((title, lines))
        return ok

    return calls, send


TH = {
    "000852.SH": {"q10": -2.12, "q05": -3.16, "q015": -5.53, "sigma30": 1.08},
    "399006.SZ": {"q10": -2.12, "q05": -3.03, "q015": -4.98, "sigma30": 1.32},
    "000300.SH": {"q10": -1.61, "q05": -2.36, "q015": -4.34, "sigma30": 0.42},
}


def test_percentile_matches_linear_interpolation():
    assert msa.percentile([1, 2, 3, 4], 0.10) == 1.3
    assert msa.percentile([1, 2, 3, 4], 0.05) == 1.15
    assert msa.percentile([], 0.5) is None


def test_classify_confirms_two_indices():
    snap = msa.classify(
        trade_date="20261204",
        as_of="202612041058",
        quotes_pct={"000852.SH": -3.60, "399006.SZ": -3.50, "000300.SH": -1.20},
        base_pct={"000852.SH": -1.60, "399006.SZ": -1.50, "000300.SH": -1.10},
        thresholds=TH,
        breadth={"yin": 0.85, "down5": 1081, "down7": 200,
                 "limit_down": 21, "limit_up": 38, "turnover_yi": 14700},
        external={},
    )
    assert snap["level"] == 2
    assert snap["as_of_hm"] == "10:58"
    assert snap["key"]["code"] in msa.SMALL_CODES
    assert snap["key"]["pct"] == -3.60  # most negative small cap wins


def test_classify_demotes_single_index_without_breadth():
    snap = msa.classify(
        trade_date="20261204",
        as_of="202612041200",
        quotes_pct={"000300.SH": -2.40},
        base_pct={"000300.SH": -1.50},
        thresholds=TH,
        breadth={"yin": 0.50, "down5": 100, "down7": 5,
                 "limit_down": 5, "limit_up": 50},
        external={},
    )
    assert snap["level"] == 1  # one index at L2 is not enough


def test_classify_velocity_breadth_needs_breadth_confirmation():
    quotes = {"000852.SH": -1.30, "399006.SZ": -1.20,
              "399303.SZ": -1.10, "000300.SH": -0.80}
    base = {"000852.SH": -0.20, "399006.SZ": -0.10,
            "399303.SZ": 0.00, "000300.SH": 0.00}
    weak = msa.classify(
        trade_date="20261204", as_of="202612041058",
        quotes_pct=quotes, base_pct=base, thresholds={},
        breadth={"yin": 0.50, "down5": 100, "down7": 5,
                 "limit_down": 5, "limit_up": 50},
        external={},
    )
    strong = msa.classify(
        trade_date="20261204", as_of="202612041058",
        quotes_pct=quotes, base_pct=base, thresholds={},
        breadth={"yin": 0.80, "down5": 308, "down7": 20,
                 "limit_down": 12, "limit_up": 38},
        external={},
    )
    assert weak["level"] == 1
    assert weak["key"]["code"] == "VEL_BREADTH"
    assert strong["level"] == 2
    assert strong["key"]["code"] == "VEL_BREADTH"


def test_build_alert_includes_evidence():
    title, lines = msa.build_alert(_snapshot(level=2))
    text = "\n".join(lines)
    assert "L2" in title and "警报" in title
    assert "创业板指 -3.50%" in text
    assert "P95" in text
    assert "阴谱 85%" in text and "跌超5% 1081只" in text
    assert "1.47 万亿" in text
    assert "NQ -2.17%" in text and "VIX 18.46" in text
    assert "不构成交易指令" in text


def test_suspect_sends_once_then_dedupes():
    calls, send = _collector()
    state = FakeState()
    first = msa.evaluate_snapshot(_snapshot(level=2), state,
                                  now=datetime(2026, 12, 4, 10, 58), sender=send)
    second = msa.evaluate_snapshot(_snapshot(level=2), state,
                                   now=datetime(2026, 12, 4, 11, 0), sender=send)
    assert first["sent"] is True
    assert second["sent"] is False
    assert len(calls) == 1
    assert state.docs["20261204"]["episode_level"] == 2
    assert state.docs["20261204"]["sent_count"] == 1


def test_upgrade_to_l3_sends_again():
    calls, send = _collector()
    state = FakeState()
    msa.evaluate_snapshot(_snapshot(level=2), state,
                          now=datetime(2026, 12, 4, 10, 58), sender=send)
    result = msa.evaluate_snapshot(_snapshot(level=3, key_pct=-4.5), state,
                                   now=datetime(2026, 12, 4, 11, 10), sender=send)
    assert result["sent"] is True
    assert len(calls) == 2
    assert state.docs["20261204"]["episode_level"] == 3


def test_realert_requires_1pp_before_1430():
    calls, send = _collector()
    state = FakeState()
    msa.evaluate_snapshot(_snapshot(level=2, key_pct=-2.0), state,
                          now=datetime(2026, 12, 4, 10, 0), sender=send)
    # 0.6pp worse is not enough
    msa.evaluate_snapshot(_snapshot(level=2, key_pct=-2.6), state,
                          now=datetime(2026, 12, 4, 10, 50), sender=send)
    assert len(calls) == 1
    # 1.2pp worse does send
    msa.evaluate_snapshot(_snapshot(level=2, key_pct=-3.2), state,
                          now=datetime(2026, 12, 4, 11, 40), sender=send)
    assert len(calls) == 2
    # after 14:30 even a 1pp drop is not pushed
    msa.evaluate_snapshot(_snapshot(level=2, key_pct=-4.5), state,
                          now=datetime(2026, 12, 4, 14, 40), sender=send)
    assert len(calls) == 2


def test_below_l2_run_resets_episode():
    calls, send = _collector()
    state = FakeState()
    msa.evaluate_snapshot(_snapshot(level=2), state,
                          now=datetime(2026, 12, 4, 10, 0), sender=send)
    msa.evaluate_snapshot(_snapshot(level=0), state,
                          now=datetime(2026, 12, 4, 10, 30), sender=send)
    msa.evaluate_snapshot(_snapshot(level=0), state,
                          now=datetime(2026, 12, 4, 11, 30), sender=send)
    result = msa.evaluate_snapshot(_snapshot(level=2), state,
                                   now=datetime(2026, 12, 4, 11, 31), sender=send)
    assert result["sent"] is True
    assert len(calls) == 2


def test_send_failure_does_not_advance_state():
    calls, send_fail = _collector(ok=False)
    state = FakeState()
    result = msa.evaluate_snapshot(_snapshot(level=2), state,
                                   now=datetime(2026, 12, 4, 10, 0), sender=send_fail)
    assert result["sent"] is False
    assert state.docs["20261204"].get("sent_count", 0) == 0
    assert "episode_level" not in state.docs["20261204"]

    calls, send_ok = _collector()
    result = msa.evaluate_snapshot(_snapshot(level=2), state,
                                   now=datetime(2026, 12, 4, 10, 1), sender=send_ok)
    assert result["sent"] is True
    assert len(calls) == 1


def test_daily_cap_blocks_l2_but_not_l3_upgrade():
    calls, send = _collector()
    state = FakeState()
    state.docs["20261204"] = {
        "sent_count": 4,
        "episode_level": 2,
        "last_level": 1,
        "below2_since": datetime(2026, 12, 4, 9, 30),
    }
    result = msa.evaluate_snapshot(_snapshot(level=2), state,
                                   now=datetime(2026, 12, 4, 10, 0), sender=send)
    assert result["sent"] is False
    result = msa.evaluate_snapshot(_snapshot(level=3, key_pct=-4.5), state,
                                   now=datetime(2026, 12, 4, 10, 1), sender=send)
    assert result["sent"] is True
    assert len(calls) == 1


def test_stale_snapshot_skips():
    calls, send = _collector()
    state = FakeState()
    result = msa.evaluate_snapshot(_snapshot(stale=True), state,
                                   now=datetime(2026, 12, 4, 10, 0), sender=send)
    assert result["sent"] is False
    assert calls == []
