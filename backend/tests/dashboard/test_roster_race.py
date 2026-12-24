"""M4 Task 8, PLAN-101 and PLAN-108: the roster is read in one statement, keyed on the caller's own
participation in the resolved run, so a membership change between two reads cannot show a stranger
(api-surface.md §2.15, §2.17; data-model.md §3.10).

Real PostgreSQL, two connections, as Task 2's race tests run: the request is served on a connection
of its own, and after the Nth statement it runs on `event_participation`, a second connection
commits the change — the caller removed from their team and two strangers put into it, which the
roster freeze allows in a `created` run. N is swept over every statement the request makes, so
whichever two reads a route made in sequence, one of the sweep's schedules falls between them.

What the caller may read is one of exactly two bodies: their team as it was, member for member, or
no team at all. A team of the old members plus the strangers is neither, and neither is a team
without the caller in it.
"""

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import Connection, Engine, event, select, update
from sqlalchemy.orm import Session

from gameframework.db.models.identity import User
from gameframework.db.models.runs import EventParticipation, EventRun, RunStatus, Team
from gameframework.db.session import get_session
from gameframework.main import app
from gameframework.services.passwords import hash_password

from ..conftest import (
    make_event_definition,
    make_event_run,
    make_participation,
    make_team,
    make_user,
    sign_in_directly,
)

DASHBOARD = "/api/v1/dashboard/player"
# More statements than the request makes: the sweep covers every one of them, and the control test
# says so.
MAX_READS = 12


@pytest.fixture
def db_session(fresh_install_db: Session) -> Session:
    """In place of the shared one: here everything is committed, as two connections must see it."""
    return fresh_install_db


@dataclass
class Interleave:
    """After the `at`th statement the request runs on `event_participation`, `change` is committed
    on another connection. `at=None` is the control: nothing changes."""

    at: int | None
    change: Any
    reads: int = 0
    fired: bool = False

    def attach(self, connection: Connection) -> None:
        event.listen(connection, "after_cursor_execute", self._after)

    def _after(self, conn: Connection, cursor: Any, statement: str, *_: Any) -> None:
        if "event_participation" not in statement:
            return
        self.reads += 1
        if self.reads == self.at:
            self.fired = True
            self.change()


@dataclass
class Scene:
    client: TestClient
    db: Session
    team: Team
    caller: User
    old_members: list[User]
    strangers: list[User]
    interleave: Interleave | None = None

    def read(self, at: int | None) -> tuple[httpx.Response, Interleave]:
        self.interleave = Interleave(at, self._replace)
        return self.client.get(DASHBOARD), self.interleave

    def _replace(self) -> None:
        """The caller leaves the team and the strangers join it, in one committed transaction."""
        engine: Engine = self.db.get_bind()  # type: ignore[assignment]
        with engine.begin() as connection:
            run_id = self.team.event_run_id
            connection.execute(
                update(EventParticipation)
                .where(
                    EventParticipation.user_id == self.caller.id,
                    EventParticipation.event_run_id == run_id,
                )
                .values(team_id=None)
            )
            connection.execute(
                update(EventParticipation)
                .where(
                    EventParticipation.user_id.in_([s.id for s in self.strangers]),
                    EventParticipation.event_run_id == run_id,
                )
                .values(team_id=self.team.id)
            )


def _account(db: Session, name: str) -> User:
    return make_user(
        db,
        username=f"{name}-{uuid.uuid4().hex[:8]}",
        display_name=f"DISPLAY-{name}",
        must_change_password=False,
        password_hash=hash_password(name),
    )


@pytest.fixture
def scene(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Scene]:
    db = db_session
    definition = make_event_definition(db)
    run: EventRun = make_event_run(db, definition=definition, status=RunStatus.created)
    captain, caller, mate = (_account(db, name) for name in ("captain", "caller", "mate"))
    team = make_team(db, run=run, captain=captain, name="TEAM-old")
    for member in (captain, caller, mate):
        make_participation(db, user=member, run=run, team_id=team.id)
    strangers = [_account(db, name) for name in ("stranger-one", "stranger-two")]
    for stranger in strangers:
        make_participation(db, user=stranger, run=run, team_id=None)
    sign_in_directly(client, db, caller)
    engine: Engine = db.get_bind()  # type: ignore[assignment]
    built = Scene(client, db, team, caller, [captain, caller, mate], strangers)

    def own_session(_request: Request) -> Iterator[Session]:
        with engine.connect() as connection:
            if built.interleave is not None:
                built.interleave.attach(connection)
            with Session(bind=connection) as session:
                yield session

    monkeypatch.setitem(app.dependency_overrides, get_session, own_session)
    yield built


def _ids(users: list[User]) -> set[str]:
    return {str(user.id) for user in users}


def test_the_control_reads_the_old_team_member_for_member(scene: Scene) -> None:
    """A positive control: with nothing changing, the body holds the team, and the sweep below can
    only be green by reading the team, not by answering that there is none."""
    response, interleave = scene.read(None)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["team"]["id"] == str(scene.team.id)
    assert {entry["user_id"] for entry in body["team"]["roster"]} == _ids(scene.old_members)
    assert 0 < interleave.reads <= MAX_READS, "the sweep must reach every statement"
    assert not interleave.fired


@pytest.mark.parametrize("at", range(1, MAX_READS + 1))
def test_a_membership_replaced_between_two_reads_never_shows_a_stranger(
    scene: Scene, at: int
) -> None:
    control, counted = scene.read(None)
    assert control.status_code == 200, control.text

    response, interleave = scene.read(at)

    assert response.status_code == 200, response.text
    if at <= counted.reads:
        assert interleave.fired, f"the request made no statement number {at} on the table"
        scene.db.expire_all()
        committed = scene.db.scalar(
            select(EventParticipation.team_id).where(EventParticipation.user_id == scene.caller.id)
        )
        assert committed is None, "the change was not committed by the second connection"
    team = response.json()["team"]
    if team is not None:
        assert team["id"] == str(scene.team.id)
        assert {entry["user_id"] for entry in team["roster"]} == _ids(scene.old_members)
    for stranger in scene.strangers:
        for value in (str(stranger.id), stranger.username, str(stranger.display_name)):
            assert value not in response.text
