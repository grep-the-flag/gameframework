"""M3-Task-Plan.md Task 12 Step 2: the H3 fake minigame app is faithful to SDK contract §4.

The fake is what every provision test of this task stands on, so what it claims is bound here, one
rule per case: a handler test that passes against an app more lenient than the contract would pass
against a handler that is wrong. Nothing here says anything about the framework's own code.
"""

import uuid
from typing import Any

import httpx
import pytest

from ..fixtures.minigame_app import FakeMinigame

TOKEN = "t" * 43
TEAM = str(uuid.uuid4())
USER = str(uuid.uuid4())
BEARER = {"Authorization": f"Bearer {TOKEN}"}
BASE = "http://gf-x-main:8000/internal"


def _body(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "team_id": TEAM,
        "team_handle": "team-9e0d42",
        "players": [{"user_id": USER, "handle": "p-3f1a8c"}],
        "rewards": {"flag": {"type": "token", "direction": "produces", "value": "ABC"}},
    }
    body.update(overrides)
    return body


@pytest.fixture
def game() -> FakeMinigame:
    return FakeMinigame(TOKEN)


def _provision(
    game: FakeMinigame, body: Any = None, headers: dict[str, str] | None = None
) -> httpx.Response:
    with game.client() as client:
        return client.post(
            f"{BASE}/provision",
            json=_body() if body is None else body,
            headers=BEARER if headers is None else headers,
        )


def _status(game: FakeMinigame, team_id: str | None = TEAM) -> httpx.Response:
    with game.client() as client:
        params = {} if team_id is None else {"team_id": team_id}
        return client.get(f"{BASE}/status", params=params, headers=BEARER)


# --------------------------------------------------------------- §4.1 the bearer token


@pytest.mark.parametrize("endpoint", ["provision", "status", "teardown"])
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong"},
        {"Authorization": f"Basic {TOKEN}"},
        {"Authorization": f"bearer {TOKEN}"},
        {"Authorization": "Bearer "},
    ],
    ids=["absent", "wrong", "other-scheme", "lowercase-scheme", "empty"],
)
def test_a_missing_or_wrong_token_is_401_with_no_detail(
    game: FakeMinigame, endpoint: str, headers: dict[str, str]
) -> None:
    with game.client() as client:
        method = "GET" if endpoint == "status" else "POST"
        response = client.request(method, f"{BASE}/{endpoint}", json=_body(), headers=headers)

    assert response.status_code == 401
    assert response.content == b""
    assert game.teams == {}  # and nothing was done


def test_the_token_is_compared_with_its_trailing_whitespace_stripped() -> None:
    game = FakeMinigame(TOKEN + "\n")

    assert _provision(game).status_code == 202


