"""M3-Task-Plan.md Task 13 Step 3: `POST /api/v1/callback/solved` (api-surface.md §2.9; SDK
contract §5.2, §5.3). The route runs the ordered checks — the verifier's three, then already
solved, the run, the challenge, the solve — and answers `200 {"state": "solved"}` for a solve and
for every replay of one.

No session and no cookie: the token is the credential. CSRF is a dependency of the session
pipeline in this codebase, not a middleware with an exemption list, so the route has nothing to
be exempted from and the tests bind both sides of that: the callback is served with a session
cookie and a forged CSRF header beside it, and the neighbouring mutating route, on the same
client, is still refused for the same header.
"""

import logging
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from gameframework.config import Settings, get_settings
from gameframework.db.models.authoring import ScoringMode
from gameframework.db.models.identity import Role
from gameframework.db.models.play import ScoreEntry, TeamChallenge, TeamChallengeState
from gameframework.db.models.runs import EventRun, RunStatus
from gameframework.db.models.runtime import SolveMode
from gameframework.main import app
from gameframework.services import solve as solve_service

from ..provisioning.conftest import World, login
from .conftest import MakeSolveWorld, add_team, token_for

State = TeamChallengeState
PATH = "/api/v1/callback/solved"
ACKNOWLEDGEMENT = {"state": "solved"}
PROBLEM_MEMBERS = {"type", "title", "status", "code", "request_id"}


@pytest.fixture
def serve(monkeypatch: pytest.MonkeyPatch) -> Callable[[World], None]:
    """The world's settings are the app's: its data directory holds the key the tokens are signed
    under."""

    def settings_of(world: World) -> None:
        def override() -> Settings:
            return world.settings

        monkeypatch.setitem(app.dependency_overrides, get_settings, override)

    return settings_of


@pytest.fixture
def world_and_client(
    raw_client: TestClient, make_solve_world: MakeSolveWorld, serve: Callable[[World], None]
) -> Iterator[Callable[..., tuple[World, TestClient]]]:
    def build(**kwargs: Any) -> tuple[World, TestClient]:
        world = make_solve_world(**kwargs)
        serve(world)
        return world, raw_client

    yield build


Build = Callable[..., tuple[World, TestClient]]


def _post(client: TestClient, token: str) -> httpx.Response:
    return client.post(PATH, json={"token": token})


def _awards(world: World) -> list[ScoreEntry]:
    return list(
        world.db.execute(select(ScoreEntry).where(ScoreEntry.team_id == world.team.id)).scalars()
    )


def _refresh(world: World) -> None:
    world.db.refresh(world.row)
    world.db.refresh(world.run)


# =============================================================== a solve


def test_a_valid_callback_solves_and_answers_the_acknowledgement(
    world_and_client: Build,
) -> None:
    world, client = world_and_client()
    world.challenge.points = 37
    add_team(world)  # a second team keeps the run open
    world.db.commit()

    response = _post(client, token_for(world))

    assert response.status_code == 200, response.text
    assert response.json() == ACKNOWLEDGEMENT
    _refresh(world)
    assert world.row.state is State.solved
    assert world.row.solved_by_user_id is None
    [award] = _awards(world)
    assert award.points_delta == 37


def test_a_challenge_worth_zero_points_is_solved_with_no_ledger_entry(
    world_and_client: Build,
) -> None:
    """data-model.md §3.14: the award is written only when it would move something, and the
    ledger refuses a zero delta. The solve is a solve all the same."""
    world, client = world_and_client()
    world.challenge.points = 0
    add_team(world)
    world.db.commit()

    response = _post(client, token_for(world))

    assert response.status_code == 200, response.text
    assert response.json() == ACKNOWLEDGEMENT
    assert _awards(world) == []
    _refresh(world)
    assert world.row.state is State.solved


def test_a_casual_run_solves_with_no_ledger_entry(world_and_client: Build) -> None:
    world, client = world_and_client(scoring_mode=ScoringMode.casual)
    assert world.challenge.points > 0  # the points are there; the run does not score them
    add_team(world)

    response = _post(client, token_for(world))

    assert response.status_code == 200, response.text
    assert _awards(world) == []
    _refresh(world)
    assert world.row.state is State.solved


