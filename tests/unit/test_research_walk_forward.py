import pytest

from services.research_walk_forward import (
    annualized_excess,
    select_cluster_candidate,
    summarize_cluster,
)


def _row(**overrides):
    base = {
        "score_variant": "model_score",
        "variant": "growth_cycle_neutral",
        "construction_mode": "industry_neutral",
        "max_industry_weight": 0.3,
        "rebalance_interval_days": 10,
        "regime_mode": "off",
        "regime_rule": None,
        "top_n": 10,
        "horizon": 10,
        "volatility_mode": "off",
        "selection_mode": "fixed_top_n",
        "max_positions": 20,
        "entry_stock_filter": "off",
        "path_gate": "off",
        "trailing_stop_pct": None,
        "index_excess_cumulative_return": 0.20,
        "annualized_return": 0.15,
        "annualized_index_benchmark_return": 0.05,
        "index_information_ratio": 0.8,
        "max_drawdown": -0.15,
    }
    base.update(overrides)
    return base


def test_annualized_excess_falls_back_to_the_difference():
    assert annualized_excess(_row()) == pytest.approx(0.10)
    assert annualized_excess(_row(annualized_excess=0.42)) == 0.42
    assert annualized_excess(_row(annualized_return=None)) is None


def test_summarize_cluster_uses_medians_and_positive_ratio():
    cluster = [_row(index_excess_cumulative_return=0.1), _row(index_excess_cumulative_return=-0.05)]
    summary = summarize_cluster(cluster)
    assert summary["size"] == 2
    assert summary["excess_median"] == 0.025
    assert summary["positive_ratio"] == 0.5


def test_selects_the_best_qualifying_cluster_and_the_median_row():
    good = [
        _row(index_excess_cumulative_return=0.30),
        _row(index_excess_cumulative_return=0.20, trailing_stop_pct=0.15),
    ]
    worse = [
        _row(top_n=50, index_excess_cumulative_return=0.02, index_information_ratio=0.5),
        _row(top_n=50, index_excess_cumulative_return=-0.01, index_information_ratio=0.5),
    ]
    pick = select_cluster_candidate(good + worse)
    assert pick["row"] is not None
    assert pick["cluster"]["core"]["top_n"] == 10
    # Median of (0.30, 0.20) is 0.25; both rows are 0.05 away, so the
    # trailing-stop-free row wins the tie-break.
    assert pick["row"]["trailing_stop_pct"] is None


def test_returns_no_candidate_when_nothing_clears_the_gates():
    rows = [
        _row(index_excess_cumulative_return=-0.10, index_information_ratio=-0.2, max_drawdown=-0.5),
        _row(index_excess_cumulative_return=-0.20, index_information_ratio=-0.1, max_drawdown=-0.4),
    ]
    pick = select_cluster_candidate(rows)
    assert pick["row"] is None
    assert pick["reason"]


def test_single_row_clusters_are_not_deployable():
    rows = [_row(index_excess_cumulative_return=0.9)]
    pick = select_cluster_candidate(rows)
    assert pick["row"] is None
    assert pick["clusters"] == 1
