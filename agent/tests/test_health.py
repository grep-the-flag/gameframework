import pytest
from fastapi.testclient import TestClient

from gfagent.main import create_app


def test_health_returns_ok_and_nothing_else() -> None:
    response = TestClient(create_app()).get("/v1/health")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {"status": "ok"}


def test_the_schema_lists_exactly_the_health_route() -> None:
    # Orchestrator agent contract §1: the one route that is not a command is
    # GET /v1/health, and the skeleton carries no command route yet.
    paths = create_app().openapi()["paths"]
    assert {path: set(operations) for path, operations in paths.items()} == {"/v1/health": {"get"}}


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_the_framework_serves_no_documentation_route(path: str) -> None:
    # The surface is the contract's and nothing the framework adds on its own.
    assert TestClient(create_app()).get(path).status_code == 404
