"""Tests for the low-level WeKnora client (retry, fallback, guards)."""

import asyncio

import httpx
import pytest

from services.kb.config import KbSettings
from services.kb.errors import (
    WeKnoraCircuitOpen,
    WeKnoraError,
    WeKnoraHTTPError,
)
from services.kb.weknora_client import WeKnoraClient


def _settings(**overrides):
    kwargs = dict(
        weknora_base_url="http://weknora.test/api/v1",
        weknora_kb_id="kb-1",
        weknora_admin_email="admin@test",
        weknora_admin_password="secret",
        retry_attempts=1,
        retry_backoff=0.0,
        request_timeout=2.0,
    )
    kwargs.update(overrides)
    return KbSettings(**kwargs)


def _client(handler, **settings_overrides):
    settings = _settings(**settings_overrides)
    return WeKnoraClient(settings, transport=httpx.MockTransport(handler))


def _login_response(request: httpx.Request) -> httpx.Response:
    assert request.url.path.endswith("/auth/login")
    return httpx.Response(200, json={"token": "tok-1"})


def test_hybrid_search_uses_low_level_endpoint_and_sends_whitelist():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/auth/login"):
            return _login_response(request)
        seen["path"] = request.url.path
        import json

        seen["body"] = json.loads(request.read().decode())
        return httpx.Response(200, json={"data": [{"id": "c1", "content": "x"}]})

    async def run():
        async with _client(handler) as client:
            result = await client.hybrid_search(
                "营收", knowledge_ids=["k1", "k2"], match_count=8
            )
        return result

    result = asyncio.run(run())
    assert result.hits[0]["id"] == "c1"
    assert seen["path"].endswith("/knowledge-bases/kb-1/hybrid-search")
    assert seen["body"]["knowledge_ids"] == ["k1", "k2"]
    assert seen["body"]["match_count"] == 8


def test_forbidden_high_level_endpoints_are_rejected():
    def handler(request):  # pragma: no cover - should never be reached
        raise AssertionError("no request expected")

    async def run():
        client = _client(handler)
        try:
            with pytest.raises(WeKnoraError):
                client._guard_path("/knowledge-search")
            with pytest.raises(WeKnoraError):
                client._guard_path("/knowledge-chat/abc")
        finally:
            await client.aclose()

    asyncio.run(run())


def test_keyword_only_500_degrades_to_hybrid():
    calls = []

    def handler(request):
        if request.url.path.endswith("/auth/login"):
            return _login_response(request)
        import json

        body = json.loads(request.read().decode())
        calls.append(body)
        if body.get("disable_vector_match") is True:
            return httpx.Response(
                500, json={"error": "SQLSTATE XX000 unrecognized node type"}
            )
        return httpx.Response(200, json={"data": [{"id": "c1", "content": "hybrid"}]})

    async def run():
        async with _client(handler) as client:
            return await client.hybrid_search("q", knowledge_ids=["k1"], keyword_only=True)

    result = asyncio.run(run())
    assert result.keyword_fallback_used is True
    assert result.hits[0]["content"] == "hybrid"
    assert len(calls) == 2


def test_4xx_not_retried():
    calls = {"n": 0}

    def handler(request):
        if request.url.path.endswith("/auth/login"):
            return _login_response(request)
        calls["n"] += 1
        return httpx.Response(403, json={"error": "forbidden"})

    async def run():
        async with _client(handler) as client:
            with pytest.raises(WeKnoraHTTPError) as exc:
                await client.hybrid_search("q")
            return exc.value

    exc = asyncio.run(run())
    assert exc.status_code == 403
    assert calls["n"] == 1


def test_5xx_retried_then_raises():
    calls = {"n": 0}

    def handler(request):
        if request.url.path.endswith("/auth/login"):
            return _login_response(request)
        calls["n"] += 1
        return httpx.Response(500, json={"error": "boom"})

    async def run():
        async with _client(handler, retry_attempts=2) as client:
            with pytest.raises(WeKnoraHTTPError):
                await client.hybrid_search("q")

    asyncio.run(run())
    assert calls["n"] == 3


def test_circuit_breaker_opens_after_threshold():
    def handler(request):
        if request.url.path.endswith("/auth/login"):
            return _login_response(request)
        return httpx.Response(500, json={"error": "boom"})

    async def run():
        client = _client(
            handler,
            retry_attempts=0,
            circuit_fail_threshold=2,
            circuit_reset_seconds=60.0,
        )
        try:
            # first two failures are recorded; the third call fails fast
            for _ in range(2):
                with pytest.raises(WeKnoraError):
                    await client.hybrid_search("q")
            with pytest.raises(WeKnoraCircuitOpen):
                await client.hybrid_search("q")
        finally:
            await client.aclose()

    asyncio.run(run())


def test_login_retry_on_401():
    state = {"logins": 0, "searches": 0}

    def handler(request):
        if request.url.path.endswith("/auth/login"):
            state["logins"] += 1
            return httpx.Response(200, json={"token": f"tok-{state['logins']}"})
        state["searches"] += 1
        auth = request.headers.get("authorization")
        if auth == "Bearer tok-1":
            return httpx.Response(401, json={"error": "expired"})
        return httpx.Response(200, json={"data": []})

    async def run():
        async with _client(handler) as client:
            return await client.hybrid_search("q")

    result = asyncio.run(run())
    assert result.hits == []
    assert state["logins"] == 2
    assert state["searches"] == 2
