"""Tests for deterministic refusal + numeric-claim audit."""

from services.kb.refusal import (
    should_refuse_before,
    unsupported_numeric_claims,
)


def test_pre_refusal_on_no_hits_and_low_score():
    assert should_refuse_before([]).refused is True
    hits = [{"score": 0.2}]
    assert should_refuse_before(hits, min_score=0.5).refused is True
    assert should_refuse_before(hits, min_score=0.1).refused is False


def test_unsupported_number_detected():
    evidence = "2025年营业收入 168,838,102,514.79 元，同比下降 1.21%。"
    bad = unsupported_numeric_claims(
        "2025年营业收入 168,838,102,514.79 元，同比上升 8.88%。", evidence
    )
    assert bad == ["8.88%"]


def test_unit_conversion_is_supported():
    evidence = "营业收入 168,838,102,514.79 元；归母净利润 82,320,067,101.68 元。"
    answer = "营业收入约 1688.38 亿元，归母净利润约 823.20 亿元。"
    assert unsupported_numeric_claims(answer, evidence) == []


def test_thousands_and_small_units_supported():
    evidence = "营业收入 423,701,834 千元，同比 +17.04%。"
    assert unsupported_numeric_claims("营业收入 423,701,834 千元", evidence) == []
    assert unsupported_numeric_claims("营业收入约 4237.02 亿元", evidence) == []


def test_dates_years_small_integers_ignored():
    evidence = "2025年年度报告，第 6 页，共 143 页。"
    assert unsupported_numeric_claims("2025 年 12 月 31 日的报告（第 2 页）", evidence) == []


def test_fabricated_large_number_flagged():
    evidence = "营业收入 100 亿元。"
    assert unsupported_numeric_claims("营业收入 999 亿元。", evidence) == ["999亿元"]


def test_plain_decimal_number_checked():
    evidence = "毛利率 22.72%，净利率 15.72%。"
    assert unsupported_numeric_claims("毛利率 22.72%", evidence) == []
    assert unsupported_numeric_claims("毛利率 25.55%", evidence) == ["25.55%"]
