"""M3 Task 2 Step 2 — the durable runner (ADR-0020, data-model.md §3.24).

Every conditional rule carries its negative case: an unexpired lease is not
claimable, a terminal row does not block a fresh enqueue, a retryable failure
is not `dead`. The two-connection test is the only one that can prove
`SKIP LOCKED` — `db_session`'s savepoint fixture holds one connection, so it
cannot produce the interleaving (M2 connection-identity standard).
"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import Engine, func, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from gameframework.db.models.infrastructure import Job, JobState, OutboxEvent
from gameframework.services import jobs
from gameframework.services.outbox import emit

from ..conftest import JobExecutor, make_job
from .conftest import fails_with, succeeds

NOW = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)


def _count(db: Session, job_type: str, business_key: str) -> int:
    return db.execute(
        select(func.count())
        .select_from(Job)
        .where(Job.job_type == job_type, Job.business_key == business_key)
    ).scalar_one()


# --------------------------------------------------------------------------
# enqueue
# --------------------------------------------------------------------------


def test_enqueue_writes_a_pending_row_due_now(db_session: Session) -> None:
    before = datetime.now(UTC)

    job = jobs.enqueue(db_session, "provision", "mini:team-1", {"team_id": "t-1"})

    assert job.state is JobState.pending
    assert job.job_type == "provision"
    assert job.business_key == "mini:team-1"
    assert job.payload == {"team_id": "t-1"}
    assert job.attempts == 0
    assert job.lease_owner is None
    assert job.lease_expires_at is None
    assert before <= job.next_attempt_at <= datetime.now(UTC)


@pytest.mark.parametrize("live_state", [JobState.pending, JobState.leased])
def test_enqueue_of_live_work_returns_the_existing_row(
    db_session: Session, live_state: JobState
) -> None:
    existing = make_job(
        db_session,
        job_type="provision",
        business_key="mini:team-1",
        payload={"first": True},
        state=live_state,
    )

    again = jobs.enqueue(db_session, "provision", "mini:team-1", {"first": False})

    assert again.id == existing.id
    assert again.state is live_state
    assert again.payload == {"first": True}
    assert _count(db_session, "provision", "mini:team-1") == 1


@pytest.mark.parametrize("terminal_state", [JobState.succeeded, JobState.failed, JobState.dead])
def test_a_terminal_row_does_not_block_a_fresh_enqueue(
    db_session: Session, terminal_state: JobState
) -> None:
    old = make_job(
        db_session, job_type="provision", business_key="mini:team-1", state=terminal_state
    )

    fresh = jobs.enqueue(db_session, "provision", "mini:team-1", {})

    assert fresh.id != old.id
    assert fresh.state is JobState.pending
    assert _count(db_session, "provision", "mini:team-1") == 2


def test_the_key_is_per_job_type_and_per_business_key(db_session: Session) -> None:
    base = jobs.enqueue(db_session, "provision", "k", {})

    other_type = jobs.enqueue(db_session, "teardown", "k", {})
    other_key = jobs.enqueue(db_session, "provision", "k2", {})

    assert len({base.id, other_type.id, other_key.id}) == 3


def test_enqueue_runs_inside_the_callers_transaction(db_session: Session) -> None:
    """A caller that rolls back leaves no job: `enqueue` neither commits nor
    opens a transaction of its own."""
    jobs.enqueue(db_session, "provision", "rolled-back", {})

    db_session.rollback()

    assert _count(db_session, "provision", "rolled-back") == 0


# --------------------------------------------------------------------------
# constants and pure rules
# --------------------------------------------------------------------------


def test_the_operating_constants_are_the_planned_ones() -> None:
    assert jobs.POLL_INTERVAL_SECONDS == 1
    assert jobs.LEASE_SECONDS == 60
    assert jobs.BACKOFF_BASE_SECONDS == 1
    assert jobs.BACKOFF_FACTOR == 2
    assert jobs.BACKOFF_CAP_SECONDS == 60


@pytest.mark.parametrize(
    ("attempts", "seconds"),
    [(1, 1), (2, 2), (3, 4), (4, 8), (5, 16), (6, 32), (7, 60), (8, 60), (30, 60)],
)
def test_backoff_doubles_from_one_second_and_is_capped_at_sixty(
    attempts: int, seconds: int
) -> None:
    assert jobs.backoff_seconds(attempts) == seconds


def test_max_attempts_is_the_per_type_table_with_a_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(jobs.MAX_ATTEMPTS, "sized", 9)

    assert jobs.max_attempts("sized") == 9
    assert jobs.max_attempts("unsized") == jobs.DEFAULT_MAX_ATTEMPTS


# --------------------------------------------------------------------------
# claim_one
# --------------------------------------------------------------------------


def test_claim_one_leases_a_due_pending_row(db_session: Session) -> None:
    job = make_job(db_session, next_attempt_at=NOW - timedelta(seconds=1))

    claimed = jobs.claim_one(db_session, "worker-1", now=NOW)

    assert claimed is not None
    assert claimed.id == job.id
    assert claimed.state is JobState.leased
    assert claimed.lease_owner == "worker-1"
    assert claimed.lease_expires_at == NOW + timedelta(seconds=jobs.LEASE_SECONDS)
    assert claimed.attempts == 1


def test_a_pending_row_not_yet_due_is_not_claimable(db_session: Session) -> None:
    job = make_job(db_session, next_attempt_at=NOW + timedelta(seconds=1))

    assert jobs.claim_one(db_session, "worker-1", now=NOW) is None
    db_session.refresh(job)
    assert job.state is JobState.pending
    assert job.attempts == 0


def test_a_live_lease_hides_the_row(db_session: Session) -> None:
    """Negative case of the expired-lease rule: a lease that has **not**
    expired is not claimable by another worker."""
    job = make_job(
        db_session,
        state=JobState.leased,
        lease_owner="worker-1",
        lease_expires_at=NOW + timedelta(seconds=1),
        attempts=1,
        next_attempt_at=NOW - timedelta(seconds=30),
    )

    assert jobs.claim_one(db_session, "worker-2", now=NOW) is None
    db_session.refresh(job)
    assert job.lease_owner == "worker-1"


def test_an_expired_lease_makes_a_crashed_workers_job_claimable_again(
    db_session: Session,
) -> None:
    job = make_job(
        db_session,
        state=JobState.leased,
        lease_owner="crashed-worker",
        lease_expires_at=NOW - timedelta(seconds=1),
        attempts=1,
        next_attempt_at=NOW - timedelta(seconds=61),
    )

    claimed = jobs.claim_one(db_session, "worker-2", now=NOW)

    assert claimed is not None
    assert claimed.id == job.id
    assert claimed.lease_owner == "worker-2"
    assert claimed.lease_expires_at == NOW + timedelta(seconds=jobs.LEASE_SECONDS)
    assert claimed.attempts == 2


@pytest.mark.parametrize("terminal_state", [JobState.succeeded, JobState.failed, JobState.dead])
def test_a_terminal_row_is_never_claimable(db_session: Session, terminal_state: JobState) -> None:
    make_job(db_session, state=terminal_state, next_attempt_at=NOW - timedelta(days=1))

    assert jobs.claim_one(db_session, "worker-1", now=NOW) is None


def test_the_earliest_due_row_is_claimed_first(db_session: Session) -> None:
    later = make_job(db_session, next_attempt_at=NOW - timedelta(seconds=5))
    earlier = make_job(db_session, next_attempt_at=NOW - timedelta(seconds=50))

    first = jobs.claim_one(db_session, "worker-1", now=NOW)
    second = jobs.claim_one(db_session, "worker-1", now=NOW)

    assert first is not None and second is not None
    assert (first.id, second.id) == (earlier.id, later.id)


def test_claim_one_with_nothing_due_returns_none(db_session: Session) -> None:
    assert jobs.claim_one(db_session, "worker-1", now=NOW) is None


def test_claim_one_skips_a_row_another_backend_has_locked(fresh_install_db: Session) -> None:
    """`FOR UPDATE SKIP LOCKED`, proven with two real connections.

    The savepoint fixture holds one connection, so row visibility inside one
    session can say nothing about a lock another backend holds. Here two
    sessions on two pooled connections run against a cloned, committed
    database, and `pg_backend_pid()` proves they are different backends.
    The locked row is the **earliest** due, so a claim that waited instead of
    skipping would block on it — `lock_timeout` turns that into a failure
    rather than a hang.
    """
    engine = fresh_install_db.get_bind()
    assert isinstance(engine, Engine)
    locked = make_job(fresh_install_db, next_attempt_at=NOW - timedelta(seconds=50))
    free = make_job(fresh_install_db, next_attempt_at=NOW - timedelta(seconds=5))

    with Session(engine) as holder, Session(engine) as claimer:
        holder_pid = holder.execute(text("SELECT pg_backend_pid()")).scalar_one()
        holder.execute(select(Job).where(Job.id == locked.id).with_for_update())

        claimer_pid = claimer.execute(text("SELECT pg_backend_pid()")).scalar_one()
        assert claimer_pid != holder_pid
        # The lock is real: the claimer's own NOWAIT attempt on it fails.
        with pytest.raises(OperationalError, match="could not obtain lock"):
            claimer.execute(select(Job.id).where(Job.id == locked.id).with_for_update(nowait=True))
        claimer.rollback()

        claimer.execute(text("SET LOCAL lock_timeout = '2s'"))
        first = jobs.claim_one(claimer, "worker-2", now=NOW)
        assert first is not None
        assert first.id == free.id

        # Only the locked row is left: skipped, not waited for.
        claimer.execute(text("SET LOCAL lock_timeout = '2s'"))
        assert jobs.claim_one(claimer, "worker-2", now=NOW) is None

        # Once the holder lets go, the row is an ordinary claimable one.
        holder.rollback()
        second = jobs.claim_one(claimer, "worker-2", now=NOW)
        assert second is not None
        assert second.id == locked.id


# --------------------------------------------------------------------------
# run_once
# --------------------------------------------------------------------------


def test_run_once_with_nothing_due_runs_no_handler(executor: JobExecutor) -> None:
    executor.register("provision", succeeds)

    assert executor.tick() is None
    assert executor.invoked == []


def test_a_succeeding_handler_completes_the_job(executor: JobExecutor, db_session: Session) -> None:
    job = make_job(db_session, job_type="provision")
    executor.register("provision", succeeds)

    done = executor.tick()

    assert done is not None
    assert done.id == job.id
    assert executor.invoked == [job.id]
    assert done.state is JobState.succeeded
    assert done.attempts == 1
    assert done.lease_owner is None
    assert done.lease_expires_at is None


def test_a_retryable_failure_leaves_the_row_pending_and_still_holding_its_key(
    executor: JobExecutor, db_session: Session
) -> None:
    job = make_job(db_session, job_type="provision", business_key="mini:team-1")
    executor.register("provision", fails_with(RuntimeError("agent unreachable")))
    tick_at = executor.now()

    failed = executor.tick(now=tick_at)

    assert failed is not None
    assert failed.id == job.id
    assert failed.state is JobState.pending
    assert failed.attempts == 1
    assert failed.next_attempt_at == tick_at + timedelta(seconds=jobs.backoff_seconds(1))
    assert failed.last_error == "RuntimeError: agent unreachable"
    assert failed.lease_owner is None
    assert failed.lease_expires_at is None
    # Still holding the key: a second enqueue returns this row, not a new one.
    again = jobs.enqueue(db_session, "provision", "mini:team-1", {})
    assert again.id == job.id
    assert _count(db_session, "provision", "mini:team-1") == 1


def test_a_backing_off_row_is_not_claimable_until_it_is_due(
    executor: JobExecutor, db_session: Session
) -> None:
    make_job(db_session, job_type="provision")
    executor.register("provision", fails_with(RuntimeError("boom")))
    tick_at = executor.now()
    executor.tick(now=tick_at)

    assert executor.tick(now=tick_at + timedelta(milliseconds=999)) is None
    assert len(executor.invoked) == 1
    assert executor.tick(now=tick_at + timedelta(seconds=1)) is not None
    assert len(executor.invoked) == 2


def test_backoff_advances_with_each_failed_attempt(
    executor: JobExecutor, db_session: Session
) -> None:
    make_job(db_session, job_type="provision")
    executor.register("provision", fails_with(RuntimeError("boom")))

    t1 = executor.now()
    first = executor.tick(now=t1)
    assert first is not None
    assert first.next_attempt_at == t1 + timedelta(seconds=1)

    t2 = first.next_attempt_at
    second = executor.tick(now=t2)
    assert second is not None
    assert second.attempts == 2
    assert second.next_attempt_at == t2 + timedelta(seconds=2)

    t3 = second.next_attempt_at
    third = executor.tick(now=t3)
    assert third is not None
    assert third.attempts == 3
    assert third.next_attempt_at == t3 + timedelta(seconds=4)


def test_exhausted_attempts_park_the_job_dead(
    executor: JobExecutor, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(jobs.MAX_ATTEMPTS, "flaky", 3)
    make_job(db_session, job_type="flaky", business_key="k")
    executor.register("flaky", fails_with(RuntimeError("still down")))

    t = executor.now()
    # One identity-mapped row: the state must be read at each tick, not after.
    states: list[JobState] = []
    final: Job | None = None
    for _ in range(3):
        final = executor.tick(now=t)
        assert final is not None
        states.append(final.state)
        t = final.next_attempt_at
    assert final is not None

    # Negative case: attempts one and two are retried, only the third parks.
    assert states == [JobState.pending, JobState.pending, JobState.dead]
    assert final.attempts == 3
    assert final.last_error == "RuntimeError: still down"
    assert final.lease_owner is None
    assert executor.tick(now=t + timedelta(days=1)) is None
    assert len(executor.invoked) == 3


def test_a_permanent_error_parks_the_job_dead_at_once(
    executor: JobExecutor, db_session: Session
) -> None:
    job = make_job(db_session, job_type="provision", business_key="mini:team-1")
    executor.register("provision", fails_with(jobs.PermanentJobError("manifest is invalid")))
    assert jobs.max_attempts("provision") > 1

    parked = executor.tick()

    assert parked is not None
    assert parked.id == job.id
    assert parked.state is JobState.dead
    assert parked.attempts == 1
    assert parked.last_error == "PermanentJobError: manifest is invalid"
    assert parked.lease_owner is None
    # Not retried: nothing becomes due however long the clock runs.
    assert executor.tick(now=executor.now() + timedelta(days=1)) is None
    assert len(executor.invoked) == 1
    # `dead` is terminal, so it no longer holds the key.
    fresh = jobs.enqueue(db_session, "provision", "mini:team-1", {})
    assert fresh.id != job.id


def test_a_job_type_with_no_handler_is_a_retryable_failure(
    executor: JobExecutor, db_session: Session
) -> None:
    """A worker that does not know the type (a rolling deploy) must not
    discard the job: it backs off like any other failure."""
    job = make_job(db_session, job_type="not-registered")

    result = executor.tick()

    assert result is not None
    assert result.id == job.id
    assert result.state is JobState.pending
    assert result.last_error is not None
    assert "not-registered" in result.last_error
    assert executor.invoked == []


def _emit_then(outcome: Exception | None) -> jobs.Handler:
    def handler(db: Session, job: Job, lease: jobs.Lease) -> None:
        db.add(OutboxEvent(topic="t", event_type="e", payload={}))
        if outcome is not None:
            raise outcome

    return handler


def test_a_handlers_writes_commit_together_with_its_completion(
    executor: JobExecutor, db_session: Session
) -> None:
    make_job(db_session, job_type="provision")
    executor.register("provision", _emit_then(None))

    executor.tick()
    db_session.rollback()  # nothing uncommitted may be left over

    assert db_session.execute(select(func.count()).select_from(OutboxEvent)).scalar_one() == 1


@pytest.mark.parametrize("error", [RuntimeError("transient"), jobs.PermanentJobError("permanent")])
def test_a_failed_handlers_partial_writes_are_discarded(
    executor: JobExecutor, db_session: Session, error: Exception
) -> None:
    make_job(db_session, job_type="provision")
    executor.register("provision", _emit_then(error))

    executor.tick()

    assert db_session.execute(select(func.count()).select_from(OutboxEvent)).scalar_one() == 0


def test_a_job_whose_leases_keep_expiring_is_parked_not_reclaimed_forever(
    executor: JobExecutor, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`attempts` counts at claim, so a job that crashes its worker every time
    still runs out of attempts. The handler is **not** run for the claim that
    exceeds the budget."""
    monkeypatch.setitem(jobs.MAX_ATTEMPTS, "crashy", 2)
    job = make_job(
        db_session,
        job_type="crashy",
        state=JobState.leased,
        attempts=2,
        lease_owner="crashed-worker",
        lease_expires_at=datetime.now(UTC) - timedelta(seconds=1),
        next_attempt_at=datetime.now(UTC) - timedelta(seconds=61),
    )
    executor.register("crashy", succeeds)

    parked = executor.tick()

    assert parked is not None
    assert parked.id == job.id
    assert parked.state is JobState.dead
    assert parked.attempts == 3
    assert parked.last_error is not None
    assert "attempts" in parked.last_error
    assert executor.invoked == []


