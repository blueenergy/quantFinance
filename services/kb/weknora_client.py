"""Minimal async client for WeKnora's *low-level* document-engine APIs.

Hard rule (P0 result): the adapter must only use
``POST /knowledge-bases/{id}/hybrid-search`` plus knowledge management
endpoints.  The high-level ``/knowledge-search`` and ``/knowledge-chat``
endpoints ignore ``knowledge_ids`` and must never be called from here.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import httpx

from .config import KbSettings, get_settings
from .errors import (
    WeKnoraAuthError,
    WeKnoraCircuitOpen,
    WeKnoraError,
    WeKnoraHTTPError,
)

_log = logging.getLogger(__name__)

# Guard: paths this client is allowed to talk to. Anything else is a bug.
_ALLOWED_PATH_PREFIXES = (
    "/auth/login",
    "/knowledge-bases",
    "/knowledge/",
    "/models",
)
_FORBIDDEN_PATHS = ("/knowledge-search", "/knowledge-chat")


@dataclass
class SearchResponse:
    hits: List[Dict[str, Any]] = field(default_factory=list)
    keyword_fallback_used: bool = False
    latency_ms: int = 0


@dataclass
class _CircuitState:
    failures: List[float] = field(default_factory=list)
    opened_at: Optional[float] = None


class WeKnoraClient:
    def __init__(
        self,
        settings: Optional[KbSettings] = None,
        *,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        self.settings = settings or get_settings()
        self._transport = transport
        self._client = httpx.AsyncClient(
            base_url=self.settings.weknora_base_url.rstrip("/"),
            transport=transport,
            timeout=httpx.Timeout(self.settings.request_timeout),
        )
        self._token: Optional[str] = None
        self._circuit = _CircuitState()

    # ── lifecycle ────────────────────────────────────────────────────────

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "WeKnoraClient":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.aclose()

    # ── circuit breaker ──────────────────────────────────────────────────

    def _check_circuit(self) -> None:
        now = time.monotonic()
        state = self._circuit
        if state.opened_at is not None:
            if now - state.opened_at < self.settings.circuit_reset_seconds:
                raise WeKnoraCircuitOpen("WeKnora circuit breaker is open")
            state.opened_at = None
            state.failures.clear()

    def _record_failure(self) -> None:
        state = self._circuit
        now = time.monotonic()
        state.failures.append(now)
        window = self.settings.circuit_reset_seconds
        state.failures = [t for t in state.failures if now - t <= window]
        if len(state.failures) >= self.settings.circuit_fail_threshold:
            state.opened_at = now
            _log.error("WeKnora circuit opened after %s failures", len(state.failures))

    def _record_success(self) -> None:
        self._circuit.failures.clear()
        self._circuit.opened_at = None

    # ── auth ─────────────────────────────────────────────────────────────

    async def _login(self) -> str:
        if not self.settings.weknora_admin_email or not self.settings.weknora_admin_password:
            raise WeKnoraAuthError("WEKNORA_ADMIN_EMAIL / WEKNORA_ADMIN_PASSWORD not configured")
        resp = await self._client.post(
            "/auth/login",
            json={
                "email": self.settings.weknora_admin_email,
                "password": self.settings.weknora_admin_password,
            },
            timeout=self.settings.request_timeout,
        )
        if resp.status_code != 200:
            raise WeKnoraAuthError(
                f"WeKnora login failed: HTTP {resp.status_code}",
                status_code=resp.status_code,
            )
        data = _json_body(resp)
        token = data.get("token") or (data.get("data") or {}).get("token")
        if not token:
            raise WeKnoraAuthError("WeKnora login response missing token")
        self._token = token
        return token

    async def _headers(self, auth: bool) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if auth:
            if not self._token:
                await self._login()
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    # ── request plumbing ─────────────────────────────────────────────────

    @staticmethod
    def _guard_path(path: str) -> None:
        for forbidden in _FORBIDDEN_PATHS:
            if forbidden in path:
                raise WeKnoraError(f"forbidden WeKnora endpoint: {path}")
        if not any(path.startswith(prefix) for prefix in _ALLOWED_PATH_PREFIXES):
            raise WeKnoraError(f"unexpected WeKnora endpoint: {path}")

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        data: Optional[Dict[str, Any]] = None,
        files: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        auth: bool = True,
        retry: bool = True,
    ) -> httpx.Response:
        self._guard_path(path)
        self._check_circuit()
        attempts = (max(0, self.settings.retry_attempts) + 1) if retry else 1
        last_error: Optional[Exception] = None
        refreshed = False

        for attempt in range(attempts):
            try:
                headers = await self._headers(auth)
                if files is not None:
                    headers.pop("Content-Type", None)
                resp = await self._client.request(
                    method,
                    path,
                    json=json_body,
                    params=params,
                    data=data,
                    files=files,
                    headers=headers,
                    timeout=timeout or self.settings.request_timeout,
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
                self._record_failure()
                if attempt + 1 < attempts:
                    await asyncio.sleep(self.settings.retry_backoff * (2**attempt))
                    continue
                raise WeKnoraError(f"WeKnora request failed: {exc!r}") from exc

            if resp.status_code == 401 and auth and not refreshed:
                refreshed = True
                self._token = None
                continue

            if resp.status_code >= 500:
                body = resp.text[:1000]
                self._record_failure()
                last_error = WeKnoraHTTPError(
                    f"WeKnora HTTP {resp.status_code}", status_code=resp.status_code, body=body
                )
                if attempt + 1 < attempts:
                    await asyncio.sleep(self.settings.retry_backoff * (2**attempt))
                    continue
                raise last_error

            if resp.status_code >= 400:
                raise WeKnoraHTTPError(
                    f"WeKnora HTTP {resp.status_code}",
                    status_code=resp.status_code,
                    body=resp.text[:1000],
                )

            self._record_success()
            return resp

        raise WeKnoraError(f"WeKnora request failed: {last_error!r}")

    # ── search ───────────────────────────────────────────────────────────

    async def hybrid_search(
        self,
        query_text: str,
        *,
        kb_id: Optional[str] = None,
        knowledge_ids: Optional[List[str]] = None,
        match_count: Optional[int] = None,
        keyword_only: bool = False,
        rerank: bool = False,
        timeout: Optional[float] = None,
        skip_context_enrichment: bool = True,
    ) -> SearchResponse:
        kb = (kb_id or self.settings.weknora_kb_id or "").strip()
        if not kb:
            raise WeKnoraError("WEKNORA_KB_ID_PUBLIC is not configured")

        count = min(
            max(1, int(match_count or self.settings.default_match_count)),
            self.settings.max_match_count,
        )
        body: Dict[str, Any] = {
            "query_text": query_text,
            "knowledge_base_ids": [kb],
            "match_count": count,
            "disable_keywords_match": False,
            "disable_vector_match": bool(keyword_only),
            "skip_context_enrichment": skip_context_enrichment,
        }
        if knowledge_ids is not None:
            body["knowledge_ids"] = list(knowledge_ids)
        if rerank:
            options: Dict[str, Any] = {
                "enabled": True,
                "top_k": self.settings.rerank_top_k,
            }
            if self.settings.rerank_threshold is not None:
                options["threshold"] = self.settings.rerank_threshold
            body["rerank"] = options

        started = time.monotonic()
        fallback_used = False
        try:
            resp = await self._request(
                "POST",
                f"/knowledge-bases/{kb}/hybrid-search",
                json_body=body,
                timeout=timeout or self.settings.search_timeout,
                retry=not keyword_only,
            )
        except WeKnoraHTTPError as exc:
            # P0 observed ParadeDB `SQLSTATE XX000` on keyword-only search.
            # Degrade to hybrid instead of failing the request.
            if keyword_only and (exc.status_code or 0) >= 500:
                _log.warning(
                    "keyword-only search failed (%s), falling back to hybrid", exc
                )
                body["disable_keywords_match"] = False
                body["disable_vector_match"] = False
                resp = await self._request(
                    "POST",
                    f"/knowledge-bases/{kb}/hybrid-search",
                    json_body=body,
                    timeout=timeout or self.settings.search_timeout,
                )
                fallback_used = True
            else:
                raise

        payload = _json_body(resp)
        hits = payload.get("data") or []
        if not isinstance(hits, list):
            hits = []
        return SearchResponse(
            hits=hits,
            keyword_fallback_used=fallback_used,
            latency_ms=int((time.monotonic() - started) * 1000),
        )

    # ── knowledge management ─────────────────────────────────────────────

    async def list_knowledge(self, kb_id: Optional[str] = None, **params: Any) -> List[Dict[str, Any]]:
        kb = kb_id or self.settings.weknora_kb_id
        resp = await self._request(
            "GET", f"/knowledge-bases/{kb}/knowledge", params=params or None
        )
        payload = _json_body(resp)
        data = payload.get("data")
        if isinstance(data, dict):
            return data.get("list") or data.get("items") or []
        return data or []

    async def get_knowledge(self, knowledge_id: str) -> Dict[str, Any]:
        resp = await self._request("GET", f"/knowledge/{knowledge_id}")
        payload = _json_body(resp)
        return payload.get("data") or payload

    async def upload_file(
        self,
        file_bytes: bytes,
        filename: str,
        metadata: Dict[str, Any],
        *,
        kb_id: Optional[str] = None,
        content_type: str = "application/pdf",
        enable_multimodel: bool = False,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        kb = kb_id or self.settings.weknora_kb_id
        resp = await self._request(
            "POST",
            f"/knowledge-bases/{kb}/knowledge/file",
            data={
                "metadata": json.dumps(metadata, ensure_ascii=False),
                "enable_multimodel": "false" if not enable_multimodel else "true",
            },
            files={"file": (filename, file_bytes, content_type)},
            timeout=timeout or max(self.settings.request_timeout, 60.0),
        )
        payload = _json_body(resp)
        return payload.get("data") or payload


def _json_body(resp: httpx.Response) -> Dict[str, Any]:
    try:
        data = resp.json()
    except Exception as exc:  # pragma: no cover - defensive
        raise WeKnoraError(f"WeKnora returned non-JSON: {resp.text[:300]!r}") from exc
    if not isinstance(data, dict):
        return {"data": data}
    return data
