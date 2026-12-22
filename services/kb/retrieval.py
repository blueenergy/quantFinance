"""Retrieval orchestration on top of WeKnora ``hybrid-search``."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

from stock_data_access.kb import knowledge_id_batches

from .config import KbSettings, get_settings
from .errors import WeKnoraCircuitOpen, WeKnoraError
from .metadata import Whitelist, resolve_whitelist
from .weknora_client import WeKnoraClient

_log = logging.getLogger(__name__)

_BATCH_CONCURRENCY = 4


@dataclass
class RetrievalResult:
    hits: List[Dict[str, Any]] = field(default_factory=list)
    whitelist: Optional[Whitelist] = None
    dropped_hits: int = 0
    degraded: bool = False
    keyword_fallback_used: bool = False
    filter_mode: str = "none"
    batches: int = 0
    latency_ms: int = 0
    warnings: List[str] = field(default_factory=list)


def _parse_pages(value: Any) -> List[int]:
    if value is None:
        return []
    if isinstance(value, int):
        return [value]
    if isinstance(value, (list, tuple, set)):
        out = []
        for item in value:
            out.extend(_parse_pages(item))
        return sorted(set(out))
    text = str(value).strip()
    if not text:
        return []
    parts = text.replace("，", ",").replace(";", ",").replace(" ", ",").split(",")
    pages = []
    for part in parts:
        part = part.strip()
        if part.isdigit():
            pages.append(int(part))
    return sorted(set(pages))


def extract_pages(hit: Mapping[str, Any]) -> Tuple[List[int], Optional[str], bool]:
    """Return (pages, page_source, citable_page)."""
    locators = hit.get("source_locators") or []
    pages = set()
    for locator in locators:
        if isinstance(locator, Mapping):
            page = locator.get("page")
            if isinstance(page, int):
                pages.add(page)
            elif isinstance(page, str) and page.isdigit():
                pages.add(int(page))
    if pages:
        return sorted(pages), "locator", True

    metadata = hit.get("metadata") or {}
    for key in ("pages", "page"):
        parsed = _parse_pages(metadata.get(key))
        if parsed:
            return parsed, "metadata", True
    return [], None, False


def normalize_hit(hit: Mapping[str, Any], doc: Mapping[str, Any]) -> Dict[str, Any]:
    metadata = hit.get("metadata") or {}
    pages, page_source, citable = extract_pages(hit)
    title = (
        metadata.get("title")
        or doc.get("title")
        or hit.get("knowledge_title")
        or ""
    )
    return {
        "chunk_id": hit.get("id"),
        "knowledge_id": hit.get("knowledge_id"),
        "doc_id": str(metadata.get("doc_id") or doc.get("doc_id") or ""),
        "title": title,
        "chunk_index": hit.get("chunk_index"),
        "chunk_type": hit.get("chunk_type") or metadata.get("chunk_kind"),
        "score": hit.get("score"),
        "match_type": hit.get("match_type"),
        "pages": pages,
        "page_source": page_source,
        "citable_page": citable,
        "content": hit.get("content") or "",
        "metadata": metadata,
    }


def _dedupe_merge(raw_hits: List[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    by_chunk: Dict[str, Mapping[str, Any]] = {}
    for hit in raw_hits:
        chunk_id = str(hit.get("id") or "")
        if not chunk_id:
            continue
        existing = by_chunk.get(chunk_id)
        if existing is None:
            by_chunk[chunk_id] = hit
            continue
        try:
            if (hit.get("score") or 0) > (existing.get("score") or 0):
                by_chunk[chunk_id] = hit
        except TypeError:
            by_chunk[chunk_id] = hit
    return list(by_chunk.values())


def _sort_hits(hits: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(
        hits,
        key=lambda h: (-float(h.get("score") or 0.0), str(h.get("doc_id") or ""), str(h.get("chunk_id") or "")),
    )


async def search(
    query: str,
    filters: Optional[Mapping[str, Any]] = None,
    *,
    client: WeKnoraClient,
    settings: Optional[KbSettings] = None,
    collection=None,
    top_k: Optional[int] = None,
    rerank: Optional[bool] = None,
    keyword_fallback: Optional[bool] = None,
) -> RetrievalResult:
    settings = settings or get_settings()
    started = time.monotonic()
    whitelist = resolve_whitelist(
        filters, collection=collection, kb_id=settings.weknora_kb_id or None
    )
    result = RetrievalResult(whitelist=whitelist)
    if whitelist.restricted and whitelist.is_empty():
        result.warnings.append("no_documents_match_filters")
        result.latency_ms = int((time.monotonic() - started) * 1000)
        return result

    use_rerank = settings.rerank_enabled if rerank is None else bool(rerank)
    if keyword_fallback is None:
        keyword_fallback = (
            whitelist.restricted
            and len(whitelist.doc_ids) <= settings.keyword_scope_max_docs
            and len(whitelist.knowledge_ids) <= settings.keyword_scope_max_ids
        )
    match_count = top_k or settings.default_match_count

    knowledge_ids = sorted(whitelist.knowledge_ids) if whitelist.restricted else []
    batches = knowledge_id_batches(knowledge_ids, settings.knowledge_ids_max) if knowledge_ids else []
    queries: List[Optional[List[str]]] = []
    if not whitelist.restricted:
        result.filter_mode = "all_public"
        queries = [None]
    elif len(batches) <= settings.max_search_batches:
        result.filter_mode = "knowledge_ids"
        queries = batches
    else:
        # Too many documents to whitelist in a single query. Search the whole
        # KB and rely on the strict post-filter (deeper candidate count).
        _log.warning(
            "whitelist too large (%s docs / %s batches); falling back to post-filter only",
            len(whitelist.doc_ids),
            len(batches),
        )
        result.filter_mode = "post_filter_only"
        result.warnings.append("whitelist_too_large_post_filter_only")
        queries = [None]
    result.batches = len(queries)

    semaphore = asyncio.Semaphore(_BATCH_CONCURRENCY)

    async def _one(
        ids: Optional[List[str]],
        *,
        keyword: bool = False,
        rerank_flag: Optional[bool] = None,
    ):
        apply_rerank = use_rerank if rerank_flag is None else rerank_flag
        async with semaphore:
            response = await client.hybrid_search(
                query,
                knowledge_ids=ids,
                match_count=settings.max_match_count if keyword else match_count,
                keyword_only=keyword,
                rerank=apply_rerank and not keyword,
            )
            return response

    tasks = [_one(ids) for ids in queries]
    if keyword_fallback:
        keyword_ids = sorted(whitelist.knowledge_ids)[: settings.keyword_scope_max_ids]
        if keyword_ids:
            tasks.append(_one(keyword_ids, keyword=True))

    responses = await asyncio.gather(*tasks, return_exceptions=True)
    raw_hits: List[Mapping[str, Any]] = []
    errors: List[BaseException] = []
    for idx, response in enumerate(responses):
        if isinstance(response, BaseException):
            # Degrade gracefully when rerank fails: retry that batch without rerank.
            is_keyword = keyword_fallback and idx == len(responses) - 1
            if use_rerank and not is_keyword and isinstance(response, WeKnoraError):
                try:
                    retry = await _one(queries[idx], keyword=False, rerank_flag=False)
                    raw_hits.extend(retry.hits)
                    result.degraded = True
                    result.warnings.append("rerank_failed_retried_without_rerank")
                    continue
                except Exception as retry_exc:  # noqa: BLE001
                    errors.append(retry_exc)
                    continue
            if is_keyword:
                result.degraded = True
                result.warnings.append("keyword_fallback_failed")
                continue
            errors.append(response)
            continue
        raw_hits.extend(response.hits)
        if response.keyword_fallback_used:
            result.degraded = True
            result.warnings.append("keyword_search_degraded_to_hybrid")

    if errors and not raw_hits:
        raise errors[0]

    raw_hits = _dedupe_merge(raw_hits)
    normalized: List[Dict[str, Any]] = []
    dropped = 0
    for hit in raw_hits:
        doc = whitelist.match_hit(hit)
        if doc is None:
            dropped += 1
            continue
        normalized.append(normalize_hit(hit, doc))

    result.hits = _sort_hits(normalized)[: max(1, match_count)]
    result.dropped_hits = dropped
    result.degraded = result.degraded or bool(errors)
    result.latency_ms = int((time.monotonic() - started) * 1000)
    return result
