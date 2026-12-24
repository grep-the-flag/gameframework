"""M3-Task-Plan.md Task 17: authored text is rendered for the reading team (api-surface.md §2.7
"Authored text is rendered per team"; SDK contract §3.2; data-model.md §3.16).

Three routes serve authored text to a participant — `GET /event` (the story), `GET /challenges` and
`GET /challenges/{id}` (a challenge's text) — and every one is driven here through a real login.
Staff read the source on the same three.
"""

import itertools
import logging
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from gameframework_sdk.validation import _placeholders  # pyright: ignore[reportPrivateUsage]
from sqlalchemy.orm import Session

from gameframework.api import event as event_api
from gameframework.config import get_settings
from gameframework.db.models.authoring import Challenge, EventDefinition
from gameframework.db.models.identity import Role, User
from gameframework.db.models.play import TeamChallengeState
from gameframework.db.models.runs import EventRun, RunStatus, Team
from gameframework.db.models.runtime import PortContainer
from gameframework.services.passwords import hash_password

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

EVENT = "/api/v1/event"
LIST = "/api/v1/challenges"
STAFF_PASSWORD = "Staff-Passw0rd!"
_LOGGER = "gameframework.services.substitution"
_S = TeamChallengeState
_PROBLEM_KEYS = {"type", "title", "status", "code", "request_id"}

# Live host ports are unique across the installation (data-model.md §6).
_host_ports: Iterator[int] = itertools.count(40000)


# --- fixtures ---------------------------------------------------------------------------------


def _languages(text: str) -> dict[str, str]:
    return {"en": text, "de": f"Deutsch {text}"}


def _story(db: Session, definition: EventDefinition, text: str) -> None:
    definition.story = _languages(text)
    db.commit()


def _world(
    db: Session, *, status: RunStatus = RunStatus.running
) -> tuple[EventDefinition, EventRun]:
    definition = make_event_definition(db)
    return definition, make_event_run(db, definition=definition, status=status)


def _account(db: Session) -> User:
    username = f"player-{uuid.uuid4().hex[:10]}"
    return make_user(
        db,
        username=username,
        role=Role.player,
        must_change_password=False,
        password_hash=hash_password(username),
    )


def _member(db: Session, run: EventRun, team: Team, handle: str) -> User:
    user = _account(db)
    make_participation(db, user=user, run=run, team_id=team.id, handle=handle)
    return user


def _login(client: TestClient, user: User) -> None:
    client.cookies.clear()
    password = user.username if user.role is Role.player else STAFF_PASSWORD
    response = client.post(
        "/api/v1/auth/login", json={"username": user.username, "password": password}
    )
    assert response.status_code == 200, response.text


def _teamless(client: TestClient, db: Session, run: EventRun, handle: str) -> User:
    """A participant of no team in a `created` run, logged in. A fresh login there is refused, as
    one without a participation is (§2.2), so the session is issued first, directly, with
    `issue_session`."""
    user = _account(db)
    sign_in_directly(client, db, user)
    make_participation(db, user=user, run=run, handle=handle)
    return user


def _challenge(
    db: Session,
    definition: EventDefinition,
    order: int,
    minigame_id: str,
    text: str,
    **overrides: Any,
) -> Challenge:
    return make_challenge(
        db,
        definition=definition,
        order_num=order,
        minigame_id=minigame_id,
        text=_languages(text),
        **overrides,
    )


# `solved` by default: it serves its text, and a team may hold only one `active` row.
def _serve(db: Session, team: Team, challenge: Challenge, state: _S = _S.solved) -> None:
    started = None if state in (_S.locked, _S.startable) else datetime.now(UTC)
    solved = datetime.now(UTC) if state is _S.solved else None
    make_team_challenge(db, team, challenge, state=state, started_at=started, solved_at=solved)


def _publish(
    db: Session,
    run: EventRun,
    minigame_id: str,
    *container_ports: int,
    released: bool = False,
    hostname: str | None = None,
) -> dict[int, int]:
    """The run's instance of `minigame_id` with one published port per container port, the second
    one on the companion container. Returns container port -> host port."""
    instance = make_minigame_instance(db, run=run, minigame_id=minigame_id, hostname=hostname)
    published: dict[int, int] = {}
    for index, container_port in enumerate(container_ports):
        published[container_port] = next(_host_ports)
        make_minigame_port(
            db,
            instance,
            container_port=container_port,
            host_port=published[container_port],
            container=PortContainer.companion if index else PortContainer.main,
            released_at=datetime.now(UTC) if released else None,
        )
    return published


