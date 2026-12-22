"""Context assembly + citation parsing/validation.

Citations are deterministic: the LLM may only reference the numbered context
blocks it was given (``[S1]`` …), and every citation is validated against the
allow-listed document and the hit's page metadata before it reaches the user.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

_MARKER_RE = re.compile(r"\[\[?((?:S\d+)(?:\s*[,，、]\s*S\d+)*)\]\]?")


@dataclass
class Citation:
    ref: str
    doc_id: str
    title: str
    pages: List[int]
    page_source: Optional[str]
    citable_page: bool
    chunk_id: Optional[str]
    quote: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ref": self.ref,
            "doc_id": self.doc_id,
            "title": self.title,
            "pages": self.pages,
            "page_source": self.page_source,
            "citable_page": self.citable_page,
            "chunk_id": self.chunk_id,
            "quote": self.quote,
        }


@dataclass
class CitationResult:
    citations: List[Citation] = field(default_factory=list)
    invalid_refs: List[str] = field(default_factory=list)
    cleaned_answer: str = ""
    cited_ref_count: int = 0


def build_context(
    hits: List[Mapping[str, Any]],
    *,
    max_chars_per_chunk: int = 1200,
) -> Tuple[str, List[Dict[str, Any]]]:
    lines: List[str] = []
    refs: List[Dict[str, Any]] = []
    for idx, hit in enumerate(hits, start=1):
        ref = f"S{idx}"
        pages = ",".join(str(p) for p in (hit.get("pages") or [])) or "无页码"
        content = str(hit.get("content") or "")[:max_chars_per_chunk]
        lines.append(
            f"[{ref}] doc_id={hit.get('doc_id')} title={hit.get('title')} "
            f"pages={pages} chunk_id={hit.get('chunk_id')} "
            f"citable_page={hit.get('citable_page')}\n{content}"
        )
        refs.append(
            {
                "ref": ref,
                "doc_id": str(hit.get("doc_id") or ""),
                "title": str(hit.get("title") or ""),
                "pages": list(hit.get("pages") or []),
                "page_source": hit.get("page_source"),
                "citable_page": bool(hit.get("citable_page")),
                "chunk_id": hit.get("chunk_id"),
                "quote": str(hit.get("content") or "")[:300],
            }
        )
    return "\n\n".join(lines), refs


def _find_marker_refs(answer: str) -> List[str]:
    refs: List[str] = []
    for group in _MARKER_RE.findall(answer or ""):
        for part in re.split(r"[,，、]\s*", group):
            part = part.strip()
            if part and part not in refs:
                refs.append(part)
    return refs


def parse_and_validate(
    answer: str,
    refs: List[Mapping[str, Any]],
    *,
    allowed_doc_ids: Optional[set] = None,
) -> CitationResult:
    """Parse ``[S1]`` markers, validate them, and strip invalid markers."""
    by_ref = {str(ref.get("ref")): ref for ref in refs}
    citations: List[Citation] = []
    invalid: List[str] = []
    seen = set()

    for ref_id in _find_marker_refs(answer):
        ref = by_ref.get(ref_id)
        if ref is None:
            invalid.append(ref_id)
            continue
        doc_id = str(ref.get("doc_id") or "")
        if allowed_doc_ids is not None and doc_id not in allowed_doc_ids:
            invalid.append(ref_id)
            continue
        if ref_id in seen:
            continue
        seen.add(ref_id)
        citations.append(
            Citation(
                ref=ref_id,
                doc_id=doc_id,
                title=str(ref.get("title") or ""),
                pages=list(ref.get("pages") or []),
                page_source=ref.get("page_source"),
                citable_page=bool(ref.get("citable_page")),
                chunk_id=ref.get("chunk_id"),
                quote=str(ref.get("quote") or ""),
            )
        )

    cleaned = answer or ""
    for ref_id in invalid:
        cleaned = _MARKER_RE.sub(
            lambda m: "" if ref_id in m.group(0) else m.group(0), cleaned
        )
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return CitationResult(
        citations=citations,
        invalid_refs=invalid,
        cleaned_answer=cleaned.strip(),
        cited_ref_count=len(_find_marker_refs(answer)),
    )


def build_evidence_text(hits: List[Mapping[str, Any]]) -> str:
    """Plain-text evidence used for deterministic numeric checks."""
    return "\n".join(str(hit.get("content") or "") for hit in hits)
