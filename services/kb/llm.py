"""OpenAI-compatible LLM client with hard timeout + model fallback."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import httpx

from .config import KbSettings, get_settings
from .errors import LlmError, LlmNotConfigured

_log = logging.getLogger(__name__)


@dataclass
class LlmResult:
    text: str
    model: str
    fallback_used: bool = False
    latency_ms: int = 0
    usage: Dict[str, Any] = field(default_factory=dict)


def _endpoint(base_url: str) -> str:
    base = (base_url or "").rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return f"{base}/chat/completions"


async def chat(
    messages: List[Dict[str, str]],
    *,
    settings: Optional[KbSettings] = None,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    timeout: Optional[float] = None,
) -> LlmResult:
    settings = settings or get_settings()
    if not settings.llm_base_url:
        raise LlmNotConfigured("KB_LLM_BASE_URL is not configured")

    models = [settings.llm_model]
    if settings.llm_fallback_model and settings.llm_fallback_model != settings.llm_model:
        models.append(settings.llm_fallback_model)

    started = time.monotonic()
    last_error: Optional[Exception] = None
    budget = max(1.0, timeout if timeout is not None else settings.llm_timeout)
    deadline = started + budget

    for model_idx, model in enumerate(models):
        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": settings.llm_temperature if temperature is None else temperature,
            "max_tokens": max_tokens or settings.llm_max_tokens,
        }
        if settings.llm_reasoning_effort:
            payload["reasoning_effort"] = settings.llm_reasoning_effort
        headers = {"Content-Type": "application/json"}
        if settings.llm_api_key:
            headers["Authorization"] = f"Bearer {settings.llm_api_key}"

        attempts = 2 if model_idx == 0 else 1
        for attempt in range(attempts):
            remaining = deadline - time.monotonic()
            if remaining <= 0.5:
                last_error = LlmError("LLM deadline exceeded")
                break
            try:
                async with httpx.AsyncClient(
                    transport=transport,
                    timeout=httpx.Timeout(min(remaining, budget)),
                ) as client:
                    resp = await client.post(
                        _endpoint(settings.llm_base_url), headers=headers, json=payload
                    )
                if resp.status_code in (429, 500, 502, 503, 504):
                    last_error = LlmError(f"LLM HTTP {resp.status_code}")
                    if attempt + 1 < attempts:
                        continue
                    break
                if resp.status_code >= 400:
                    last_error = LlmError(
                        f"LLM HTTP {resp.status_code}: {resp.text[:300]}"
                    )
                    break
                data = resp.json()
                text = _extract_text(data)
                if not text:
                    last_error = LlmError("LLM returned empty content")
                    break
                return LlmResult(
                    text=text,
                    model=model,
                    fallback_used=model_idx > 0,
                    latency_ms=int((time.monotonic() - started) * 1000),
                    usage=data.get("usage") or {},
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = LlmError(f"LLM request failed: {exc!r}")
                _log.warning("LLM %s attempt %s failed: %r", model, attempt + 1, exc)

    raise LlmError(f"LLM call failed: {last_error}")


def _extract_text(data: Dict[str, Any]) -> str:
    choices = data.get("choices") or []
    if not choices:
        return ""
    message = choices[0].get("message") or {}
    content = message.get("content") or ""
    if not content and message.get("reasoning_content"):
        content = message["reasoning_content"]
    return str(content).strip()
