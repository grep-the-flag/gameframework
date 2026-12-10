"""Handlers the runner's tests register. The H1 executor itself, `JobExecutor`, lives in the
top-level `tests/conftest.py` with the other shared mechanisms (M2 Task 1a)."""

from sqlalchemy.orm import Session

from gameframework.db.models.infrastructure import Job
from gameframework.services import jobs


def succeeds(db: Session, job: Job, lease: jobs.Lease) -> None:
    return None


def fails_with(exc: Exception) -> jobs.Handler:
    def handler(db: Session, job: Job, lease: jobs.Lease) -> None:
        raise exc

    return handler