def test_the_final_solve_of_a_casual_run_finishes_it(world_and_client: Build) -> None:
    world, client = world_and_client(scoring_mode=ScoringMode.casual)

    assert _post(client, token_for(world)).status_code == 200

    _refresh(world)
    assert world.run.status is RunStatus.finished
    assert _awards(world) == []


def test_the_final_solve_through_the_route_finishes_the_run(world_and_client: Build) -> None:
    world, client = world_and_client()

    assert _post(client, token_for(world)).status_code == 200

    _refresh(world)
    assert world.run.status is RunStatus.finished


def test_the_route_needs_no_session_cookie_and_no_csrf_token(world_and_client: Build) -> None:
    world, client = world_and_client()
    assert not client.cookies

    response = _post(client, token_for(world))

    assert response.status_code == 200


def test_a_body_without_a_token_is_a_request_error(world_and_client: Build) -> None:
    _world, client = world_and_client()

    response = client.post(PATH, json={})

    assert response.status_code == 422
    assert response.json()["code"] == "request_invalid"


# =============================================================== a replay


def test_a_replay_is_the_same_200_and_no_second_award(world_and_client: Build) -> None:
    world, client = world_and_client()
    world.challenge.points = 37
    add_team(world)
    world.db.commit()
    token = token_for(world)
    first = _post(client, token)

    second = _post(client, token)

    assert (first.status_code, second.status_code) == (200, 200)
    assert second.json() == first.json() == ACKNOWLEDGEMENT
    # against the award the solve ought to have written: one entry, of the challenge's points
    [award] = _awards(world)
    assert award.points_delta == 37


def test_a_replay_after_the_final_solve_finished_the_run_is_still_acknowledged(
    world_and_client: Build,
) -> None:
    world, client = world_and_client()
    token = token_for(world)
    assert _post(client, token).status_code == 200
    _refresh(world)
    assert world.run.status is RunStatus.finished  # the lost response's run is over

    replay = _post(client, token)

    assert replay.status_code == 200
    assert replay.json() == ACKNOWLEDGEMENT
    assert len(_awards(world)) == 1


def test_a_replay_while_the_run_is_paused_is_acknowledged_before_the_status_is_read(
    world_and_client: Build,
) -> None:
    world, client = world_and_client()
    add_team(world)
    token = token_for(world)
    assert _post(client, token).status_code == 200
    world.run.status = RunStatus.paused
    world.db.commit()

    replay = _post(client, token)

    assert replay.status_code == 200
    assert replay.json() == ACKNOWLEDGEMENT


# =============================================================== the run and the challenge


def test_a_paused_run_answers_503_run_paused_and_writes_nothing(world_and_client: Build) -> None:
    world, client = world_and_client(run_status=RunStatus.paused)

    response = _post(client, token_for(world))

    assert response.status_code == 503
    assert response.json()["code"] == "run_paused"
    _refresh(world)
    assert world.row.state is State.active
    assert _awards(world) == []


@pytest.mark.parametrize("status", [RunStatus.created, RunStatus.finished])
def test_any_other_status_answers_409_run_not_running_with_the_status(
    world_and_client: Build, status: RunStatus
) -> None:
    world, client = world_and_client(run_status=status)

    response = _post(client, token_for(world))

    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "run_not_running"
    assert body["run_status"] == status.value
    assert body["status"] == 409  # the HTTP status is not overwritten by the extension
    assert _awards(world) == []


@pytest.mark.parametrize("state", [State.provisioning, State.provision_failed])
def test_a_row_that_is_not_active_answers_409_challenge_not_active(
    world_and_client: Build, state: TeamChallengeState
) -> None:
    world, client = world_and_client(row_state=state)

    response = _post(client, token_for(world))

    assert response.status_code == 409
    assert response.json()["code"] == "challenge_not_active"
    assert _awards(world) == []
    _refresh(world)
    assert world.row.state is state


