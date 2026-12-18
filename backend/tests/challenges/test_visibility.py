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

import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from gameframework.db.models.authoring import Challenge, EventDefinition, UnlockMode
from gameframework.db.models.identity import Role, User
from gameframework.db.models.play import TeamChallenge, TeamChallengeState
from gameframework.db.models.runs import EventRun, RunStatus, Team
from gameframework.main import create_app
from gameframework.services import challenges as challenge_service
from gameframework.services.definitions import pinned_manifest
from gameframework.services.passwords import hash_password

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
_PARTICIPANT_KEYS = {"id", "order", "title", "points", "hint_cost", "hint_cap", "state", "offered"}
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
    assert set(entry) == _PARTICIPANT_KEYS | ({"text"} if text_served else set())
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
    "minigame_name_solved",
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
def test_a_participants_entries_carry_exactly_the_ruled_keys(
    client: TestClient, leak_world: dict[str, Any], route: str
) -> None:
    """A new field — a dependency edge, a version, `solved_at`, an attempt counter — fails here."""
    _login(client, leak_world["player"])
    solved, active, unstarted = leak_world["challenges"]

    assert set(_read(client, route, solved)) == _PARTICIPANT_KEYS | {"text"}
    assert set(_read(client, route, active)) == _PARTICIPANT_KEYS | {"text"}
    assert set(_read(client, route, unstarted)) == _PARTICIPANT_KEYS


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
    hidden, shown = schemas["ParticipantChallengeOut"], schemas["ParticipantChallengeTextOut"]
    staff = schemas["StaffChallengeOut"]

    assert "text" not in hidden["properties"]
    assert "text" in shown["required"]
    assert "null" not in str(shown["properties"]["text"])
    for component in (hidden, shown):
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
