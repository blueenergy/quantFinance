"""Unit tests for the data catalog MCP payload helpers."""

from routers.hermes_quant_tools import (
    _data_catalog_entry_payload,
    _data_catalog_search_payload,
)


def test_search_finds_volume_price():
    payload = _data_catalog_search_payload(q="volume_price", database="quant_data")
    assert payload["success"] is True
    assert payload["total"] >= 1
    keys = {item["key"] for item in payload["items"]}
    assert "quant_data.volume_price" in keys


def test_search_hides_admin_only_by_default():
    hidden = _data_catalog_search_payload(q="bridge_heartbeat_alerts")
    assert hidden["total"] == 0

    visible = _data_catalog_search_payload(
        q="bridge_heartbeat_alerts", include_admin_only=True
    )
    assert visible["total"] == 1
    assert visible["items"][0]["key"] == "quant_realtime.bridge_heartbeat_alerts"


def test_entry_returns_pipeline_and_fields_without_runtime():
    payload = _data_catalog_entry_payload(
        "quant_data.volume_price", include_runtime=False
    )
    assert payload["success"] is True
    assert payload["entry"]["primary_key"] == ["symbol", "trade_date"]
    assert any(row["id"] == "stock_daily" for row in payload["pipelines"])
    assert any(field["name"] == "symbol" for field in payload["entry"]["fields"])
    assert payload["runtime"] is None


def test_entry_rejects_admin_only_unless_asked():
    denied = _data_catalog_entry_payload(
        "quant_realtime.bigqmt_shadow_snapshots", include_runtime=False
    )
    assert denied["success"] is False
    assert "admin_only" in denied["error"]

    allowed = _data_catalog_entry_payload(
        "quant_realtime.bigqmt_shadow_snapshots",
        include_admin_only=True,
        include_runtime=False,
    )
    assert allowed["success"] is True
    assert allowed["entry"]["sensitivity"] == "admin_only"


def test_entry_unknown_returns_error():
    payload = _data_catalog_entry_payload("quant_data.not_a_collection", include_runtime=False)
    assert payload["success"] is False
    assert "unknown collection" in payload["error"]
