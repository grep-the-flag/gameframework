"""M3-Task-Plan.md Task 16: `GET /api/v1/me/team/rewards` (api-surface.md §2.7, §2.17;
data-model.md §3.13; SDK contract §6) — the one read path of the vault: the produced values of the
challenges the session's own team has solved, and nothing else.

Every absent-by-construction case is its own test, and each one is arranged so that a route which
did not leave the thing out would show it: an unsolved challenge whose value is *in the vault*, a
rival team that holds a distinct value for the same reward definition, a reward type whose two
projections differ, a query parameter that names the other team. A test that only checked what is
present would pass against a route that serves everything.
"""

import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from gameframework.config import get_settings
from gameframework.db.models.authoring import (
    Challenge,
    EventDefinition,
    RewardDefinition,
    RewardType,
)
from gameframework.db.models.feedback import AuditLog
from gameframework.db.models.identity import Role, User
from gameframework.db.models.play import TeamChallenge, TeamChallengeState
from gameframework.db.models.runs import EventRun, RunStatus, Team
from gameframework.main import app
from gameframework.services.passwords import hash_password
from gameframework.services.rewards import Value, generate_reward
from gameframework.services.solve import SolveOutcome, solve_challenge

from ..conftest import (
    make_challenge,
    make_event_definition,
    make_event_run,
    make_participation,
    make_reward_definition,
    make_team,
    make_team_challenge,
    make_user,
    sign_in_directly,
)
from ..leaks import closed, holds

PATH = "/api/v1/me/team/rewards"
SOLVED = TeamChallengeState.solved
PROBLEM_MEMBERS = {"type", "title", "status", "code", "request_id"}
STAFF_PASSWORD = "Staff-Passw0rd!"


def _account(db: Session, prefix: str = "player") -> User:
    """A player account that can log in: the initial password is the username."""
    username = f"{prefix}-{uuid.uuid4().hex[:10]}"
    return make_user(db, username=username, password_hash=hash_password(username))


def _player(db: Session, run: EventRun, team: Team | None) -> User:
    """A participant of `team` — of no team when `team` is `None` — who can log in."""
    user = _account(db)
    make_participation(db, user=user, run=run, team_id=None if team is None else team.id)
    return user


def _staff(db: Session, role: Role) -> User:
    return make_user(
        db, role=role, password_hash=hash_password(STAFF_PASSWORD), must_change_password=False
    )


def _login(client: TestClient, user: User, password: str | None = None) -> None:
    client.cookies.clear()
    response = client.post(
        "/api/v1/auth/login",
        json={"username": user.username, "password": password or user.username},
    )
    assert response.status_code == 200, response.text


def _read(client: TestClient, **params: str) -> httpx.Response:
    return client.get(PATH, params=params)


# What a failing test prints. The values here are the test database's, generated for the test, but
# the repository and its CI logs are public: a failure shows an answer's status and its body closed
# (`leaks.closed`), and never a value. The comparisons are made on locals first, since pytest
# prints the arguments of a call inside a failed `assert`.


def _safe(response: httpx.Response) -> str:
    try:
        body = closed(response.json())
    except ValueError:
        body = "<not JSON>"
    return f"{response.status_code} {body}"


def _answered(response: httpx.Response, status: int) -> None:
    assert response.status_code == status, _safe(response)


def _serves(response: httpx.Response, reader: User, items: list[dict[str, Any]]) -> None:
    """The answer is `200`, names `reader` as the caller and carries exactly `items`, compared
    closed."""
    _answered(response, 200)
    answered = closed(response.json())
    expected = closed({"user_id": str(reader.id), "items": items})
    assert answered == expected


def _shows(response: httpx.Response, secret: str) -> bool:
    return holds(response.json(), secret)


