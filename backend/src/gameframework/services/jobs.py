"""The durable job runner (ADR-0020, data-model.md §3.24).

Every asynchronous operation is a `job` row. `enqueue` writes one inside the
caller's transaction, `claim_one` leases the next due row with `FOR UPDATE
SKIP LOCKED`, and `run_once` is the one tick the worker loop (and the H1
test helper) drives: claim, run the handler, record the outcome.

**The operating constants live here and nowhere else** — `GET /jobs` reports
these very objects, so what an operator reads is what the runner does.

**State, as the runner writes it** (data-model.md §3.24):

- a retryable failure returns the row to `pending` with a later
  `next_attempt_at`, so a job that is still retrying keeps holding its
  business key;
- `dead` is reached when attempts are exhausted **or** when the handler
  raises `PermanentJobError` — both need the same operator decision;
- `failed` is never written.

`attempts` counts at claim, not at failure: a worker that dies mid-job has
still spent an attempt, so a job that kills its worker cannot be reclaimed
forever.

**The lease fence.** Whatever a run's outcome — succeeded, retry, dead — it is
recorded only while this worker still holds the lease. A handler that outlives
its lease may find the row reclaimed by another worker; the late completion
must not overwrite that worker's. The outcome is one conditional `UPDATE ...
WHERE state = 'leased' AND lease_owner = :worker`, in the same transaction as
the handler's own writes. If it matches nothing the run is rolled back and
nothing is recorded: the row, and the work, belong to someone else. The
`UPDATE` takes the row lock, held to commit, so no claim can slip between the
check and the commit.

**Renewal.** A handler that waits on something longer than one lease — the
`start` job, whose single deploy may take longer than `LEASE_SECONDS` — is handed
a `Lease` and renews it before each such wait. A renewal is the same conditional
`UPDATE`, run in the handler's current transaction and not committed by itself:
the handler's next commit makes it durable together with whatever the
transaction holds, so every commit a handler makes mid-job is fenced exactly like
the outcome. It raises `LeaseLostError` when it matches nothing, and a handler
that lets that propagate — or raises it itself — records nothing: the runner
rolls back and leaves the row as it is. There is no background heartbeat: a
heartbeat would keep a lease alive for a handler that is stuck, where a renewal
before each wait is bounded by that wait.
"""

import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import ColumnElement, and_, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from gameframework.db.models.infrastructure import Job, JobState

POLL_INTERVAL_SECONDS: Final = 1
LEASE_SECONDS: Final = 60
BACKOFF_BASE_SECONDS: Final = 1
BACKOFF_FACTOR: Final = 2
BACKOFF_CAP_SECONDS: Final = 60
# The M3 plan fixes the table's shape; the consuming tasks set its entries.
# The fallback is the M3 findings document's example figure, not a number a
# handler was sized against.
DEFAULT_MAX_ATTEMPTS: Final = 5

START_JOB_TYPE: Final = "start"
PROVISION_JOB_TYPE: Final = "provision"
TEARDOWN_JOB_TYPE: Final = "teardown"
RECONCILE_JOB_TYPE: Final = "reconcile"
REMOVE_INSTANCE_JOB_TYPE: Final = "remove_instance"
START_INSTANCE_JOB_TYPE: Final = "start_instance"
FINISH_JOB_TYPE: Final = "finish"

MAX_ATTEMPTS: dict[str, int] = {
    # Eight attempts back off for 1+2+4+8+16+32+60 = 123 s: long enough to ride out an agent or
    # proxy container being recreated, and a 504'd operation still finishing. A retry is cheap
    # because every step of the job is a no-op where it is already done. `finish` is the same kind
    # of work — it removes what `start` deployed — and has the same budget.
    START_JOB_TYPE: 8,
    FINISH_JOB_TYPE: 8,
    # Five attempts back off for 1+2+4+8 = 15 s: the M3 findings' figure, sized so that a team
    # that cannot be provisioned is parked, and the operator alerted, soon after it started a
    # challenge. Every attempt is idempotent against the minigame (SDK contract §4.3).
    PROVISION_JOB_TYPE: 5,
}


