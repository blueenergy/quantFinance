"""Unit tests for implemented-dividend selection in valuation DDM."""
import pytest

from services.valuation import _aggregate_dividend_years, _implemented_dividends


def _row(**overrides):
    row = {
        "ts_code": "600519.SH",
        "end_date": "20251231",
        "ann_date": "20260417",
        "div_proc": "实施",
        "cash_div": 28.02423,
        "cash_div_tax": 28.02423,
        "base_share": 125008.1601,
        "record_date": "20260625",
        "ex_date": "20260626",
        "pay_date": "20260627",
    }
    row.update(overrides)
    return row


def test_implemented_dividends_excludes_non_implemented_and_dedupes_events():
    rows = [
        _row(ann_date="20260417"),
        _row(ann_date="20260612"),  # same implementation event, different ann_date
        _row(div_proc="停止实施", ann_date="20260101"),
        _row(div_proc="股东大会通过", ann_date="20260102"),
        _row(div_proc="预案", ann_date="20260103"),
        _row(
            div_proc="实施 ",
            end_date="20250930",
            ex_date="20251219",
            record_date="20251218",
        ),
        _row(
            div_proc="特别分红实施",
            end_date="20241231",
            ex_date="20241218",
            record_date="20241217",
            cash_div=10.0,
            cash_div_tax=10.0,
        ),
    ]

    implemented = _implemented_dividends(rows)

    assert [row["div_proc"].strip() for row in implemented] == [
        "实施",
        "实施",
        "特别分红实施",
    ]
    assert implemented[0]["total_cash_dividend_wan"] == pytest.approx(
        28.02423 * 125008.1601
    )


def test_aggregate_dividend_years_counts_each_implemented_event_once():
    rows = [
        _row(ann_date="20260417"),
        _row(ann_date="20260612"),
    ]

    annual = _aggregate_dividend_years(rows)

    assert len(annual) == 1
    assert annual[0]["year"] == "2025"
    assert annual[0]["events"] == 1
    assert annual[0]["total_cash_dividend_wan"] == pytest.approx(
        28.02423 * 125008.1601
    )
