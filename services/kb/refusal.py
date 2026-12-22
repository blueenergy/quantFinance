"""Deterministic refusal helpers + numeric-claim audit.

Rules:
* No hits (or best score below the configured threshold) → refuse without
  calling the LLM.
* After generation, numbers in the answer must be traceable to the retrieved
  chunks (literal, unit-conversion, or rounding-compatible). Unsupported
  numbers trigger one stricter retry; if they persist the answer is refused.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

REFUSAL_MESSAGE = "知识库中没有足够依据回答该问题。"

_REFUSAL_KEYWORDS = (
    "无法",
    "没有足够",
    "没有找到",
    "未找到",
    "不存在",
    "无依据",
    "无法提供",
    "不能确认",
    "知识库中没有",
    "资料中没有",
    "未披露",
    "未发布",
)

_NUMBER_RE = re.compile(
    r"(?<![\w])"
    r"([+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?|[+-]?\d+(?:\.\d+)?)"
    r"\s*(亿元|万元|千元|百万元|元|%|％|个百分点)?"
)
_DATE_RE = re.compile(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{8}")

_UNIT_MULTIPLIERS = {
    "元": Decimal(1),
    "千元": Decimal(10) ** 3,
    "万元": Decimal(10) ** 4,
    "百万元": Decimal(10) ** 6,
    "亿元": Decimal(10) ** 8,
}
_PCT_UNITS = {"%", "％", "个百分点"}
_MONEY_UNITS = set(_UNIT_MULTIPLIERS)
_UNIT_SCALE_FACTORS = [Decimal(1), Decimal(10) ** 3, Decimal(10) ** 4, Decimal(10) ** 6, Decimal(10) ** 8]


@dataclass
class NumericClaim:
    raw: str
    value: Decimal
    unit: Optional[str]
    decimals: int
    normalized_cny: Optional[Decimal] = None

    @property
    def kind(self) -> str:
        if self.unit in _PCT_UNITS:
            return "pct"
        if self.unit in _MONEY_UNITS:
            return "cny"
        return "plain"


@dataclass
class RefusalDecision:
    refused: bool
    reason: str = ""


def should_refuse_before(
    hits: List[Mapping[str, Any]],
    min_score: Optional[float] = None,
) -> RefusalDecision:
    if not hits:
        return RefusalDecision(True, "no_hits")
    if min_score is not None:
        try:
            best = max(float(hit.get("score") or 0.0) for hit in hits)
        except (TypeError, ValueError):
            best = 0.0
        if best < float(min_score):
            return RefusalDecision(True, f"best_score_below_threshold:{best:.4f}")
    return RefusalDecision(False, "")


def is_refusal_answer(answer: str) -> bool:
    text = answer or ""
    return any(word in text for word in _REFUSAL_KEYWORDS)


def _to_decimal(raw: str) -> Optional[Decimal]:
    try:
        return Decimal(raw.replace(",", ""))
    except (InvalidOperation, ValueError):
        return None


def _decimals(raw: str) -> int:
    text = raw.split(".")[-1] if "." in raw else ""
    return len(text.replace(",", ""))


def extract_claims(text: str) -> List[NumericClaim]:
    cleaned = _DATE_RE.sub(" ", text or "")
    claims: List[NumericClaim] = []
    for match in _NUMBER_RE.finditer(cleaned):
        raw = match.group(1)
        unit = match.group(2)
        value = _to_decimal(raw)
        if value is None:
            continue
        decimals = _decimals(raw)
        normalized = None
        if unit in _MONEY_UNITS:
            normalized = value * _UNIT_MULTIPLIERS[unit]
        claims.append(
            NumericClaim(
                raw=raw,
                value=value,
                unit=unit,
                decimals=decimals,
                normalized_cny=normalized,
            )
        )
    return claims


def _is_material(claim: NumericClaim) -> bool:
    if claim.unit:
        return True
    if claim.decimals > 0:
        return True
    if abs(claim.value) < 1000:
        return False
    if Decimal(1900) <= claim.value <= Decimal(2100):
        return False
    return True


def _round_match(candidate: Decimal, target: Decimal, decimals: int) -> bool:
    if decimals <= 6:
        quant = Decimal(1).scaleb(-decimals)
        if candidate.quantize(quant) == target:
            return True
    if target == 0:
        return candidate == 0
    return abs(candidate - target) / abs(target) <= Decimal("1e-6")


def _literal_present(raw: str, evidence: str) -> bool:
    if raw in evidence:
        return True
    compact = raw.replace(",", "")
    return compact in evidence.replace(",", "")


def unsupported_numeric_claims(answer: str, evidence: str) -> List[str]:
    """Return raw numeric tokens in the answer that have no evidence support."""
    evidence_clean = _DATE_RE.sub(" ", evidence or "")
    evidence_claims = extract_claims(evidence_clean)
    evidence_raw_values = [claim.value for claim in evidence_claims]
    evidence_money = [
        claim.normalized_cny for claim in evidence_claims if claim.normalized_cny is not None
    ]
    evidence_pct = [
        claim.value for claim in evidence_claims if claim.unit in _PCT_UNITS
    ]
    evidence_literals = {claim.raw.replace(",", "") for claim in evidence_claims}
    evidence_literals.update(
        raw.replace(",", "") for raw in re.findall(r"\d[\d,]*\.?\d*", evidence_clean)
    )

    unsupported: List[str] = []
    for claim in extract_claims(answer or ""):
        if not _is_material(claim):
            continue
        if _literal_present(claim.raw, evidence_clean):
            continue
        compact = claim.raw.replace(",", "")
        if compact in evidence_literals:
            continue
        supported = False
        if claim.kind == "cny" and claim.normalized_cny is not None:
            targets = []
            for value in evidence_raw_values:
                for factor in _UNIT_SCALE_FACTORS:
                    targets.append(value * factor)
            targets.extend(evidence_money)
            supported = any(
                _round_match(candidate, target, claim.decimals)
                for target in targets
                for candidate in (claim.value, claim.normalized_cny)
            )
        elif claim.kind == "pct":
            targets = evidence_pct + evidence_raw_values + [v * 100 for v in evidence_raw_values]
            supported = any(
                _round_match(candidate, target, claim.decimals)
                for target in targets
                for candidate in (claim.value,)
            )
        else:
            targets = evidence_raw_values
            supported = any(
                _round_match(candidate, target, claim.decimals)
                for target in targets
                for candidate in (claim.value,)
            )
        if not supported:
            unsupported.append(claim.raw + (claim.unit or ""))
    return unsupported