@dataclass
class Game:
    """A running run of one definition and two teams, each with a player who can log in; the first
    team's captain can too. Rewards are added with `earn`/`hold`, the two places a value is
    written."""

    db: Session
    definition: EventDefinition
    run: EventRun
    team: Team
    rival: Team
    captain: User
    player: User
    rival_player: User
    challenges: list[Challenge] = field(default_factory=list)

    def earn(
        self,
        name: str,
        reward_type: RewardType = RewardType.token,
        *,
        state: TeamChallengeState = SOLVED,
        challenge: Challenge | None = None,
    ) -> tuple[Challenge, RewardDefinition, Value]:
        """A challenge producing reward `name`, in `state` for the team, whose value for it is in
        the vault whatever the state is — generation happens at start, not at solve."""
        if challenge is None:
            challenge = make_challenge(self.db, self.definition, order_num=len(self.challenges) + 1)
            self.challenges.append(challenge)
        reward = make_reward_definition(self.db, challenge, name=name, type=reward_type)
        if self.db.get(TeamChallenge, (self.team.id, challenge.id)) is None:
            make_team_challenge(self.db, self.team, challenge, state=state)
        value = generate_reward(self.db, self.run, self.team, reward, get_settings())
        self.db.commit()
        return challenge, reward, value

    def hold(
        self, reward: RewardDefinition, team: Team, state: TeamChallengeState = SOLVED
    ) -> Value:
        """`team`'s own row, in `state`, for the challenge `reward` is produced by, and its own
        value of it."""
        challenge = self.db.get(Challenge, reward.producer_challenge_id)
        assert challenge is not None
        make_team_challenge(self.db, team, challenge, state=state)
        value = generate_reward(self.db, self.run, team, reward, get_settings())
        self.db.commit()
        return value

    def set_status(self, status: RunStatus) -> None:
        self.run.status = status
        self.db.commit()

    def audit_rows(self) -> int:
        return self.db.execute(select(func.count()).select_from(AuditLog)).scalar_one()


@pytest.fixture
def game(db_session: Session) -> Game:
    definition = make_event_definition(db_session)
    run = make_event_run(db_session, definition, status=RunStatus.running)
    captain = _account(db_session, "captain")
    team = make_team(db_session, run, captain=captain)
    make_participation(db_session, user=captain, run=run, team_id=team.id)
    rival = make_team(db_session, run)
    return Game(
        db=db_session,
        definition=definition,
        run=run,
        team=team,
        rival=rival,
        captain=captain,
        player=_player(db_session, run, team),
        rival_player=_player(db_session, run, rival),
    )


def _item(challenge: Challenge, reward: RewardDefinition, value: Any) -> dict[str, Any]:
    return {
        "challenge_id": str(challenge.id),
        "name": reward.name,
        "type": reward.type.value,
        "value": value,
    }


# ====================================================================== what a team is served


@pytest.mark.parametrize("member", ["captain", "player"])
def test_every_member_reads_the_produced_values_after_a_solve(
    game: Game, client: TestClient, member: str
) -> None:
    challenge, reward, value = game.earn("flag")
    _login(client, getattr(game, member))

    response = _read(client)

    _serves(response, getattr(game, member), [_item(challenge, reward, value["token"])])


@pytest.mark.parametrize("status", [RunStatus.paused, RunStatus.finished])
def test_a_paused_or_finished_run_still_serves_the_loot(
    game: Game, client: TestClient, status: RunStatus
) -> None:
    challenge, reward, value = game.earn("flag")
    game.set_status(status)
    _login(client, game.player)

    response = _read(client)

    _serves(response, game.player, [_item(challenge, reward, value["token"])])


def test_a_run_finished_by_its_last_solve_serves_that_solves_loot(
    game: Game, client: TestClient
) -> None:
    """The loot of the solve that ends the run is the team's to read afterwards (api-surface.md
    §2.7, Q6): the challenge is `active` and its value is in the vault, nothing is served until the
    one solve path solves it, and that solve is what finishes the run — the test does not set the
    status itself, and shows it moved."""
    challenge, reward, value = game.earn("flag", state=TeamChallengeState.active)
    _login(client, game.player)
    _serves(_read(client), game.player, [])

    outcome = solve_challenge(game.db, game.run, game.team, challenge, solver=game.player)

    assert outcome is SolveOutcome.solved
    game.db.refresh(game.run)
    assert game.run.status is RunStatus.finished
    _serves(_read(client), game.player, [_item(challenge, reward, value["token"])])


def test_the_loot_of_every_solved_challenge_is_served_in_challenge_order(
    game: Game, client: TestClient
) -> None:
    second = game.earn("second")
    first = game.earn("first", challenge=make_challenge(game.db, game.definition, order_num=0))
    # One challenge producing two rewards: both are the team's loot, ordered by reward name.
    extra = game.earn("a-key", challenge=second[0])
    _login(client, game.player)

    response = _read(client)

    _serves(
        response,
        game.player,
        [
            _item(first[0], first[1], first[2]["token"]),
            _item(second[0], extra[1], extra[2]["token"]),
            _item(second[0], second[1], second[2]["token"]),
        ],
    )


def test_a_team_with_no_solved_challenge_is_served_an_empty_set(
    game: Game, client: TestClient
) -> None:
    _login(client, game.player)

    response = _read(client)

    _serves(response, game.player, [])


