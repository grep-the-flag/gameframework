"""M4 Task 2: `start` under a race answers what the document names (api-surface.md §2.7).

Two teammates start at once. Read without a lock, both pass the occupancy read, and what the second
then writes depends on when it writes: on the first's uncommitted write it meets one of the two
partial unique indexes (data-model.md §3.12, §3.24); after the first's attempt has ended it meets
nothing, and starts that attempt again or occupies the team a second time.

Both starts go through the route, each on a connection of its own, and each is held where a test
names it by a barrier keyed on the statement its own connection is about to run, so that the order
is the one named and not one the scheduler picked. Who waits for whom is read from PostgreSQL
(`tests/two_sessions.py`). The schedules are Q30's (M4 Task 2's section review): they hold whether a
start takes the team's lock before it reads or not, and end in the same assertions either way —
without a lock the second reaches the same barrier as the first; with one it waits for the first,
and is held once it has the lock and before it reads.

The first attempt's job is ended by the real runner (`jobs.run_once`) with a stand-in for the
provision handler that writes the outcome the real one writes: the row moved on from
`provisioning`, and a failure committed under the lease before it is raised, as `_park` does. It
generates no reward: the real handler's `vault_entry` would ask for the team's row, which the second
holds under a lock.
"""

import re
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from threading import Event
from typing import Any

import httpx
import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import Connection, event, select, text, update
from sqlalchemy.engine import Engine, ExceptionContext
from sqlalchemy.orm import Session

from gameframework.db.models.authoring import Challenge, UnlockMode
from gameframework.db.models.identity import User
from gameframework.db.models.infrastructure import Job, JobState
from gameframework.db.models.play import TeamChallenge, TeamChallengeState
from gameframework.db.models.runs import EventRun, RunStatus, Team
from gameframework.db.session import get_session
from gameframework.main import app
from gameframework.services import jobs

from ..conftest import (
    make_challenge,
    make_event_definition,
    make_event_run,
    make_job,
    make_participation,
    make_team,
    make_team_challenge,
    make_user,
    sign_in_directly,
)
from ..two_sessions import WAIT_SECONDS, eventually

# The header that says which of the two teammates a request is, so that its connection gets that
# teammate's barriers.
PARTY_HEADER = "X-Test-Party"

# The statements the barriers are keyed on, as SQLAlchemy renders them. The first write of a start
# is whichever of its two comes first; the read of the progress rows is the one select from
# `team_challenge`; the team's row is read by a select from `team` itself (not `team_challenge`).
_WRITE = re.compile(r"\s*(INSERT INTO job\b|UPDATE team_challenge\b)")
_PROGRESS_READ = re.compile(r"\s*SELECT\b.*\bFROM team_challenge\b", re.DOTALL)
_TEAM_READ = re.compile(r"\s*SELECT\b.*\bFROM team\b", re.DOTALL)
_ROW_WRITE = re.compile(r"\s*UPDATE team_challenge\b")

_OCCUPYING = (
    TeamChallengeState.provisioning,
    TeamChallengeState.active,
    TeamChallengeState.provision_failed,
)


@dataclass
class Hold:
    """One place a request stops, when armed: `reached` once it is there, and it goes on at
    `release`."""

    armed: bool = False
    reached: Event = field(default_factory=Event)
    release: Event = field(default_factory=Event)

    def stop(self) -> None:
        if not self.armed or self.reached.is_set():
            return
        self.reached.set()
        if not self.release.wait(WAIT_SECONDS):
            raise AssertionError("held past the time: the test never released it")


