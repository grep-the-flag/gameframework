"""H1 — the job executor helper (M3-Task-Plan.md, "How each orchestration
task is verified without a live event").

It drives **one tick** of the runner deterministically — claim, run, assert —
with no background loop and no sleeping, against real PostgreSQL through the
one shared `db_session` fixture. Time is the only thing it owns: the runner
takes `now` as an argument, so a test moves a lease past its expiry or a
backoff past its due time by passing a later instant, not by waiting.

It is a helper, not a second isolation mechanism: it takes the session the
caller already holds (M2 Task 1a).
"""

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import Session

from gameframework.db.models.infrastructure import Job
from gameframework.services import jobs


class JobExecutor:
    def __init__(self, db: Session) -> None:
        self.db = db
        self.handlers: dict[str, jobs.Handler] = {}
        # Ids of the jobs a handler was actually invoked for, in order — what
        # "the handler was not called" is asserted against.
        self.invoked: list[uuid.UUID] = []

    def now(self) -> datetime:
        return datetime.now(UTC)

    def register(self, job_type: str, handler: jobs.Handler) -> None:
        def recording(db: Session, job: Job, lease: jobs.Lease) -> None:
            self.invoked.append(job.id)
            handler(db, job, lease)

        self.handlers[job_type] = recording

    def tick(self, worker_id: str = "worker-1", *, now: datetime | None = None) -> Job | None:
        return jobs.run_once(
            self.db, worker_id, self.handlers, now=now if now is not None else self.now()
        )


def succeeds(db: Session, job: Job, lease: jobs.Lease) -> None:
    return None


def fails_with(exc: Exception) -> jobs.Handler:
    def handler(db: Session, job: Job, lease: jobs.Lease) -> None:
        raise exc

    return handler


@pytest.fixture()
def executor(db_session: Session) -> JobExecutor:
    return JobExecutor(db_session)