class PermanentJobError(Exception):
    """Raised by a handler for a failure no retry can fix. The runner parks
    the job `dead` at once instead of backing off."""


class LeaseLostError(Exception):
    """The row is no longer this claim's: another worker holds it, or it was released. Raised by
    `Lease.renew`; the runner records nothing for a handler that raises it."""


def _held_by(job_id: uuid.UUID, owner: str) -> tuple[ColumnElement[bool], ...]:
    """The predicate of every write the runner makes on a claim: the row is still leased, to this
    owner. One definition, shared by the outcome and the renewal."""
    return (Job.id == job_id, Job.state == JobState.leased, Job.lease_owner == owner)


class Lease:
    """What a handler is given to keep its claim alive. The owner is this claim's, handed over by
    the runner — never read back from the row, where after a reclaim it is someone else's."""

    def __init__(self, db: Session, job_id: uuid.UUID, owner: str) -> None:
        self._db = db
        self._job_id = job_id
        self._owner = owner

    def renew(self, seconds: float) -> None:
        """Hold the lease for `seconds` more from now, in the caller's transaction and without
        committing it. Raises `LeaseLostError` if the claim is gone."""
        renewed = self._db.execute(
            update(Job)
            .where(*_held_by(self._job_id, self._owner))
            .values(lease_expires_at=datetime.now(UTC) + timedelta(seconds=seconds))
            .returning(Job.id),
            execution_options={"synchronize_session": False},
        ).scalar_one_or_none()
        if renewed is None:
            raise LeaseLostError(f"the lease of job {self._job_id} is no longer held")

    def renew_for(self, bound_seconds: float) -> None:
        """Renew for what one unit of waiting can take — an agent call, a poll — plus one ordinary
        lease, so a unit that runs to its bound still leaves the job a full lease to commit in."""
        self.renew(bound_seconds + LEASE_SECONDS)


def fence(db: Session, lease: Lease, bound_seconds: float) -> None:
    """Renew for a unit's bound, then commit: the renewal and everything written since become
    durable together, under the lease fence, before the call that follows. The one place a handler
    commits mid-job."""
    lease.renew_for(bound_seconds)
    db.commit()


Handler = Callable[[Session, Job, Lease], None]


def max_attempts(job_type: str) -> int:
    return MAX_ATTEMPTS.get(job_type, DEFAULT_MAX_ATTEMPTS)


def backoff_seconds(attempts: int) -> int:
    """The wait after the `attempts`-th failed attempt (1-based)."""
    return min(BACKOFF_BASE_SECONDS * BACKOFF_FACTOR ** (attempts - 1), BACKOFF_CAP_SECONDS)


def enqueue(
    db: Session,
    job_type: str,
    business_key: str,
    payload: dict[str, Any],
    *,
    due: datetime | None = None,
) -> Job:
    """Write a `pending` row in the caller's transaction — no commit here. It is due now, or at
    `due` for work that is scheduled rather than asked for.

    One statement does the whole job: `ON CONFLICT` on the non-terminal
    partial unique index (`uq_job_business_key_non_terminal`) turns a second
    enqueue of live work into a no-op update, and `RETURNING` hands back the
    row that holds the key — the new one or the existing one — so two
    concurrent enqueuers cannot both insert and cannot race a select against
    the other's commit. A terminal row is outside the index and blocks
    nothing.
    """
    statement = (
        insert(Job)
        .values(
            job_type=job_type,
            business_key=business_key,
            payload=payload,
            state=JobState.pending,
            next_attempt_at=due if due is not None else datetime.now(UTC),
        )
        .on_conflict_do_update(
            index_elements=[Job.job_type, Job.business_key],
            index_where=text("state IN ('pending', 'leased')"),
            set_={"job_type": Job.job_type},
        )
        .returning(Job)
    )
    return db.execute(statement, execution_options={"populate_existing": True}).scalar_one()


