import pytest
from fastapi.testclient import TestClient

from gfagent.config import Settings
from gfagent.main import create_app

from .conftest import AUTH, SECRET


def _app():
    return create_app(Settings(secret=SECRET))  # type: ignore[call-arg]


def test_health_returns_ok_and_nothing_else() -> None:
    response = TestClient(_app()).get("/v1/health")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {"status": "ok"}


def test_the_schema_lists_exactly_the_health_route_and_the_command_route() -> None:
    # Orchestrator agent contract §1: every command is POST /v1/commands/{command}, and the
    # one route that is not a command is GET /v1/health.
    paths = _app().openapi()["paths"]
    assert {path: set(operations) for path, operations in paths.items()} == {
        "/v1/health": {"get"},
        "/v1/commands/{command}": {"post"},
    }


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_the_framework_serves_no_documentation_route(path: str) -> None:
    # The surface is the contract's and nothing the framework adds on its own. Sent with the
    # secret: without it every path but health answers 401 and would hide a served route.
    assert TestClient(_app()).get(path, headers=AUTH).status_code == 404


def test_the_app_starts_and_stops_with_its_gates_in_front_of_it() -> None:
    # The lifespan is not an HTTP request: the authentication gate and the request-id
    # middleware pass it straight through.
    with TestClient(_app()) as client:
        assert client.get("/v1/health").status_code == 200
