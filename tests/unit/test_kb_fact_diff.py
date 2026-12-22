"""Golden tests for the deterministic research-fact diff engine."""

import json
from decimal import Decimal

from stock_data_access.research_facts import validate_fact

from services.kb.fact_diff import diff_facts


def _fact(
    *,
    doc_id="B01",
    metric="revenue",
    period="20261231",
    period_basis="forecast",
    value_raw="0",
    unit_raw="元",
    caliber="reported",
    source_type="research",
    value_low=None,
    value_high=None,
    value_text=None,
    currency=None,
    ts_code="600519.SH",
    unit=None,
):
    row = {
        "doc_id": doc_id,
        "knowledge_id": f"k-{doc_id}",
        "chunk_id": f"c-{doc_id}",
        "page": 2,
        "source_type": source_type,
        "ts_code": ts_code,
        "company": "贵州茅台",
        "period": period,
        "period_basis": period_basis,
        "metric": metric,
        "caliber": caliber,
        "value_raw": value_raw,
        "unit_raw": unit_raw,
        "value_low": value_low,
        "value_high": value_high,
        "value_text": value_text,
        "quote": f"quote {metric} {value_raw}",
        "confidence": 0.95,
        "extractor_version": "test",
        "review_status": "auto",
        "title": f"doc {doc_id}",
    }
    if currency:
        row["currency"] = currency
    fact = validate_fact(row)
    if unit:
        fact["unit"] = unit
    return fact


def test_forecast_diff_e02_values():
    left = [_fact(doc_id="B03", value_raw="609771", unit_raw="百万元")]
    right = [_fact(doc_id="B04", value_raw="617392", unit_raw="百万元")]
    diff = diff_facts(left, right)
    assert diff["summary"]["value_diff"] == 1
    item = diff["items"][0]
    assert item["status"] == "value_diff"
    assert item["left_value"] == "609771000000"
    assert item["right_value"] == "617392000000"
    assert item["abs_diff"] == "-7621000000"
    expected_pct = (Decimal("-7621000000") / Decimal("617392000000") * 100)
    assert abs(Decimal(item["pct_diff"]) - expected_pct) < Decimal("0.000001")
    assert item["key"]["period_basis"] == "forecast"


def test_forecast_completion_e01():
    actual = _fact(
        doc_id="tushare",
        period="20260930",
        period_basis="actual",
        source_type="tushare",
        value_raw="130970743649.04",
    )
    forecast = _fact(
        doc_id="B01", value_raw="175300000000", unit_raw="元"
    )
    diff = diff_facts([actual], [forecast])
    assert diff["summary"]["completions"] == 1
    assert diff["summary"]["missing"] == 0
    completion = diff["completions"][0]
    assert completion["status"] == "period_mismatch"
    assert completion["reason"] == "forecast_full_year_vs_actual_ytd"
    assert completion["key"]["period_actual"] == "20260930"
    assert completion["key"]["period_forecast"] == "20261231"
    expected = Decimal("130970743649.04") / Decimal("175300000000") * 100
    assert abs(Decimal(completion["completion_pct"]) - expected) < Decimal("0.000001")
    assert completion["implied_remaining"] == "44329256350.96"


def test_completion_multiple_forecasts_against_one_actual():
    actual = _fact(
        doc_id="T",
        period="20260930",
        period_basis="actual",
        source_type="tushare",
        value_raw="130970743649.04",
    )
    f1 = _fact(doc_id="B01", value_raw="175300000000")
    f2 = _fact(doc_id="B02", value_raw="174700000000")
    diff = diff_facts([actual], [f1, f2])
    assert len(diff["completions"]) == 2
    assert {c["forecast"]["doc_id"] for c in diff["completions"]} == {"B01", "B02"}
    assert diff["summary"]["missing"] == 0


def test_guidance_range_vs_actual_within_g01():
    guidance = _fact(
        doc_id="C03",
        period="20241231",
        period_basis="guidance",
        source_type="forecast",
        value_low="35600000",
        value_high="36600000",
        value_raw="35600000~36600000",
        unit_raw="万元",
    )
    actual = _fact(
        doc_id="A03",
        period="20241231",
        period_basis="actual",
        source_type="annual_report",
        value_raw="362012554000",
        unit_raw="元",
    )
    diff = diff_facts([actual], [guidance])
    assert diff["summary"]["match"] == 1
    item = diff["items"][0]
    assert item["status"] == "match"
    assert item["range_check"] == "within"
    assert item["basis_differs"] is True
    assert item["left_value"] == "362012554000"
    assert item["right_value"] == {"low": "356000000000", "high": "366000000000"}