@dataclass
class Party:
    """One teammate's start: the backend its connection runs on, where it stops, and what it wrote
    to the challenge's row (the attempt it began)."""

    backend: int | None = None
    before_team: Hold = field(default_factory=Hold)
    before_read: Hold = field(default_factory=Hold)
    before_write: Hold = field(default_factory=Hold)
    at_commit: Hold = field(default_factory=Hold)
    wrote: bool = False
    row_written: dict[str, Any] = field(default_factory=dict)

    def holds(self) -> tuple[Hold, ...]:
        return (self.before_team, self.before_read, self.before_write, self.at_commit)

    def attach(self, connection: Connection) -> None:
        self.backend = connection.connection.dbapi_connection.info.backend_pid  # type: ignore[union-attr]

        def before(conn: Connection, cursor: Any, statement: str, parameters: Any, *_: Any) -> None:
            if _WRITE.match(statement):
                self.before_write.stop()
            elif _PROGRESS_READ.match(statement):
                self.before_read.stop()
            elif _TEAM_READ.match(statement):
                self.before_team.stop()

        def after(conn: Connection, cursor: Any, statement: str, parameters: Any, *_: Any) -> None:
            if _WRITE.match(statement):
                self.wrote = True
            if _ROW_WRITE.match(statement) and isinstance(parameters, dict):
                self.row_written = dict(parameters)

        def commit(conn: Connection) -> None:
            if self.wrote:
                self.at_commit.stop()

        event.listen(connection, "before_cursor_execute", before)
        event.listen(connection, "after_cursor_execute", after)
        event.listen(connection, "commit", commit)


@dataclass
class Race:
    db: Session
    run: EventRun
    team: Team
    first_challenge: Challenge
    other_challenge: Challenge
    first: Party
    second: Party
    violations: list[str | None]
    send: Callable[[str, Challenge], Future[httpx.Response]]

    @property
    def engine(self) -> Engine:
        return self.db.get_bind()  # type: ignore[return-value]


@pytest.fixture
def db_session(fresh_install_db: Session) -> Session:
    """In place of the shared one: here everything is committed, as two connections must see it."""
    return fresh_install_db


def _player(db: Session) -> User:
    return make_user(db, username=f"player-{uuid.uuid4().hex[:8]}")


@pytest.fixture
def race(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Race]:
    """A running run in manual mode, one team of two players, two challenges both startable — each
    of its own minigame (SDK contract §3.4, check 9), so that their `provision` jobs carry two
    business keys. Each player has a client of their own that answers a server error as the
    response it is (`raise_server_exceptions=False`), and each start a connection of its own."""
    db = db_session
    definition = make_event_definition(db, unlock_mode=UnlockMode.manual)
    run = make_event_run(
        db, definition=definition, status=RunStatus.running, unlock_mode=UnlockMode.manual
    )
    team = make_team(db, run=run)
    first_player, second_player = _player(db), _player(db)
    for player in (first_player, second_player):
        make_participation(db, user=player, run=run, team_id=team.id)
    first_challenge = make_challenge(db, definition=definition, order_num=1, minigame_id="race-x")
    other_challenge = make_challenge(db, definition=definition, order_num=2, minigame_id="race-y")
    for challenge in (first_challenge, other_challenge):
        make_team_challenge(db, team, challenge)

    parties = {"first": Party(), "second": Party()}
    engine: Engine = db.get_bind()  # type: ignore[assignment]

    def own_session(request: Request) -> Iterator[Session]:
        with engine.connect() as connection:
            party = parties.get(request.headers.get(PARTY_HEADER, ""))
            if party is not None and request.url.path.endswith("/start"):
                party.attach(connection)
            with Session(bind=connection) as session:
                yield session

    violations: list[str | None] = []

    def record(context: ExceptionContext) -> None:
        error = context.original_exception
        if str(getattr(error, "sqlstate", "") or "").startswith("23"):
            violations.append(error.diag.constraint_name)  # type: ignore[attr-defined]

    event.listen(engine, "handle_error", record)

    clients: dict[str, TestClient] = {}
    tokens: dict[str, str] = {}
    with ThreadPoolExecutor() as pool:
        try:
            for name, player in (("first", first_player), ("second", second_player)):
                own = TestClient(
                    app,
                    base_url="https://app.event.example.com",
                    client=("127.0.0.1", 50000),
                    raise_server_exceptions=False,
                    headers={PARTY_HEADER: name},
                )
                clients[name] = own.__enter__()
                sign_in_directly(own, db, player)
                tokens[name] = own.get("/api/v1/auth/csrf").json()["csrf_token"]
            # Once both clients have started: the lifespan calls the override with no request.
            monkeypatch.setitem(app.dependency_overrides, get_session, own_session)

            def send(name: str, challenge: Challenge) -> Future[httpx.Response]:
                return pool.submit(
                    clients[name].post,
                    f"/api/v1/challenges/{challenge.id}/start",
                    headers={"X-CSRF-Token": tokens[name]},
                )

            yield Race(
                db=db,
                run=run,
                team=team,
                first_challenge=first_challenge,
                other_challenge=other_challenge,
                first=parties["first"],
                second=parties["second"],
                violations=violations,
                send=send,
            )
        finally:
            # Whatever failed, nothing stays held: every barrier lets go before the pool is joined.
            for party in parties.values():
                for hold in party.holds():
                    hold.release.set()
            for own in clients.values():
                own.__exit__(None, None, None)
            event.remove(engine, "handle_error", record)


