"""Regression tests for the MCP read/actions REST surface guard.

FastApiMCP's ``include_tags`` only filters the MCP tool list. The FastAPI
routes themselves are still mounted, so without this guard the read instance
(3002) serves action routes such as ``/api/hermes-tools/analysis/deep`` and
untagged internal routes such as ``/api/hermes-tools/user/llm-config`` (which
returns a user's LLM api_key).
"""

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient

import main
from routers.hermes_quant_tools import MCP_ACTION_TAG, MCP_READ_TAG, MCP_RESEARCH_TAG


def _dummy_client() -> TestClient:
    app = FastAPI()
    router = APIRouter(prefix="/hermes-tools")

    @router.get("/read", tags=[MCP_READ_TAG])
    def read_route():
        return {"ok": "read"}

    @router.post("/action", tags=[MCP_ACTION_TAG])
    def action_route():
        return {"ok": "action"}

    @router.post("/research", tags=[MCP_RESEARCH_TAG])
    def research_route():
        return {"ok": "research"}

    @router.get("/internal")
    def internal_route():
        return {"ok": "internal"}

    app.include_router(router, dependencies=[Depends(main._enforce_mcp_surface)])
    return TestClient(app)


def test_read_mode_allows_only_read_tag(monkeypatch):
    monkeypatch.setattr(main, "_MCP_ONLY_PROCESS", True)
    monkeypatch.setattr(main, "_MCP_SERVER_MODE", "read")
    client = _dummy_client()

    assert client.get("/hermes-tools/read").status_code == 200
    assert client.post("/hermes-tools/action").status_code == 404
    assert client.get("/hermes-tools/internal").status_code == 404


def test_actions_mode_allows_only_action_tag(monkeypatch):
    monkeypatch.setattr(main, "_MCP_ONLY_PROCESS", True)
    monkeypatch.setattr(main, "_MCP_SERVER_MODE", "actions")
    client = _dummy_client()

    assert client.post("/hermes-tools/action").status_code == 200
    assert client.get("/hermes-tools/read").status_code == 404
    assert client.get("/hermes-tools/internal").status_code == 404


def test_research_mode_allows_only_research_tag(monkeypatch):
    monkeypatch.setattr(main, "_MCP_ONLY_PROCESS", True)
    monkeypatch.setattr(main, "_MCP_SERVER_MODE", "research")
    client = _dummy_client()

    assert client.post("/hermes-tools/research").status_code == 200
    assert client.get("/hermes-tools/read").status_code == 404
    assert client.post("/hermes-tools/action").status_code == 404
    assert client.get("/hermes-tools/internal").status_code == 404


def test_guard_disabled_off_mcp_only_process(monkeypatch):
    monkeypatch.setattr(main, "_MCP_ONLY_PROCESS", False)
    monkeypatch.setattr(main, "_MCP_SERVER_MODE", "all")
    client = _dummy_client()

    assert client.get("/hermes-tools/read").status_code == 200
    assert client.post("/hermes-tools/action").status_code == 200
    assert client.post("/hermes-tools/research").status_code == 200
    assert client.get("/hermes-tools/internal").status_code == 200


@pytest.mark.parametrize(
    "method,path,kwargs",
    [
        ("post", "/api/hermes-tools/analysis/deep", {"json": {"symbol": "600114"}}),
        ("get", "/api/hermes-tools/user/llm-config?username=blue_energy", {}),
        ("get", "/api/hermes-tools/user/dsh-quota?username=blue_energy", {}),
        ("post", "/api/hermes-tools/dsh/audit", {"json": {"event": "test"}}),
    ],
)
def test_read_instance_blocks_action_and_untagged_routes(monkeypatch, method, path, kwargs):
    monkeypatch.setattr(main, "_MCP_ONLY_PROCESS", True)
    monkeypatch.setattr(main, "_MCP_SERVER_MODE", "read")
    client = TestClient(main.app)

    response = getattr(client, method)(path, **kwargs)
    assert response.status_code == 404


def test_read_instance_still_serves_read_routes(monkeypatch):
    monkeypatch.setattr(main, "_MCP_ONLY_PROCESS", True)
    monkeypatch.setattr(main, "_MCP_SERVER_MODE", "read")
    client = TestClient(main.app)

    response = client.get("/api/hermes-tools/market/summary")
    # 401/503 means the route passed the guard and stopped at auth; 404 would
    # mean the guard swallowed a legitimate read route.
    assert response.status_code != 404


def test_actions_instance_blocks_read_routes(monkeypatch):
    monkeypatch.setattr(main, "_MCP_ONLY_PROCESS", True)
    monkeypatch.setattr(main, "_MCP_SERVER_MODE", "actions")
    client = TestClient(main.app)

    response = client.get("/api/hermes-tools/market/summary")
    assert response.status_code == 404


def test_research_instance_blocks_regular_api_and_read_routes(monkeypatch):
    monkeypatch.setattr(main, "_MCP_ONLY_PROCESS", True)
    monkeypatch.setattr(main, "_MCP_SERVER_MODE", "research")
    client = TestClient(main.app)

    # The full portfolio-research REST surface (including activation) must not
    # be reachable on 3004 even though main.app mounts it.
    assert (
        client.post("/api/portfolio-research/jobs", json={}).status_code == 404
    )
    assert client.get("/api/hermes-tools/market/summary").status_code == 404
    assert client.get("/api/hermes-tools/portfolio-research/options").status_code == 404
    # The two write paths pass the middleware and stop at auth/validation.
    assert (
        client.post(
            "/api/hermes-tools/portfolio-research/prepare", json={}
        ).status_code
        != 404
    )
    assert client.get("/health").status_code != 404


def test_read_and_actions_instances_block_research_routes(monkeypatch):
    body = {
        "start_date": "20250101",
        "end_date": "20250131",
    }
    for mode in ("read", "actions"):
        monkeypatch.setattr(main, "_MCP_ONLY_PROCESS", True)
        monkeypatch.setattr(main, "_MCP_SERVER_MODE", mode)
        client = TestClient(main.app)
        response = client.post(
            "/api/hermes-tools/portfolio-research/prepare", json=body
        )
        assert response.status_code == 404