def claim_one(db: Session, worker_id: str, *, now: datetime | None = None) -> Job | None:
    """Lease the earliest due row: a `pending` one whose `next_attempt_at` has
    arrived, or a `leased` one whose lease has expired (its worker crashed).
    `SKIP LOCKED` lets concurrent workers pass over a row another is claiming
    instead of waiting on it. Commits, so the lease is visible to the others.
    """
    moment = now if now is not None else datetime.now(UTC)
    job = db.execute(
        select(Job)
        .where(
            or_(
                and_(Job.state == JobState.pending, Job.next_attempt_at <= moment),
                and_(Job.state == JobState.leased, Job.lease_expires_at <= moment),
            )
        )
        .order_by(Job.next_attempt_at)
        .limit(1)
        .with_for_update(skip_locked=True)
    ).scalar_one_or_none()
    if job is None:
        return None
    job.state = JobState.leased
    job.lease_owner = worker_id
    job.lease_expires_at = moment + timedelta(seconds=LEASE_SECONDS)
    job.attempts += 1
    db.commit()
    return job


def run_once(
    db: Session,
    worker_id: str,
    handlers: Mapping[str, Handler],
    *,
    now: datetime | None = None,
) -> Job | None:
    """One tick: claim a due job, run its handler, record the outcome.

    Returns the job it processed, or `None` when nothing was due. The
    handler's own writes and the outcome commit together; a failing handler's
    writes are rolled back before the failure is recorded. If the lease was
    lost during the run (see the module docstring) nothing is recorded, the
    handler's writes are rolled back, and the returned row is the one the
    other worker now owns.
    """
    moment = now if now is not None else datetime.now(UTC)
    job = claim_one(db, worker_id, now=moment)
    if job is None:
        return None

    # Read now: after a rollback the row may belong to another worker, and
    # these are *this* claim's facts.
    job_id, job_type, attempt = job.id, job.job_type, job.attempts
    budget = max_attempts(job_type)
    if attempt > budget:
        # Reclaimed after an expired lease with the budget already spent:
        # the handler is not run again.
        outcome: dict[str, Any] | None = {
            "state": JobState.dead,
            "last_error": f"attempts exhausted: lease expired before completion (budget {budget})",
        }
    else:
        outcome = _run_handler(db, handlers, job, attempt, budget, moment, worker_id)

    if outcome is not None and _record(db, job_id, worker_id, outcome):
        db.commit()
    else:
        db.rollback()
    return job


def _run_handler(
    db: Session,
    handlers: Mapping[str, Handler],
    job: Job,
    attempt: int,
    budget: int,
    now: datetime,
    worker_id: str,
) -> dict[str, Any] | None:
    """The outcome to record, or `None` when the handler lost its lease and nothing is to be."""
    job_type = job.job_type
    try:
        handler = handlers.get(job_type)
        if handler is None:
            # A rolling deploy, not a bad job: back off like any failure.
            raise LookupError(f"no handler registered for job_type {job_type!r}")
        handler(db, job, Lease(db, job.id, worker_id))
    except LeaseLostError:
        db.rollback()
        return None
    except Exception as exc:
        db.rollback()
        error = f"{type(exc).__name__}: {exc}"
        if isinstance(exc, PermanentJobError) or attempt >= budget:
            return {"state": JobState.dead, "last_error": error}
        return {
            "state": JobState.pending,
            "last_error": error,
            "next_attempt_at": now + timedelta(seconds=backoff_seconds(attempt)),
        }
    return {"state": JobState.succeeded}


def _record(db: Session, job_id: uuid.UUID, worker_id: str, outcome: dict[str, Any]) -> bool:
    """Write the outcome and release the lease — only if `worker_id` still
    holds it. True when the row was ours to write."""
    recorded = db.execute(
        update(Job)
        # `state = 'leased'` is implied by every release clearing `lease_owner`;
        # it is kept only against a future path that changes state without
        # clearing the owner, and no test binds it for that reason.
        .where(*_held_by(job_id, worker_id))
        .values(**outcome, lease_owner=None, lease_expires_at=None)
        .returning(Job.id),
        execution_options={"synchronize_session": False},
    ).scalar_one_or_none()
    return recorded is not None
