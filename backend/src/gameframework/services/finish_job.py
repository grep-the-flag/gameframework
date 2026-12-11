"""The `finish` job (M3-Task-Plan.md Task 13a; api-surface.md §2.6, "The end of a run removes its
instances"; orchestrator-agent-contract.md §5.2, §5.6; data-model.md §3.15, §3.16; ADR-0019,
ADR-0020).

`finish_run` enqueues one of these in the transaction that finishes a run, whichever way the run got
there. The job **removes** every instance of the run that may be deployed — one still holding a
stored credential (data-model.md §3.15) — through the start job's own removal, which clears the
credentials and the handles once the agent has confirmed. It removes and does not stop: a stopped
instance is still held by the agent, and the next run's `start` could not change the proxy's
entrypoints while it is (contract §5.6, `instances_present`). It touches no port — those were freed
in the finishing transaction — and does not talk to the proxy: the entrypoints are the next
`start`'s to replace.

**Idempotent by the credential it clears.** An instance without one gets no agent call, so a repeat
makes none; one the agent no longer holds answers `already_absent`, which is a success. The job
goes on past an instance it could not remove, commits what the others cleared, and then raises, so
the runner retries only what remains. A run that is not `finished` is not the job's to touch: only a
finish enqueues it, and a finished run does not go back.
"""

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from gameframework.config import get_settings
from gameframework.db.models.infrastructure import Job
from gameframework.db.models.runs import EventRun, RunStatus
from gameframework.db.models.runtime import MinigameInstance
from gameframework.services import jobs
from gameframework.services.jobs import Lease, PermanentJobError
from gameframework.services.orchestrator import orchestrator_from_settings
from gameframework.services.start_job import remove_one


class FinishJobError(PermanentJobError):
    """The run the job is for does not exist: nothing a retry can change."""


class InstancesNotRemovedError(Exception):
    """One or more instances the agent could not remove, each named with the agent's code. The
    runner retries the job; the instances removed meanwhile have been committed."""


def handle(db: Session, job: Job, lease: Lease) -> None:
    run_id = uuid.UUID(job.payload["run_id"])
    run = db.get(EventRun, run_id)
    if run is None:
        raise FinishJobError(f"run {run_id} does not exist")
    if run.status is not RunStatus.finished:
        return
    holding = (
        db.execute(
            select(MinigameInstance)
            .where(
                MinigameInstance.event_run_id == run.id,
                MinigameInstance.management_token_encrypted.is_not(None),
            )
            .order_by(MinigameInstance.minigame_id)
        )
        .scalars()
        .all()
    )
    if not holding:
        return
    orchestrator = orchestrator_from_settings(get_settings())
    stuck = [
        problem
        for instance in holding
        if (problem := remove_one(db, lease, orchestrator, instance)) is not None
    ]
    if stuck:
        # The runner rolls back on the error below: what the removals cleared is committed here,
        # with a renewal of its own, so the retry asks only about what remains.
        jobs.fence(db, lease, 0)
        raise InstancesNotRemovedError("; ".join(stuck))
