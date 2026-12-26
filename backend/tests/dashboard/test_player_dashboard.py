"""M4-Task-Plan.md Task 8: `GET /dashboard/player`, the one read of what the player page shows
(api-surface.md §2.15, §2.7, §2.17; data-model.md §3.1, §3.10, §3.11).

The aggregate embeds the body of `GET /event` and the items of `GET /challenges`, so what binds
"the same visibility rules" is equality with those two routes, read by the same session, over teams
that between them hold a row in every state. Every test that says something is absent searches the
whole body for a value that only the thing it is about could have put there.
"""

import itertools
import logging
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from gameframework.config import get_settings
from gameframework.db.models.authoring import Challenge, EventDefinition
from gameframework.db.models.feedback import AuditLog
from gameframework.db.models.identity import Role, User
from gameframework.db.models.play import TeamChallenge, TeamChallengeState
from gameframework.db.models.runs import EventRun, RunStatus, Team
from gameframework.db.models.runtime import PortContainer
from gameframework.main import create_app
from gameframework.services.passwords import hash_password
from gameframework.services.users import tombstone_user

from ..conftest import (
    make_challenge,
    make_event_definition,
    make_event_run,
    make_minigame_instance,
    make_minigame_port,
    make_participation,
    make_team,
    make_team_challenge,
    make_user,
    sign_in_directly,
)

DASHBOARD = "/api/v1/dashboard/player"
EVENT = "/api/v1/event"
LIST = "/api/v1/challenges"
STAFF_PASSWORD = "Staff-Passw0rd!"
DEMO_EVENT = Path(__file__).resolve().parents[3] / "fixtures/events/demo-heist/event.yaml"

_S = TeamChallengeState
_OCCUPYING = (_S.provisioning, _S.active, _S.provision_failed)
_LOGGER = "gameframework.services.substitution"
_PROBLEM_KEYS = {"type", "title", "status", "code", "request_id"}
_ROSTER_KEYS = {"user_id", "username", "display_name", "is_captain", "activated"}

# Live host ports are unique across the installation (data-model.md §6).
_host_ports = itertools.count(41000)


# --- fixtures ---------------------------------------------------------------------------------


def _languages(text: str) -> dict[str, str]:
    return {"en": text, "de": f"Deutsch {text}"}


def _world(
    db: Session, *, status: RunStatus = RunStatus.running, story: str = "Story"
) -> tuple[EventDefinition, EventRun]:
    definition = make_event_definition(db, story=_languages(story))
    return definition, make_event_run(db, definition=definition, status=status)


def _account(db: Session, **overrides: Any) -> User:
    username = overrides.pop("username", f"player-{uuid.uuid4().hex[:10]}")
    fields: dict[str, Any] = dict(
        username=username,
        role=Role.player,
        must_change_password=False,
        password_hash=hash_password(username),
    )
    fields.update(overrides)
    return make_user(db, **fields)


def _member(
    db: Session, run: EventRun, team: Team | None, handle: str | None = None, **overrides: Any
) -> User:
    """A participant of `team` (of no team when `None`) who can log in."""
    user = _account(db, **overrides)
    extra: dict[str, Any] = {} if handle is None else {"handle": handle}
    make_participation(db, user=user, run=run, team_id=None if team is None else team.id, **extra)
    return user


def _team(db: Session, run: EventRun, **overrides: Any) -> tuple[Team, User]:
    """A team and its captain, who is a member of it."""
    captain = _account(db)
    team = make_team(db, run=run, captain=captain, **overrides)
    make_participation(db, user=captain, run=run, team_id=team.id)
    return team, captain


def _staff(db: Session, role: Role) -> User:
    return make_user(
        db, role=role, must_change_password=False, password_hash=hash_password(STAFF_PASSWORD)
    )


def _login(client: TestClient, user: User) -> None:
    client.cookies.clear()
    password = user.username if user.role is Role.player else STAFF_PASSWORD
    response = client.post(
        "/api/v1/auth/login", json={"username": user.username, "password": password}
    )
    assert response.status_code == 200, response.text