# ---------------------------------------------------------------------------
# reads, each on a session of its own: what is committed, not what this session saw before
# ---------------------------------------------------------------------------


def _waits_for(race: Race, waiter: int | None, holder: int | None) -> bool:
    """Whether `waiter` waits for a lock `holder` holds, asked on a connection of its own."""
    if waiter is None or holder is None:
        return False
    asked = text("select cast(:holder as integer) = any(pg_blocking_pids(:waiter))")
    with Session(race.engine) as asks:
        return bool(asks.execute(asked, {"holder": holder, "waiter": waiter}).scalar_one())


@dataclass(frozen=True)
class Attempt:
    state: TeamChallengeState
    callback_jti: uuid.UUID | None
    started_at: datetime | None


def _attempt(race: Race, challenge: Challenge) -> Attempt:
    with Session(race.engine) as reads:
        row = reads.get(TeamChallenge, (race.team.id, challenge.id))
        assert row is not None
        return Attempt(row.state, row.callback_jti, row.started_at)


def _occupying(race: Race) -> dict[uuid.UUID, TeamChallengeState]:
    with Session(race.engine) as reads:
        rows = reads.execute(
            select(TeamChallenge.challenge_id, TeamChallenge.state).where(
                TeamChallenge.team_id == race.team.id, TeamChallenge.state.in_(_OCCUPYING)
            )
        ).all()
    return {challenge_id: state for challenge_id, state in rows}


def _provision_jobs(race: Race) -> list[tuple[JobState, str]]:
    with Session(race.engine) as reads:
        rows = reads.execute(
            select(Job.state, Job.payload)
            .where(Job.job_type == jobs.PROVISION_JOB_TYPE)
            .order_by(Job.created_at)
        ).all()
    return [(state, payload["challenge_id"]) for state, payload in rows]


def _written(party: Party) -> tuple[uuid.UUID | None, datetime | None]:
    """The attempt a start wrote to the challenge's row: its id and when it began."""
    return party.row_written.get("callback_jti"), party.row_written.get("started_at")


def _end_the_first_attempt(race: Race, *, succeeded: bool) -> None:
    """The first start's `provision` job, run by the real runner to `succeeded` with the row
    `active`, or to `dead` with the row `provision_failed` — and both read back committed."""
    challenge_id = race.first_challenge.id

    def provision(db: Session, job: Job, lease: jobs.Lease) -> None:
        db.execute(
            update(TeamChallenge)
            .where(
                TeamChallenge.team_id == race.team.id,
                TeamChallenge.challenge_id == challenge_id,
                TeamChallenge.state == TeamChallengeState.provisioning,
            )
            .values(
                state=TeamChallengeState.active
                if succeeded
                else TeamChallengeState.provision_failed
            ),
            execution_options={"synchronize_session": False},
        )
        if not succeeded:
            jobs.fence(db, lease, 0)
            raise jobs.PermanentJobError("the minigame refused the provision")

    with Session(race.engine) as worker:
        ran = jobs.run_once(worker, "race-worker", {jobs.PROVISION_JOB_TYPE: provision})
        assert ran is not None and ran.payload["challenge_id"] == str(challenge_id)
    ended = (JobState.succeeded, TeamChallengeState.active)
    if not succeeded:
        ended = (JobState.dead, TeamChallengeState.provision_failed)
    assert _provision_jobs(race) == [(ended[0], str(challenge_id))]
    assert _attempt(race, race.first_challenge).state is ended[1]