def test_a_solved_challenge_whose_value_is_not_in_the_vault_serves_nothing(
    game: Game, client: TestClient
) -> None:
    challenge = make_challenge(game.db, game.definition)
    make_reward_definition(game.db, challenge, name="ghost")
    make_team_challenge(game.db, game.team, challenge, state=SOLVED)
    _login(client, game.player)

    response = _read(client)

    _serves(response, game.player, [])


# ============================================================ absent by construction: unsolved


@pytest.mark.parametrize(
    "state", [s for s in TeamChallengeState if s is not SOLVED], ids=lambda s: s.value
)
def test_an_unsolved_challenges_value_is_absent_though_it_is_in_the_vault(
    game: Game, client: TestClient, state: TeamChallengeState
) -> None:
    solved_challenge, solved_reward, solved_value = game.earn("earned")
    _challenge, _reward, hidden = game.earn("unearned", state=state)
    distinct = hidden["token"] != solved_value["token"]
    assert distinct, "the two values must differ for the absence to mean anything"
    _login(client, game.player)

    response = _read(client)

    _serves(response, game.player, [_item(solved_challenge, solved_reward, solved_value["token"])])
    shown = _shows(response, hidden["token"])
    assert not shown, "the unearned value is in the answer"


# ================================================== absent by construction: consumer projection


def test_the_ssh_keypair_is_served_as_the_loot_it_is(game: Game, client: TestClient) -> None:
    challenge, reward, value = game.earn("door", RewardType.ssh_keypair)
    _login(client, game.player)

    response = _read(client)

    _serves(
        response,
        game.player,
        [
            _item(
                challenge,
                reward,
                {"private_key": value["private_key"], "public_key": value["public_key"]},
            )
        ],
    )


def test_the_password_is_served_without_its_hash_or_scheme(game: Game, client: TestClient) -> None:
    challenge, reward, value = game.earn("login", RewardType.password)
    _login(client, game.player)

    response = _read(client)

    _serves(response, game.player, [_item(challenge, reward, {"password": value["password"]})])
    hash_shown = _shows(response, value["password_hash"])  # the verifier a consumer is given
    scheme_shown = _shows(response, "sha512-crypt")
    assert not hash_shown
    assert not scheme_shown


def test_the_certificate_is_served_without_its_private_key(game: Game, client: TestClient) -> None:
    challenge, reward, value = game.earn("tls", RewardType.ssl_cert)
    _login(client, game.player)

    response = _read(client)

    served = holds(response.json(), value["private_key"])  # the one member only the consumer holds
    assert not served
    public = {"certificate": value["certificate"], "ca_certificate": value["ca_certificate"]}
    _serves(response, game.player, [_item(challenge, reward, public)])


# ======================================================== absent by construction: another team


def test_another_teams_session_is_served_an_empty_set_and_never_these_values(
    game: Game, client: TestClient
) -> None:
    _challenge, _reward, value = game.earn("flag")
    _login(client, game.rival_player)

    response = _read(client)

    _serves(response, game.rival_player, [])
    shown = _shows(response, value["token"])
    assert not shown, "another team's value is in the answer"


def test_two_teams_that_solved_the_same_challenge_are_each_served_their_own_value(
    game: Game, client: TestClient
) -> None:
    challenge, reward, mine = game.earn("flag")
    theirs = game.hold(reward, game.rival)
    distinct = theirs["token"] != mine["token"]
    assert distinct, "the two values must differ for the comparison to mean anything"

    _login(client, game.rival_player)
    rival_response = _read(client)
    _login(client, game.player)
    own_response = _read(client)

    _serves(rival_response, game.rival_player, [_item(challenge, reward, theirs["token"])])
    _serves(own_response, game.player, [_item(challenge, reward, mine["token"])])


def test_a_team_holding_its_own_value_for_a_challenge_only_another_team_solved_is_served_nothing(
    game: Game, client: TestClient
) -> None:
    """The challenge is solved — by the other team. This team has started it, so the vault holds its
    own value, and what is not hers to read is decided by her own row and not by the challenge."""
    challenge, reward, mine = game.earn("flag")
    theirs = game.hold(reward, game.rival, TeamChallengeState.active)
    distinct = theirs["token"] != mine["token"]
    assert distinct, "the two values must differ for the comparison to mean anything"

    _login(client, game.rival_player)
    rival_response = _read(client)
    _login(client, game.player)
    own_response = _read(client)

    _serves(rival_response, game.rival_player, [])
    shown = _shows(rival_response, theirs["token"])
    assert not shown, "the team's own unearned value is in the answer"
    _serves(own_response, game.player, [_item(challenge, reward, mine["token"])])


# ============================================================ absent by construction: a parameter


