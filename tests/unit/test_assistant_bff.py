"""Unit tests for Hermes BFF stream parsing (MVP)."""

import asyncio

from routers import assistant_bff
from routers.assistant_bff import (
    ChatContextInput,
    _context_from_request,
    _parse_openai_sse_line,
    _should_inject_analysis_history_context,
    _should_inject_ladder_context,
)


def test_parse_openai_delta_content():
    line = 'data: {"choices":[{"index":0,"delta":{"content":"Hi"},"finish_reason":null}]}'
    assert _parse_openai_sse_line(line) == "Hi"


def test_parse_openai_done():
    assert _parse_openai_sse_line("data: [DONE]") == "__DONE__"


def test_parse_ignores_non_data():
    assert _parse_openai_sse_line(": keepalive") is None


def test_ladder_tab_injects_without_keyword(monkeypatch):
    monkeypatch.setattr(assistant_bff, "_LADDER_INJECT_ENABLED", True)
    assert _should_inject_ladder_context(
        "分析最高标和龙头的晋级逻辑", "limit-up-ladder"
    )


def test_ladder_keyword_injects_off_ladder_page(monkeypatch):
    monkeypatch.setattr(assistant_bff, "_LADDER_INJECT_ENABLED", True)
    assert _should_inject_ladder_context("总结今天连板天梯的高度", "home")


def test_unrelated_page_does_not_inject(monkeypatch):
    monkeypatch.setattr(assistant_bff, "_LADDER_INJECT_ENABLED", True)
    assert not _should_inject_ladder_context("总结我最近的深度分析结论", "history")


def test_ladder_injection_respects_disable_flag(monkeypatch):
    monkeypatch.setattr(assistant_bff, "_LADDER_INJECT_ENABLED", False)
    assert not _should_inject_ladder_context("连板天梯", "limit-up-ladder")


def test_history_tab_injects_history_without_keyword(monkeypatch):
    monkeypatch.setattr(assistant_bff, "_ANALYSIS_HISTORY_INJECT_ENABLED", True)
    assert _should_inject_analysis_history_context(
        "对比最近几份深度分析", "history"
    )
    assert not _should_inject_analysis_history_context(
        "今天大盘怎么样", "market-analysis"
    )


def test_context_from_request_sanitizes_details():
    ctx = _context_from_request(
        ChatContextInput(
            tab="portfolio-research",
            symbol="",
            name="",
            details={"job_id": "job-1", "unknown": "drop"},
        )
    )
    assert ctx["tab"] == "portfolio-research"
    assert ctx["details"] == {"job_id": "job-1"}


def test_build_dsh_user_message_injects_page_summary(monkeypatch):
    captured = {}

    async def fake_summary(context, current_user):
        captured["context"] = context
        captured["user"] = current_user
        return "【当前页面实时摘要】\nMARKER-SUMMARY"

    monkeypatch.setattr(
        assistant_bff.assistant_page_summaries,
        "build_page_summary_fragment",
        fake_summary,
    )
    message = asyncio.run(
        assistant_bff._build_dsh_user_message(
            "总结这个任务",
            {"tab": "portfolio-research", "details": {"job_id": "job-1"}},
            "user-1",
            [],
            current_user={"id": "user-1", "username": "alice"},
        )
    )
    assert captured["context"]["tab"] == "portfolio-research"
    assert captured["user"]["id"] == "user-1"
    assert "【当前页面上下文】" in message
    assert "MARKER-SUMMARY" in message
    assert message.index("【当前页面上下文】") < message.index("MARKER-SUMMARY")
    assert message.index("MARKER-SUMMARY") < message.index("【用户问题】")