def _challenge(db: Session, definition: EventDefinition, order: int, **overrides: Any) -> Challenge:
    """A challenge whose every identifying string is its own: a value found in a body can only have
    come from this challenge, in this field."""
    tag = f"c{order}-{uuid.uuid4().hex[:6]}"
    fields: dict[str, Any] = dict(
        order_num=order,
        slug=f"slug-{tag}",
        minigame_id=f"mg-{tag}",
        minigame_host_label=f"host-{tag}",
        title={"en": f"TITLE-en-{tag}", "de": f"TITLE-de-{tag}"},
        text={"en": f"TEXT-en-{tag}", "de": f"TEXT-de-{tag}"},
    )
    fields.update(overrides)
    return make_challenge(db, definition=definition, **fields)


def _row(
    db: Session,
    run: EventRun,
    team: Team,
    challenge: Challenge,
    state: TeamChallengeState,
    hostname: str | None = None,
) -> TeamChallenge:
    """One row of `team` for `challenge` in `state`, with what the state needs: the times it
    carries, and for `active` the run's instance of the game, which names the solve mode."""
    now = datetime.now(UTC)
    started = None if state in (_S.locked, _S.startable) else now
    solved = now if state is _S.solved else None
    if state is _S.active:
        make_minigame_instance(db, run, minigame_id=challenge.minigame_id, hostname=hostname)
    return make_team_challenge(
        db, team, challenge, state=state, started_at=started, solved_at=solved
    )


def _publish(db: Session, run: EventRun, minigame_id: str) -> int:
    """The run's instance of `minigame_id` with one published port; returns the host port."""
    instance = make_minigame_instance(db, run, minigame_id=minigame_id, hostname=None)
    host_port = next(_host_ports)
    make_minigame_port(
        db, instance, container_port=22, host_port=host_port, container=PortContainer.main
    )
    return host_port


def _dashboard(client: TestClient) -> dict[str, Any]:
    response = client.get(DASHBOARD)
    assert response.status_code == 200, response.text
    return dict(response.json())


# --- the body ---------------------------------------------------------------------------------


def _teams_in_every_state(
    db: Session, definition: EventDefinition, run: EventRun
) -> tuple[list[User], list[Challenge]]:
    """Three teams over six challenges. One team cannot hold a row in every state, since it holds
    at most one occupying row (data-model.md §6): between them, the three hold all six."""
    challenges = [_challenge(db, definition, order) for order in range(1, 7)]
    layout = [
        (_S.solved, _S.startable, _S.locked, _S.active, _S.locked, _S.locked),
        (_S.startable, _S.provisioning, _S.locked, _S.locked, _S.solved, _S.startable),
        (_S.provision_failed, _S.solved, _S.startable, _S.locked, _S.locked, _S.locked),
    ]
    players: list[User] = []
    for states in layout:
        team, captain = _team(db, run)
        for challenge, state in zip(challenges, states, strict=True):
            _row(db, run, team, challenge, state)
        players.append(captain)
    return players, challenges


def test_challenges_equal_get_challenges_for_the_same_session(
    client: TestClient, db_session: Session
) -> None:
    definition, run = _world(db_session)
    players, challenges = _teams_in_every_state(db_session, definition, run)
    seen: set[str] = set()

    for player in players:
        _login(client, player)
        listing = client.get(LIST)
        assert listing.status_code == 200, listing.text
        dashboard = _dashboard(client)
        body = str(dashboard)
        assert dashboard["challenges"] == listing.json()["items"]
        seen |= {item["state"] for item in dashboard["challenges"]}
        for challenge, item in zip(challenges, dashboard["challenges"], strict=True):
            if item["state"] in ("locked", "startable"):
                assert challenge.title["en"] not in body
                assert challenge.text["en"] not in body

    assert seen == {state.value for state in _S}