@pytest.mark.parametrize("parameter", ["team_id", "team", "team_handle", "captain_id"])
def test_no_query_parameter_selects_a_team(game: Game, client: TestClient, parameter: str) -> None:
    _challenge, _reward, value = game.earn("flag")
    _login(client, game.rival_player)
    names_the_first_team = {
        "team_id": str(game.team.id),
        "team": str(game.team.id),
        "team_handle": game.team.handle,
        "captain_id": str(game.captain.id),
    }

    response = _read(client, **{parameter: names_the_first_team[parameter]})

    _serves(response, game.rival_player, [])
    shown = _shows(response, value["token"])
    assert not shown, "the other team's value is in the answer"


def test_the_route_declares_no_parameter_and_no_path_id() -> None:
    operation = app.openapi()["paths"]["/api/v1/me/team/rewards"]["get"]

    assert operation.get("parameters", []) == []


# ======================================================================================= refusals


@pytest.mark.parametrize("role", [Role.admin, Role.gameadmin])
def test_a_staff_session_is_refused_role_denied(game: Game, client: TestClient, role: Role) -> None:
    _challenge, _reward, value = game.earn("flag")
    _login(client, _staff(game.db, role), STAFF_PASSWORD)

    response = _read(client)

    _answered(response, 403)
    assert response.json()["code"] == "role_denied"
    shown = _shows(response, value["token"])
    assert not shown, "the team's value is in the refusal"


def test_no_session_is_refused(game: Game, client: TestClient) -> None:
    game.earn("flag")
    client.cookies.clear()

    assert _read(client).status_code == 401


def test_a_created_run_is_refused_run_not_running(game: Game, client: TestClient) -> None:
    """The one status left that the loot is not readable in (api-surface.md §2.7, §2.17): the run
    has not started, so no team has earned anything."""
    _challenge, _reward, value = game.earn("flag")
    _login(client, game.player)
    game.set_status(RunStatus.created)

    response = _read(client)

    _answered(response, 409)
    body = response.json()
    assert body["code"] == "run_not_running"
    assert body["run_status"] == "created"
    assert set(body) == PROBLEM_MEMBERS | {"run_status"}
    shown = _shows(response, value["token"])
    assert not shown, "the team's value is in the refusal"


def test_the_lifecycle_refusal_comes_before_the_team_is_resolved(
    game: Game, client: TestClient
) -> None:
    """An account with a live session whose only participation is in a `created` run and has no
    team yet — reachable because the participation arrives after the session does (api-surface.md
    §2.7), and a login into it is refused (§2.2), so the session is issued directly, with
    `issue_session`. It is answered for the run's state, not as an object that is not theirs."""
    user = _account(game.db, "late")
    sign_in_directly(client, game.db, user)
    created = make_event_run(game.db, game.definition, status=RunStatus.created)
    make_participation(game.db, user=user, run=created, team_id=None)

    response = _read(client)

    _answered(response, 409)
    body = response.json()
    assert body["code"] == "run_not_running"
    assert body["run_status"] == "created"


def test_a_participant_without_a_team_in_a_running_run_is_refused_not_found(
    game: Game, client: TestClient
) -> None:
    game.earn("flag")
    _login(client, _player(game.db, game.run, None))

    response = _read(client)

    _answered(response, 404)
    assert response.json()["code"] == "object_not_found"


def test_a_player_with_no_participation_is_refused_not_found(
    game: Game, client: TestClient
) -> None:
    game.earn("flag")
    # The login route refuses an account that belongs to no run (api-surface.md §2.2), so the
    # session is issued directly, with `issue_session`, and not through it.
    sign_in_directly(client, game.db, _account(game.db, "stranger"))

    response = _read(client)

    _answered(response, 404)
    assert response.json()["code"] == "object_not_found"


# ============================================================================== no audit row


@pytest.mark.parametrize(
    "outcome", ["served", "empty", "run_finished", "run_created", "role_denied"]
)
def test_reading_the_loot_writes_no_audit_row(game: Game, client: TestClient, outcome: str) -> None:
    game.earn("flag")
    if outcome == "role_denied":
        _login(client, _staff(game.db, Role.admin), STAFF_PASSWORD)
    else:
        _login(client, game.rival_player if outcome == "empty" else game.player)
    if outcome == "run_finished":
        game.set_status(RunStatus.finished)
    if outcome == "run_created":
        game.set_status(RunStatus.created)
    before = game.audit_rows()

    response = _read(client)

    expected = {
        "served": 200,
        "empty": 200,
        "run_finished": 200,
        "run_created": 409,
        "role_denied": 403,
    }
    _answered(response, expected[outcome])
    assert game.audit_rows() == before
