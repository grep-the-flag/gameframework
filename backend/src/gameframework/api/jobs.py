"""`GET /jobs` and `POST /jobs/{id}/retry` (api-surface.md §2.8; ADR-0020;
M3-Task-Plan.md Task 2 Step 4). Staff only — the Roles column of §2.8.
"""

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as DbSession

from gameframework.api.deps import current_session
from gameframework.api.errors import ProblemError, not_found
from gameframework.api.pagination import paginate
from gameframework.db.models.feedback import AuditScope
from gameframework.db.models.identity import Role
from gameframework.db.models.infrastructure import Job, JobState
from gameframework.db.session import get_session
from gameframework.services import jobs
from gameframework.services.audit import write_audit
from gameframework.services.sessions import AuthContext

router = APIRouter(tags=["jobs"])

_STAFF_ROLES = (Role.admin, Role.gameadmin)


class JobOut(BaseModel):
    id: uuid.UUID
    job_type: str
    business_key: str
    state: JobState
    attempts: int
    max_attempts: int
    next_attempt_at: datetime
    lease_owner: str | None
    lease_expires_at: datetime | None
    last_error: str | None
    created_at: datetime


class BackoffOut(BaseModel):
    base_seconds: int
    factor: int
    cap_seconds: int


class MaxAttemptsOut(BaseModel):
    default: int
    by_type: dict[str, int]


class OperatingOut(BaseModel):
    poll_interval_seconds: int
    lease_seconds: int
    backoff: BackoffOut
    max_attempts: MaxAttemptsOut


class JobListResponse(BaseModel):
    items: list[JobOut]
    next_cursor: str | None
    operating: OperatingOut


def _job_out(job: Job) -> JobOut:
    return JobOut(
        id=job.id,
        job_type=job.job_type,
        business_key=job.business_key,
        state=job.state,
        attempts=job.attempts,
        max_attempts=jobs.max_attempts(job.job_type),
        next_attempt_at=job.next_attempt_at,
        lease_owner=job.lease_owner,
        lease_expires_at=job.lease_expires_at,
        last_error=job.last_error,
        created_at=job.created_at,
    )


def _operating() -> OperatingOut:
    """The runner's own constants, read from `services/jobs.py` at call time —
    what an operator reads here is what the runner does, with no second copy."""
    return OperatingOut(
        poll_interval_seconds=jobs.POLL_INTERVAL_SECONDS,
        lease_seconds=jobs.LEASE_SECONDS,
        backoff=BackoffOut(
            base_seconds=jobs.BACKOFF_BASE_SECONDS,
            factor=jobs.BACKOFF_FACTOR,
            cap_seconds=jobs.BACKOFF_CAP_SECONDS,
        ),
        max_attempts=MaxAttemptsOut(
            default=jobs.DEFAULT_MAX_ATTEMPTS, by_type=dict(jobs.MAX_ATTEMPTS)
        ),
    )


@router.get("/jobs")
def list_jobs(
    job_type: str | None = None,
    state: JobState | None = None,
    cursor: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    auth: AuthContext = Depends(current_session(*_STAFF_ROLES)),
    db: DbSession = Depends(get_session),
) -> JobListResponse:
    """api-surface.md §2.8 / §1: background work made visible, cursor-paginated
    and filterable by type and state. Ordered by `id` — the one key
    `paginate` seeks on."""
    query = select(Job)
    if job_type is not None:
        query = query.where(Job.job_type == job_type)
    if state is not None:
        query = query.where(Job.state == state)
    page = paginate(db, query, cursor=cursor, limit=limit)
    return JobListResponse(
        items=[_job_out(job) for job in page.items],
        next_cursor=page.next_cursor,
        operating=_operating(),
    )


def _live_holder(db: DbSession, job: Job) -> Job | None:
    """The `pending` or `leased` job holding `job`'s `(job_type, business_key)`,
    if any — the one the partial unique index would collide with."""
    return db.execute(
        select(Job).where(
            Job.job_type == job.job_type,
            Job.business_key == job.business_key,
            Job.state.in_([JobState.pending, JobState.leased]),
            Job.id != job.id,
        )
    ).scalar_one_or_none()


@router.post("/jobs/{job_id}/retry")
def retry_job(
    job_id: uuid.UUID,
    auth: AuthContext = Depends(current_session(*_STAFF_ROLES)),
    db: DbSession = Depends(get_session),
) -> JobOut:
    """api-surface.md §2.8: the `dead` row itself goes back to `pending` —
    attempts reset, due now, `last_error` kept until the next attempt replaces
    it — so one unit of work stays one row.

    The live-key check is made first, and the partial unique index is the
    backstop for a concurrent `enqueue` that lands between the check and the
    write: both answer `job_key_live`. The reset and its audit row commit
    together (`write_audit` commits the open transaction).

    **Audit scope: `installation`.** `job` is an installation table whose rows
    outlive the run they concern (data-model.md §3.24), and a `participant` row
    is deleted with its run (§3.23) — which would delete the record of a
    destruction job's retry by the job being retried. The row carries the job's
    type and its spent attempts and nothing from its payload or business key,
    which may name a run or a team.
    """
    job = db.get(Job, job_id)
    if job is None:
        not_found("object_not_found")
    if job.state is not JobState.dead:
        raise ProblemError(409, "job_not_dead")

    spent_attempts = job.attempts
    holder = _live_holder(db, job)
    if holder is None:
        job.state = JobState.pending
        job.attempts = 0
        job.next_attempt_at = datetime.now(UTC)
        job.lease_owner = None
        job.lease_expires_at = None
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            holder = _live_holder(db, job)
            assert holder is not None, "the unique index refused a retry no live job explains"
    if holder is not None:
        raise ProblemError(409, "job_key_live", extensions={"live_job_id": str(holder.id)})

    write_audit(
        db,
        actor_user_id=auth.user.id,
        scope=AuditScope.installation,
        event_run_id=None,
        action="job_retried",
        target_type="job",
        target_id=job.id,
        details={"job_type": job.job_type, "attempts": spent_attempts},
    )
    return _job_out(job)
