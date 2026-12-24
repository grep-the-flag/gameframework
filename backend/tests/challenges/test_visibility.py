"""M3-Task-Plan.md Task 16a: the player read surface — `GET /challenges` and
`GET /challenges/{id}` serve the caller's team view (api-surface.md §2.7 "The player read surface
serves the team's view", §2.17, §3.2; data-model.md §3.5, §3.12; ADR-0004).

Every hidden thing is absent from the body, and every absence is its own test, arranged so that a
route which did not leave the thing out would show it: distinct sentinel values per challenge and
per language, a real solver, a real instance hostname, rival teams over the same challenges. The
negatives search the **whole body** for the value, not one key — a placeholder entry that carried
the authored title under another key would pass a check of `title` alone. A test that only
checked what is present would pass against a route that serves everything.

Each team is read through its own session (`_login` clears the jar), and the two routes are
asserted separately — the layer is shared, the routes are not.
"""

import json
import logging
import uuid
from collections import Counter
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from sqlalchemy.orm import Session

from gameframework.db.models.authoring import (
    Challenge,
    DependencySource,
    EventDefinition,
    UnlockMode,
)
from gameframework.db.models.identity import Role, User
from gameframework.db.models.infrastructure import InstalledArtifact
from gameframework.db.models.play import TeamChallenge, TeamChallengeState
from gameframework.db.models.runs import EventRun, RunStatus, Team
from gameframework.db.models.runtime import MinigameInstance, SolveMode
from gameframework.main import app, create_app
from gameframework.services import challenges as challenge_service
from gameframework.services import definitions
from gameframework.services.definitions import pinned_manifest
from gameframework.services.passwords import hash_password

from ..api.problem_schema import assert_is_a_problem
from ..conftest import (
    make_challenge,
    make_challenge_dependency,
    make_event_definition,
    make_event_run,
    make_installed_artifact,
    make_minigame_instance,
    make_minigame_manifest,
    make_participation,
    make_team,
    make_team_challenge,
    make_user,
    sign_in_directly,
)

LIST = "/api/v1/challenges"
ROUTES = pytest.mark.parametrize("route", ["list", "detail"])
STAFF_PASSWORD = "Staff-Passw0rd!"

_S = TeamChallengeState
_PARTICIPANT_KEYS = {
    "id",
    "order",
    "title",
    "points",
    "hint_cost",
    "hint_cap",
    "state",
    "offered",
    "game_title",
    "requires",
}
# The keys of an entry, by the row's state alone (api-surface.md §2.7): `text` where the table
# serves it, `accepts_flag` while `active`, `solved_at` once `solved`.
_STATE_KEYS = {
    _S.locked: _PARTICIPANT_KEYS,
    _S.startable: _PARTICIPANT_KEYS,
    _S.provisioning: _PARTICIPANT_KEYS | {"text"},
    _S.provision_failed: _PARTICIPANT_KEYS | {"text"},
    _S.active: _PARTICIPANT_KEYS | {"text", "accepts_flag"},
    _S.solved: _PARTICIPANT_KEYS | {"text", "solved_at"},
}
_STAFF_KEYS = {"id", "slug", "order", "title", "text", "points", "hint_cost", "hint_cap"}


# --- fixtures ---------------------------------------------------------------------------------


def _world(
    db: Session,
    *,
    unlock_mode: UnlockMode = UnlockMode.manual,
    status: RunStatus = RunStatus.running,
) -> tuple[EventDefinition, EventRun]:
    definition = make_event_definition(db, unlock_mode=unlock_mode)
    run = make_event_run(db, definition=definition, status=status, unlock_mode=unlock_mode)
    return definition, run


def _account(db: Session) -> User:
    username = f"player-{uuid.uuid4().hex[:10]}"
    return make_user(
        db,
        username=username,
        role=Role.player,
        must_change_password=False,
        password_hash=hash_password(username),
    )


def _member(db: Session, run: EventRun, team: Team | None) -> User:
    """A participant of `team` — of no team when `team` is `None` — who can log in."""
    user = _account(db)
    make_participation(db, user=user, run=run, team_id=None if team is None else team.id)
    return user


def _team(db: Session, run: EventRun) -> tuple[Team, User]:
    team = make_team(db, run=run)
    return team, _member(db, run, team)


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
    come from this challenge, in this language, in this field."""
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
    team: Team,
    challenge: Challenge,
    state: TeamChallengeState,
    **overrides: Any,
) -> TeamChallenge:
    fields: dict[str, Any] = {}
    if state in (_S.provisioning, _S.active, _S.provision_failed, _S.solved):
        fields["started_at"] = datetime.now(UTC)
    if state is _S.solved:
        fields["solved_at"] = datetime.now(UTC)
    fields.update(overrides)
    return make_team_challenge(db, team, challenge, state=state, **fields)


def _placeholder(challenge: Challenge) -> dict[str, str]:
    return {lang: f"Challenge {challenge.order_num}" for lang in challenge.title}


def _items(client: TestClient) -> dict[str, dict[str, Any]]:
    response = client.get(LIST)
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    entries = {item["id"]: item for item in items}
    assert len(entries) == len(items), "an id is listed twice"
    return entries


def _detail(client: TestClient, challenge: Challenge) -> httpx.Response:
    return client.get(f"{LIST}/{challenge.id}")


def _read(client: TestClient, route: str, challenge: Challenge) -> dict[str, Any]:
    """The one entry a route serves for `challenge` — the list's item or the detail body."""
    if route == "list":
        entries = _items(client)
        assert str(challenge.id) in entries, entries
        return entries[str(challenge.id)]
    response = _detail(client, challenge)
    assert response.status_code == 200, response.text
    return dict(response.json())


def _bodies(client: TestClient, route: str, challenges: list[Challenge]) -> list[str]:
    """Every body the route serves for these challenges, as text — what a leak is searched in."""
    if route == "list":
        responses = [client.get(LIST)]
    else:
        responses = [_detail(client, challenge) for challenge in challenges]
    for response in responses:
        assert response.status_code == 200, response.text
    return [response.text for response in responses]


# --- Step 2: the six states, each a valid fixture of its own ------------------------------------


@ROUTES
@pytest.mark.parametrize(
    ("state", "authored_title", "text_served"),
    [
        (_S.locked, False, False),
        (_S.startable, False, False),
        (_S.provisioning, False, True),
        (_S.active, False, True),
        (_S.provision_failed, False, True),
        (_S.solved, True, True),
    ],
)
def test_title_and_text_follow_the_rows_state(
    client: TestClient,
    db_session: Session,
    route: str,
    state: TeamChallengeState,
    authored_title: bool,
    text_served: bool,
) -> None:
    """The §2.7 table. One team per state (a team holds at most one `provisioning` or `active` row,
    data-model.md §6), so each case is a fixture the database accepts."""
    definition, run = _world(db_session)
    team, player = _team(db_session, run)
    challenge = _challenge(db_session, definition, 4)
    make_minigame_instance(db_session, run, minigame_id=challenge.minigame_id)
    _row(db_session, team, challenge, state)
    _login(client, player)

    entry = _read(client, route, challenge)

    assert entry["order"] == 4
    assert entry["state"] == state.value
    assert entry["title"] == (challenge.title if authored_title else _placeholder(challenge))
    if text_served:
        assert entry["text"] == challenge.text
    else:
        assert "text" not in entry
    assert set(entry) == _STATE_KEYS[state]
    assert isinstance(entry["offered"], bool)


def test_the_placeholder_is_a_language_map_of_the_authored_titles_keys(
    client: TestClient, db_session: Session
) -> None:
    definition, run = _world(db_session)
    team, player = _team(db_session, run)
    challenge = _challenge(
        db_session, definition, 30, title={"en": "One", "de": "Eins", "fr": "Un"}
    )
    _row(db_session, team, challenge, _S.startable)
    _login(client, player)

    assert _items(client)[str(challenge.id)]["title"] == {
        "en": "Challenge 30",
        "de": "Challenge 30",
        "fr": "Challenge 30",
    }


# --- Step 2: each hidden field absent, the whole body searched ----------------------------------


@pytest.fixture()
def leak_world(db_session: Session) -> dict[str, Any]:
    """One team with a solved challenge (a real solver, a real instance hostname), a started one
    and an unstarted one wired behind the solved one — every string a participant must never read
    exists, distinct, in the database."""
    definition, run = _world(db_session)
    team, player = _team(db_session, run)
    solver = _member(db_session, run, team)
    solved, active, unstarted = (
        _challenge(
            db_session, definition, order, minigame_version=f"7.{order}.0-{uuid.uuid4().hex[:6]}"
        )
        for order in (1, 2, 3)
    )
    make_challenge_dependency(db_session, unstarted, solved)
    _row(db_session, team, solved, _S.solved, solved_by_user_id=solver.id)
    _row(db_session, team, active, _S.active)
    _row(db_session, team, unstarted, _S.startable)
    forbidden: dict[str, str] = {"solver_id": str(solver.id), "solver_username": solver.username}
    for name, challenge in (("solved", solved), ("active", active), ("unstarted", unstarted)):
        instance = make_minigame_instance(
            db_session,
            run,
            minigame_id=challenge.minigame_id,
            hostname=f"hostname-{uuid.uuid4().hex[:8]}.event.example.com",
        )
        assert instance.hostname is not None
        minigame_name = f"MINIGAME-{uuid.uuid4().hex[:8]}"
        make_installed_artifact(
            db_session,
            artifact_id=challenge.minigame_id,
            version=challenge.minigame_version,
            image_digest=challenge.minigame_image_digest,
            companion_image_digest=challenge.minigame_companion_image_digest,
            manifest=make_minigame_manifest(
                challenge.minigame_id, challenge.minigame_version, name={"en": minigame_name}
            ),
        )
        pinned = pinned_manifest(db_session, challenge)
        assert pinned is not None and pinned["name"] == {"en": minigame_name}
        forbidden[f"minigame_name_{name}"] = minigame_name
        forbidden[f"minigame_version_{name}"] = challenge.minigame_version
        forbidden[f"hostname_{name}"] = instance.hostname
        forbidden[f"slug_{name}"] = challenge.slug
        forbidden[f"minigame_id_{name}"] = challenge.minigame_id
        forbidden[f"host_label_{name}"] = challenge.minigame_host_label
    for name, challenge in (("active", active), ("unstarted", unstarted)):
        for lang, value in challenge.title.items():
            forbidden[f"authored_title_{name}_{lang}"] = value
    for lang, value in unstarted.text.items():
        forbidden[f"hidden_text_unstarted_{lang}"] = value
    return {"player": player, "challenges": [solved, active, unstarted], "forbidden": forbidden}