def test_event_equals_get_event_for_the_same_session(
    client: TestClient, db_session: Session
) -> None:
    _definition, run = _world(db_session, story="Ahoy {{team.handle}} and {{player.handle}}")
    stories: list[dict[str, str]] = []

    for _unused in range(2):
        _team_row, captain = _team(db_session, run)
        _login(client, captain)
        served = client.get(EVENT)
        assert served.status_code == 200, served.text
        dashboard = _dashboard(client)
        assert dashboard["event"] == served.json()
        assert set(dashboard["event"]) == {"run", "definition"}
        stories.append(dashboard["event"]["definition"]["story"])

    assert stories[0] != stories[1], "each team reads a story rendered for it"


@pytest.mark.parametrize("state", _OCCUPYING)
def test_active_challenge_is_the_occupying_entry(
    client: TestClient, db_session: Session, state: TeamChallengeState
) -> None:
    definition, run = _world(db_session)
    team, captain = _team(db_session, run)
    other, occupying, solved = (_challenge(db_session, definition, n) for n in (1, 2, 3))
    _row(db_session, run, team, other, _S.startable)
    _row(db_session, run, team, occupying, state)
    _row(db_session, run, team, solved, _S.solved)
    _login(client, captain)

    assert _dashboard(client)["active_challenge_id"] == str(occupying.id)


def test_active_challenge_is_null_where_no_entry_occupies_the_team(
    client: TestClient, db_session: Session
) -> None:
    definition, run = _world(db_session)
    team, captain = _team(db_session, run)
    for order, state in enumerate((_S.startable, _S.locked, _S.solved), start=1):
        _row(db_session, run, team, _challenge(db_session, definition, order), state)
    _login(client, captain)

    body = _dashboard(client)

    assert "active_challenge_id" in body and body["active_challenge_id"] is None