def test_the_last_permitted_attempt_after_a_crash_still_runs(
    executor: JobExecutor, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Negative case of the rule above: attempt number == the budget runs."""
    monkeypatch.setitem(jobs.MAX_ATTEMPTS, "crashy", 2)
    job = make_job(
        db_session,
        job_type="crashy",
        state=JobState.leased,
        attempts=1,
        lease_owner="crashed-worker",
        lease_expires_at=datetime.now(UTC) - timedelta(seconds=1),
        next_attempt_at=datetime.now(UTC) - timedelta(seconds=61),
    )
    executor.register("crashy", succeeds)

    done = executor.tick()

    assert done is not None
    assert done.state is JobState.succeeded
    assert executor.invoked == [job.id]


# --------------------------------------------------------------------------
# the lease fence — a completion is recorded only while the lease is held
# --------------------------------------------------------------------------

_FIRST_WORKER_OUTCOMES = [
    pytest.param(None, id="succeeds"),
    pytest.param(RuntimeError("worker-1 failed"), id="retryable-failure"),
    pytest.param(jobs.PermanentJobError("worker-1 permanent"), id="permanent-failure"),
]


def _run_two_workers(
    engine: Engine,
    *,
    second_worker_at: datetime,
    first_outcome: Exception | None,
    second_completes: bool = True,
) -> tuple[Job, list[str]]:
    """Worker-1 claims at `NOW` and, **during its handler**, worker-2 runs a
    tick at `second_worker_at` on its own connection. Worker-1's handler has
    written an outbox row in its still-open transaction by then. Returns the
    job row and the outbox topics as a third, independent connection sees
    them once both have finished.

    Two real connections: the second worker's claim has to *commit* while the
    first worker's transaction is open, which one savepoint-wrapped session
    cannot do (the commit would also persist the first worker's writes).
    With `second_completes=False` worker-2 only claims and is still running
    when worker-1 finishes.
    """

    def second_handler(db: Session, job: Job, lease: jobs.Lease) -> None:
        db.add(OutboxEvent(topic="second", event_type="e", payload={}))

    def first_handler(db: Session, job: Job, lease: jobs.Lease) -> None:
        db.add(OutboxEvent(topic="first", event_type="e", payload={}))
        db.flush()
        if second_completes:
            jobs.run_once(second, "worker-2", {"slow": second_handler}, now=second_worker_at)
        else:
            jobs.claim_one(second, "worker-2", now=second_worker_at)
        if first_outcome is not None:
            raise first_outcome

    with Session(engine) as first, Session(engine) as second, Session(engine) as check:
        job = make_job(
            check, job_type="slow", business_key="k", next_attempt_at=NOW - timedelta(seconds=1)
        )
        jobs.run_once(first, "worker-1", {"slow": first_handler}, now=NOW)
        check.expire_all()
        row = check.get(Job, job.id)
        assert row is not None
        topics = sorted(check.execute(select(OutboxEvent.topic)).scalars())
        return row, topics


@pytest.mark.parametrize("first_outcome", _FIRST_WORKER_OUTCOMES)
def test_a_completion_after_the_lease_was_lost_records_nothing(
    fresh_install_db: Session, first_outcome: Exception | None
) -> None:
    """The lease expires during worker-1's handler and worker-2 claims the row
    and completes it. Whatever worker-1 then concludes — success, retry or
    dead — records nothing, and its handler's writes are gone. Worker-2's
    outcome stands: `succeeded` on its second attempt, no error carried over."""
    engine = fresh_install_db.get_bind()
    assert isinstance(engine, Engine)

    row, topics = _run_two_workers(
        engine,
        second_worker_at=NOW + timedelta(seconds=jobs.LEASE_SECONDS + 1),
        first_outcome=first_outcome,
    )

    assert row.state is JobState.succeeded
    assert row.attempts == 2
    assert row.last_error is None
    assert row.lease_owner is None
    assert topics == ["second"]


@pytest.mark.parametrize("first_outcome", _FIRST_WORKER_OUTCOMES)
def test_a_completion_while_another_worker_holds_the_lease_records_nothing(
    fresh_install_db: Session, first_outcome: Exception | None
) -> None:
    """The same loss, but worker-2 is still running: the row is `leased`, just
    not to worker-1. The fence is the owner, not only the state — a check on
    `leased` alone would let worker-1 release worker-2's lease."""
    engine = fresh_install_db.get_bind()
    assert isinstance(engine, Engine)

    row, topics = _run_two_workers(
        engine,
        second_worker_at=NOW + timedelta(seconds=jobs.LEASE_SECONDS + 1),
        first_outcome=first_outcome,
        second_completes=False,
    )

    assert row.state is JobState.leased
    assert row.lease_owner == "worker-2"
    assert row.attempts == 2
    assert row.last_error is None
    assert topics == []


@pytest.mark.parametrize(
    ("first_outcome", "state", "last_error", "topics"),
    [
        pytest.param(None, JobState.succeeded, None, ["first"], id="succeeds"),
        pytest.param(
            RuntimeError("worker-1 failed"),
            JobState.pending,
            "RuntimeError: worker-1 failed",
            [],
            id="retryable-failure",
        ),
        pytest.param(
            jobs.PermanentJobError("worker-1 permanent"),
            JobState.dead,
            "PermanentJobError: worker-1 permanent",
            [],
            id="permanent-failure",
        ),
    ],
)
def test_a_handler_that_finishes_within_its_lease_records_normally(
    fresh_install_db: Session,
    first_outcome: Exception | None,
    state: JobState,
    last_error: str | None,
    topics: list[str],
) -> None:
    """Negative case of the fence, on the same interleaving: worker-2 *tries*
    to claim during worker-1's run, but the lease is still live, so it gets
    nothing and worker-1's outcome is recorded as usual."""
    engine = fresh_install_db.get_bind()
    assert isinstance(engine, Engine)

    row, seen = _run_two_workers(
        engine,
        second_worker_at=NOW + timedelta(seconds=jobs.LEASE_SECONDS - 1),
        first_outcome=first_outcome,
    )

    assert row.state is state
    assert row.attempts == 1
    assert row.last_error == last_error
    assert row.lease_owner is None
    assert seen == topics


# --------------------------------------------------------------------------
# fault injection — a worker restart mid-job (ADR-0020's durability criterion)
# --------------------------------------------------------------------------


class WorkerCrash(BaseException):
    """The process dying inside a handler. A `BaseException` on purpose: the
    runner records an ordinary handler `Exception` as a failure, so this is
    the one thing it cannot record — it propagates out of `run_once` and the
    row is left exactly as the claim made it."""


def _observe(engine: Engine, job_id: object) -> tuple[Job, list[str]]:
    """The job row and the outbox event types as an independent connection sees
    them — what survived, not what any worker's session believes."""
    with Session(engine) as observer:
        row = observer.get(Job, job_id)
        assert row is not None
        observer.expunge(row)
        return row, sorted(observer.execute(select(OutboxEvent.event_type)).scalars())


def test_a_worker_restart_mid_job_loses_nothing_and_completes_it_exactly_once(
    fresh_install_db: Session,
) -> None:
    """Worker A claims the job, does part of the work, and its process dies.
    The lease holds the job for its full term — nobody else may take it —
    and once the lease has passed worker B claims it and completes it. The
    work lands once: A's half-done writes died with its transaction and B's
    stand. Real connections throughout: A's death is its session closing, so
    its open transaction rolls back as a dead process's would."""
    engine = fresh_install_db.get_bind()
    assert isinstance(engine, Engine)
    job = make_job(
        fresh_install_db,
        job_type="provision",
        business_key="mini:team-1",
        next_attempt_at=NOW - timedelta(seconds=1),
    )

    def crashing(db: Session, claimed: Job, lease: jobs.Lease) -> None:
        emit(db, "run.r1.status", "provisioned-by-a", {})
        raise WorkerCrash

    def provisioning(db: Session, claimed: Job, lease: jobs.Lease) -> None:
        emit(db, "run.r1.status", "provisioned-by-b", {})

    # --- worker A claims, starts, and dies -------------------------------
    process_a = Session(engine)
    worker_a = JobExecutor(process_a)
    worker_a.register("provision", crashing)
    with pytest.raises(WorkerCrash):
        worker_a.tick("worker-a", now=NOW)
    process_a.close()

    row, events = _observe(engine, job.id)
    assert worker_a.invoked == [job.id]
    assert row.state is JobState.leased
    assert row.lease_owner == "worker-a"
    assert row.attempts == 1
    assert row.lease_expires_at == NOW + timedelta(seconds=jobs.LEASE_SECONDS)
    assert events == []  # A's half-done write did not survive its process

    # --- inside the lease: B may not take it ------------------------------
    with Session(engine) as process_b:
        worker_b = JobExecutor(process_b)
        worker_b.register("provision", provisioning)

        assert worker_b.tick("worker-b", now=NOW + timedelta(seconds=30)) is None
        assert worker_b.invoked == []
        row, _ = _observe(engine, job.id)
        assert (row.state, row.lease_owner) == (JobState.leased, "worker-a")

        # --- past the lease: B claims it and completes it ----------------
        done = worker_b.tick("worker-b", now=NOW + timedelta(seconds=jobs.LEASE_SECONDS + 1))
        assert done is not None
        assert worker_b.invoked == [job.id]

        # --- and nothing is left to run again -----------------------------
        assert worker_b.tick("worker-b", now=NOW + timedelta(days=1)) is None
        assert worker_b.invoked == [job.id]

    row, events = _observe(engine, job.id)
    assert row.state is JobState.succeeded
    assert row.attempts == 2
    assert row.lease_owner is None
    assert events == ["provisioned-by-b"]


# --------------------------------------------------------------------------
# lease renewal — a handler that outlives one lease extends it, fenced like
# its outcome (data-model.md §3.24)
# --------------------------------------------------------------------------


def _lease_expiry(db: Session, job_id: object) -> datetime:
    expiry = db.execute(select(Job.lease_expires_at).where(Job.id == job_id)).scalar_one()
    assert expiry is not None
    return expiry


def _steal(db: Session, job_id: object, new_owner: str = "worker-2") -> None:
    """Another worker takes the row, as a reclaim after the lease lapsed does."""
    db.execute(
        update(Job)
        .where(Job.id == job_id)
        .values(lease_owner=new_owner, lease_expires_at=datetime.now(UTC) + timedelta(hours=1))
    )


def test_a_renewal_extends_the_lease_but_does_not_commit_by_itself(
    executor: JobExecutor, db_session: Session
) -> None:
    make_job(db_session, job_type="slow")
    seen: dict[str, datetime] = {}

    def handler(db: Session, job: Job, lease: jobs.Lease) -> None:
        lease.renew(1000)
        seen["in_transaction"] = _lease_expiry(db, job.id)
        db.rollback()
        seen["after_rollback"] = _lease_expiry(db, job.id)

    executor.register("slow", handler)
    started = datetime.now(UTC)

    executor.tick()

    assert seen["in_transaction"] >= started + timedelta(seconds=1000)
    # Rolled back with the rest of the handler's transaction: the claim's lease again.
    assert seen["after_rollback"] < started + timedelta(seconds=jobs.LEASE_SECONDS + 5)


def test_the_handlers_next_commit_makes_the_renewal_durable(
    executor: JobExecutor, db_session: Session
) -> None:
    make_job(db_session, job_type="slow")
    seen: dict[str, datetime] = {}

    def handler(db: Session, job: Job, lease: jobs.Lease) -> None:
        lease.renew(1000)
        db.commit()
        db.rollback()
        seen["after_commit"] = _lease_expiry(db, job.id)

    executor.register("slow", handler)
    started = datetime.now(UTC)

    executor.tick()

    assert seen["after_commit"] >= started + timedelta(seconds=1000)


def test_a_renewal_of_a_lease_that_is_no_longer_this_claims_raises(
    executor: JobExecutor, db_session: Session
) -> None:
    make_job(db_session, job_type="slow")
    seen: dict[str, object] = {}

    def handler(db: Session, job: Job, lease: jobs.Lease) -> None:
        _steal(db, job.id)
        try:
            lease.renew(1000)
        except jobs.LeaseLostError:
            seen["raised"] = True
            return
        seen["raised"] = False
        seen["expiry"] = _lease_expiry(db, job.id)

    executor.register("slow", handler)

    executor.tick()

    # The owner the renewal checks is this claim's, handed over by the runner: re-reading it from
    # the row would find worker-2 there and renew another worker's lease.
    assert seen["raised"] is True


def test_a_handler_that_raises_lease_lost_records_nothing(
    executor: JobExecutor, db_session: Session
) -> None:
    job = make_job(db_session, job_type="slow")

    def handler(db: Session, job: Job, lease: jobs.Lease) -> None:
        db.add(OutboxEvent(topic="lost", event_type="e", payload={}))
        db.flush()
        raise jobs.LeaseLostError("the lease is gone")

    executor.register("slow", handler)

    executor.tick(worker_id="worker-1")

    # Not retried, not dead, not succeeded: the row is left exactly as the claim made it, whoever
    # holds it now. The handler's own writes are gone.
    db_session.refresh(job)
    assert (job.state, job.lease_owner, job.attempts, job.last_error) == (
        JobState.leased,
        "worker-1",
        1,
        None,
    )
    assert db_session.execute(select(OutboxEvent.topic)).scalars().all() == []


def test_a_renewal_that_finds_the_lease_gone_ends_the_handler_with_nothing_recorded(
    executor: JobExecutor, db_session: Session
) -> None:
    job = make_job(db_session, job_type="slow")
    reached: list[str] = []

    def handler(db: Session, job: Job, lease: jobs.Lease) -> None:
        _steal(db, job.id)
        db.commit()  # the other worker's claim is durable, whatever becomes of this transaction
        db.add(OutboxEvent(topic="lost", event_type="e", payload={}))
        lease.renew(1000)
        reached.append("after the renewal")

    executor.register("slow", handler)

    executor.tick(worker_id="worker-1")

    assert reached == []
    db_session.refresh(job)
    assert (job.state, job.lease_owner, job.last_error) == (JobState.leased, "worker-2", None)
    assert db_session.execute(select(OutboxEvent.topic)).scalars().all() == []


def test_start_has_an_attempt_budget_of_eight() -> None:
    assert jobs.max_attempts(jobs.START_JOB_TYPE) == 8
    assert jobs.START_JOB_TYPE == "start"