_FORBIDDEN_KINDS = [
    "solver_id",
    "solver_username",
    "hostname_solved",
    "hostname_active",
    "hostname_unstarted",
    "slug_solved",
    "slug_active",
    "slug_unstarted",
    "minigame_id_solved",
    "minigame_id_active",
    "minigame_id_unstarted",
    "minigame_name_active",
    "minigame_name_unstarted",
    "minigame_version_solved",
    "minigame_version_active",
    "minigame_version_unstarted",
    "host_label_solved",
    "host_label_active",
    "host_label_unstarted",
    "authored_title_active_en",
    "authored_title_active_de",
    "authored_title_unstarted_en",
    "authored_title_unstarted_de",
    "hidden_text_unstarted_en",
    "hidden_text_unstarted_de",
]


@ROUTES
@pytest.mark.parametrize("kind", _FORBIDDEN_KINDS)
def test_a_participant_never_reads(
    client: TestClient, leak_world: dict[str, Any], route: str, kind: str
) -> None:
    """One value, one test, the whole body: the slug (as descriptive as the title), the minigame's
    id, name, version and host label and the instance's hostname, the solver, the authored title of
    an unsolved
    challenge — also inside a placeholder entry — and the text of one not started."""
    _login(client, leak_world["player"])
    value = leak_world["forbidden"][kind]

    for body in _bodies(client, route, leak_world["challenges"]):
        assert value not in body


@ROUTES
def test_the_solved_games_name_is_in_its_own_entry_and_in_no_other(
    client: TestClient, leak_world: dict[str, Any], route: str
) -> None:
    """Replaces the blanket prohibition of the solved name (M4 Task 7): the name is the solved
    entry's own `game_title`, and nowhere in the serialized content of an unsolved sibling."""
    _login(client, leak_world["player"])
    solved, active, unstarted = leak_world["challenges"]
    name = leak_world["forbidden"]["minigame_name_solved"]

    assert _read(client, route, solved)["game_title"] == {"en": name}
    for sibling in (active, unstarted):
        assert name not in json.dumps(_read(client, route, sibling))


@ROUTES
def test_a_participants_entries_carry_exactly_the_ruled_keys(
    client: TestClient, leak_world: dict[str, Any], route: str
) -> None:
    """A new field — a dependency edge, a version, `solved_at`, an attempt counter — fails here."""
    _login(client, leak_world["player"])
    solved, active, unstarted = leak_world["challenges"]

    assert set(_read(client, route, solved)) == _STATE_KEYS[_S.solved]
    assert set(_read(client, route, active)) == _STATE_KEYS[_S.active]
    assert set(_read(client, route, unstarted)) == _STATE_KEYS[_S.startable]


@ROUTES
def test_hint_cap_is_served_as_stored_null_included(
    client: TestClient, db_session: Session, route: str
) -> None:
    definition, run = _world(db_session)
    team, player = _team(db_session, run)
    uncapped = _challenge(db_session, definition, 1, points=20, hint_cap=None)
    capped = _challenge(db_session, definition, 2, points=20, hint_cap=7, hint_cost=3)
    _row(db_session, team, uncapped, _S.startable)
    _row(db_session, team, capped, _S.startable)
    _login(client, player)

    uncapped_entry = _read(client, route, uncapped)
    capped_entry = _read(client, route, capped)

    assert "hint_cap" in uncapped_entry
    assert uncapped_entry["hint_cap"] is None
    assert [capped_entry[key] for key in ("points", "hint_cost", "hint_cap")] == [20, 3, 7]


# --- Step 2: the detail route is bound by the row like the list ---------------------------------


def _assert_not_found(response: httpx.Response, hidden: Challenge) -> None:
    """The bare Problem Details shape, and nothing of the challenge asked for anywhere in it."""
    assert response.status_code == 404, response.text
    body = response.json()
    assert set(body) == {"type", "title", "status", "code", "request_id"}
    assert body["code"] == "object_not_found"
    for value in (
        hidden.slug,
        hidden.minigame_id,
        hidden.minigame_host_label,
        *hidden.title.values(),
        *hidden.text.values(),
    ):
        assert value not in response.text


@pytest.mark.parametrize("teamed", [True, False], ids=["teamed", "teamless"])
def test_a_created_run_has_no_rows_so_no_entries_and_no_detail(
    client: TestClient, db_session: Session, teamed: bool
) -> None:
    """The session is issued before the participation exists, and directly with `issue_session`
    (a login is refused without one, and into a `created` run, §2.2), and survives it: the
    participant's current run falls to the `created` one."""
    definition, run = _world(db_session, status=RunStatus.created)
    challenge = _challenge(db_session, definition, 1)
    user = _account(db_session)
    sign_in_directly(client, db_session, user)
    team = make_team(db_session, run=run) if teamed else None
    make_participation(db_session, user=user, run=run, team_id=None if team is None else team.id)

    listing = client.get(LIST)
    detail = _detail(client, challenge)

    assert listing.status_code == 200, listing.text
    assert listing.json() == {"items": []}
    _assert_not_found(detail, challenge)


def test_a_participant_with_no_resolved_run_is_refused_on_both_routes(
    client: TestClient, db_session: Session
) -> None:
    other_definition, _other_run = _world(db_session)
    challenge = _challenge(db_session, other_definition, 1)
    # The login route refuses an account that belongs to no run (api-surface.md §2.2), so the
    # session is issued directly, with `issue_session`, and not through it.
    sign_in_directly(client, db_session, _account(db_session))

    _assert_not_found(client.get(LIST), challenge)
    _assert_not_found(_detail(client, challenge), challenge)


def test_a_challenge_only_the_other_runs_team_holds_a_row_for_is_not_found(
    client: TestClient, db_session: Session
) -> None:
    """Two runs of one definition share the challenge's UUID; the row decides, and the caller's
    team holds none in the run they are reading."""
    definition, old_run = _world(db_session, status=RunStatus.finished)
    new_run = make_event_run(db_session, definition=definition, status=RunStatus.running)
    challenge = _challenge(db_session, definition, 1)
    old_team, _old_player = _team(db_session, old_run)
    _row(db_session, old_team, challenge, _S.solved)
    _new_team, player = _team(db_session, new_run)
    _login(client, player)

    listing = client.get(LIST)

    assert listing.json() == {"items": []}
    _assert_not_found(_detail(client, challenge), challenge)


def test_a_challenge_of_another_definition_is_not_found_for_a_participant(
    client: TestClient, db_session: Session
) -> None:
    _definition, run = _world(db_session)
    _own_team, player = _team(db_session, run)
    foreign = _challenge(db_session, make_event_definition(db_session), 1)
    _login(client, player)

    _assert_not_found(_detail(client, foreign), foreign)


@ROUTES
def test_the_team_is_the_callers_team_in_the_resolved_run(
    client: TestClient, db_session: Session, route: str
) -> None:
    """One participant, two runs of one definition, the same challenge UUID: the running run
    decides, and the team is the caller's team in it — not the team of the participation that is
    most recent (the old one is made so)."""
    definition, old_run = _world(db_session, status=RunStatus.finished)
    new_run = make_event_run(db_session, definition=definition, status=RunStatus.running)
    challenge = _challenge(db_session, definition, 1)
    old_team = make_team(db_session, run=old_run)
    new_team = make_team(db_session, run=new_run)
    player = _account(db_session)
    make_participation(db_session, user=player, run=new_run, team_id=new_team.id)
    make_participation(
        db_session,
        user=player,
        run=old_run,
        team_id=old_team.id,
        created_at=datetime(2099, 1, 1, tzinfo=UTC),
    )
    _row(db_session, old_team, challenge, _S.solved)
    _row(db_session, new_team, challenge, _S.startable)
    _login(client, player)

    entry = _read(client, route, challenge)

    assert entry["state"] == "startable"
    assert entry["title"] == _placeholder(challenge)
    assert "text" not in entry


# --- Step 3: the caller's team, and no other ----------------------------------------------------


def test_a_participants_list_is_the_teams_rows_once_each_in_order(
    client: TestClient, db_session: Session
) -> None:
    """The raw sequence, not a lookup: an extra, repeated or foreign entry shows here. A rival team
    holds a solved row for every one of these challenges and for one the caller has none for."""
    definition, run = _world(db_session)
    third, first, second = (_challenge(db_session, definition, order) for order in (30, 10, 20))
    rivals_only = _challenge(db_session, definition, 40)
    team, player = _team(db_session, run)
    rival, _rival_player = _team(db_session, run)
    for challenge in (third, first, second):
        _row(db_session, team, challenge, _S.locked)
    for challenge in (third, first, second, rivals_only):
        _row(db_session, rival, challenge, _S.solved)
    _login(client, player)

    response = client.get(LIST)

    listed = [(item["id"], item["order"]) for item in response.json()["items"]]
    assert listed == [(str(first.id), 10), (str(second.id), 20), (str(third.id), 30)]
    for challenge in (first, second, third, rivals_only):
        assert challenge.title["en"] not in response.text
        assert challenge.text["en"] not in response.text


