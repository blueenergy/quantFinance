"""Deterministic research-fact diff engine (pure Python + Decimal).

No LLM, no floating point arithmetic.  The LLM is only allowed downstream to
explain the returned diff JSON; it never computes or rewrites numbers.

Alignment stages (in order, deterministic):
  1. exact key (ts_code, period, period_basis, metric, caliber, currency)
  2. same key but different currency           → unit_mismatch
  3. same key but different caliber            → caliber_mismatch
  4. same period but different period_basis    → compare, basis_differs=True
     (e.g. 业绩预告 guidance range vs 年报 actual)
  5. remaining same (ts_code, period, metric) with multiple differences
     → mismatch status without arithmetic
  6. forecast FY vs actual YTD same year        → completion (status=period_mismatch)
  7. unmatched                                  → missing

Output item order is stable (no timestamps), so tests and audit are
reproducible byte-for-byte for the same inputs.
"""
from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from stock_data_access.research_facts import decimal_str, normalize_period

DIFF_VERSION = "factdiff-1"
_YTD_ENDS = ("0331", "0630", "0930")


def _dec(value: Any) -> Optional[Decimal]:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def _is_range(fact: Mapping[str, Any]) -> bool:
    return fact.get("value_low") is not None and fact.get("value_high") is not None


def _norm_text(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).strip()
    return re.sub(r"\s+", "", text)


def fact_brief(fact: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "fact_id": fact.get("fact_id"),
        "doc_id": fact.get("doc_id"),
        "title": fact.get("title") or "",
        "source_type": fact.get("source_type") or "",
        "period": fact.get("period") or "",
        "period_basis": fact.get("period_basis") or "",
        "metric": fact.get("metric") or "",
        "caliber": fact.get("caliber") or "",
        "page": fact.get("page"),
        "knowledge_id": fact.get("knowledge_id") or "",
        "chunk_id": fact.get("chunk_id") or "",
        "quote": fact.get("quote") or "",
        "value_raw": fact.get("value_raw") or "",
        "unit_raw": fact.get("unit_raw") or "",
        "value_num": fact.get("value_num"),
        "value_cny": fact.get("value_cny"),
        "value_pct": fact.get("value_pct"),
        "value_low": fact.get("value_low"),
        "value_high": fact.get("value_high"),
        "value_text": fact.get("value_text"),
        "unit": fact.get("unit") or "",
        "currency": fact.get("currency") or "",
        "confidence": fact.get("confidence"),
        "review_status": fact.get("review_status") or "",
        "source_doc_ids": list(fact.get("source_doc_ids") or []),
    }


def _key_fields(fact: Mapping[str, Any], fields: Sequence[str]) -> Tuple[str, ...]:
    return tuple(str(fact.get(f) or "") for f in fields)


def _canonical_fact_key(fact: Mapping[str, Any]) -> Dict[str, str]:
    return {
        "ts_code": str(fact.get("ts_code") or ""),
        "period": str(fact.get("period") or ""),
        "period_basis": str(fact.get("period_basis") or ""),
        "metric": str(fact.get("metric") or ""),
        "caliber": str(fact.get("caliber") or ""),
        "currency": str(fact.get("currency") or ""),
    }