def test_preliminary_vs_actual_equal_g02():
    prelim = _fact(
        doc_id="C05",
        period="20251231",
        period_basis="preliminary",
        source_type="preliminary",
        value_raw="337532000000",
    )
    actual = _fact(
        doc_id="A06",
        period="20251231",
        period_basis="actual",
        source_type="annual_report",
        value_raw="337532000000",
    )
    diff = diff_facts([prelim], [actual])
    assert diff["summary"]["match"] == 1
    item = diff["items"][0]
    assert item["status"] == "match"
    assert item["basis_differs"] is True
    assert item["abs_diff"] == "0"


def test_forecast_vs_actual_same_period_is_basis_compare():
    forecast = _fact(doc_id="B01", value_raw="175300000000", period_basis="forecast")
    actual = _fact(
        doc_id="A02",
        value_raw="168838102514.79",
        period_basis="actual",
        source_type="annual_report",
    )
    diff = diff_facts([actual], [forecast])
    assert diff["summary"]["completions"] == 0
    item = diff["items"][0]
    assert item["status"] == "value_diff"
    assert item["basis_differs"] is True
    assert item["abs_diff"] == "-6461897485.21"


def test_caliber_mismatch_has_no_arithmetic():
    left = [_fact(doc_id="A", value_raw="100", caliber="reported")]
    right = [_fact(doc_id="B", value_raw="100", caliber="adjusted")]
    diff = diff_facts(left, right)
    item = diff["items"][0]
    assert item["status"] == "caliber_mismatch"
    assert item["mismatched_fields"] == ["caliber"]
    assert item["abs_diff"] is None


def test_currency_mismatch_unit_mismatch():
    left = [
        _fact(
            doc_id="B07",
            metric="target_price",
            period="20261231",
            period_basis="forecast",
            value_raw="125",
            unit_raw="元",
        )
    ]
    right = [
        _fact(
            doc_id="B08",
            metric="target_price",
            period="20261231",
            period_basis="forecast",
            value_raw="109",
            unit_raw="元",
            currency="HKD",
        )
    ]
    diff = diff_facts(left, right)
    assert diff["items"][0]["status"] == "unit_mismatch"
    assert diff["items"][0]["mismatched_fields"] == ["currency"]


def test_text_metric_rating():
    left = [
        _fact(
            doc_id="B02",
            metric="rating",
            period="20261231",
            period_basis="forecast",
            value_text="增持",
            value_raw="",
        )
    ]
    right = [
        _fact(
            doc_id="B01",
            metric="rating",
            period="20261231",
            period_basis="forecast",
            value_text="买入",
            value_raw="",
        )
    ]
    diff = diff_facts(left, right)
    assert diff["items"][0]["status"] == "value_diff"
    assert diff["items"][0]["left_value"] == "增持"
    assert diff["items"][0]["right_value"] == "买入"


def test_missing_and_deterministic_output():
    left = [
        _fact(doc_id="B01", metric="revenue", value_raw="175300000000"),
        _fact(doc_id="B01", metric="basic_eps", value_raw="66.87", unit_raw="元/股"),
    ]
    right = [
        _fact(doc_id="B02", metric="revenue", value_raw="174700000000"),
    ]
    d1 = diff_facts(left, right)
    d2 = diff_facts(left, right)
    assert json.dumps(d1, ensure_ascii=False, sort_keys=True) == json.dumps(
        d2, ensure_ascii=False, sort_keys=True
    )
    assert d1["summary"]["missing"] == 1
    missing = [it for it in d1["items"] if it["status"] == "missing"][0]
    assert missing["key"]["metric"] == "basic_eps"
    assert missing["missing_side"] == "right"
    assert missing["left"][0]["doc_id"] == "B01"


def test_duplicate_identical_facts_collapse_conflicting_stay_visible():
    a1 = _fact(doc_id="B01", value_raw="175300000000")
    a2 = _fact(doc_id="B02", value_raw="175300000000")
    b = _fact(doc_id="B03", value_raw="175300000000")
    diff = diff_facts([a1, a2], [b])
    assert diff["summary"]["left_facts"] == 1
    assert diff["items"][0]["status"] == "match"
    assert diff["items"][0]["left"][0]["source_doc_ids"] == ["B01", "B02"]

    c1 = _fact(doc_id="B01", value_raw="175300000000")
    c2 = _fact(doc_id="B02", value_raw="174700000000")
    diff2 = diff_facts([c1, c2], [b])
    assert diff2["summary"]["left_facts"] == 2


def test_tolerance_allows_rounding_match():
    left = [_fact(doc_id="A", value_raw="100.004")]
    right = [_fact(doc_id="B", value_raw="100.000")]
    assert diff_facts(left, right)["items"][0]["status"] == "value_diff"
    matched = diff_facts(left, right, absolute_tolerance="0.01")
    assert matched["items"][0]["status"] == "match"
    rel = diff_facts(left, right, relative_tolerance="0.0001")
    assert rel["items"][0]["status"] == "match"