@ROUTES
def test_two_teams_over_the_same_challenges_each_read_only_their_own_states(
    client: TestClient, db_session: Session, route: str
) -> None:
    definition, run = _world(db_session)
    first, second = _challenge(db_session, definition, 1), _challenge(db_session, definition, 2)
    team_a, player_a = _team(db_session, run)
    team_b, player_b = _team(db_session, run)
    _instance(db_session, run, second)
    _row(db_session, team_a, first, _S.solved)
    _row(db_session, team_a, second, _S.active)
    _row(db_session, team_b, first, _S.locked)
    _row(db_session, team_b, second, _S.locked)

    _login(client, player_a)
    a_first, a_second = _read(client, route, first), _read(client, route, second)
    _login(client, player_b)
    b_first, b_second = _read(client, route, first), _read(client, route, second)

    assert (a_first["state"], a_second["state"]) == ("solved", "active")
    assert (b_first["state"], b_second["state"]) == ("locked", "locked")
    assert a_first["title"] == first.title and b_first["title"] == _placeholder(first)
    assert a_first["text"] == first.text and "text" not in b_first
    assert a_second["text"] == second.text and "text" not in b_second


@ROUTES
def test_title_text_state_and_offer_are_each_the_callers_own_never_a_mix_of_rows(
    client: TestClient, db_session: Session, route: str
) -> None:
    """Four teams on one challenge: solved, active, locked behind an unsolved dependency, and
    startable with the dependency solved. The offer differs between the last two — an offer taken
    from any one of the other rows would read the same for three of them."""
    definition, run = _world(db_session)
    gate = _challenge(db_session, definition, 1)
    target = _challenge(db_session, definition, 2)
    make_challenge_dependency(db_session, target, gate)
    _instance(db_session, run, target)
    cases = [
        # gate state, target state, authored title, text served, offered
        (_S.solved, _S.solved, True, True, False),
        (_S.solved, _S.active, False, True, False),
        (_S.startable, _S.locked, False, False, False),
        (_S.solved, _S.startable, False, False, True),
    ]
    players = []
    for gate_state, target_state, *_expected in cases:
        team, player = _team(db_session, run)
        _row(db_session, team, gate, gate_state)
        _row(db_session, team, target, target_state)
        players.append(player)

    for player, (_gate, state, authored, text_served, offered) in zip(players, cases, strict=True):
        _login(client, player)
        entry = _read(client, route, target)
        assert entry["state"] == state.value
        assert entry["title"] == (target.title if authored else _placeholder(target))
        assert ("text" in entry) is text_served, state
        assert entry["offered"] is offered, state


@ROUTES
def test_a_foreign_team_id_in_the_query_changes_nothing(
    client: TestClient, db_session: Session, route: str
) -> None:
    definition, run = _world(db_session)
    challenge = _challenge(db_session, definition, 1)
    team_a, player_a = _team(db_session, run)
    team_b, _player_b = _team(db_session, run)
    _row(db_session, team_a, challenge, _S.startable)
    _row(db_session, team_b, challenge, _S.solved)
    _login(client, player_a)
    url = LIST if route == "list" else f"{LIST}/{challenge.id}"
    plain = client.get(url)

    response = client.get(url, params={"team_id": str(team_b.id)})

    assert response.status_code == 200, response.text
    assert response.json() == plain.json()
    entries = response.json()["items"] if route == "list" else [response.json()]
    assert [(entry["id"], entry["state"], entry["title"]) for entry in entries] == [
        (str(challenge.id), "startable", _placeholder(challenge))
    ]
    assert challenge.title["en"] not in response.text
    assert challenge.text["en"] not in response.text


@ROUTES
def test_a_captain_and_a_teammate_read_the_same_view(
    client: TestClient, db_session: Session, route: str
) -> None:
    definition, run = _world(db_session)
    challenge = _challenge(db_session, definition, 1)
    captain = _account(db_session)
    team = make_team(db_session, run=run, captain=captain)
    make_participation(db_session, user=captain, run=run, team_id=team.id)
    teammate = _member(db_session, run, team)
    _instance(db_session, run, challenge)
    _row(db_session, team, challenge, _S.active)

    _login(client, captain)
    as_captain = _read(client, route, challenge)
    _login(client, teammate)
    as_teammate = _read(client, route, challenge)

    assert as_captain == as_teammate
    assert as_captain["state"] == "active"
    assert as_captain["title"] == _placeholder(challenge)


# --- Step 3: `offered` is start's third check and nothing more ----------------------------------


@ROUTES
def test_guided_mode_offers_the_lowest_eligible_challenge_not_the_lowest_order(
    client: TestClient, db_session: Session, route: str
) -> None:
    """Order 1 sits behind an unsolved dependency, orders 2 and 3 are eligible: exactly order 2 is
    offered — a route that took the lowest `order` without eligibility would offer order 1."""
    definition, run = _world(db_session, unlock_mode=UnlockMode.guided)
    blocked = _challenge(db_session, definition, 1)
    lowest_eligible = _challenge(db_session, definition, 2)
    competing = _challenge(db_session, definition, 3)
    make_challenge_dependency(db_session, blocked, lowest_eligible)
    team, player = _team(db_session, run)
    _row(db_session, team, blocked, _S.locked)
    _row(db_session, team, lowest_eligible, _S.startable)
    _row(db_session, team, competing, _S.startable)
    _login(client, player)

    offers = [
        _read(client, route, challenge)["offered"]
        for challenge in (blocked, lowest_eligible, competing)
    ]

    assert offers == [False, True, False]


@ROUTES
def test_manual_mode_offers_every_eligible_challenge(
    client: TestClient, db_session: Session, route: str
) -> None:
    definition, run = _world(db_session)
    blocked, first, second = (_challenge(db_session, definition, order) for order in (1, 2, 3))
    make_challenge_dependency(db_session, blocked, first)
    team, player = _team(db_session, run)
    _row(db_session, team, blocked, _S.locked)
    _row(db_session, team, first, _S.startable)
    _row(db_session, team, second, _S.startable)
    _login(client, player)

    offers = [_read(client, route, c)["offered"] for c in (blocked, first, second)]

    assert offers == [False, True, True]


@ROUTES
def test_guided_mode_with_nothing_eligible_offers_nothing(
    client: TestClient, db_session: Session, route: str
) -> None:
    definition, run = _world(db_session, unlock_mode=UnlockMode.guided)
    running, behind = _challenge(db_session, definition, 1), _challenge(db_session, definition, 2)
    make_challenge_dependency(db_session, behind, running)
    team, player = _team(db_session, run)
    _instance(db_session, run, running)
    _row(db_session, team, running, _S.active)
    _row(db_session, team, behind, _S.locked)
    _login(client, player)

    assert _read(client, route, running)["offered"] is False
    assert _read(client, route, behind)["offered"] is False


@ROUTES
@pytest.mark.parametrize("status", [RunStatus.paused, RunStatus.finished])
@pytest.mark.parametrize("occupying", [_S.active, _S.provisioning, _S.provision_failed])
def test_offered_ignores_the_runs_status_and_the_teams_occupancy(
    client: TestClient,
    db_session: Session,
    route: str,
    status: RunStatus,
    occupying: TeamChallengeState,
) -> None:
    """`start`'s first two checks (the run's status, the team's occupancy) each have their own code
    and are already on the surface; `offered` is the third check only."""
    definition, run = _world(db_session, status=status)
    held, free = _challenge(db_session, definition, 1), _challenge(db_session, definition, 2)
    team, player = _team(db_session, run)
    _instance(db_session, run, held)
    _row(db_session, team, held, occupying)
    _row(db_session, team, free, _S.startable)
    _login(client, player)

    assert _read(client, route, free)["offered"] is True
    assert _read(client, route, held)["offered"] is False


def test_the_list_and_the_detail_serve_the_same_entry(
    client: TestClient, db_session: Session
) -> None:
    definition, run = _world(db_session, unlock_mode=UnlockMode.guided)
    challenges = [_challenge(db_session, definition, order) for order in (1, 2, 3, 4)]
    make_challenge_dependency(db_session, challenges[3], challenges[0])
    team, player = _team(db_session, run)
    states = (_S.startable, _S.startable, _S.locked, _S.locked)
    for challenge, state in zip(challenges, states, strict=True):
        _row(db_session, team, challenge, state)
    _login(client, player)

    listed = _items(client)

    for challenge in challenges:
        assert _detail(client, challenge).json() == listed[str(challenge.id)]