def _values_equal(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    if str(a.get("unit") or "") == "TEXT":
        return _norm_text(a.get("value_text")) == _norm_text(b.get("value_text"))
    if _is_range(a) and _is_range(b):
        return (
            _dec(a.get("value_low")) == _dec(b.get("value_low"))
            and _dec(a.get("value_high")) == _dec(b.get("value_high"))
        )
    if _is_range(a) or _is_range(b):
        return False
    return _dec(a.get("value_num")) == _dec(b.get("value_num"))


def _dedupe_side(facts: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Collapse identical duplicates within one side; keep conflicts visible."""
    groups: Dict[tuple, List[Dict[str, Any]]] = {}
    for raw in facts:
        fact = dict(raw)
        key = tuple(_canonical_fact_key(fact).values())
        groups.setdefault(key, []).append(fact)
    out: List[Dict[str, Any]] = []
    for key in sorted(groups):
        rows = sorted(
            groups[key],
            key=lambda f: (
                str(f.get("doc_id") or ""),
                int(f.get("page") or 0),
                str(f.get("fact_id") or ""),
            ),
        )
        if not rows:
            continue
        if all(_values_equal(rows[0], other) for other in rows[1:]):
            merged = dict(rows[0])
            doc_ids = sorted(
                {
                    str(r.get("doc_id") or "")
                    for r in rows
                    if str(r.get("doc_id") or "")
                }
            )
            merged["source_doc_ids"] = doc_ids
            out.append(merged)
        else:
            for row in rows:
                row = dict(row)
                row["source_doc_ids"] = [str(row.get("doc_id") or "")]
                out.append(row)
    return out


def _pct_diff(left: Decimal, right: Decimal) -> Optional[Decimal]:
    if right == 0:
        return None
    with localcontext() as ctx:
        ctx.prec = 28
        return (left - right) / abs(right) * Decimal("100")


def _fmt(value: Optional[Decimal]) -> Optional[str]:
    if value is None:
        return None
    return decimal_str(value)


def _compare_numeric(
    left_fact: Mapping[str, Any],
    right_fact: Mapping[str, Any],
    *,
    abs_tol: Decimal,
    rel_tol: Decimal,
) -> Dict[str, Any]:
    """Compare numeric facts (point or range) with canonical Decimal."""
    if str(left_fact.get("unit") or "") == "TEXT" or str(
        right_fact.get("unit") or ""
    ) == "TEXT":
        lv = _norm_text(left_fact.get("value_text"))
        rv = _norm_text(right_fact.get("value_text"))
        return {
            "status": "match" if lv == rv else "value_diff",
            "left_value": left_fact.get("value_text"),
            "right_value": right_fact.get("value_text"),
            "abs_diff": None,
            "pct_diff": None,
            "range_check": None,
        }
    l_range = _is_range(left_fact)
    r_range = _is_range(right_fact)
    if l_range and r_range:
        ll, lh = _dec(left_fact["value_low"]), _dec(left_fact["value_high"])
        rl, rh = _dec(right_fact["value_low"]), _dec(right_fact["value_high"])
        if ll == rl and lh == rh:
            return {
                "status": "match",
                "left_value": {"low": _fmt(ll), "high": _fmt(lh)},
                "right_value": {"low": _fmt(rl), "high": _fmt(rh)},
                "abs_diff": None,
                "pct_diff": None,
                "range_check": "equal",
            }
        overlap = max(ll, rl) <= min(lh, rh)
        return {
            "status": "value_diff",
            "left_value": {"low": _fmt(ll), "high": _fmt(lh)},
            "right_value": {"low": _fmt(rl), "high": _fmt(rh)},
            "abs_diff": None,
            "pct_diff": None,
            "range_check": "overlap" if overlap else "disjoint",
        }
    if l_range and not r_range:
        ll, lh = _dec(left_fact["value_low"]), _dec(left_fact["value_high"])
        point = _dec(right_fact.get("value_num"))
        if point is None:
            raise ValueError("right fact has no numeric value")
        within = ll <= point <= lh
        distance = None
        if not within:
            distance = ll - point if point < ll else point - lh
        return {
            "status": "match" if within else "value_diff",
            "left_value": {"low": _fmt(ll), "high": _fmt(lh)},
            "right_value": _fmt(point),
            "abs_diff": _fmt(distance) if distance is not None else None,
            "pct_diff": None,
            "range_check": "within" if within else "outside",
        }
    if r_range and not l_range:
        rl, rh = _dec(right_fact["value_low"]), _dec(right_fact["value_high"])
        point = _dec(left_fact.get("value_num"))
        if point is None:
            raise ValueError("left fact has no numeric value")
        within = rl <= point <= rh
        distance = None
        if not within:
            distance = rl - point if point < rl else point - rh
        return {
            "status": "match" if within else "value_diff",
            "left_value": _fmt(point),
            "right_value": {"low": _fmt(rl), "high": _fmt(rh)},
            "abs_diff": _fmt(distance) if distance is not None else None,
            "pct_diff": None,
            "range_check": "within" if within else "outside",
        }
    left_val = _dec(left_fact.get("value_num"))
    right_val = _dec(right_fact.get("value_num"))
    if left_val is None or right_val is None:
        return {
            "status": "missing",
            "left_value": left_fact.get("value_num"),
            "right_value": right_fact.get("value_num"),
            "abs_diff": None,
            "pct_diff": None,
            "range_check": None,
            "reason": "non_numeric_value",
        }
    abs_diff = left_val - right_val
    tolerance = max(abs_tol, rel_tol * abs(right_val))
    matched = abs(abs_diff) <= tolerance
    return {
        "status": "match" if matched else "value_diff",
        "left_value": _fmt(left_val),
        "right_value": _fmt(right_val),
        "abs_diff": _fmt(abs_diff),
        "pct_diff": _fmt(_pct_diff(left_val, right_val)),
        "range_check": None,
    }


def _item(
    status: str,
    left_fact: Optional[Mapping[str, Any]],
    right_fact: Optional[Mapping[str, Any]],
    *,
    fields: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    key_source = left_fact or right_fact or {}
    key = _canonical_fact_key(key_source)
    item: Dict[str, Any] = {
        "status": status,
        "key": key,
        "left": [fact_brief(left_fact)] if left_fact is not None else [],
        "right": [fact_brief(right_fact)] if right_fact is not None else [],
    }
    if fields:
        item.update(fields)
    return item


def _pair_exact(
    left: List[Dict[str, Any]], right: List[Dict[str, Any]]
) -> Tuple[List[Tuple[Dict[str, Any], Dict[str, Any]]], List[int], List[int]]:
    by_left: Dict[tuple, List[int]] = {}
    for i, f in enumerate(left):
        by_left.setdefault(tuple(_canonical_fact_key(f).values()), []).append(i)
    by_right: Dict[tuple, List[int]] = {}
    for j, f in enumerate(right):
        by_right.setdefault(tuple(_canonical_fact_key(f).values()), []).append(j)
    pairs: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    used_l, used_r = set(), set()
    for key in sorted(set(by_left) & set(by_right)):
        li, rj = by_left[key], by_right[key]
        for i, j in zip(li, rj):
            pairs.append((left[i], right[j]))
            used_l.add(i)
            used_r.add(j)
    return (
        pairs,
        [i for i in range(len(left)) if i not in used_l],
        [j for j in range(len(right)) if j not in used_r],
    )


def diff_facts(
    left_facts: Iterable[Mapping[str, Any]],
    right_facts: Iterable[Mapping[str, Any]],
    *,
    absolute_tolerance: str = "0",
    relative_tolerance: str = "0",
) -> Dict[str, Any]:
    """Return deterministic structured diff of two fact sets."""
    abs_tol = Decimal(str(absolute_tolerance or "0"))
    rel_tol = Decimal(str(relative_tolerance or "0"))
    left = _dedupe_side(left_facts)
    right = _dedupe_side(right_facts)
    items: List[Dict[str, Any]] = []

    def compare_pair(
        lf: Mapping[str, Any], rf: Mapping[str, Any], **extra
    ) -> Dict[str, Any]:
        result = _compare_numeric(lf, rf, abs_tol=abs_tol, rel_tol=rel_tol)
        if "reason" in result:
            result.pop("reason")
            result["status"] = "missing"
        fields = {
            "left_value": result.get("left_value"),
            "right_value": result.get("right_value"),
            "abs_diff": result.get("abs_diff"),
            "pct_diff": result.get("pct_diff"),
            "range_check": result.get("range_check"),
            "basis_differs": False,
        }
        fields.update(extra)
        return _item(result["status"], lf, rf, fields=fields)

    # Stage 1: exact key.
    exact_pairs, left_idx, right_idx = _pair_exact(left, right)
    for lf, rf in exact_pairs:
        items.append(compare_pair(lf, rf))

    # Stages 2-4: exact on all but one dimension.
    def stage(
        rem_l: List[int],
        rem_r: List[int],
        key_fields: Sequence[str],
        diff_field: str,
        status: str,
    ) -> Tuple[List[int], List[int]]:
        r_groups: Dict[tuple, List[int]] = {}
        for j in rem_r:
            r_groups.setdefault(_key_fields(right[j], key_fields), []).append(j)
        new_l, new_r = [], list(rem_r)
        used_r: set = set()
        for i in rem_l:
            key = _key_fields(left[i], key_fields)
            candidates = [
                j
                for j in r_groups.get(key, [])
                if j not in used_r
                and str(left[i].get(diff_field) or "")
                != str(right[j].get(diff_field) or "")
            ]
            if not candidates:
                new_l.append(i)
                continue
            j = candidates[0]
            used_r.add(j)
            lf, rf = left[i], right[j]
            fields = {
                "mismatched_fields": [diff_field],
                "left_value": fact_brief(lf).get("value_num")
                if diff_field != "currency"
                else lf.get("currency"),
                "right_value": fact_brief(rf).get("value_num")
                if diff_field != "currency"
                else rf.get("currency"),
                "abs_diff": None,
                "pct_diff": None,
                "range_check": None,
                "basis_differs": diff_field == "period_basis",
            }
            if status == "basis":
                # Same period, different period_basis: still compare values.
                extra = {
                    "mismatched_fields": [diff_field],
                    "basis_differs": True,
                    "left_period_basis": lf.get("period_basis"),
                    "right_period_basis": rf.get("period_basis"),
                }
                items.append(compare_pair(lf, rf, **extra))
            elif status == "unit_mismatch":
                items.append(_item(status, lf, rf, fields=fields))
            elif status == "caliber_mismatch":
                items.append(_item(status, lf, rf, fields=fields))
        new_r = [j for j in rem_r if j not in used_r]
        return new_l, new_r

    base_without = ["ts_code", "period", "period_basis", "metric", "caliber"]
    left_idx, right_idx = stage(
        left_idx, right_idx, base_without, "currency", "unit_mismatch"
    )
    base_without2 = ["ts_code", "period", "period_basis", "metric", "currency"]
    left_idx, right_idx = stage(
        left_idx, right_idx, base_without2, "caliber", "caliber_mismatch"
    )
    base_without3 = ["ts_code", "period", "metric", "caliber", "currency"]
    left_idx, right_idx = stage(
        left_idx, right_idx, base_without3, "period_basis", "basis"
    )

    # Stage 5: same (ts_code, period, metric) with multiple mismatched dims.
    r_groups: Dict[tuple, List[int]] = {}
    for j in right_idx:
        r_groups.setdefault(
            _key_fields(right[j], ("ts_code", "period", "metric")), []
        ).append(j)
    used_r5: set = set()
    next_left: List[int] = []
    for i in left_idx:
        key = _key_fields(left[i], ("ts_code", "period", "metric"))
        candidates = [
            j for j in r_groups.get(key, []) if j not in used_r5
        ]
        if not candidates:
            next_left.append(i)
            continue
        j = candidates[0]
        used_r5.add(j)
        lf, rf = left[i], right[j]
        mismatched = [
            f
            for f in ("currency", "caliber", "period_basis")
            if str(lf.get(f) or "") != str(rf.get(f) or "")
        ]
        if "currency" in mismatched:
            status = "unit_mismatch"
        elif "caliber" in mismatched:
            status = "caliber_mismatch"
        else:
            status = "basis"
        if status == "basis":
            items.append(
                compare_pair(
                    lf,
                    rf,
                    mismatched_fields=mismatched,
                    basis_differs=True,
                    left_period_basis=lf.get("period_basis"),
                    right_period_basis=rf.get("period_basis"),
                )
            )
        else:
            items.append(
                _item(
                    status,
                    lf,
                    rf,
                    fields={
                        "mismatched_fields": mismatched,
                        "left_value": lf.get("value_num"),
                        "right_value": rf.get("value_num"),
                        "abs_diff": None,
                        "pct_diff": None,
                        "range_check": None,
                        "basis_differs": "period_basis" in mismatched,
                    },
                )
            )
    left_idx = next_left
    right_idx = [j for j in right_idx if j not in used_r5]

    # Stage 6: forecast FY vs actual YTD same year → completion.
    completions: List[Dict[str, Any]] = []
    paired_l6: set = set()
    paired_r6: set = set()
    for i in left_idx:
        for j in right_idx:
            lf, rf = left[i], right[j]
            pair = _completion_pair(lf, rf)
            if pair is None:
                continue
            actual_f, forecast_f = pair
            completions.append(_completion_record(actual_f, forecast_f))
            paired_l6.add(i)
            paired_r6.add(j)
    left_idx = [i for i in left_idx if i not in paired_l6]
    right_idx = [j for j in right_idx if j not in paired_r6]

    # Stage 7: missing.
    for i in left_idx:
        items.append(_item("missing", left[i], None, fields={"missing_side": "right"}))
    for j in right_idx:
        items.append(_item("missing", None, right[j], fields={"missing_side": "left"}))

    items.sort(
        key=lambda it: (
            it["key"]["ts_code"],
            it["key"]["metric"],
            it["key"]["period"],
            it["key"]["period_basis"],
            it["key"]["caliber"],
            it["key"]["currency"],
            it["status"],
            (it["left"][0]["doc_id"] if it["left"] else ""),
            (it["right"][0]["doc_id"] if it["right"] else ""),
        )
    )
    completions.sort(
        key=lambda c: (
            c["key"]["ts_code"],
            c["key"]["metric"],
            c["key"]["period_actual"],
            c["key"]["period_forecast"],
            c["actual"]["doc_id"],
            c["forecast"]["doc_id"],
        )
    )
    summary: Dict[str, int] = {
        "left_facts": len(left),
        "right_facts": len(right),
        "items": len(items),
        "completions": len(completions),
    }
    for status in (
        "match",
        "value_diff",
        "unit_mismatch",
        "caliber_mismatch",
        "missing",
    ):
        summary[status] = sum(1 for it in items if it["status"] == status)
    basis_differs = sum(1 for it in items if it.get("basis_differs"))
    summary["basis_differs"] = basis_differs
    return {
        "version": DIFF_VERSION,
        "summary": summary,
        "items": items,
        "completions": completions,
    }


def _completion_pair(
    left: Mapping[str, Any], right: Mapping[str, Any]
) -> Optional[Tuple[Mapping[str, Any], Mapping[str, Any]]]:
    """Return (actual, forecast) when one side is FY forecast and other YTD actual."""
    def as_actual_fc(actual, forecast):
        if str(actual.get("period_basis") or "") != "actual":
            return None
        if str(forecast.get("period_basis") or "") != "forecast":
            return None
        pa = str(actual.get("period") or "")
        pf = str(forecast.get("period") or "")
        if not (len(pa) == 8 and len(pf) == 8):
            return None
        if pa[:4] != pf[:4]:
            return None
        if pa[4:] not in _YTD_ENDS or pf[4:] != "1231":
            return None
        if str(actual.get("metric") or "") != str(forecast.get("metric") or ""):
            return None
        if str(actual.get("caliber") or "") != str(forecast.get("caliber") or ""):
            return None
        if str(actual.get("currency") or "") != str(forecast.get("currency") or ""):
            return None
        if str(actual.get("ts_code") or "") != str(forecast.get("ts_code") or ""):
            return None
        return actual, forecast

    return as_actual_fc(left, right) or as_actual_fc(right, left)


def _completion_record(
    actual: Mapping[str, Any], forecast: Mapping[str, Any]
) -> Dict[str, Any]:
    actual_val = _dec(actual.get("value_num"))
    if actual_val is None and _is_range(actual):
        actual_val = None
    forecast_val = _dec(forecast.get("value_num"))
    record: Dict[str, Any] = {
        "status": "period_mismatch",
        "reason": "forecast_full_year_vs_actual_ytd",
        "key": {
            "ts_code": str(actual.get("ts_code") or ""),
            "metric": str(actual.get("metric") or ""),
            "caliber": str(actual.get("caliber") or ""),
            "currency": str(actual.get("currency") or ""),
            "period_actual": str(actual.get("period") or ""),
            "period_forecast": str(forecast.get("period") or ""),
        },
        "actual": fact_brief(actual),
        "forecast": fact_brief(forecast),
        "completion_pct": None,
        "forecast_low_completion_pct": None,
        "forecast_high_completion_pct": None,
        "implied_remaining": None,
    }
    if actual_val is None:
        return record
    if _is_range(forecast):
        low = _dec(forecast.get("value_low"))
        high = _dec(forecast.get("value_high"))
        if low and high:
            record["forecast_low_completion_pct"] = _fmt(
                _ratio_pct(actual_val, low)
            )
            record["forecast_high_completion_pct"] = _fmt(
                _ratio_pct(actual_val, high)
            )
        return record
    if forecast_val is not None and forecast_val != 0:
        record["completion_pct"] = _fmt(_ratio_pct(actual_val, forecast_val))
        record["implied_remaining"] = _fmt(forecast_val - actual_val)
    return record


def _ratio_pct(numerator: Decimal, denominator: Decimal) -> Optional[Decimal]:
    if denominator == 0:
        return None
    with localcontext() as ctx:
        ctx.prec = 28
        return numerator / denominator * Decimal("100")
