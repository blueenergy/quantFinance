"""KB adapter configuration (env-driven, read per call so tests can patch)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_optional_float(name: str) -> Optional[float]:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


@dataclass(frozen=True)
class KbSettings:
    # WeKnora (internal only; never exposed to the browser)
    weknora_base_url: str = "http://127.0.0.1:18081/api/v1"
    weknora_kb_id: str = ""
    weknora_admin_email: str = ""
    weknora_admin_password: str = ""

    # HTTP / retry / circuit breaker
    request_timeout: float = 10.0
    search_timeout: float = 8.0
    retry_attempts: int = 2
    retry_backoff: float = 0.5
    circuit_fail_threshold: int = 5
    circuit_reset_seconds: float = 15.0

    # Retrieval
    default_match_count: int = 20
    max_match_count: int = 30
    knowledge_ids_max: int = 20
    max_search_batches: int = 20
    keyword_scope_max_docs: int = 3
    keyword_scope_max_ids: int = 20
    rerank_enabled: bool = False
    rerank_top_k: int = 20
    rerank_threshold: Optional[float] = None
    refusal_min_score: Optional[float] = None

    # LLM (OpenAI-compatible; MiniMax validated in P0, provider-agnostic)
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = "MiniMax-M3.1-Flash"
    llm_fallback_model: str = ""
    llm_timeout: float = 12.0
    llm_max_tokens: int = 4096
    llm_temperature: float = 0.1
    llm_reasoning_effort: str = "low"

    # Ingest hand-off (P1-B worker consumes the queue)
    upload_dir: str = "/app/kb_uploads"

    @classmethod
    def from_env(cls) -> "KbSettings":
        return cls(
            weknora_base_url=_env("WEKNORA_BASE_URL", cls.weknora_base_url),
            weknora_kb_id=_env("WEKNORA_KB_ID_PUBLIC"),
            weknora_admin_email=_env("WEKNORA_ADMIN_EMAIL"),
            weknora_admin_password=_env("WEKNORA_ADMIN_PASSWORD"),
            request_timeout=_env_float("KB_REQUEST_TIMEOUT_SECONDS", cls.request_timeout),
            search_timeout=_env_float("KB_SEARCH_TIMEOUT_SECONDS", cls.search_timeout),
            retry_attempts=_env_int("KB_RETRY_ATTEMPTS", cls.retry_attempts),
            retry_backoff=_env_float("KB_RETRY_BACKOFF_SECONDS", cls.retry_backoff),
            circuit_fail_threshold=_env_int(
                "KB_CIRCUIT_FAIL_THRESHOLD", cls.circuit_fail_threshold
            ),
            circuit_reset_seconds=_env_float(
                "KB_CIRCUIT_RESET_SECONDS", cls.circuit_reset_seconds
            ),
            default_match_count=_env_int(
                "KB_DEFAULT_MATCH_COUNT", cls.default_match_count
            ),
            max_match_count=_env_int("KB_MAX_MATCH_COUNT", cls.max_match_count),
            knowledge_ids_max=_env_int(
                "KB_KNOWLEDGE_IDS_MAX", cls.knowledge_ids_max
            ),
            max_search_batches=_env_int("KB_MAX_SEARCH_BATCHES", cls.max_search_batches),
            keyword_scope_max_docs=_env_int(
                "KB_KEYWORD_SCOPE_MAX_DOCS", cls.keyword_scope_max_docs
            ),
            keyword_scope_max_ids=_env_int(
                "KB_KEYWORD_SCOPE_MAX_IDS", cls.keyword_scope_max_ids
            ),
            rerank_enabled=_env_bool("KB_RERANK_ENABLED", cls.rerank_enabled),
            rerank_top_k=_env_int("KB_RERANK_TOP_K", cls.rerank_top_k),
            rerank_threshold=_env_optional_float("KB_RERANK_THRESHOLD"),
            refusal_min_score=_env_optional_float("KB_REFUSAL_MIN_SCORE"),
            llm_base_url=_env("KB_LLM_BASE_URL"),
            llm_api_key=_env("KB_LLM_API_KEY"),
            llm_model=_env("KB_LLM_MODEL", cls.llm_model),
            llm_fallback_model=_env("KB_LLM_FALLBACK_MODEL"),
            llm_timeout=_env_float("KB_LLM_TIMEOUT_SECONDS", cls.llm_timeout),
            llm_max_tokens=_env_int("KB_LLM_MAX_TOKENS", cls.llm_max_tokens),
            llm_temperature=_env_float("KB_LLM_TEMPERATURE", cls.llm_temperature),
            llm_reasoning_effort=_env("KB_LLM_REASONING_EFFORT", cls.llm_reasoning_effort),
            upload_dir=_env("KB_UPLOAD_DIR", cls.upload_dir),
        )


def get_settings() -> KbSettings:
    return KbSettings.from_env()