def test_one_function_decides_the_offer_for_the_list_the_detail_and_start(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Patch the one function with an answer the graph contradicts — the challenge locked behind an
    unsolved dependency is offered, the startable one is not — and see all three callers follow."""
    definition, run = _world(db_session)
    gate = _challenge(db_session, definition, 1)
    natural = _challenge(db_session, definition, 2)
    patched = _challenge(db_session, definition, 3)
    make_challenge_dependency(db_session, patched, gate)
    team, player = _team(db_session, run)
    _row(db_session, team, gate, _S.startable)
    _row(db_session, team, natural, _S.startable)
    _row(db_session, team, patched, _S.locked)
    _login(client, player)

    def only_patched(*_args: object, **_kwargs: object) -> set[uuid.UUID]:
        return {patched.id}

    monkeypatch.setattr(challenge_service, "offered_challenge_ids", only_patched)

    listed = _items(client)
    assert listed[str(patched.id)]["offered"] is True
    assert listed[str(natural.id)]["offered"] is False
    assert _detail(client, patched).json()["offered"] is True
    assert _detail(client, natural).json()["offered"] is False
    refused = client.post(f"{LIST}/{natural.id}/start")
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "challenge_not_offered"
    started = client.post(f"{LIST}/{patched.id}/start")
    assert started.status_code == 200, started.text


# --- Step 3: the state alone, not `started_at`, not the run's status ----------------------------


@ROUTES
def test_a_force_solved_challenge_never_started_is_served_in_full(
    client: TestClient, db_session: Session, route: str
) -> None:
    definition, run = _world(db_session)
    team, player = _team(db_session, run)
    challenge = _challenge(db_session, definition, 1)
    _row(db_session, team, challenge, _S.solved, started_at=None)
    _login(client, player)

    entry = _read(client, route, challenge)

    assert entry["title"] == challenge.title
    assert entry["text"] == challenge.text


@ROUTES
def test_a_startable_row_that_still_carries_a_start_time_is_hidden(
    client: TestClient, db_session: Session, route: str
) -> None:
    """The state alone: a `startable` row is hidden whatever its timestamps say."""
    definition, run = _world(db_session)
    team, player = _team(db_session, run)
    challenge = _challenge(db_session, definition, 1)
    _row(db_session, team, challenge, _S.startable, started_at=datetime.now(UTC))
    _login(client, player)

    entry = _read(client, route, challenge)

    assert "text" not in entry
    assert entry["title"] == _placeholder(challenge)


@ROUTES
def test_a_finished_run_reveals_nothing_more(
    client: TestClient, db_session: Session, route: str
) -> None:
    definition, run = _world(db_session, status=RunStatus.finished)
    team, player = _team(db_session, run)
    unsolved, started = _challenge(db_session, definition, 1), _challenge(db_session, definition, 2)
    _instance(db_session, run, started)
    _row(db_session, team, unsolved, _S.startable)
    _row(db_session, team, started, _S.active)
    _login(client, player)

    unsolved_entry = _read(client, route, unsolved)
    started_entry = _read(client, route, started)

    assert unsolved_entry["title"] == _placeholder(unsolved)
    assert "text" not in unsolved_entry
    assert started_entry["title"] == _placeholder(started)
    assert started_entry["text"] == started.text


# --- Step 3: staff read the authored content, no team state -------------------------------------


@ROUTES
@pytest.mark.parametrize("role", [Role.admin, Role.gameadmin])
def test_staff_read_the_authored_content_and_no_team_state(
    client: TestClient, db_session: Session, route: str, role: Role
) -> None:
    definition, run = _world(db_session)
    team, _player = _team(db_session, run)
    first = _challenge(db_session, definition, 1, points=12, hint_cap=None)
    second = _challenge(db_session, definition, 2)
    _row(db_session, team, first, _S.solved)
    _row(db_session, team, second, _S.startable)
    _login(client, _staff(db_session, role))

    entry = _read(client, route, first)
    other = _read(client, route, second)

    assert list(entry) == [
        "id",
        "slug",
        "order",
        "title",
        "text",
        "points",
        "hint_cost",
        "hint_cap",
    ]
    assert entry == {
        "id": str(first.id),
        "slug": first.slug,
        "order": 1,
        "title": first.title,
        "text": first.text,
        "points": 12,
        "hint_cost": first.hint_cost,
        "hint_cap": None,
    }
    assert set(other) == _STAFF_KEYS
    assert other["title"] == second.title and other["text"] == second.text


def test_staff_list_is_every_challenge_of_the_runs_definition_in_order(
    client: TestClient, db_session: Session
) -> None:
    definition, _run = _world(db_session)
    late, early = _challenge(db_session, definition, 9), _challenge(db_session, definition, 3)
    _login(client, _staff(db_session, Role.admin))

    response = client.get(LIST)

    assert [item["id"] for item in response.json()["items"]] == [str(early.id), str(late.id)]


# --- the published contract ---------------------------------------------------------------------


def test_the_published_participant_models_never_declare_a_nullable_text() -> None:
    spec = create_app().openapi()
    schemas = spec["components"]["schemas"]
    hidden = schemas["ParticipantChallengeOut"]
    shown = [
        schemas[name]
        for name in (
            "ParticipantServedChallengeOut",
            "ParticipantActiveChallengeOut",
            "ParticipantSolvedChallengeOut",
        )
    ]
    staff = schemas["StaffChallengeOut"]

    assert "text" not in hidden["properties"]
    for component in shown:
        assert "text" in component["required"]
        assert "null" not in str(component["properties"]["text"])
    for component in (hidden, *shown):
        assert {"state", "offered", "hint_cap"} <= set(component["required"])
        assert component["properties"]["offered"]["type"] == "boolean"
        assert {"type": "null"} in component["properties"]["hint_cap"]["anyOf"]
        assert "slug" not in component["properties"]
    assert "state" not in staff["properties"] and "offered" not in staff["properties"]
    assert "slug" in staff["properties"]


def test_both_read_routes_publish_a_named_success_body() -> None:
    spec = create_app().openapi()

    refs = {
        path.rsplit("/", 1)[-1]: item["get"]["responses"]["200"]["content"]["application/json"][
            "schema"
        ]["$ref"].rsplit("/", 1)[-1]
        for path, item in spec["paths"].items()
        if path.endswith(("/challenges", "/challenges/{challenge_id}"))
    }

    assert refs == {
        "challenges": "ChallengeListResponse",
        "{challenge_id}": "ChallengeDetailResponse",
    }


# === M4 Task 7: what the player page shows ======================================================
#
# `game_title`, `requires`, `solved_at` and `accepts_flag` (api-surface.md §2.7, "Four fields the
# player page shows"). Each is read through the caller's team row, so each test arranges rival teams
# or rival sources whose values differ, and every absence is searched in the whole body.

_VISIBILITY_LOGGER = "gameframework.services.visibility"
# The manifest's name has keys of its own (`fr`), not the title's (`en`, `de`): a placeholder that
# took the name's keys, or a name that took the title's, shows in the map.
_NAME = {"en": "NAME-en-5c1d", "de": "NAME-de-5c1d", "fr": "NAME-fr-5c1d"}
_NAMED_GAME = "hidden-game"
_ALL_STATES = list(TeamChallengeState)


def _errors(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The error records of the visibility layer alone: the central 500 handler logs on its own."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == _VISIBILITY_LOGGER and record.levelno == logging.ERROR
    ]


def _instance(
    db: Session, run: EventRun, challenge: Challenge, mode: SolveMode = SolveMode.flag
) -> MinigameInstance:
    return make_minigame_instance(
        db, run, minigame_id=challenge.minigame_id, solve_mode=mode, hostname=None
    )


def _pin(
    db: Session, challenge: Challenge, name: dict[str, str] = _NAME, **overrides: Any
) -> InstalledArtifact:
    """The installed artifact of exactly what `challenge` pinned, unless `overrides` move a part
    of the pin (`version`, `image_digest`, `companion_image_digest`) or the `manifest`."""
    version = overrides.pop("version", challenge.minigame_version)
    manifest_overrides = overrides.pop("manifest", {})
    return make_installed_artifact(
        db,
        artifact_id=challenge.minigame_id,
        version=version,
        image_digest=overrides.pop("image_digest", challenge.minigame_image_digest),
        companion_image_digest=overrides.pop(
            "companion_image_digest", challenge.minigame_companion_image_digest
        ),
        manifest=make_minigame_manifest(
            challenge.minigame_id, version, name=name, **manifest_overrides
        ),
    )


def _game_placeholder(challenge: Challenge) -> dict[str, str]:
    return {language: f"Game {challenge.order_num}" for language in challenge.title}


def _required(entry: dict[str, Any]) -> list[dict[str, Any]]:
    return list(entry["requires"])


def _lenient(client: TestClient) -> TestClient:
    """The same session through a client that answers an unhandled exception instead of raising it
    into the test (`tests/api/test_error_contract.py`)."""
    own = TestClient(
        app,
        base_url="https://app.event.example.com",
        client=("127.0.0.1", 50000),
        raise_server_exceptions=False,
    )
    for cookie in client.cookies.jar:
        own.cookies.jar.set_cookie(cookie)
    return own


# --- game_title -------------------------------------------------------------------------------


@ROUTES
@pytest.mark.parametrize("state", _ALL_STATES)
def test_game_title_is_a_placeholder_until_the_solve_and_the_manifests_name_after(
    client: TestClient, db_session: Session, route: str, state: TeamChallengeState
) -> None:
    definition, run = _world(db_session)
    team, player = _team(db_session, run)
    challenge = _challenge(db_session, definition, 4)
    _instance(db_session, run, challenge)
    _pin(db_session, challenge)
    _row(db_session, team, challenge, state)
    _login(client, player)

    entry = _read(client, route, challenge)

    if state is _S.solved:
        assert entry["game_title"] == _NAME
    else:
        # The title map's keys, and the order: not the manifest name's keys, not its words.
        assert entry["game_title"] == {"en": "Game 4", "de": "Game 4"}
        for body in _bodies(client, route, [challenge]):
            for value in (*_NAME.values(), challenge.minigame_id):
                assert value not in body


@ROUTES
def test_a_solved_games_title_is_the_name_maps_own_keys_and_not_the_challenge_titles(
    client: TestClient, db_session: Session, route: str
) -> None:
    definition, run = _world(db_session)
    team, player = _team(db_session, run)
    challenge = _challenge(db_session, definition, 2, title={"en": "One", "de": "Eins"})
    _instance(db_session, run, challenge)
    _pin(db_session, challenge, {"en": "Name", "ja": "Namae"})
    _row(db_session, team, challenge, _S.solved)
    _login(client, player)

    assert _read(client, route, challenge)["game_title"] == {"en": "Name", "ja": "Namae"}


@ROUTES
@pytest.mark.parametrize("cause", ["absent", "neighbour", "main-digest", "companion-digest"])
def test_a_pin_that_has_left_the_store_keeps_the_placeholder_and_logs_the_challenge(
    client: TestClient,
    db_session: Session,
    caplog: pytest.LogCaptureFixture,
    route: str,
    cause: str,
) -> None:
    """The manifest of exactly the pin, never a neighbour: a newer satisfying version, the same
    version with another image digest and the same with another companion digest all stand for a
    pin that has left."""
    definition, run = _world(db_session)
    team, player = _team(db_session, run)
    challenge = _challenge(db_session, definition, 3)
    _instance(db_session, run, challenge)
    other = {"en": "NEIGHBOUR-9e2b"}
    if cause == "neighbour":
        _pin(db_session, challenge, other, version="1.9.0")
    elif cause == "main-digest":
        _pin(db_session, challenge, other, image_digest="sha256:" + "9" * 64)
    elif cause == "companion-digest":
        _pin(db_session, challenge, other, companion_image_digest="sha256:" + "8" * 64)
    _row(db_session, team, challenge, _S.solved)
    _login(client, player)
    caplog.clear()

    entry = _read(client, route, challenge)

    assert entry["game_title"] == _game_placeholder(challenge)
    assert "NEIGHBOUR" not in json.dumps(entry)
    errors = _errors(caplog)
    assert len(errors) == 1 and str(challenge.id) in errors[0], errors


@ROUTES
def test_the_pinned_version_wins_over_a_newer_one_that_satisfies_the_range(
    client: TestClient, db_session: Session, route: str
) -> None:
    definition, run = _world(db_session)
    team, player = _team(db_session, run)
    challenge = _challenge(db_session, definition, 3)
    _instance(db_session, run, challenge)
    _pin(db_session, challenge, {"en": "PINNED-OLD"})
    _pin(db_session, challenge, {"en": "NEWER-1.5"}, version="1.5.0")
    _row(db_session, team, challenge, _S.solved)
    _login(client, player)

    assert _read(client, route, challenge)["game_title"] == {"en": "PINNED-OLD"}


_GUARDED_NAMES = {
    "one-language": {"en": "The Vault", "de": "{{minigame.hidden-game.host}}"},
    "every-language": {
        "en": "{{minigame.hidden-game.port}}",
        "de": "{{minigame.hidden-game.host}}",
    },
    "unterminated-after-text": {"en": "The Vault", "de": "Prefix {{minigame.hidden-game.host"},
    "unknown-complete": {"en": "The Vault", "de": "{{no.such.thing}}"},
}
_CLEAN_NAMES = {
    "closer-only": {"en": "The Vault", "de": "a }} b"},
    "lone-brace": {"en": "A { B", "de": "C"},
    "ordinary": {"en": "The Vault", "de": "Der Tresor", "fr": "Le Coffre"},
}


@ROUTES
@pytest.mark.parametrize("name", list(_GUARDED_NAMES), ids=list(_GUARDED_NAMES))
def test_a_manifest_name_with_a_placeholder_opener_is_treated_as_a_pin_that_has_left(
    client: TestClient,
    db_session: Session,
    caplog: pytest.LogCaptureFixture,
    route: str,
    name: str,
) -> None:
    """The SDK checks no placeholder in a minigame's own name (Task 7's ruling, PLAN-001): `{{`
    anywhere in any value withholds the whole map, whether the placeholder is whole, unknown or
    never closed — and the named game's id is nowhere in the body."""
    definition, run = _world(db_session)
    team, player = _team(db_session, run)
    challenge = _challenge(db_session, definition, 3)
    _instance(db_session, run, challenge)
    _pin(db_session, challenge, _GUARDED_NAMES[name])
    _row(db_session, team, challenge, _S.solved)
    _login(client, player)
    caplog.clear()

    entry = _read(client, route, challenge)
    body = json.dumps(entry)

    assert entry["game_title"] == _game_placeholder(challenge)
    for raw in _GUARDED_NAMES[name].values():
        assert raw not in body
    assert "The Vault" not in body
    assert _NAMED_GAME not in body
    errors = _errors(caplog)
    assert len(errors) == 1 and str(challenge.id) in errors[0], errors