def test_health_asks_for_no_token_and_answers_only_a_status(game: FakeMinigame) -> None:
    with game.client() as client:
        response = client.get(f"{BASE}/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_the_identity_headers_are_never_read_on_a_lifecycle_path(game: FakeMinigame) -> None:
    forged = {**BEARER, "X-Team-Id": str(uuid.uuid4()), "X-User-Id": str(uuid.uuid4())}

    _provision(game, headers=forged)

    assert set(game.teams) == {TEAM}


# --------------------------------------------------------------- §4.3 provision


def test_provision_accepts_with_202_and_the_only_state_it_carries(game: FakeMinigame) -> None:
    response = _provision(game)

    assert response.status_code == 202
    assert response.json() == {"state": "provisioning"}


_FLAG = {"type": "token", "direction": "produces", "value": "A"}


@pytest.mark.parametrize(
    "body",
    [
        _body(team_id="not-a-uuid"),
        _body(team_handle=""),
        _body(players="nobody"),
        _body(players=[{"user_id": "x", "handle": "p-3f1a8c"}]),
        _body(players=[{"user_id": USER, "handle": "P-UPPER"}]),
        _body(rewards=[]),
        _body(rewards={"flag": {**_FLAG, "type": "secret"}}),
        _body(rewards={"flag": {**_FLAG, "direction": "sideways"}}),
        _body(rewards={"flag": {"type": "token", "direction": "produces"}}),
        [],
    ],
    ids=[
        "team-id",
        "team-handle",
        "players-type",
        "user-id",
        "handle",
        "rewards-type",
        "reward-type",
        "reward-direction",
        "reward-value",
        "not-an-object",
    ],
)
def test_a_malformed_payload_is_400(game: FakeMinigame, body: object) -> None:
    assert _provision(game, body=body).status_code == 400


def test_a_callback_game_refuses_a_payload_without_its_callback() -> None:
    game = FakeMinigame(TOKEN, solve_mode="callback")

    assert _provision(game).status_code == 400
    callback = {"url": "http://callback.x/api/v1/callback/solved", "token": "j"}
    assert _provision(game, body=_body(callback=callback)).status_code == 202


def test_a_repeat_provision_converges_and_never_duplicates(game: FakeMinigame) -> None:
    other = str(uuid.uuid4())
    _provision(game)
    first = list(game.teams[TEAM].created)

    again = _provision(game)
    assert again.status_code == 202
    assert game.teams[TEAM].created == first

    # The payload in front of it, not the first one: a second player is created, the first left.
    grown = _body(
        players=[
            {"user_id": USER, "handle": "p-3f1a8c"},
            {"user_id": other, "handle": "p-aaaaaa"},
        ]
    )
    _provision(game, body=grown)
    assert game.teams[TEAM].created == [*first, f"player:{other}"]


# --------------------------------------------------------------- §4.4 status


def test_status_answers_the_team_and_404s_for_an_unknown_one(game: FakeMinigame) -> None:
    _provision(game)

    known = _status(game)
    unknown = _status(game, str(uuid.uuid4()))

    assert known.status_code == 200
    assert known.json() == {"team_id": TEAM, "state": "ready"}
    assert unknown.status_code == 404


def test_status_without_a_team_is_the_instance_summary(game: FakeMinigame) -> None:
    empty = _status(game, None)
    _provision(game)
    held = _status(game, None)

    assert empty.json() == {"state": "ok", "teams": []}
    assert held.json() == {"state": "ok", "teams": [{"team_id": TEAM, "state": "ready"}]}


def test_status_polls_answer_provisioning_until_the_scripted_number_have_passed(
    game: FakeMinigame,
) -> None:
    game.polls_before_ready = 2
    _provision(game)

    states = [_status(game).json()["state"] for _ in range(3)]

    assert states == ["provisioning", "provisioning", "ready"]


def test_a_queued_status_answers_ahead_of_the_team_with_its_detail(game: FakeMinigame) -> None:
    _provision(game)
    game.queue_status("error", {"reason": "no disk"})

    first, second = _status(game).json(), _status(game).json()

    assert first == {"team_id": TEAM, "state": "error", "detail": {"reason": "no disk"}}
    assert second == {"team_id": TEAM, "state": "ready"}


def _listed(game: FakeMinigame) -> list[dict[str, str]]:
    teams: list[dict[str, str]] = _status(game, None).json()["teams"]
    return teams


def test_a_failed_team_stays_error_on_both_statuses_until_it_is_provisioned_again(
    game: FakeMinigame,
) -> None:
    _provision(game)
    game.fail(TEAM)

    # Reads do not consume it, unlike a queued status, and the instance summary lists it too.
    assert _status(game).json() == {"team_id": TEAM, "state": "error"}
    assert _status(game).json() == {"team_id": TEAM, "state": "error"}
    assert _listed(game) == [{"team_id": TEAM, "state": "error"}]

    assert _provision(game).status_code == 202  # the repeat provision converges on the payload ...

    assert _status(game).json() == {"team_id": TEAM, "state": "ready"}  # ... and clears the failure
    assert _listed(game) == [{"team_id": TEAM, "state": "ready"}]


def test_a_provision_the_game_refuses_does_not_clear_a_failed_team(game: FakeMinigame) -> None:
    _provision(game)
    game.fail(TEAM)

    assert _provision(game, body=_body(team_handle="")).status_code == 400

    assert _status(game).json()["state"] == "error"


def test_only_a_team_the_instance_holds_can_be_failed(game: FakeMinigame) -> None:
    with pytest.raises(KeyError):
        game.fail(TEAM)


def test_a_forgotten_team_is_404_on_status(game: FakeMinigame) -> None:
    _provision(game)
    game.forget(TEAM)

    assert _status(game).status_code == 404


def test_a_malformed_team_id_on_status_is_400(game: FakeMinigame) -> None:
    assert _status(game, "nope").status_code == 400


# --------------------------------------------------------------- §4.5 teardown


def test_teardown_is_200_removed_whether_or_not_the_team_was_there(game: FakeMinigame) -> None:
    _provision(game)
    with game.client() as client:
        first = client.post(f"{BASE}/teardown", json={"team_id": TEAM}, headers=BEARER)
        second = client.post(f"{BASE}/teardown", json={"team_id": TEAM}, headers=BEARER)

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json() == {"state": "removed"}
    assert game.teams == {}


def test_teardown_of_a_malformed_body_is_400(game: FakeMinigame) -> None:
    with game.client() as client:
        response = client.post(f"{BASE}/teardown", json={"team_id": "x"}, headers=BEARER)

    assert response.status_code == 400


# --------------------------------------------------------------- the knobs


@pytest.mark.parametrize("status", [400, 401, 404, 409, 422, 500, 502, 503])
def test_respond_scripts_any_status_of_the_retry_table(game: FakeMinigame, status: int) -> None:
    game.respond("provision", status)

    scripted = _provision(game)
    assert scripted.status_code == status
    assert game.teams == {}  # the scripted call did nothing

    assert _provision(game).status_code == 202  # one call, as scripted, and then the app itself


@pytest.mark.parametrize(
    ("kind", "error"),
    [("timeout", httpx.TimeoutException), ("refused", httpx.ConnectError)],
)
def test_a_transport_fault_ends_the_call_before_the_app(
    game: FakeMinigame, kind: Any, error: type[Exception]
) -> None:
    game.transport_fault("provision", kind)

    with pytest.raises(error):
        _provision(game)
    assert game.calls == []

    assert _provision(game).status_code == 202


def test_every_call_that_reaches_the_app_is_recorded_with_its_host(game: FakeMinigame) -> None:
    _provision(game)

    [call] = game.calls_to("provision")
    assert call.host == "gf-x-main:8000"
    assert call.headers["authorization"] == f"Bearer {TOKEN}"
    assert call.body == _body()
    assert call.status == 202
