"""Verify hermes-tools routes are mounted by process mode.

The request-time guard is the second layer; this test checks the first layer:
read/actions/internal routers are not even mounted on the wrong MCP process.
"""

from fastapi import FastAPI

import main


def _paths(mode: str) -> set[str]:
    app = FastAPI()
    main._include_hermes_routers(app, mode)
    return set(app.openapi()["paths"])


def test_read_mode_mounts_only_read_routes():
    paths = _paths("read")
    assert "/api/hermes-tools/market/summary" in paths
    assert "/api/hermes-tools/data-pulse/news" in paths
    assert "/api/hermes-tools/ladder/reasoning" in paths
    assert "/api/hermes-tools/portfolio-research/options" in paths
    assert "/api/hermes-tools/portfolio-research/status/{job_id}" in paths
    assert "/api/hermes-tools/model-training/options" in paths
    assert "/api/hermes-tools/model-training/jobs" in paths
    assert "/api/hermes-tools/model-training/jobs/{job_id}/result" in paths
    assert "/api/hermes-tools/model-training/snapshots" in paths
    assert "/api/hermes-tools/model-registry/models/{model_id}" in paths
    assert "/api/hermes-tools/factor-research/options" in paths
    assert "/api/hermes-tools/factor-research/catalog" in paths
    assert "/api/hermes-tools/factor-research/registry/summary" in paths
    assert "/api/hermes-tools/factor-research/registry/factors" in paths
    assert "/api/hermes-tools/factor-research/registry/factors/{factor_id}" in paths
    assert "/api/hermes-tools/factor-backtest/jobs" in paths
    assert "/api/hermes-tools/factor-backtest/jobs/{job_id}" in paths
    assert "/api/hermes-tools/factor-backtest/jobs/{job_id}/result" in paths
    assert "/api/hermes-tools/factor-incremental/options" in paths
    assert "/api/hermes-tools/factor-incremental/jobs" in paths
    assert "/api/hermes-tools/factor-incremental/jobs/{job_id}" in paths
    assert "/api/hermes-tools/factor-incremental/jobs/{job_id}/result" in paths
    assert "/api/hermes-tools/factor-backtest/prepare" not in paths
    assert "/api/hermes-tools/factor-incremental/prepare" not in paths
    assert "/api/hermes-tools/analysis/deep" not in paths
    assert "/api/hermes-tools/user/llm-config" not in paths


def test_actions_mode_mounts_only_action_routes():
    paths = _paths("actions")
    assert "/api/hermes-tools/analysis/deep" in paths
    assert "/api/hermes-tools/market/summary" not in paths
    assert "/api/hermes-tools/data-pulse/news" not in paths
    assert "/api/hermes-tools/factor-backtest/prepare" not in paths
    assert "/api/hermes-tools/factor-incremental/prepare" not in paths
    assert "/api/hermes-tools/user/llm-config" not in paths


def test_research_mode_mounts_only_research_routes():
    paths = _paths("research")
    assert "/api/hermes-tools/portfolio-research/prepare" in paths
    assert "/api/hermes-tools/portfolio-research/submit" in paths
    assert "/api/hermes-tools/model-training/prepare" in paths
    assert "/api/hermes-tools/model-training/submit" in paths
    assert "/api/hermes-tools/model-shadow/prepare" in paths
    assert "/api/hermes-tools/model-shadow/submit" in paths
    assert "/api/hermes-tools/factor-backtest/prepare" in paths
    assert "/api/hermes-tools/factor-backtest/submit" in paths
    assert "/api/hermes-tools/factor-incremental/prepare" in paths
    assert "/api/hermes-tools/factor-incremental/submit" in paths
    assert "/api/hermes-tools/factor-research/options" not in paths
    assert "/api/hermes-tools/factor-incremental/options" not in paths
    assert "/api/hermes-tools/portfolio-research/options" not in paths
    assert "/api/hermes-tools/model-training/options" not in paths
    assert "/api/hermes-tools/market/summary" not in paths
    assert "/api/hermes-tools/analysis/deep" not in paths


def test_all_mode_mounts_every_hermes_route():
    paths = _paths("all")
    assert "/api/hermes-tools/analysis/deep" in paths
    assert "/api/hermes-tools/market/summary" in paths
    assert "/api/hermes-tools/user/llm-config" in paths
    assert "/api/hermes-tools/portfolio-research/prepare" in paths
    assert "/api/hermes-tools/model-training/prepare" in paths
    assert "/api/hermes-tools/model-training/submit" in paths
    assert "/api/hermes-tools/model-shadow/prepare" in paths
    assert "/api/hermes-tools/model-shadow/submit" in paths
    assert "/api/hermes-tools/factor-backtest/prepare" in paths
    assert "/api/hermes-tools/factor-backtest/submit" in paths
    assert "/api/hermes-tools/factor-incremental/prepare" in paths
    assert "/api/hermes-tools/factor-incremental/submit" in paths
    assert "/api/hermes-tools/factor-research/options" in paths
    assert "/api/hermes-tools/factor-incremental/options" in paths
