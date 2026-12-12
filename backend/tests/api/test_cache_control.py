"""api-surface.md §1, "Caching": every `/api/v1` response carries `Cache-Control: no-store`, set
once for the whole surface and not per route — the API is authenticated and some answers carry
credentials (the team's loot, §2.7), and a route that forgot the header would be the one that
leaked.

The cases are chosen so that no single route's own code could be what provides the header: a public
success, problem bodies the framework raises and the route raises, the one response that carries
credentials, and the unhandled `500` that is answered outside the middleware stack.
"""

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from gameframework.config import get_settings
from gameframework.db.models.play import TeamChallengeState
from gameframework.db.models.runs import RunStatus
from gameframework.main import app
from gameframework.services.passwords import hash_password
from gameframework.services.rewards import generate_reward

from ..conftest import (
    make_challenge,
    make_event_definition,
    make_event_run,
    make_participation,
    make_reward_definition,
    make_team,
    make_team_challenge,
    make_user,
)

NO_STORE = "no-store"


def test_a_public_success_carries_no_store(client: TestClient) -> None:
    response = client.get("/api/v1/info")

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == NO_STORE


def test_a_problem_a_route_raises_carries_no_store(client: TestClient) -> None:
    client.cookies.clear()

    response = client.get("/api/v1/me/team/rewards")

    assert response.status_code == 401, response.text
    assert response.headers["cache-control"] == NO_STORE


def test_a_problem_the_framework_raises_carries_no_store(client: TestClient) -> None:
    response = client.get(f"/api/v1/{uuid.uuid4().hex}")

    assert response.status_code == 404, response.text
    assert response.json()["code"] == "route_not_found"
    assert response.headers["cache-control"] == NO_STORE


def test_the_loot_response_carries_no_store(client: TestClient, db_session: Session) -> None:
    definition = make_event_definition(db_session)
    run = make_event_run(db_session, definition, status=RunStatus.running)
    username = f"player-{uuid.uuid4().hex[:10]}"
    player = make_user(db_session, username=username, password_hash=hash_password(username))
    team = make_team(db_session, run)
    make_participation(db_session, user=player, run=run, team_id=team.id)
    challenge = make_challenge(db_session, definition)
    make_team_challenge(db_session, team, challenge, state=TeamChallengeState.solved)
    reward = make_reward_definition(db_session, challenge, name="flag")
    token = generate_reward(db_session, run, team, reward, get_settings())["token"]
    db_session.commit()
    login = client.post("/api/v1/auth/login", json={"username": username, "password": username})
    assert login.status_code == 200, login.text

    response = client.get("/api/v1/me/team/rewards")

    assert response.status_code == 200, response.text
    assert token in response.text  # the response under test is the one that carries a credential
    assert response.headers["cache-control"] == NO_STORE


@pytest.mark.usefixtures("client")
def test_an_unhandled_exception_carries_no_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answered by Starlette's outermost `ServerErrorMiddleware`, outside every middleware this
    application adds, so the header has to be on that response by its own means. The shared
    `client` fixture is requested for what it installs, the database override the lifespan of the
    client built here runs under; that client is its own only because it must not re-raise."""

    def raising(_name: str) -> str:
        raise RuntimeError("boom")

    monkeypatch.setattr("gameframework.api.info.version", raising)
    with TestClient(
        app,
        base_url="https://app.event.example.com",
        client=("127.0.0.1", 50000),
        raise_server_exceptions=False,
    ) as own_client:
        response = own_client.get("/api/v1/info")

    assert response.status_code == 500, response.text
    assert response.json()["code"] == "internal_error"
    assert response.headers["cache-control"] == NO_STORE


def test_a_response_outside_the_api_surface_is_not_given_the_header(client: TestClient) -> None:
    response = client.get(f"/{uuid.uuid4().hex}")

    assert response.status_code == 404, response.text
    assert "cache-control" not in response.headers