@ROUTES
@pytest.mark.parametrize("name", list(_CLEAN_NAMES), ids=list(_CLEAN_NAMES))
def test_a_manifest_name_without_an_opener_is_served_as_it_is_and_logs_nothing(
    client: TestClient,
    db_session: Session,
    caplog: pytest.LogCaptureFixture,
    route: str,
    name: str,
) -> None:
    definition, run = _world(db_session)
    team, player = _team(db_session, run)
    challenge = _challenge(db_session, definition, 3)
    _instance(db_session, run, challenge)
    _pin(db_session, challenge, _CLEAN_NAMES[name])
    _row(db_session, team, challenge, _S.solved)
    _login(client, player)
    caplog.clear()

    assert _read(client, route, challenge)["game_title"] == _CLEAN_NAMES[name]
    assert _errors(caplog) == []


@ROUTES
def test_the_manifest_is_looked_up_once_per_solved_row_and_for_no_other_state(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    """The recording wrapper keeps the real lookup: what is counted is what the layer asked for."""
    definition, run = _world(db_session)
    team, player = _team(db_session, run)
    calls: list[uuid.UUID] = []
    real = definitions.pinned_manifest

    def recording(db: Session, challenge: Challenge) -> Any:
        calls.append(challenge.id)
        return real(db, challenge)

    monkeypatch.setattr(definitions, "pinned_manifest", recording)
    solved_a, solved_b, active, startable, locked = (
        _challenge(db_session, definition, order) for order in (1, 2, 3, 4, 5)
    )
    for challenge, state in (
        (solved_a, _S.solved),
        (solved_b, _S.solved),
        (active, _S.active),
        (startable, _S.startable),
        (locked, _S.locked),
    ):
        _instance(db_session, run, challenge)
        _row(db_session, team, challenge, state)
    _pin(db_session, solved_a)
    _login(client, player)

    _read(client, route, startable)

    assert Counter(calls) == Counter({solved_a.id: 1, solved_b.id: 1})


@ROUTES
def test_no_lookup_is_made_where_no_row_is_solved(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    definition, run = _world(db_session)
    team, player = _team(db_session, run)
    calls: list[uuid.UUID] = []

    def recording(db: Session, challenge: Challenge) -> None:
        calls.append(challenge.id)

    monkeypatch.setattr(definitions, "pinned_manifest", recording)
    challenge = _challenge(db_session, definition, 1)
    _instance(db_session, run, challenge)
    _row(db_session, team, challenge, _S.active)
    _login(client, player)

    _read(client, route, challenge)

    assert calls == []


# --- requires ---------------------------------------------------------------------------------


@ROUTES
@pytest.mark.parametrize(
    ("explicit_solved", "reward_solved"),
    [(True, False), (False, True), (True, True), (False, False)],
)
def test_requires_lists_both_sources_in_order_each_title_as_the_team_reads_it(
    client: TestClient, db_session: Session, route: str, explicit_solved: bool, reward_solved: bool
) -> None:
    definition, run = _world(db_session)
    team, player = _team(db_session, run)
    explicit_dep = _challenge(db_session, definition, 1)
    reward_dep = _challenge(db_session, definition, 2)
    dependent = _challenge(db_session, definition, 3)
    # The reward edge is written first: the list follows the prerequisites' `order`, not the edges'.
    make_challenge_dependency(db_session, dependent, reward_dep, source=DependencySource.reward)
    make_challenge_dependency(db_session, dependent, explicit_dep)
    for challenge, solved in ((explicit_dep, explicit_solved), (reward_dep, reward_solved)):
        _row(db_session, team, challenge, _S.solved if solved else _S.startable)
    _row(db_session, team, dependent, _S.locked)
    _login(client, player)

    entry = _read(client, route, dependent)

    assert _required(entry) == [
        {
            "order": 1,
            "title": explicit_dep.title if explicit_solved else _placeholder(explicit_dep),
        },
        {"order": 2, "title": reward_dep.title if reward_solved else _placeholder(reward_dep)},
    ]
    assert all(set(item) == {"order", "title"} for item in _required(entry))
    prerequisites_json = json.dumps(entry["requires"])
    for prerequisite in (explicit_dep, reward_dep):
        for value in (
            str(prerequisite.id),
            prerequisite.slug,
            prerequisite.minigame_id,
            prerequisite.minigame_host_label,
        ):
            assert value not in prerequisites_json


@ROUTES
def test_a_challenge_with_no_dependency_requires_an_empty_list(
    client: TestClient, db_session: Session, route: str
) -> None:
    definition, run = _world(db_session)
    team, player = _team(db_session, run)
    challenge = _challenge(db_session, definition, 1)
    _row(db_session, team, challenge, _S.startable)
    _login(client, player)

    assert _read(client, route, challenge)["requires"] == []


@ROUTES
def test_requires_is_listed_in_every_state_of_the_dependent(
    client: TestClient, db_session: Session, route: str
) -> None:
    """A team may know where a challenge sits (Concept §1): the list is the same on a locked row as
    on a solved one, and each title is the team's own."""
    definition, run = _world(db_session)
    prerequisite = _challenge(db_session, definition, 1)
    dependent = _challenge(db_session, definition, 2)
    make_challenge_dependency(db_session, dependent, prerequisite)
    _instance(db_session, run, dependent)
    for state in _ALL_STATES:
        team, player = _team(db_session, run)
        _row(db_session, team, prerequisite, _S.startable)
        _row(db_session, team, dependent, state)
        _login(client, player)
        assert _required(_read(client, route, dependent)) == [
            {"order": 1, "title": _placeholder(prerequisite)}
        ], state


# --- three teams on one chain: the caller's own rows, never another's --------------------------


@ROUTES
def test_three_teams_on_one_chain_each_read_their_own_titles_and_game_titles(
    client: TestClient, db_session: Session, route: str
) -> None:
    definition, run = _world(db_session)
    required = _challenge(db_session, definition, 1)
    dependent = _challenge(db_session, definition, 2)
    make_challenge_dependency(db_session, dependent, required)
    for challenge in (required, dependent):
        _instance(db_session, run, challenge)
    _pin(db_session, required, {"en": "REQUIRED-GAME"})
    _pin(db_session, dependent, {"en": "DEPENDENT-GAME"})
    solved_team, solved_player = _team(db_session, run)
    started_team, started_player = _team(db_session, run)
    unstarted_team, unstarted_player = _team(db_session, run)
    _row(db_session, solved_team, required, _S.solved)
    _row(db_session, solved_team, dependent, _S.startable)
    _row(db_session, started_team, required, _S.active)
    _row(db_session, started_team, dependent, _S.locked)
    _row(db_session, unstarted_team, required, _S.startable)
    _row(db_session, unstarted_team, dependent, _S.locked)
    expected = [
        (solved_player, {"en": "REQUIRED-GAME"}, required.title),
        (started_player, _game_placeholder(required), _placeholder(required)),
        (unstarted_player, _game_placeholder(required), _placeholder(required)),
    ]

    for player, required_game_title, required_title in expected:
        _login(client, player)
        required_entry = _read(client, route, required)
        dependent_entry = _read(client, route, dependent)
        assert required_entry["game_title"] == required_game_title
        assert _required(dependent_entry) == [{"order": 1, "title": required_title}]
        assert dependent_entry["game_title"] == _game_placeholder(dependent)
        assert "DEPENDENT-GAME" not in json.dumps(dependent_entry)


# --- solved_at --------------------------------------------------------------------------------


def _at(day: int, hour: int, minute: int) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


@ROUTES
def test_solved_at_is_the_rows_own_solve_time_and_never_the_start_or_another_teams(
    client: TestClient, db_session: Session, route: str
) -> None:
    definition, run = _world(db_session)
    challenge = _challenge(db_session, definition, 1)
    _instance(db_session, run, challenge)
    _pin(db_session, challenge)
    first, first_player = _team(db_session, run)
    second, second_player = _team(db_session, run)
    times = {
        first_player.id: (_at(1, 9, 0), _at(1, 10, 30)),
        second_player.id: (_at(2, 9, 5), _at(2, 11, 45)),
    }
    _row(db_session, first, challenge, _S.solved, started_at=_at(1, 9, 0), solved_at=_at(1, 10, 30))
    _row(
        db_session, second, challenge, _S.solved, started_at=_at(2, 9, 5), solved_at=_at(2, 11, 45)
    )

    for player in (first_player, second_player):
        _login(client, player)
        started, solved = times[player.id]
        served = datetime.fromisoformat(_read(client, route, challenge)["solved_at"])
        assert served == solved
        assert served != started
        assert served not in {t for pair in times.values() for t in pair if t != solved}


@ROUTES
@pytest.mark.parametrize("state", [s for s in _ALL_STATES if s is not TeamChallengeState.solved])
def test_solved_at_is_absent_as_a_key_whatever_the_stored_column_says(
    client: TestClient, db_session: Session, route: str, state: TeamChallengeState
) -> None:
    """The state alone decides: a cancelled row can still carry a stale `solved_at`."""
    definition, run = _world(db_session)
    team, player = _team(db_session, run)
    challenge = _challenge(db_session, definition, 1)
    _instance(db_session, run, challenge)
    _row(db_session, team, challenge, state, solved_at=_at(1, 10, 30))
    _login(client, player)

    assert "solved_at" not in _read(client, route, challenge)


@ROUTES
def test_a_force_solved_row_serves_the_stored_solve_time(
    client: TestClient, db_session: Session, route: str
) -> None:
    definition, run = _world(db_session)
    team, player = _team(db_session, run)
    challenge = _challenge(db_session, definition, 1)
    _instance(db_session, run, challenge)
    _row(db_session, team, challenge, _S.solved, started_at=None, solved_at=_at(3, 8, 15))
    _login(client, player)

    assert datetime.fromisoformat(_read(client, route, challenge)["solved_at"]) == _at(3, 8, 15)


# --- accepts_flag -----------------------------------------------------------------------------


@ROUTES
@pytest.mark.parametrize("state", _ALL_STATES)
@pytest.mark.parametrize("mode", [SolveMode.flag, SolveMode.callback])
def test_accepts_flag_is_served_while_the_row_is_active_alone(
    client: TestClient, db_session: Session, route: str, state: TeamChallengeState, mode: SolveMode
) -> None:
    definition, run = _world(db_session)
    team, player = _team(db_session, run)
    challenge = _challenge(db_session, definition, 1)
    _instance(db_session, run, challenge, mode)
    _row(db_session, team, challenge, state)
    _login(client, player)

    entry = _read(client, route, challenge)

    if state is _S.active:
        assert entry["accepts_flag"] is (mode is SolveMode.flag)
    else:
        assert "accepts_flag" not in entry


@ROUTES
@pytest.mark.parametrize(
    ("instance_mode", "manifest_mode"),
    [(SolveMode.flag, "callback"), (SolveMode.callback, "flag"), (SolveMode.flag, None)],
    ids=["flag-instance", "callback-instance", "no-manifest"],
)
def test_accepts_flag_follows_the_instance_and_never_the_manifest(
    client: TestClient,
    db_session: Session,
    route: str,
    instance_mode: SolveMode,
    manifest_mode: str | None,
) -> None:
    """The mode the flag route refuses on (`api/challenges.py`, `solve_mode_mismatch`)."""
    definition, run = _world(db_session)
    team, player = _team(db_session, run)
    challenge = _challenge(db_session, definition, 1)
    _instance(db_session, run, challenge, instance_mode)
    if manifest_mode is not None:
        _pin(db_session, challenge, manifest={"solve_mode": manifest_mode})
    _row(db_session, team, challenge, _S.active)
    _login(client, player)

    assert _read(client, route, challenge)["accepts_flag"] is (instance_mode is SolveMode.flag)


@ROUTES
@pytest.mark.parametrize(
    "callers_instance_first", [True, False], ids=["callers-first", "other-first"]
)
@pytest.mark.parametrize("current_mode", [SolveMode.flag, SolveMode.callback])
def test_accepts_flag_reads_the_instance_of_the_callers_run_not_another_runs(
    client: TestClient,
    db_session: Session,
    route: str,
    current_mode: SolveMode,
    callers_instance_first: bool,
) -> None:
    """One definition, two runs, one minigame id, opposite modes: the caller's own run decides,
    whichever instance was written first — a lookup that forgot the run would take the last."""
    definition, old_run = _world(db_session, status=RunStatus.finished)
    new_run = make_event_run(db_session, definition=definition, status=RunStatus.running)
    challenge = _challenge(db_session, definition, 1)
    other_mode = SolveMode.callback if current_mode is SolveMode.flag else SolveMode.flag
    runs = [(new_run, current_mode), (old_run, other_mode)]
    for run, mode in runs if callers_instance_first else reversed(runs):
        _instance(db_session, run, challenge, mode)
    team, player = _team(db_session, new_run)
    _row(db_session, team, challenge, _S.active)
    _login(client, player)

    assert _read(client, route, challenge)["accepts_flag"] is (current_mode is SolveMode.flag)


@ROUTES
@pytest.mark.parametrize("status", [RunStatus.paused, RunStatus.finished])
def test_accepts_flag_is_served_in_a_paused_and_a_finished_run(
    client: TestClient, db_session: Session, route: str, status: RunStatus
) -> None:
    definition, run = _world(db_session, status=status)
    team, player = _team(db_session, run)
    challenge = _challenge(db_session, definition, 1)
    _instance(db_session, run, challenge, SolveMode.callback)
    _row(db_session, team, challenge, _S.active)
    _login(client, player)

    assert _read(client, route, challenge)["accepts_flag"] is False


# --- an active row without its instance breaks an invariant ------------------------------------


@pytest.mark.parametrize("broken_first", [True, False], ids=["broken-first", "broken-last"])
def test_an_active_row_without_an_instance_fails_that_teams_every_read(
    client: TestClient,
    db_session: Session,
    caplog: pytest.LogCaptureFixture,
    broken_first: bool,
) -> None:
    """Provisioning creates the instance before the row is `active`. A row without one fails the
    whole request of its team — list and every detail, unknown and foreign ids included — and the
    log names the challenge; a second team of the run whose own instance is valid reads on."""
    definition, run = _world(db_session)
    orders = (1, 2, 3) if broken_first else (3, 2, 1)
    broken, good, other_game = (_challenge(db_session, definition, o) for o in orders)
    foreign = _challenge(db_session, make_event_definition(db_session), 1)
    _instance(db_session, run, other_game)
    team, player = _team(db_session, run)
    second_team, second_player = _team(db_session, run)
    _row(db_session, team, broken, _S.active)
    _row(db_session, team, good, _S.startable)
    _row(db_session, team, other_game, _S.startable)
    _row(db_session, second_team, broken, _S.startable)
    _row(db_session, second_team, good, _S.startable)
    _row(db_session, second_team, other_game, _S.active)
    _login(client, player)
    own = _lenient(client)

    for path in (
        LIST,
        f"{LIST}/{broken.id}",
        f"{LIST}/{good.id}",
        f"{LIST}/{uuid.uuid4()}",
        f"{LIST}/{foreign.id}",
    ):
        caplog.clear()
        response = own.get(path)
        assert_is_a_problem(response, status=500, code="internal_error")
        for value in (broken.minigame_id, "instance", "solve_mode"):
            assert value not in response.text
        errors = _errors(caplog)
        assert len(errors) == 1 and str(broken.id) in errors[0], (path, errors)

    _login(client, second_player)
    listed = _items(client)
    assert listed[str(other_game.id)]["accepts_flag"] is True
    assert listed[str(broken.id)]["state"] == "startable"
    assert _detail(client, broken).status_code == 200


# --- requires: a title that carries a placeholder is not copied --------------------------------

_LEGACY_TITLES = {
    "one-language": {"en": "The Vault", "de": "{{minigame.hidden-game.host}}"},
    "every-language": {
        "en": "{{minigame.hidden-game.port}}",
        "de": "{{minigame.hidden-game.host}}",
    },
    "unterminated-after-text": {"en": "The Vault", "de": "Prefix {{minigame.hidden-game.host"},
    "unknown-complete": {"en": "The Vault", "de": "{{no.such.thing}}"},
}
_CLEAN_TITLES = {
    "closer-only": {"en": "The Vault", "de": "a }} b"},
    "lone-brace": {"en": "A { B", "de": "C"},
    "ordinary": {"en": "The Vault", "de": "Der Tresor"},
}


def _legacy_chain(
    db: Session,
    *,
    title: dict[str, str],
    text: dict[str, str] | None = None,
    status: RunStatus = RunStatus.running,
    sources: tuple[DependencySource, ...] = (DependencySource.explicit,),
) -> dict[str, Any]:
    """A solved prerequisite A whose stored title is `title` (a definition validated before the
    SDK refused a placeholder there), a valid pinned manifest for it, and one dependent per source,
    each in the state its place in the chain gives it."""
    definition, run = _world(db, status=status)
    team, player = _team(db, run)
    prerequisite = _challenge(db, definition, 1, title=title, **({"text": text} if text else {}))
    _instance(db, run, prerequisite)
    _pin(db, prerequisite)
    _row(db, team, prerequisite, _S.solved)
    dependents: list[Challenge] = []
    for index, source in enumerate(sources):
        dependent = _challenge(db, definition, 2 + index)
        make_challenge_dependency(db, dependent, prerequisite, source=source)
        _row(db, team, dependent, _S.startable)
        dependents.append(dependent)
    return {
        "definition": definition,
        "run": run,
        "team": team,
        "player": player,
        "prerequisite": prerequisite,
        "dependents": dependents,
    }


@pytest.mark.parametrize("title", list(_LEGACY_TITLES), ids=list(_LEGACY_TITLES))
def test_a_prerequisite_title_with_an_opener_is_not_copied_into_requires_when_its_own_read_fails(
    client: TestClient, db_session: Session, caplog: pytest.LogCaptureFixture, title: str
) -> None:
    """The case that makes the guard necessary: the prerequisite's text cannot be rendered, so the
    team cannot read its title anywhere — the list and its own detail answer the sanitized failure —
    and the dependent's detail, which does answer, must not carry the title instead."""
    world = _legacy_chain(db_session, title=_LEGACY_TITLES[title], text={"en": "{{no.such.thing}}"})
    prerequisite, [dependent] = world["prerequisite"], world["dependents"]
    _login(client, world["player"])
    caplog.clear()

    listing = client.get(LIST)
    own_detail = client.get(f"{LIST}/{prerequisite.id}")
    assert listing.status_code == own_detail.status_code == 500
    assert listing.json()["code"] == own_detail.json()["code"] == "placeholder_unresolved"
    caplog.clear()
    detail = client.get(f"{LIST}/{dependent.id}")

    assert detail.status_code == 200, detail.text
    assert _required(detail.json()) == [{"order": 1, "title": _placeholder(prerequisite)}]
    for value in (*_LEGACY_TITLES[title].values(), _NAMED_GAME, "{{"):
        assert value not in detail.text
    errors = _errors(caplog)
    assert len(errors) == 1 and str(prerequisite.id) in errors[0], errors


@ROUTES
@pytest.mark.parametrize("title", list(_LEGACY_TITLES), ids=list(_LEGACY_TITLES))
def test_the_guard_covers_every_kind_of_dependent_and_both_sources(
    client: TestClient, db_session: Session, route: str, title: str
) -> None:
    """Where the prerequisite's own read succeeds: a hidden dependent, a text-bearing one and a
    solved one, over an explicit and a reward edge. The prerequisite's own title is not touched."""
    world = _legacy_chain(
        db_session,
        title=_LEGACY_TITLES[title],
        sources=(DependencySource.explicit, DependencySource.reward, DependencySource.explicit),
    )
    db, run, team = db_session, world["run"], world["team"]
    prerequisite = world["prerequisite"]
    hidden, active, solved = world["dependents"]
    for dependent, state in ((active, _S.active), (solved, _S.solved)):
        row = db.get(TeamChallenge, (team.id, dependent.id))
        assert row is not None
        row.state = state
        row.started_at = row.solved_at = datetime.now(UTC)
        if state is _S.active:
            row.solved_at = None
        _instance(db, run, dependent)
        _pin(db, dependent)
    db.commit()
    _login(client, world["player"])

    entries = [_read(client, route, dependent) for dependent in (hidden, active, solved)]

    assert [e["state"] for e in entries] == ["startable", "active", "solved"]
    for entry in entries:
        assert _required(entry) == [{"order": 1, "title": _placeholder(prerequisite)}]
        for value in (*_LEGACY_TITLES[title].values(), _NAMED_GAME):
            assert value not in json.dumps(entry)
    assert _read(client, route, prerequisite)["title"] == prerequisite.title


@ROUTES
@pytest.mark.parametrize("title", list(_CLEAN_TITLES), ids=list(_CLEAN_TITLES))
@pytest.mark.parametrize("status", [RunStatus.running, RunStatus.finished])
def test_a_title_without_an_opener_is_copied_as_authored_and_logs_nothing(
    client: TestClient,
    db_session: Session,
    caplog: pytest.LogCaptureFixture,
    route: str,
    title: str,
    status: RunStatus,
) -> None:
    world = _legacy_chain(db_session, title=_CLEAN_TITLES[title], status=status)
    [dependent] = world["dependents"]
    _login(client, world["player"])
    caplog.clear()

    entry = _read(client, route, dependent)

    assert _required(entry) == [{"order": 1, "title": _CLEAN_TITLES[title]}]
    assert _errors(caplog) == []


@ROUTES
@pytest.mark.parametrize("status", [RunStatus.running, RunStatus.finished])
def test_a_finished_run_guards_the_title_too(
    client: TestClient, db_session: Session, route: str, status: RunStatus
) -> None:
    world = _legacy_chain(db_session, title=_LEGACY_TITLES["one-language"], status=status)
    [dependent] = world["dependents"]
    _login(client, world["player"])

    entry = _read(client, route, dependent)

    assert _required(entry) == [{"order": 1, "title": _placeholder(world["prerequisite"])}]
    assert _NAMED_GAME not in json.dumps(entry)


@ROUTES
def test_a_team_that_has_not_solved_the_prerequisite_reads_a_placeholder_and_no_error(
    client: TestClient, db_session: Session, caplog: pytest.LogCaptureFixture, route: str
) -> None:
    world = _legacy_chain(db_session, title=_LEGACY_TITLES["one-language"])
    other, other_player = _team(db_session, world["run"])
    prerequisite, [dependent] = world["prerequisite"], world["dependents"]
    _row(db_session, other, prerequisite, _S.startable)
    _row(db_session, other, dependent, _S.locked)
    _login(client, other_player)
    caplog.clear()

    entry = _read(client, route, dependent)

    assert _required(entry) == [{"order": 1, "title": _placeholder(prerequisite)}]
    assert _errors(caplog) == []


# --- the log: one line per affected challenge per request ---------------------------------------


@ROUTES
def test_a_prerequisite_referenced_by_two_dependents_is_logged_once_per_request(
    client: TestClient, db_session: Session, caplog: pytest.LogCaptureFixture, route: str
) -> None:
    world = _legacy_chain(
        db_session,
        title=_LEGACY_TITLES["one-language"],
        sources=(DependencySource.explicit, DependencySource.reward),
    )
    prerequisite, dependents = world["prerequisite"], world["dependents"]
    _login(client, world["player"])

    for dependent in (*dependents, *dependents):
        caplog.clear()
        _read(client, route, dependent)
        errors = _errors(caplog)
        assert len(errors) == 1 and str(prerequisite.id) in errors[0], errors


@ROUTES
def test_a_challenge_with_a_guarded_title_and_a_missing_manifest_is_logged_once(
    client: TestClient, db_session: Session, caplog: pytest.LogCaptureFixture, route: str
) -> None:
    definition, run = _world(db_session)
    team, player = _team(db_session, run)
    prerequisite = _challenge(db_session, definition, 1, title=_LEGACY_TITLES["one-language"])
    dependent = _challenge(db_session, definition, 2)
    make_challenge_dependency(db_session, dependent, prerequisite)
    _instance(db_session, run, prerequisite)
    _row(db_session, team, prerequisite, _S.solved)
    _row(db_session, team, dependent, _S.startable)
    _login(client, player)
    caplog.clear()

    _read(client, route, dependent)

    errors = _errors(caplog)
    assert len(errors) == 1 and str(prerequisite.id) in errors[0], errors


@ROUTES
def test_two_affected_challenges_are_each_logged_once_beside_a_clean_one(
    client: TestClient, db_session: Session, caplog: pytest.LogCaptureFixture, route: str
) -> None:
    definition, run = _world(db_session)
    team, player = _team(db_session, run)
    first = _challenge(db_session, definition, 1, title=_LEGACY_TITLES["one-language"])
    second = _challenge(db_session, definition, 2, title=_LEGACY_TITLES["every-language"])
    clean = _challenge(db_session, definition, 3)
    dependents = [_challenge(db_session, definition, order) for order in (4, 5)]
    for prerequisite in (first, second):
        for dependent in dependents:
            make_challenge_dependency(db_session, dependent, prerequisite)
    for challenge in (first, second, clean):
        _instance(db_session, run, challenge)
        _pin(db_session, challenge)
        _row(db_session, team, challenge, _S.solved)
    for dependent in dependents:
        _row(db_session, team, dependent, _S.startable)
    _login(client, player)
    caplog.clear()

    _read(client, route, dependents[0])

    errors = _errors(caplog)
    assert len(errors) == 2, errors
    for affected in (first, second):
        assert sum(str(affected.id) in message for message in errors) == 1, errors
    assert not any(str(clean.id) in message for message in errors)


@ROUTES
def test_a_snapshot_of_clean_solved_rows_logs_nothing(
    client: TestClient, db_session: Session, caplog: pytest.LogCaptureFixture, route: str
) -> None:
    definition, run = _world(db_session)
    team, player = _team(db_session, run)
    solved = _challenge(db_session, definition, 1)
    dependent = _challenge(db_session, definition, 2)
    make_challenge_dependency(db_session, dependent, solved)
    _instance(db_session, run, solved)
    _pin(db_session, solved)
    _row(db_session, team, solved, _S.solved)
    _row(db_session, team, dependent, _S.startable)
    _login(client, player)
    caplog.clear()

    _read(client, route, dependent)

    assert _errors(caplog) == []


# --- eligibility is the same function over both sources ----------------------------------------


@pytest.mark.parametrize("mode", [UnlockMode.manual, UnlockMode.guided])
@pytest.mark.parametrize(
    ("explicit_solved", "reward_solved"), [(False, True), (True, False), (True, True)]
)
def test_a_dependent_is_offered_and_startable_only_when_every_source_is_solved(
    client: TestClient,
    db_session: Session,
    mode: UnlockMode,
    explicit_solved: bool,
    reward_solved: bool,
) -> None:
    """The dependent has the lowest order, so a guided read that forgot one source offers it."""
    definition, run = _world(db_session, unlock_mode=mode)
    dependent, explicit_dep, reward_dep, competitor = (
        _challenge(db_session, definition, order) for order in (1, 2, 3, 4)
    )
    make_challenge_dependency(db_session, dependent, explicit_dep)
    make_challenge_dependency(db_session, dependent, reward_dep, source=DependencySource.reward)
    team, player = _team(db_session, run)
    _row(db_session, team, dependent, _S.locked)
    _row(db_session, team, explicit_dep, _S.solved if explicit_solved else _S.startable)
    _row(db_session, team, reward_dep, _S.solved if reward_solved else _S.startable)
    _row(db_session, team, competitor, _S.startable)
    _login(client, player)
    eligible = {competitor.order_num}
    if explicit_solved and reward_solved:
        eligible.add(dependent.order_num)
    if not explicit_solved:
        eligible.add(explicit_dep.order_num)
    if not reward_solved:
        eligible.add(reward_dep.order_num)
    if mode is UnlockMode.guided:
        eligible = {min(eligible)}

    for route in ("list", "detail"):
        offers = {
            c.order_num: _read(client, route, c)["offered"]
            for c in (dependent, explicit_dep, reward_dep, competitor)
        }
        assert {order for order, offered in offers.items() if offered} == eligible, route
        assert _required(_read(client, route, dependent)) == [
            {
                "order": 2,
                "title": explicit_dep.title if explicit_solved else _placeholder(explicit_dep),
            },
            {"order": 3, "title": reward_dep.title if reward_solved else _placeholder(reward_dep)},
        ]

    response = client.post(f"{LIST}/{dependent.id}/start")
    if dependent.order_num in eligible:
        assert response.status_code == 200, response.text
    else:
        assert response.status_code == 409, response.text
        assert response.json()["code"] == "challenge_not_offered"


# --- the published contract of the four variants -----------------------------------------------

_HIDDEN, _SERVED = "ParticipantChallengeOut", "ParticipantServedChallengeOut"
_ACTIVE, _SOLVED = "ParticipantActiveChallengeOut", "ParticipantSolvedChallengeOut"
_VARIANT_STATES = {
    _HIDDEN: {"locked", "startable"},
    _SERVED: {"provisioning", "provision_failed"},
    _ACTIVE: {"active"},
    _SOLVED: {"solved"},
}


def _schemas() -> dict[str, Any]:
    return create_app().openapi()["components"]["schemas"]


def _union_members(schema: dict[str, Any]) -> set[str]:
    return {ref["$ref"].rsplit("/", 1)[-1] for ref in schema["anyOf"]}


def _states(schema: dict[str, Any]) -> set[str]:
    state = schema["properties"]["state"]
    return set(state["enum"]) if "enum" in state else {state["const"]}


def test_both_routes_publish_the_staff_model_and_four_disjoint_participant_variants() -> None:
    schemas = _schemas()
    listed = _union_members(schemas["ChallengeListResponse"]["properties"]["items"]["items"])
    detail = _union_members(schemas["ChallengeDetailResponse"])

    assert listed == detail == {"StaffChallengeOut", *_VARIANT_STATES}
    seen: set[str] = set()
    for name, states in _VARIANT_STATES.items():
        assert _states(schemas[name]) == states, name
        assert not seen & states
        seen |= states
    assert seen == {state.value for state in TeamChallengeState}


def test_the_variants_require_exactly_the_fields_their_states_serve() -> None:
    schemas = _schemas()
    common = {"id", "order", "title", "points", "hint_cost", "hint_cap", "state", "offered"}
    common |= {"game_title", "requires"}
    expected_extra = {
        _HIDDEN: set(),
        _SERVED: {"text"},
        _ACTIVE: {"text", "accepts_flag"},
        _SOLVED: {"text", "solved_at"},
    }
    for name, extra in expected_extra.items():
        schema = schemas[name]
        assert set(schema["required"]) == common | extra, name
        assert set(schema["properties"]) == common | extra, name
        assert schema["additionalProperties"] is False, name
        assert {"type": "null"} in schema["properties"]["hint_cap"]["anyOf"]
    assert schemas[_ACTIVE]["properties"]["accepts_flag"]["type"] == "boolean"
    solved_at = schemas[_SOLVED]["properties"]["solved_at"]
    assert solved_at["type"] == "string" and solved_at["format"] == "date-time"
    for name in (_HIDDEN, _SERVED, _ACTIVE, _SOLVED):
        assert "null" not in str(schemas[name]["properties"].get("solved_at", ""))
        assert "null" not in str(schemas[name]["properties"].get("accepts_flag", ""))
    required_item = schemas["RequiredChallengeOut"]
    assert set(required_item["properties"]) == {"order", "title"} == set(required_item["required"])
    assert required_item["additionalProperties"] is False
    assert {"game_title", "requires", "solved_at", "accepts_flag"}.isdisjoint(
        schemas["StaffChallengeOut"]["properties"]
    )


def _validator() -> Draft202012Validator:
    return Draft202012Validator(
        {
            "$ref": "#/components/schemas/ChallengeListResponse",
            "components": {"schemas": _schemas()},
        }
    )


def _body(state: str, **extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "order": 1,
        "title": {"en": "Challenge 1"},
        "points": 10,
        "hint_cost": 1,
        "hint_cap": None,
        "state": state,
        "offered": False,
        "game_title": {"en": "Game 1"},
        "requires": [{"order": 0, "title": {"en": "Challenge 0"}}],
    }
    return {"items": [{**base, **extra}]}


@pytest.mark.parametrize(
    "body",
    [
        _body("locked"),
        _body("startable"),
        _body("provisioning", text={"en": "t"}),
        _body("provision_failed", text={"en": "t"}),
        _body("active", text={"en": "t"}, accepts_flag=False),
        _body("solved", text={"en": "t"}, solved_at="2026-12-01T10:30:00Z"),
    ],
    ids=["locked", "startable", "provisioning", "provision_failed", "active", "solved"],
)
def test_the_published_schema_accepts_a_body_of_each_state(body: dict[str, Any]) -> None:
    _validator().validate(body)


@pytest.mark.parametrize(
    "body",
    [
        _body("active", text={"en": "t"}),
        _body("solved", text={"en": "t"}),
        _body("solved", text={"en": "t"}, solved_at=None),
        _body("active", text={"en": "t"}, accepts_flag=None),
        _body("startable", solved_at="2026-12-01T10:30:00Z"),
        _body("provisioning", text={"en": "t"}, accepts_flag=True),
        _body("locked", text={"en": "t"}),
        _body("startable", requires=[{"order": 0, "title": {"en": "x"}, "id": "x"}]),
        {"items": [{k: v for k, v in _body("startable")["items"][0].items() if k != "game_title"}]},
        {"items": [{k: v for k, v in _body("startable")["items"][0].items() if k != "requires"}]},
    ],
    ids=[
        "active-without-flag",
        "solved-without-time",
        "solved-null-time",
        "active-null-flag",
        "startable-with-solved-at",
        "provisioning-with-flag",
        "locked-with-text",
        "requires-with-id",
        "no-game-title",
        "no-requires",
    ],
)
def test_the_published_schema_refuses_a_body_that_breaks_a_states_fields(
    body: dict[str, Any],
) -> None:
    assert not _validator().is_valid(body)