def test_the_run_is_judged_before_the_challenge(world_and_client: Build) -> None:
    world, client = world_and_client(run_status=RunStatus.paused, row_state=State.provisioning)

    response = _post(client, token_for(world))

    assert response.status_code == 503
    assert response.json()["code"] == "run_paused"


def test_already_solved_is_judged_before_the_run_whatever_its_status(
    world_and_client: Build,
) -> None:
    """A solved row of a finished run: the acknowledgement, not `run_not_running`."""
    world, client = world_and_client(row_state=State.solved, run_status=RunStatus.finished)

    response = _post(client, token_for(world))

    assert response.status_code == 200
    assert response.json() == ACKNOWLEDGEMENT


# =============================================================== the token: 401 and 409


def _expired(world: World) -> str:
    return token_for(world, exp=int(datetime.now(UTC).timestamp()) - 1)


def _wrong_minigame(world: World) -> str:
    return token_for(world, minigame_id="another-game")


def _earlier_attempt(world: World) -> str:
    return token_for(world, jti="3f2504e0-4f89-41d3-9a0c-0305e82c3301")


def _not_a_token(world: World) -> str:
    return "not a token"


def _forged(world: World) -> str:
    return token_for(world).rsplit(".", 1)[0] + ".forged"


@pytest.mark.parametrize(
    "make_token",
    [_forged, _expired, _wrong_minigame, _earlier_attempt, _not_a_token],
    ids=["forged", "expired", "wrong-minigame", "earlier-attempt", "not-a-token"],
)
def test_a_token_the_framework_cannot_honour_is_401_with_the_code_and_nothing_else(
    world_and_client: Build, make_token: Callable[[World], str]
) -> None:
    world, client = world_and_client()

    response = _post(client, make_token(world))

    assert response.status_code == 401
    body = response.json()
    assert set(body) == PROBLEM_MEMBERS  # no detail, no fields, no extension
    assert body["code"] == "callback_token_invalid"
    assert _awards(world) == []
    _refresh(world)
    assert world.row.state is State.active


def test_every_failing_check_of_the_token_answers_one_and_the_same_body(
    world_and_client: Build,
) -> None:
    world, client = world_and_client()
    bodies = []
    for make_token in (_forged, _expired, _wrong_minigame, _earlier_attempt):
        body = _post(client, make_token(world)).json()
        body.pop("request_id")
        bodies.append(body)

    assert all(body == bodies[0] for body in bodies)


def test_a_valid_token_for_a_flag_challenge_is_409_solve_mode_mismatch(
    world_and_client: Build,
) -> None:
    world, client = world_and_client(solve_mode="flag")

    response = _post(client, token_for(world))

    assert response.status_code == 409
    assert response.json()["code"] == "solve_mode_mismatch"
    assert _awards(world) == []


# =============================================================== the checks again, after the locks


def _race(monkeypatch: pytest.MonkeyPatch, change: Callable[[Any], None]) -> None:
    """What happens in another transaction between the route's read and the solve's locks: the
    change is made in the database behind the caller's objects, and the real solve then runs."""
    real = solve_service.solve_challenge

    def raced(db: Any, run: Any, team: Any, challenge: Any, **kwargs: Any) -> Any:
        change(db)
        return real(db, run, team, challenge, **kwargs)

    monkeypatch.setattr("gameframework.api.callback.solve_challenge", raced)


