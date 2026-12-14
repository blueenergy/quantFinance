"""Walk-forward candidate selection for portfolio-research sweeps.

The sweep produces hundreds of rows per window. Walk-forward needs one
deterministic rule that turns "the 720-row table" into "the combo this
window would deploy", so that every rolling window is judged by the *same*
procedure. Keeping the rule here (pure functions, no DB) lets the runner
script and the unit tests share it.

Rule:
  1. Group rows that share the same structural core (trailing stops and
     other arm switches stay in the cluster).
  2. Keep clusters with at least ``min_cluster_size`` members -- a single
     row is a point, not a neighbourhood, and is exactly what max-of-N
     overfitting looks like.
  3. Keep clusters whose medians clear the deployment gates.
  4. Pick the qualifying cluster with the best median annualized excess.
  5. Inside it, pick the row closest to the cluster median excess (never the
     best row), preferring rows without a trailing stop on ties.
"""

from typing import Any, Dict, Iterable, List, Optional, Sequence

CLUSTER_CORE_KEYS: Sequence[str] = (
    "score_variant",
    "variant",
    "construction_mode",
    "max_industry_weight",
    "rebalance_interval_days",
    "regime_mode",
    "regime_rule",
    "top_n",
    "horizon",
    "volatility_mode",
    "selection_mode",
    "max_positions",
    "entry_stock_filter",
    "path_gate",
)

DEFAULT_GATES: Dict[str, float] = {
    "min_cluster_size": 2,
    "min_excess_median": 0.0,
    "min_ir": 0.3,
    "min_mdd": -0.35,
    "min_positive_ratio": 0.6,
}


def _number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if result == result else None  # drop NaN


def _median(values: Iterable[float]) -> Optional[float]:
    items = sorted(values)
    if not items:
        return None
    middle = len(items) // 2
    if len(items) % 2:
        return items[middle]
    return (items[middle - 1] + items[middle]) / 2


def annualized_excess(row: Dict[str, Any]) -> Optional[float]:
    direct = _number(row.get("annualized_excess"))
    if direct is not None:
        return direct
    total = _number(row.get("annualized_return"))
    benchmark = _number(row.get("annualized_index_benchmark_return"))
    if total is None or benchmark is None:
        return None
    return total - benchmark


def _core_key(row: Dict[str, Any]) -> tuple:
    return tuple(str(row.get(key)) for key in CLUSTER_CORE_KEYS)


def cluster_rows(rows: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    groups: Dict[tuple, List[Dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault(_core_key(row), []).append(row)
    return list(groups.values())


def summarize_cluster(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    excess = [value for value in (_number(r.get("index_excess_cumulative_return")) for r in rows) if value is not None]
    annualized = [value for value in (annualized_excess(r) for r in rows) if value is not None]
    ir = [value for value in (_number(r.get("index_information_ratio")) for r in rows) if value is not None]
    mdd = [value for value in (_number(r.get("max_drawdown")) for r in rows) if value is not None]
    positive = sum(1 for value in excess if value > 0)
    core = rows[0] if rows else {}
    return {
        "size": len(rows),
        "core": {key: core.get(key) for key in CLUSTER_CORE_KEYS},
        "excess_median": _median(excess),
        "annualized_excess_median": _median(annualized),
        "ir_median": _median(ir),
        "mdd_median": _median(mdd),
        "positive_ratio": (positive / len(excess)) if excess else None,
    }


def _passes(summary: Dict[str, Any], gates: Dict[str, float]) -> bool:
    excess = summary.get("excess_median")
    ir = summary.get("ir_median")
    mdd = summary.get("mdd_median")
    positive = summary.get("positive_ratio")
    if summary["size"] < gates["min_cluster_size"]:
        return False
    if excess is None or excess < gates["min_excess_median"]:
        return False
    if ir is None or ir < gates["min_ir"]:
        return False
    if mdd is None or mdd < gates["min_mdd"]:
        return False
    if positive is None or positive < gates["min_positive_ratio"]:
        return False
    return True


def _pick_row(rows: List[Dict[str, Any]], target: Optional[float]) -> Optional[Dict[str, Any]]:
    if not rows:
        return None

    def distance(row: Dict[str, Any]) -> tuple:
        value = _number(row.get("index_excess_cumulative_return"))
        gap = abs(value - target) if (value is not None and target is not None) else float("inf")
        # Prefer the simpler arm (no trailing stop) when the gap ties.
        trailing = row.get("trailing_stop_pct")
        return (gap, 1 if trailing else 0)

    return min(rows, key=distance)


def select_cluster_candidate(
    rows: List[Dict[str, Any]], gates: Optional[Dict[str, float]] = None
) -> Dict[str, Any]:
    """Return the row a walk-forward window would deploy, plus its cluster.

    ``row`` is ``None`` when no cluster clears the gates; callers should
    record that window as "no candidate" instead of forcing a pick -- that
    is itself a result.
    """

    merged = dict(DEFAULT_GATES)
    if gates:
        merged.update(gates)
    summaries = [summarize_cluster(cluster) for cluster in cluster_rows(rows)]
    qualified = [summary for summary in summaries if _passes(summary, merged)]
    pool = qualified or []
    # Rank by annualized median first, cumulative median second.
    pool.sort(
        key=lambda s: (
            s.get("annualized_excess_median") if s.get("annualized_excess_median") is not None else float("-inf"),
            s.get("excess_median") if s.get("excess_median") is not None else float("-inf"),
        ),
        reverse=True,
    )
    best = pool[0] if pool else None
    if best is None:
        return {
            "row": None,
            "cluster": None,
            "qualified": 0,
            "clusters": len(summaries),
            "gates": merged,
            "reason": "no cluster cleared the deployment gates",
        }
    members = [row for row in rows if _core_key(row) == tuple(str(best["core"].get(key)) for key in CLUSTER_CORE_KEYS)]
    row = _pick_row(members, best.get("excess_median"))
    return {
        "row": row,
        "cluster": best,
        "qualified": len(qualified),
        "clusters": len(summaries),
        "gates": merged,
    }
