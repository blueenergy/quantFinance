"""Tests for the data_pulse_news MCP read tool payload."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from routers.hermes_quant_tools import _data_pulse_news_payload


def _news_doc():
    fetched_at = (datetime.now(timezone.utc) - timedelta(minutes=30)).replace(
        tzinfo=None
    )
    return {
        "_id": "latest",
        "fetched_at": fetched_at,
        "total": 3,
        "categories": {
            "地缘政治": [
                {
                    "title": "Older Iran headline",
                    "title_zh": "较早的伊朗消息",
                    "source": "BBC World",
                    "published": "2026-12-21 16:02",
                    "published_at": datetime(2026, 12, 21, 16, 2),
                    "url": "https://example.com/older",
                },
                {
                    "title": "Newer Hormuz headline",
                    "title_zh": "较新的霍尔木兹消息",
                    "source": "CNBC",
                    "published": "2026-12-22 15:00",
                    "published_at": datetime(2026, 12, 22, 15, 0),
                    "url": "https://example.com/newer",
                },
            ],
            "科技/AI": [
                {
                    "title": "Chip stocks fall after AI export bill",
                    "source": "CNBC",
                    "published": "2026-12-22 15:58",
                    "published_at": datetime(2026, 12, 22, 15, 58),
                    "url": "https://example.com/chip",
                }
            ],
        },
    }


def test_payload_prefers_zh_title_sorts_newest_first_and_hides_url_by_default():
    payload = _data_pulse_news_payload(_news_doc())

    assert payload["success"] is True
    assert payload["is_fresh"] is True
    assert payload["total"] == 3
    assert payload["returned"] == 3
    geo = payload["categories"]["地缘政治"]
    assert [item["title"] for item in geo] == ["较新的霍尔木兹消息", "较早的伊朗消息"]
    assert geo[0]["source"] == "CNBC"
    assert "url" not in geo[0]
    # English title is used when no Chinese translation exists.
    tech = payload["categories"]["科技/AI"][0]
    assert tech["title"] == "Chip stocks fall after AI export bill"


def test_payload_filters_by_category_since_and_limit():
    payload = _data_pulse_news_payload(
        _news_doc(),
        category="地缘政治",
        since="20261222",
        limit=1,
    )
    assert list(payload["categories"].keys()) == ["地缘政治"]
    assert payload["returned"] == 1
    assert payload["categories"]["地缘政治"][0]["title"] == "较新的霍尔木兹消息"
    assert "note" not in payload

    limited = _data_pulse_news_payload(_news_doc(), category="地缘政治", limit=1)
    assert limited["returned"] == 1
    assert "limit=1" in limited["note"]

    full = _data_pulse_news_payload(_news_doc(), since="2026-12-22")
    assert full["returned"] == 2
    assert "地缘政治" in full["categories"]
    assert "科技/AI" in full["categories"]


def test_payload_include_url_and_unknown_category():
    payload = _data_pulse_news_payload(
        _news_doc(), category="科技/AI", include_url=True
    )
    assert payload["categories"]["科技/AI"][0]["url"] == "https://example.com/chip"

    unknown = _data_pulse_news_payload(_news_doc(), category="不存在")
    assert unknown["success"] is False
    assert "地缘政治" in unknown["available_categories"]

    with pytest.raises(ValueError):
        _data_pulse_news_payload(_news_doc(), since="not-a-date")


def test_payload_handles_missing_cache():
    payload = _data_pulse_news_payload(None)
    assert payload["success"] is False
    assert "暂无新闻数据" in payload["error"]