def test_a_row_solved_between_the_read_and_the_lock_answers_the_acknowledgement(
    world_and_client: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route has read the row `active`; before its locks, another transaction solved it. What
    the locks find is the acknowledgement of a solve that has happened, never an error."""
    world, client = world_and_client()
    add_team(world)
    _race(
        monkeypatch,
        lambda db: db.execute(
            update(TeamChallenge)
            .where(TeamChallenge.team_id == world.team.id)
            .values(state=State.solved, solved_at=datetime.now(UTC))
            .execution_options(synchronize_session=False)
        ),
    )

    response = _post(client, token_for(world))

    assert response.status_code == 200
    assert response.json() == ACKNOWLEDGEMENT
    assert _awards(world) == []  # the other transaction's solve is the one that counts


def test_a_run_paused_between_the_read_and_the_lock_answers_503(
    world_and_client: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, client = world_and_client()
    _race(
        monkeypatch,
        lambda db: db.execute(
            update(EventRun)
            .where(EventRun.id == world.run.id)
            .values(status=RunStatus.paused)
            .execution_options(synchronize_session=False)
        ),
    )

    response = _post(client, token_for(world))

    assert response.status_code == 503
    assert response.json()["code"] == "run_paused"
    assert _awards(world) == []


def test_a_challenge_that_left_active_between_the_read_and_the_lock_answers_409(
    world_and_client: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, client = world_and_client()
    _race(
        monkeypatch,
        lambda db: db.execute(
            update(TeamChallenge)
            .where(TeamChallenge.team_id == world.team.id)
            .values(state=State.provision_failed)
            .execution_options(synchronize_session=False)
        ),
    )

    response = _post(client, token_for(world))

    assert response.status_code == 409
    assert response.json()["code"] == "challenge_not_active"
    assert _awards(world) == []


# =============================================================== CSRF: this path and no other


def test_the_route_is_served_with_a_session_and_a_forged_csrf_header_beside_it(
    client: TestClient, make_solve_world: MakeSolveWorld, serve: Callable[[World], None]
) -> None:
    world = make_solve_world()
    serve(world)
    login(client, world.db, Role.admin)

    response = client.post(
        PATH, json={"token": token_for(world)}, headers={"X-CSRF-Token": "forged"}
    )

    assert response.status_code == 200


def test_the_neighbouring_mutating_route_is_still_refused_for_the_same_header(
    client: TestClient, make_solve_world: MakeSolveWorld
) -> None:
    world = make_solve_world()
    login(client, world.db, Role.admin)

    response = client.post(
        f"/api/v1/runs/{world.run.id}/transition",
        json={"action": "pause"},
        headers={"X-CSRF-Token": "forged"},
    )

    assert response.status_code == 403
    assert response.json()["code"] == "csrf_token_invalid"


def test_the_route_answers_only_post(world_and_client: Build) -> None:
    _world, client = world_and_client()

    assert client.get(PATH).status_code == 405
    assert client.put(PATH, json={"token": "x"}).status_code == 405


# =============================================================== no token in any log line


Operation = Callable[[World, TestClient], tuple[httpx.Response, str]]


def _first_solve(world: World, client: TestClient) -> tuple[httpx.Response, str]:
    token = token_for(world)
    return _post(client, token), token


def _replay(world: World, client: TestClient) -> tuple[httpx.Response, str]:
    add_team(world)
    token = token_for(world)
    _post(client, token)
    return _post(client, token), token


def _forged_token(world: World, client: TestClient) -> tuple[httpx.Response, str]:
    token = _forged(world)
    return _post(client, token), token


def _mismatch(world: World, client: TestClient) -> tuple[httpx.Response, str]:
    world.instance.solve_mode = SolveMode.flag
    world.db.commit()
    token = token_for(world)
    return _post(client, token), token


def _paused(world: World, client: TestClient) -> tuple[httpx.Response, str]:
    world.run.status = RunStatus.paused
    world.db.commit()
    token = token_for(world)
    return _post(client, token), token


def _earlier(world: World, client: TestClient) -> tuple[httpx.Response, str]:
    token = _earlier_attempt(world)
    return _post(client, token), token


@pytest.mark.parametrize(
    "operation",
    [_first_solve, _replay, _forged_token, _mismatch, _paused, _earlier],
    ids=["solve", "replay", "forged", "flag-mismatch", "paused", "earlier-attempt"],
)
def test_no_token_or_segment_reaches_a_log_line_or_a_response_in_any_operation(
    world_and_client: Build,
    caplog: pytest.LogCaptureFixture,
    operation: Operation,
) -> None:
    world, client = world_and_client()
    caplog.set_level(logging.DEBUG)

    response, token = operation(world, client)

    header, payload, signature = token.split(".")
    for label, value in {
        "token": token,
        "header": header,
        "payload": payload,
        "signature": signature,
    }.items():
        assert value not in caplog.text, f"the {label} reached a log line"
        assert value not in response.text, f"the {label} was echoed in the response"