# --- reading ----------------------------------------------------------------------------------


def _story_of(client: TestClient) -> dict[str, str]:
    response = client.get(EVENT)
    assert response.status_code == 200, response.text
    return response.json()["definition"]["story"]


def _text_of(client: TestClient, challenge: Challenge) -> dict[str, str]:
    """The challenge's served text, which the list and the detail route must agree on."""
    listing = client.get(LIST)
    assert listing.status_code == 200, listing.text
    [entry] = [item for item in listing.json()["items"] if item["id"] == str(challenge.id)]
    detail = client.get(f"{LIST}/{challenge.id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["text"] == entry["text"]
    return entry["text"]


def _assert_unresolved(response: httpx.Response, *unsaid: str) -> None:
    assert response.status_code == 500, response.text
    body = response.json()
    assert body["code"] == "placeholder_unresolved"
    assert set(body) == _PROBLEM_KEYS
    for value in ("{{", *unsaid):
        assert value not in response.text


def _errors(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == _LOGGER and record.levelno == logging.ERROR
    ]


# --- what a participant reads -----------------------------------------------------------------


def test_every_variable_and_form_is_substituted_in_every_language(
    client: TestClient, db_session: Session
) -> None:
    definition, run = _world(db_session)
    team = make_team(db_session, run=run)
    player = _member(db_session, run, team, "Heron")
    first_ports = _publish(db_session, run, "game-a", 22)
    second_ports = _publish(db_session, run, "game-b", 80)
    first = _challenge(
        db_session,
        definition,
        1,
        "game-a",
        "{{team.handle}} {{player.handle}} ssh -p {{minigame.port}} {{minigame.host}} "
        "web {{minigame.game-b.port}} }}",
    )
    second = _challenge(db_session, definition, 2, "game-b", "{{minigame.port.80}}")
    _story(
        db_session,
        definition,
        "{{team.handle}} {{player.handle}} {{minigame.game-a.host}}:{{minigame.game-a.port}} "
        "{{minigame.game-b.port.80}} }}",
    )
    _serve(db_session, team, first)
    _serve(db_session, team, second)
    host = get_settings().player_tcp_host
    _login(client, player)

    assert _text_of(client, first) == _languages(
        f"{team.handle} Heron ssh -p {first_ports[22]} {host} web {second_ports[80]} }}}}"
    )
    assert _text_of(client, second) == _languages(str(second_ports[80]))
    assert _story_of(client) == _languages(
        f"{team.handle} Heron {host}:{first_ports[22]} {second_ports[80]} }}}}"
    )


def test_a_substituted_value_is_not_read_again(client: TestClient, db_session: Session) -> None:
    definition, run = _world(db_session)
    team = make_team(db_session, run=run, handle="{{player.handle}}")
    player = _member(db_session, run, team, "Heron")
    _story(db_session, definition, "{{team.handle}}|{{player.handle}}")
    _login(client, player)

    assert _story_of(client) == _languages("{{player.handle}}|Heron")


def test_the_host_is_the_configured_one(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    definition, run = _world(db_session)
    team = make_team(db_session, run=run)
    player = _member(db_session, run, team, "Heron")
    _publish(db_session, run, "game-a", 22)
    challenge = _challenge(db_session, definition, 1, "game-a", "{{minigame.host}}")
    _story(db_session, definition, "{{minigame.game-a.host}}")
    _serve(db_session, team, challenge)
    monkeypatch.setattr(get_settings(), "player_tcp_host", "second-host.example.test")
    _login(client, player)

    assert _text_of(client, challenge) == _languages("second-host.example.test")
    assert _story_of(client) == _languages("second-host.example.test")


def test_identical_short_form_text_resolves_against_each_challenges_own_game(
    client: TestClient, db_session: Session
) -> None:
    definition, run = _world(db_session)
    team = make_team(db_session, run=run)
    player = _member(db_session, run, team, "Heron")
    first_ports = _publish(db_session, run, "game-a", 22)
    second_ports = _publish(db_session, run, "game-b", 22)
    first = _challenge(db_session, definition, 1, "game-a", "port {{minigame.port}}")
    second = _challenge(db_session, definition, 2, "game-b", "port {{minigame.port}}")
    _serve(db_session, team, first)
    _serve(db_session, team, second)
    _login(client, player)

    assert _text_of(client, first) == _languages(f"port {first_ports[22]}")
    assert _text_of(client, second) == _languages(f"port {second_ports[22]}")


def test_two_container_ports_each_get_their_own_host_port(
    client: TestClient, db_session: Session
) -> None:
    definition, run = _world(db_session)
    team = make_team(db_session, run=run)
    player = _member(db_session, run, team, "Heron")
    ports = _publish(db_session, run, "game-a", 22, 80)
    challenge = _challenge(
        db_session, definition, 1, "game-a", "{{minigame.port.22}} {{minigame.port.80}}"
    )
    _story(db_session, definition, "{{minigame.game-a.port.80}} {{minigame.game-a.port.22}}")
    _serve(db_session, team, challenge)
    _login(client, player)

    assert _text_of(client, challenge) == _languages(f"{ports[22]} {ports[80]}")
    assert _story_of(client) == _languages(f"{ports[80]} {ports[22]}")


@pytest.mark.parametrize("state", [_S.provisioning, _S.active, _S.provision_failed, _S.solved])
def test_text_is_substituted_in_every_state_that_serves_it(
    client: TestClient, db_session: Session, state: _S
) -> None:
    definition, run = _world(db_session)
    team = make_team(db_session, run=run)
    player = _member(db_session, run, team, "Heron")
    challenge = _challenge(db_session, definition, 1, "game-a", "{{player.handle}}")
    if state is _S.active:
        # An `active` row has its instance (data-model.md §3.15); without it the read fails.
        make_minigame_instance(db_session, run, minigame_id="game-a")
    _serve(db_session, team, challenge, state)
    _login(client, player)

    assert _text_of(client, challenge) == _languages("Heron")
    if state is _S.active:
        assert client.get(f"{LIST}/{challenge.id}").json()["accepts_flag"] is True


# --- whose values -----------------------------------------------------------------------------


def test_each_reader_gets_their_own_handle_their_teams_and_their_runs_port(
    client: TestClient, db_session: Session
) -> None:
    """Two members of one team, a second team, and a finished run of the same definition whose
    ports are released: every value belongs to the reader, in the run they are reading."""
    definition, old_run = _world(db_session, status=RunStatus.finished)
    run = make_event_run(db_session, definition=definition, status=RunStatus.running)
    challenge = _challenge(
        db_session,
        definition,
        1,
        "game-a",
        "{{team.handle}} {{player.handle}} {{minigame.port}}",
    )
    _story(db_session, definition, "{{team.handle}} {{player.handle}} {{minigame.game-a.port}}")
    old_ports = _publish(db_session, old_run, "game-a", 22, released=True)
    ports = _publish(db_session, run, "game-a", 22)
    team = make_team(db_session, run=run, handle="Otters")
    rival = make_team(db_session, run=run, handle="Badgers")
    old_team = make_team(db_session, run=old_run, handle="Voles")
    _serve(db_session, team, challenge)
    _serve(db_session, rival, challenge)
    _serve(db_session, old_team, challenge)
    heron = _member(db_session, run, team, "Heron")
    # The same account also played the finished run, and that participation is the newer one.
    make_participation(
        db_session,
        user=heron,
        run=old_run,
        team_id=old_team.id,
        handle="Ibis",
        created_at=datetime(2099, 1, 1, tzinfo=UTC),
    )
    teammate = _member(db_session, run, team, "Wren")
    other = _member(db_session, run, rival, "Crane")
    past_only = _member(db_session, old_run, old_team, "Swift")

    for reader, expected in [
        (heron, f"Otters Heron {ports[22]}"),
        (teammate, f"Otters Wren {ports[22]}"),
        (other, f"Badgers Crane {ports[22]}"),
        (past_only, f"Voles Swift {old_ports[22]}"),
    ]:
        _login(client, reader)
        assert _text_of(client, challenge) == _languages(expected)
        assert _story_of(client) == _languages(expected)


def test_a_participant_without_a_team_gets_every_value_they_have(
    client: TestClient, db_session: Session
) -> None:
    definition, run = _world(db_session, status=RunStatus.created)
    ports = _publish(db_session, run, "game-a", 22)
    _challenge(db_session, definition, 1, "game-a", "unused")
    _story(
        db_session,
        definition,
        "{{player.handle}} {{minigame.game-a.host}}:{{minigame.game-a.port}}",
    )
    _teamless(client, db_session, run, "Heron")

    host = get_settings().player_tcp_host
    assert _story_of(client) == _languages(f"Heron {host}:{ports[22]}")


def test_a_participant_without_a_team_has_no_team_handle(
    client: TestClient, db_session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    definition, run = _world(db_session, status=RunStatus.created)
    _story(db_session, definition, "{{team.handle}}")
    _teamless(client, db_session, run, "Heron")

    response = client.get(EVENT)

    _assert_unresolved(response, "team.handle")
    [message] = _errors(caplog)
    assert repr("{{team.handle}}") in message and str(run.id) in message


def test_every_value_comes_from_the_run_the_route_resolved(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A roster import lands between the route's resolution and the rendering, and would now win
    a second resolution: the story and the handle must still be the first run's."""
    definition, run = _world(db_session, status=RunStatus.created)
    _other_definition, later_run = _world(db_session, status=RunStatus.created)
    _story(db_session, definition, "{{player.handle}}")
    player = _teamless(client, db_session, run, "Heron")
    resolve = event_api.resolve_current_run

    def resolve_then_import(db: Session, user: User | None) -> EventRun | None:
        resolved = resolve(db, user)
        make_participation(
            db_session,
            user=player,
            run=later_run,
            handle="Ibis",
            created_at=datetime(2099, 1, 1, tzinfo=UTC),
        )
        return resolved

    monkeypatch.setattr(event_api, "resolve_current_run", resolve_then_import)

    response = client.get(EVENT)

    assert response.status_code == 200, response.text
    assert response.json()["run"]["id"] == str(run.id)
    assert response.json()["definition"]["story"] == _languages("Heron")


# --- staff, and text the caller may not read --------------------------------------------------


@pytest.mark.parametrize("role", [Role.admin, Role.gameadmin])
def test_staff_read_the_source_on_all_three_routes(
    client: TestClient, db_session: Session, role: Role
) -> None:
    definition, run = _world(db_session)
    source = "{{team.handle}} {{player.handle}} {{minigame.port}} {{no.such.thing}}"
    challenge = _challenge(db_session, definition, 1, "game-a", source)
    _story(db_session, definition, source)
    _publish(db_session, run, "game-a", 22)
    staff = make_user(
        db_session,
        role=role,
        must_change_password=False,
        password_hash=hash_password(STAFF_PASSWORD),
    )
    _login(client, staff)

    assert _text_of(client, challenge) == _languages(source)
    assert _story_of(client) == _languages(source)


def test_text_the_team_may_not_read_is_never_resolved(
    client: TestClient,
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    definition, run = _world(db_session)
    team = make_team(db_session, run=run)
    player = _member(db_session, run, team, "Heron")
    served = _challenge(db_session, definition, 1, "game-a", "{{player.handle}}")
    locked = _challenge(db_session, definition, 2, "game-a", "locked {{no.such.thing}}")
    startable = _challenge(db_session, definition, 3, "game-a", "startable {{unterminated")
    _serve(db_session, team, served)
    _serve(db_session, team, locked, _S.locked)
    _serve(db_session, team, startable, _S.startable)
    parsed: list[str] = []

    def record(text: str) -> Iterator[tuple[str, str | None]]:
        parsed.append(text)
        return _placeholders(text)

    monkeypatch.setattr(f"{_LOGGER}._placeholders", record)
    _login(client, player)

    assert _text_of(client, served) == _languages("Heron")
    for hidden in (locked, startable):
        assert client.get(f"{LIST}/{hidden.id}").status_code == 200
    assert set(parsed) == set(_languages("{{player.handle}}").values())
    assert _errors(caplog) == []


@pytest.mark.parametrize(
    ("good_order", "broken_order"), [(1, 2), (2, 1)], ids=["good-first", "broken-first"]
)
def test_another_challenges_broken_text_does_not_fail_the_detail_of_a_good_one(
    client: TestClient, db_session: Session, good_order: int, broken_order: int
) -> None:
    definition, run = _world(db_session)
    team = make_team(db_session, run=run)
    player = _member(db_session, run, team, "Heron")
    good = _challenge(db_session, definition, good_order, "game-a", "{{player.handle}}")
    broken = _challenge(db_session, definition, broken_order, "game-a", "{{no.such.thing}}")
    _serve(db_session, team, good)
    _serve(db_session, team, broken)
    _login(client, player)

    detail = client.get(f"{LIST}/{good.id}")

    assert detail.status_code == 200, detail.text
    assert detail.json()["text"] == _languages("Heron")
    _assert_unresolved(client.get(LIST), "no.such.thing")
    _assert_unresolved(client.get(f"{LIST}/{broken.id}"), "no.such.thing")


# --- unresolved -------------------------------------------------------------------------------


def _broken_world(db: Session, ports: tuple[int, ...]) -> tuple[EventDefinition, EventRun]:
    """`own-game` is this event's, publishing `ports`. `stray-game` has an instance and a port in
    this run, and only **another** event's challenge references it."""
    definition, run = _world(db)
    _publish(db, run, "own-game", *ports)
    _publish(db, run, "stray-game", 22)
    _challenge(db, make_event_definition(db), 1, "stray-game", "unused")
    return definition, run


@pytest.mark.parametrize(
    ("placeholder", "ports"),
    [
        pytest.param("{{player.handle", (22,), id="unterminated"),
        pytest.param("{{ team.handle }}", (22,), id="inner-whitespace"),
        pytest.param("{{team.score}}", (22,), id="unknown-variable"),
        pytest.param("{{minigame.no-such-game.port}}", (22,), id="unknown-minigame"),
        pytest.param("{{minigame.stray-game.port}}", (22,), id="another-events-minigame"),
        pytest.param("{{minigame.port}}", (), id="no-mapping-port"),
        pytest.param("{{minigame.host}}", (), id="no-mapping-host"),
        pytest.param("{{minigame.port}}", (22, 80), id="ambiguous-port"),
        pytest.param("{{minigame.port.9999}}", (22,), id="undeclared-port"),
        pytest.param("{{minigame.port." + "9" * 5000 + "}}", (22,), id="oversized-suffix"),
    ],
)
def test_an_unresolved_placeholder_in_a_challenge_is_a_500_only_the_log_explains(
    client: TestClient,
    db_session: Session,
    caplog: pytest.LogCaptureFixture,
    placeholder: str,
    ports: tuple[int, ...],
) -> None:
    definition, run = _broken_world(db_session, ports)
    team = make_team(db_session, run=run)
    player = _member(db_session, run, team, "Heron")
    challenge = _challenge(db_session, definition, 1, "own-game", placeholder)
    _serve(db_session, team, challenge)
    _login(client, player)

    for url in (LIST, f"{LIST}/{challenge.id}"):
        caplog.clear()

        response = client.get(url)

        _assert_unresolved(response, placeholder.strip("{} "), "own-game", "stray-game")
        [message] = _errors(caplog)
        for value in (repr(placeholder), str(run.id), str(challenge.id), "own-game"):
            assert value in message


@pytest.mark.parametrize(
    "placeholder",
    [
        "{{player.handle",
        "{{team.score}}",
        "{{minigame.port}}",
        "{{minigame.host}}",
        "{{minigame.stray-game.host}}",
    ],
)
def test_an_unresolved_placeholder_in_the_story_is_a_500_only_the_log_explains(
    client: TestClient, db_session: Session, caplog: pytest.LogCaptureFixture, placeholder: str
) -> None:
    """The story has no owning challenge, so the short form has nothing to resolve against."""
    definition, run = _broken_world(db_session, (22,))
    _challenge(db_session, definition, 1, "own-game", "unused")
    _story(db_session, definition, placeholder)
    team = make_team(db_session, run=run)
    player = _member(db_session, run, team, "Heron")
    _login(client, player)

    response = client.get(EVENT)

    _assert_unresolved(response, placeholder.strip("{} "), "own-game", "stray-game")
    [message] = _errors(caplog)
    assert repr(placeholder) in message and str(run.id) in message


# --- what never leaves ------------------------------------------------------------------------


def test_no_participant_response_names_the_game_its_label_or_its_hostname(
    client: TestClient, db_session: Session
) -> None:
    definition, run = _world(db_session)
    team = make_team(db_session, run=run)
    player = _member(db_session, run, team, "Heron")
    _publish(db_session, run, "sentinel-game", 22, hostname="sentinel-hostname.event.example.com")
    reference = "{{minigame.sentinel-game.host}}:{{minigame.sentinel-game.port}}"
    challenge = _challenge(
        db_session, definition, 1, "sentinel-game", reference, minigame_host_label="sentinel-label"
    )
    _story(db_session, definition, reference)
    _serve(db_session, team, challenge)
    _login(client, player)

    responses = [client.get(url) for url in (EVENT, LIST, f"{LIST}/{challenge.id}")]
    _story(db_session, definition, "{{minigame.sentinel-game.port.9999}}")
    failure = client.get(EVENT)

    assert [response.status_code for response in responses] == [200, 200, 200]
    assert failure.status_code == 500
    for response in (*responses, failure):
        assert "sentinel-" not in response.text
        assert "{{" not in response.text