def _held_after_the_firsts_read(race: Race, second_challenge: Challenge) -> Future[httpx.Response]:
    """Q30's synchronisation of orders 3 and 4: the first is held after its read and before its
    first write, and the second is sent. Without a lock the second reaches the same barrier; with
    one it waits for the first, and is held once it has the lock and before it reads. The first
    then commits, its job is ended — by the caller — and only then is the second released."""
    race.first.before_write.armed = True
    race.second.before_write.armed = True
    first = race.send("first", race.first_challenge)
    assert race.first.before_write.reached.wait(WAIT_SECONDS), "the first never reached its write"
    second = race.send("second", second_challenge)

    def read_or_waits() -> bool:
        return race.second.before_write.reached.is_set() or _waits_for(
            race, race.second.backend, race.first.backend
        )

    assert eventually(read_or_waits), "the second neither read nor waited for the first"
    if not race.second.before_write.reached.is_set():
        race.second.before_read.armed = True
    race.first.before_write.release.set()
    answer = first.result(WAIT_SECONDS)
    assert answer.status_code == 200, answer.text
    if race.second.before_read.armed:
        assert race.second.before_read.reached.wait(WAIT_SECONDS), "the second never read"
    return second


def _release(party: Party) -> None:
    for hold in party.holds():
        hold.release.set()


# ---------------------------------------------------------------------------
# orders 1 and 2: the second is held at the first's uncommitted write, released after its commit
# ---------------------------------------------------------------------------


def _held_at_the_firsts_commit(race: Race, second_challenge: Challenge) -> Future[httpx.Response]:
    race.first.at_commit.armed = True
    first = race.send("first", race.first_challenge)
    assert race.first.at_commit.reached.wait(WAIT_SECONDS), "the first never reached its commit"
    second = race.send("second", second_challenge)
    waited = eventually(lambda: _waits_for(race, race.second.backend, race.first.backend))
    race.first.at_commit.release.set()
    answer = first.result(WAIT_SECONDS)
    assert answer.status_code == 200, answer.text
    assert waited, "the second did not wait for the first's uncommitted write"
    return second


def test_two_challenges_started_at_once_answer_team_occupied(race: Race) -> None:
    second = _held_at_the_firsts_commit(race, race.other_challenge)
    answer = second.result(WAIT_SECONDS)

    assert set(race.violations) <= {"uq_team_challenge_active_per_team"}, race.violations
    assert answer.status_code == 409, (answer.status_code, answer.json(), race.violations)
    body = answer.json()
    assert body["code"] == "team_occupied"
    assert body["challenge_id"] == str(race.first_challenge.id)
    assert body["challenge_state"] == "provisioning"
    assert _occupying(race) == {race.first_challenge.id: TeamChallengeState.provisioning}
    assert _attempt(race, race.other_challenge) == Attempt(TeamChallengeState.startable, None, None)
    assert _provision_jobs(race) == [(JobState.pending, str(race.first_challenge.id))]


def test_one_challenge_started_twice_at_once_answers_the_replay(race: Race) -> None:
    second = _held_at_the_firsts_commit(race, race.first_challenge)
    answer = second.result(WAIT_SECONDS)

    assert set(race.violations) <= {"uq_job_business_key_non_terminal"}, race.violations
    assert answer.status_code == 200, (answer.status_code, answer.json(), race.violations)
    assert answer.json() == {
        "challenge_id": str(race.first_challenge.id),
        "team_id": str(race.team.id),
        "state": "provisioning",
    }
    jti, started_at = _written(race.first)
    assert _attempt(race, race.first_challenge) == Attempt(
        TeamChallengeState.provisioning, jti, started_at
    )
    assert _provision_jobs(race) == [(JobState.pending, str(race.first_challenge.id))]


# ---------------------------------------------------------------------------
# orders 3 and 4: the second read before the first wrote, and goes on once the first's job ended
# ---------------------------------------------------------------------------


def test_a_start_that_read_before_the_first_ones_job_ended_leaves_the_row_alone(
    race: Race,
) -> None:
    second = _held_after_the_firsts_read(race, race.first_challenge)
    jti, started_at = _written(race.first)
    _end_the_first_attempt(race, succeeded=True)
    _release(race.second)
    answer = second.result(WAIT_SECONDS)

    assert _attempt(race, race.first_challenge) == Attempt(
        TeamChallengeState.active, jti, started_at
    )
    assert _provision_jobs(race) == [(JobState.succeeded, str(race.first_challenge.id))]
    assert answer.status_code == 200, answer.text
    assert answer.json() == {
        "challenge_id": str(race.first_challenge.id),
        "team_id": str(race.team.id),
        "state": "active",
    }


