"""The worker entrypoint (ADR-0020, ADR-0021; M3-Task-Plan.md Task 2).

    python -m gameframework.worker

Same image as the API, different command. **This is the only job loop in the
system**: the API process never runs jobs (ADR-0021), so a restart of either
one cannot stall or duplicate the other's work.

One tick is `jobs.run_once` on a session of its own, after making sure the next
reconciliation sweep is scheduled (`reconcile.ensure_scheduled`: the sweep is a recurring job,
and this is what recurs it); an idle tick waits one poll interval. A `SIGTERM` or `SIGINT` lets
the job in hand finish and ends the loop — a job cut off by a harder stop is recovered the
ordinary way, by its lease expiring.

An unexpected error (the database going away, say) ends the process rather
than being swallowed: the restart policy brings it back, and a job it was
holding is reclaimed when its lease lapses.
"""

import logging
import os
import signal
import socket
import threading
import uuid
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from types import FrameType

from sqlalchemy.orm import Session

from gameframework.db.session import get_engine
from gameframework.services import finish_job, jobs, provisioning, reconcile, start_job

_logger = logging.getLogger(__name__)


def new_worker_id() -> str:
    """An identity unique to this worker instance: host, pid and a random
    suffix. The lease fence compares `lease_owner` against it, so two workers
    that shared one would each look like the owner of the other's lease —
    which is why the pid alone (a container's is often 1) is not enough."""
    return f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"


def open_session() -> Session:
    return Session(get_engine())


def production_handlers() -> dict[str, jobs.Handler]:
    """`job_type` -> handler: the one place that says which handler runs which job, and the only
    one the worker's `main` reads. It lives here and not in `jobs` because the handlers pull in the
    agent client and the rest of what a job does, which the API process, importing `jobs` for
    `enqueue`, has no use for. The tasks that own a job type add its entry."""
    return {
        jobs.START_JOB_TYPE: start_job.handle,
        jobs.PROVISION_JOB_TYPE: provisioning.handle,
        jobs.TEARDOWN_JOB_TYPE: provisioning.teardown,
        jobs.RECONCILE_JOB_TYPE: reconcile.handle,
        jobs.REMOVE_INSTANCE_JOB_TYPE: reconcile.remove_instance_handle,
        jobs.START_INSTANCE_JOB_TYPE: reconcile.start_instance_handle,
        jobs.FINISH_JOB_TYPE: finish_job.handle,
    }


def run(
    stop: threading.Event,
    *,
    worker_id: str | None = None,
    handlers: Mapping[str, jobs.Handler] | None = None,
    session_factory: Callable[[], AbstractContextManager[Session]] = open_session,
) -> None:
    """Tick until `stop` is set. A tick that ran a job is followed at once by
    the next; a tick that found nothing waits one poll interval (or until
    `stop`)."""
    identity = worker_id if worker_id is not None else new_worker_id()
    registry = production_handlers() if handlers is None else handlers
    _logger.info("worker %s started", identity)
    while not stop.is_set():
        with session_factory() as db:
            reconcile.ensure_scheduled(db)
            job = jobs.run_once(db, identity, registry)
            if job is not None:
                _logger.info(
                    "worker %s ran a %s job: state=%s attempts=%d",
                    identity,
                    job.job_type,
                    job.state.value,
                    job.attempts,
                )
        if job is None:
            stop.wait(jobs.POLL_INTERVAL_SECONDS)
    _logger.info("worker %s stopped", identity)


def install_signal_handlers(stop: threading.Event) -> None:
    def request_stop(signum: int, frame: FrameType | None) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    stop = threading.Event()
    install_signal_handlers(stop)
    run(stop)


if __name__ == "__main__":
    main()