def test_substituted_for_the_callers_team(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    definition, run = _world(db_session, story="{{team.handle}}|{{minigame.game-a.host}}")
    port = _publish(db_session, run, "game-a")
    text = "{{player.handle}}@{{minigame.host}}:{{minigame.port}}"
    challenge = _challenge(db_session, definition, 1, minigame_id="game-a", text=_languages(text))
    first, _captain = _team(db_session, run, handle="team-first")
    second, _other_captain = _team(db_session, run, handle="team-second")
    heron = _member(db_session, run, first, "heron")
    ibis = _member(db_session, run, second, "ibis")
    for team in (first, second):
        _row(db_session, run, team, challenge, _S.solved)
    host = get_settings().player_tcp_host
    _login(client, heron)

    one = _dashboard(client)
    monkeypatch.setattr(get_settings(), "player_tcp_host", "second-host.example.test")
    two = _dashboard(client)
    _login(client, ibis)
    other = _dashboard(client)

    assert one["event"]["definition"]["story"] == _languages(f"team-first|{host}")
    assert one["challenges"][0]["text"] == _languages(f"heron@{host}:{port}")
    assert two["event"]["definition"]["story"] == _languages("team-first|second-host.example.test")
    assert two["challenges"][0]["text"] == _languages(f"heron@second-host.example.test:{port}")
    assert other["event"]["definition"]["story"] == _languages(
        "team-second|second-host.example.test"
    )
    assert other["challenges"][0]["text"] == _languages(f"ibis@second-host.example.test:{port}")


# --- scope ------------------------------------------------------------------------------------


def _roster(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["user_id"]: entry for entry in body["team"]["roster"]}


def _named_team(
    db: Session, run: EventRun, name: str, *, mates: int = 1
) -> tuple[Team, list[User]]:
    """A team of a captain and `mates` more, each with a display name of their own."""
    captain = _account(db, display_name=f"DISPLAY-{name}-captain")
    team = make_team(db, run=run, captain=captain, name=f"TEAM-{name}")
    make_participation(db, user=captain, run=run, team_id=team.id)
    members = [captain]
    for number in range(mates):
        members.append(_member(db, run, team, display_name=f"DISPLAY-{name}-mate-{number}"))
    return team, members


def test_serves_the_callers_own_team_only(client: TestClient, db_session: Session) -> None:
    definition, run = _world(db_session)
    first, second = _challenge(db_session, definition, 1), _challenge(db_session, definition, 2)
    heron, heron_members = _named_team(db_session, run, "Heron")
    ibis, ibis_members = _named_team(db_session, run, "Ibis", mates=2)
    _row(db_session, run, heron, first, _S.solved)
    _row(db_session, run, heron, second, _S.active)
    _row(db_session, run, ibis, first, _S.startable)
    _row(db_session, run, ibis, second, _S.locked)

    for team, members, other_team, other_members, active in (
        (heron, heron_members, ibis, ibis_members, str(second.id)),
        (ibis, ibis_members, heron, heron_members, None),
    ):
        _login(client, members[0])
        response = client.get(DASHBOARD)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["team"]["id"] == str(team.id) and body["team"]["name"] == team.name
        assert set(_roster(body)) == {str(member.id) for member in members}
        assert body["active_challenge_id"] == active
        assert [item["state"] for item in body["challenges"]] == (
            ["solved", "active"] if active else ["startable", "locked"]
        )
        for value in (
            other_team.name,
            str(other_team.id),
            other_team.handle,
            *(str(member.id) for member in other_members),
            *(member.username for member in other_members),
            *(str(member.display_name) for member in other_members),
        ):
            assert value not in response.text


def test_roster_fields_are_the_ruled_ones(client: TestClient, db_session: Session) -> None:
    _definition, run = _world(db_session)
    captain = _account(db_session, display_name="DISPLAY-captain")
    team = make_team(db_session, run=run, captain=captain)
    make_participation(db_session, user=captain, run=run, team_id=team.id)
    fresh = _member(db_session, run, team, must_change_password=True, display_name="DISPLAY-fresh")
    erased_early = _member(
        db_session, run, team, must_change_password=True, display_name="DISPLAY-erased-early"
    )
    erased_late = _member(db_session, run, team, display_name="DISPLAY-erased-late")
    tombstone_user(db_session, erased_early)
    tombstone_user(db_session, erased_late)
    _login(client, captain)

    response = client.get(DASHBOARD)

    assert response.status_code == 200, response.text
    roster = _roster(response.json())
    members = (captain, fresh, erased_early, erased_late)
    assert set(roster) == {str(member.id) for member in members}
    for member in members:
        entry = roster[str(member.id)]
        assert set(entry) == _ROSTER_KEYS
        assert entry["activated"] is (not member.must_change_password)
        assert entry["is_captain"] is (member.id == captain.id)
    assert roster[str(captain.id)]["username"] == captain.username
    assert roster[str(captain.id)]["display_name"] == "DISPLAY-captain"
    assert roster[str(fresh.id)]["username"] == fresh.username
    assert roster[str(fresh.id)]["display_name"] == "DISPLAY-fresh"
    assert roster[str(fresh.id)]["activated"] is False
    for erased in (erased_early, erased_late):
        assert roster[str(erased.id)]["username"] is None
        assert roster[str(erased.id)]["display_name"] is None
        assert f"deleted-{erased.id}" not in response.text
    assert "DISPLAY-erased" not in response.text
    assert roster[str(erased_early.id)]["activated"] is False
    assert roster[str(erased_late.id)]["activated"] is True


def test_an_erased_members_names_are_null_whatever_the_row_still_holds(
    client: TestClient, db_session: Session
) -> None:
    """Staff can still edit an erased account's display name (`PATCH /users/{id}` does not look at
    `deleted_at`), so the erased row may hold a name again: the roster does not read it."""
    _definition, run = _world(db_session)
    team, captain = _team(db_session, run)
    erased = _member(db_session, run, team, display_name="DISPLAY-before")
    tombstone_user(db_session, erased)
    erased.display_name = "DISPLAY-populated-after-the-erasure"
    db_session.commit()
    _login(client, captain)

    response = client.get(DASHBOARD)

    assert response.status_code == 200, response.text
    entry = _roster(response.json())[str(erased.id)]
    assert set(entry) == _ROSTER_KEYS
    assert entry["username"] is None and entry["display_name"] is None
    assert "DISPLAY-populated" not in response.text
    assert f"deleted-{erased.id}" not in response.text


def test_carries_no_host_label_and_no_instance_hostname(
    client: TestClient, db_session: Session
) -> None:
    """No field the server builds carries either (Q27). The sentinels are values no authored text,
    team name or username can contain, so a body that holds one took it from a label or a host."""
    definition, run = _world(db_session)
    team, captain = _team(db_session, run)
    domain = get_settings().event_domain
    sentinels: list[str] = []
    for order, state in enumerate((_S.solved, _S.active, _S.startable, _S.locked), start=1):
        label = f"sentinel-label-{order}"
        hostname = f"{label}.{domain}"
        challenge = _challenge(
            db_session,
            definition,
            order,
            minigame_id=f"sentinel-game-{order}",
            minigame_host_label=label,
        )
        if state is not _S.active:
            make_minigame_instance(
                db_session, run, minigame_id=challenge.minigame_id, hostname=hostname
            )
        _row(db_session, run, team, challenge, state, hostname=hostname)
        sentinels += [label, hostname]
    _login(client, captain)

    response = client.get(DASHBOARD)

    assert response.status_code == 200, response.text
    assert len(response.json()["challenges"]) == 4
    for sentinel in sentinels:
        assert sentinel not in response.text
    assert "sentinel-game" not in response.text


def test_a_texts_tcp_host_and_port_are_served_as_substituted(
    client: TestClient, db_session: Session
) -> None:
    """The other half of the rule above: the TCP tier is the one address a text carries (§2.7), on
    the demo event's second text as it is written."""
    event = yaml.safe_load(DEMO_EVENT.read_text())
    second = next(c for c in event["challenges"] if c["id"] == "escalate")
    definition, run = _world(db_session)
    port = _publish(db_session, run, second["minigame"]["id"])
    challenge = _challenge(
        db_session, definition, 1, minigame_id=second["minigame"]["id"], text=second["text"]
    )
    team, _captain = _team(db_session, run)
    heron = _member(db_session, run, team, "heron")
    _row(db_session, run, team, challenge, _S.solved)
    _login(client, heron)

    served = _dashboard(client)["challenges"][0]["text"]

    host = get_settings().player_tcp_host
    for language in ("en", "de"):
        assert f"heron@{host} -p {port}" in served[language]
        assert "{{" not in served[language]


@pytest.mark.parametrize("role", [Role.admin, Role.gameadmin])
def test_refused_to_staff(client: TestClient, db_session: Session, role: Role) -> None:
    _definition, run = _world(db_session)
    _team(db_session, run)
    _login(client, _staff(db_session, role))

    response = client.get(DASHBOARD)

    assert response.status_code == 403, response.text
    assert response.json()["code"] == "role_denied"


def test_a_participant_without_a_team_reads_a_null_team(
    client: TestClient, db_session: Session
) -> None:
    definition, run = _world(db_session, status=RunStatus.created, story="No team needed")
    _challenge(db_session, definition, 1)
    loner = _member(db_session, run, None)
    sign_in_directly(client, db_session, loner)

    body = _dashboard(client)

    assert "team" in body and body["team"] is None
    assert body["active_challenge_id"] is None
    assert body["challenges"] == []
    assert body["event"]["definition"]["story"] == _languages("No team needed")


def test_a_participant_without_a_team_where_the_story_needs_one_is_a_500_with_no_body(
    client: TestClient, db_session: Session
) -> None:
    _definition, run = _world(db_session, status=RunStatus.created, story="Hail {{team.handle}}")
    loner = _member(db_session, run, None)
    sign_in_directly(client, db_session, loner)

    response = client.get(DASHBOARD)

    assert response.status_code == 500, response.text
    assert response.json()["code"] == "placeholder_unresolved"
    assert set(response.json()) == _PROBLEM_KEYS
    assert "{{" not in response.text and "team.handle" not in response.text


@pytest.mark.parametrize(
    "status", [RunStatus.created, RunStatus.running, RunStatus.paused, RunStatus.finished]
)
def test_a_run_in_any_status_is_answered(
    client: TestClient, db_session: Session, status: RunStatus
) -> None:
    definition, run = _world(db_session, status=status)
    team, captain = _team(db_session, run)
    occupying = _challenge(db_session, definition, 1)
    if status is not RunStatus.created:  # the rows are written when the run starts (§3.12)
        _row(db_session, run, team, occupying, _S.provisioning)
        _row(db_session, run, team, _challenge(db_session, definition, 2), _S.startable)
    sign_in_directly(client, db_session, captain)

    body = _dashboard(client)

    assert body["event"]["run"]["status"] == status.value
    assert body["team"]["id"] == str(team.id)
    if status is RunStatus.created:
        assert body["challenges"] == [] and body["active_challenge_id"] is None
    else:
        assert len(body["challenges"]) == 2
        assert body["active_challenge_id"] == str(occupying.id)


def test_a_read_writes_no_audit_row(client: TestClient, db_session: Session) -> None:
    definition, run = _world(db_session, status=RunStatus.paused)
    team, captain = _team(db_session, run)
    _row(db_session, run, team, _challenge(db_session, definition, 1), _S.provisioning)
    _login(client, captain)
    before = db_session.scalar(select(func.count()).select_from(AuditLog))

    _dashboard(client)

    assert db_session.scalar(select(func.count()).select_from(AuditLog)) == before


def test_no_resolved_run_is_a_404(client: TestClient, db_session: Session) -> None:
    _world(db_session)
    sign_in_directly(client, db_session, _account(db_session))

    response = client.get(DASHBOARD)

    assert response.status_code == 404, response.text
    assert response.json()["code"] == "object_not_found"


def test_an_account_in_two_runs_reads_the_run_the_session_resolves(
    client: TestClient, db_session: Session
) -> None:
    """A `created` run never outranks a readable one (§2.6), and the roster is the one of the
    participation in the run that was resolved, not of the newest participation."""
    _definition, finished = _world(db_session, status=RunStatus.finished)
    _other_definition, newer = _world(db_session, status=RunStatus.created)
    old_team, old_members = _named_team(db_session, finished, "Old")
    new_team, new_members = _named_team(db_session, newer, "New")
    traveller = old_members[1]
    make_participation(
        db_session,
        user=traveller,
        run=newer,
        team_id=new_team.id,
        created_at=datetime(2099, 1, 1, tzinfo=UTC),
    )
    sign_in_directly(client, db_session, traveller)

    response = client.get(DASHBOARD)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["event"]["run"]["id"] == str(finished.id)
    assert body["team"]["id"] == str(old_team.id)
    assert set(_roster(body)) == {str(member.id) for member in old_members}
    assert str(new_members[0].id) not in response.text and new_team.name not in response.text


def test_a_captain_and_a_teammate_read_the_same_roster(
    client: TestClient, db_session: Session
) -> None:
    _definition, run = _world(db_session)
    _team_row, members = _named_team(db_session, run, "Heron", mates=2)
    captain, mate = members[0], members[1]
    rosters: list[dict[str, dict[str, Any]]] = []

    for reader in (captain, mate):
        _login(client, reader)
        rosters.append(_roster(_dashboard(client)))

    assert rosters[0] == rosters[1]
    assert {uid for uid, entry in rosters[0].items() if entry["is_captain"]} == {str(captain.id)}


def test_the_dashboard_names_its_reader(client: TestClient, db_session: Session) -> None:
    """Two teammates read one roster and one team, and each answer says whose it is (api-surface.md
    §2.15): the page publishes an answer only for the user it shows (M4 Task 16, PLAN-T16-019)."""
    _definition, run = _world(db_session)
    _team_row, members = _named_team(db_session, run, "Heron", mates=2)
    answers: list[dict[str, Any]] = []

    for reader in members[:2]:
        _login(client, reader)
        answers.append(_dashboard(client))

    assert [answer["user_id"] for answer in answers] == [str(m.id) for m in members[:2]]
    assert answers[0]["team"] == answers[1]["team"]


def test_a_participant_without_a_team_is_named_too(client: TestClient, db_session: Session) -> None:
    _definition, run = _world(db_session, status=RunStatus.created)
    loner = _member(db_session, run, None)
    sign_in_directly(client, db_session, loner)

    assert _dashboard(client)["user_id"] == str(loner.id)


def test_a_team_id_in_the_query_changes_nothing(client: TestClient, db_session: Session) -> None:
    definition, run = _world(db_session)
    heron, heron_members = _named_team(db_session, run, "Heron")
    ibis, _ibis_members = _named_team(db_session, run, "Ibis")
    _row(db_session, run, heron, _challenge(db_session, definition, 1), _S.provisioning)
    _login(client, heron_members[0])

    plain = client.get(DASHBOARD)
    forged = client.get(DASHBOARD, params={"team_id": str(ibis.id), "run_id": str(uuid.uuid4())})

    assert forged.status_code == 200, forged.text
    assert forged.json() == plain.json()


# --- placeholders the layer has decided on ----------------------------------------------------


def _errors(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == _LOGGER and record.levelno == logging.ERROR
    ]


def test_an_unresolved_placeholder_in_a_served_text_is_a_500_with_no_body(
    client: TestClient, db_session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    definition, run = _world(db_session)
    team, captain = _team(db_session, run)
    challenge = _challenge(
        db_session, definition, 1, minigame_id="own-game", text=_languages("go {{team.score}}")
    )
    _row(db_session, run, team, challenge, _S.solved)
    _login(client, captain)

    response = client.get(DASHBOARD)

    assert response.status_code == 500, response.text
    assert response.json()["code"] == "placeholder_unresolved"
    assert set(response.json()) == _PROBLEM_KEYS
    for value in ("{{", "team.score", "own-game", str(challenge.id)):
        assert value not in response.text
    [message] = _errors(caplog)
    assert str(challenge.id) in message and "team.score" in message


def test_a_withheld_texts_invalid_placeholder_is_never_read(
    client: TestClient, db_session: Session
) -> None:
    definition, run = _world(db_session)
    team, captain = _team(db_session, run)
    for order, state in ((1, _S.locked), (2, _S.startable)):
        challenge = _challenge(
            db_session, definition, order, text=_languages("never {{team.score}} {{")
        )
        _row(db_session, run, team, challenge, state)
    _login(client, captain)

    response = client.get(DASHBOARD)

    assert response.status_code == 200, response.text
    assert [item["state"] for item in response.json()["challenges"]] == ["locked", "startable"]
    assert "never" not in response.text


# --- the published contract -------------------------------------------------------------------


def _schemas() -> dict[str, Any]:
    return create_app().openapi()["components"]["schemas"]


def test_the_published_dashboard_lists_only_the_participant_entries() -> None:
    schemas = _schemas()
    response = schemas["PlayerDashboardResponse"]
    items = response["properties"]["challenges"]["items"]

    members = {ref["$ref"].rsplit("/", 1)[-1] for ref in items["anyOf"]}

    assert members == {
        "ParticipantChallengeOut",
        "ParticipantServedChallengeOut",
        "ParticipantActiveChallengeOut",
        "ParticipantSolvedChallengeOut",
    }
    assert set(response["required"]) == {
        "event",
        "challenges",
        "team",
        "active_challenge_id",
        "user_id",
    }
    assert response["properties"]["user_id"]["type"] == "string"
    assert {"type": "null"} in response["properties"]["team"]["anyOf"]
    assert {"type": "null"} in response["properties"]["active_challenge_id"]["anyOf"]
    roster = schemas["RosterEntryOut"]
    assert set(roster["required"]) == set(roster["properties"]) == _ROSTER_KEYS
    for name in ("username", "display_name"):
        assert {"type": "null"} in roster["properties"][name]["anyOf"]
    assert set(schemas["DashboardTeamOut"]["required"]) == {"id", "name", "roster"}