@pytest.mark.parametrize("same", [True, False], ids=["the same challenge", "another challenge"])
def test_a_start_that_read_before_the_first_provision_failed_answers_team_occupied(
    race: Race, same: bool
) -> None:
    target = race.first_challenge if same else race.other_challenge
    second = _held_after_the_firsts_read(race, target)
    jti, started_at = _written(race.first)
    _end_the_first_attempt(race, succeeded=False)
    _release(race.second)
    answer = second.result(WAIT_SECONDS)

    assert _occupying(race) == {race.first_challenge.id: TeamChallengeState.provision_failed}
    assert _attempt(race, race.first_challenge) == Attempt(
        TeamChallengeState.provision_failed, jti, started_at
    )
    assert _attempt(race, race.other_challenge) == Attempt(TeamChallengeState.startable, None, None)
    assert _provision_jobs(race) == [(JobState.dead, str(race.first_challenge.id))]
    assert answer.status_code == 409, answer.text
    body = answer.json()
    assert body["code"] == "team_occupied"
    assert body["challenge_id"] == str(race.first_challenge.id)
    assert body["challenge_state"] == "provision_failed"


# ---------------------------------------------------------------------------
# the run's status, read again once the start may write (Q30, ruled at the section review)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", [RunStatus.paused, RunStatus.finished], ids=lambda s: s.value)
@pytest.mark.parametrize("held", [False, True], ids=["a start", "a replay"])
def test_a_run_paused_or_finished_while_a_start_waits_answers_run_not_running(
    race: Race, status: RunStatus, held: bool
) -> None:
    """The start is held before its first statement on the team's row — after the route resolved
    the run as `running` — and the run leaves `running` meanwhile. The status the start goes on
    with is the one committed then, and the gate comes before occupancy and the replay (api-surface
    .md §2.7, the three ordered refusals)."""
    if held:
        with Session(race.engine) as writes:
            row = writes.get(TeamChallenge, (race.team.id, race.first_challenge.id))
            assert row is not None
            row.state = TeamChallengeState.active
            writes.commit()
    before = _attempt(race, race.first_challenge)
    race.first.before_team.armed = True
    start = race.send("first", race.first_challenge)
    assert race.first.before_team.reached.wait(WAIT_SECONDS), "the start never reached the team"
    with Session(race.engine) as writes:
        writes.execute(update(EventRun).where(EventRun.id == race.run.id).values(status=status))
        writes.commit()
    _release(race.first)
    answer = start.result(WAIT_SECONDS)

    assert answer.status_code == 409, (answer.status_code, answer.json())
    body = answer.json()
    assert body["code"] == "run_not_running"
    assert body["run_status"] == status.value
    assert _attempt(race, race.first_challenge) == before
    assert _provision_jobs(race) == []


# ---------------------------------------------------------------------------
# the repair maps no constraint: an integrity error of any other one stays the global `500`
# ---------------------------------------------------------------------------


def test_another_constraint_is_not_mapped(race: Race) -> None:
    """A start whose new job is given the id of a job already committed meets the job's primary
    key — an integrity error no race explains. It is answered by the global handler, `500
    internal_error`, and the start's writes go with it."""
    taken = make_job(race.db, job_type=jobs.TEARDOWN_JOB_TYPE, business_key="unrelated")
    taken_id = taken.id

    def the_taken_id(mapper: Any, connection: Connection, job: Job) -> None:
        job.id = taken_id

    event.listen(Job, "before_insert", the_taken_id)
    try:
        answer = race.send("first", race.first_challenge).result(WAIT_SECONDS)
    finally:
        event.remove(Job, "before_insert", the_taken_id)

    assert race.violations == ["job_pkey"], race.violations
    assert answer.status_code == 500, (answer.status_code, answer.json())
    assert answer.json()["code"] == "internal_error"
    assert _attempt(race, race.first_challenge) == Attempt(TeamChallengeState.startable, None, None)
    with Session(race.engine) as reads:
        left = reads.execute(select(Job.id, Job.job_type, Job.business_key)).all()
    assert left == [(taken_id, jobs.TEARDOWN_JOB_TYPE, "unrelated")]
