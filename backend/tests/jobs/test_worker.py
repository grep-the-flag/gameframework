"""M3 Task 2 — the worker entrypoint (ADR-0020, ADR-0021).

`worker.py` is the only job loop in the system. These tests drive it with a
scripted stop event: the loop ends after a set number of checks, so a loop
that is broken fails an assertion rather than hanging the suite.
"""

import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from contextlib import nullcontext
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from gameframework import worker
from gameframework.db.models.infrastructure import Job, JobState
from gameframework.db.session import get_engine
from gameframework.services import jobs

from ..conftest import make_job
from .conftest import succeeds


class ScriptedStop(threading.Event):
    """A stop event that lets the loop's condition be checked `max_checks`
    times, then reports itself set, and that records — without sleeping —
    every wait the loop asks for."""

    def __init__(self, max_checks: int) -> None:
        super().__init__()
        self.max_checks = max_checks
        self.checks = 0
        self.waits: list[float | None] = []

    def is_set(self) -> bool:
        self.checks += 1
        return self.checks > self.max_checks or super().is_set()

    def wait(self, timeout: float | None = None) -> bool:
        self.waits.append(timeout)
        return False


def _in(db: Session) -> Any:
    return lambda: nullcontext(db)


def _state(db: Session, job: Job) -> tuple[JobState, int]:
    db.refresh(job)
    return job.state, job.attempts


# --------------------------------------------------------------------------
# the loop
# --------------------------------------------------------------------------


def test_an_idle_tick_waits_one_poll_interval(db_session: Session) -> None:
    stop = ScriptedStop(max_checks=1)

    worker.run(stop, worker_id="w", handlers={}, session_factory=_in(db_session))

    assert stop.waits == [jobs.POLL_INTERVAL_SECONDS]


def test_a_busy_worker_takes_the_next_job_without_waiting(db_session: Session) -> None:
    """Negative case of the idle wait: while jobs are due there is no pause
    between them — only the tick that finds nothing waits."""
    first = make_job(db_session, job_type="work")
    second = make_job(db_session, job_type="work")
    stop = ScriptedStop(max_checks=3)

    worker.run(stop, worker_id="w", handlers={"work": succeeds}, session_factory=_in(db_session))

    assert _state(db_session, first) == (JobState.succeeded, 1)
    assert _state(db_session, second) == (JobState.succeeded, 1)
    assert stop.waits == [jobs.POLL_INTERVAL_SECONDS]


def test_a_stop_during_a_job_lets_it_finish_and_takes_no_further_one(
    db_session: Session,
) -> None:
    stop = threading.Event()
    in_flight = make_job(db_session, job_type="work")
    waiting = make_job(db_session, job_type="work")

    def stops_the_worker(db: Session, job: Job, lease: jobs.Lease) -> None:
        stop.set()

    worker.run(
        stop, worker_id="w", handlers={"work": stops_the_worker}, session_factory=_in(db_session)
    )

    states = {_state(db_session, in_flight), _state(db_session, waiting)}
    assert states == {(JobState.succeeded, 1), (JobState.pending, 0)}


def test_an_unexpected_error_ends_the_worker_and_is_not_swallowed(
    monkeypatch: pytest.MonkeyPatch, db_session: Session
) -> None:
    def database_gone(*args: object, **kwargs: object) -> Job | None:
        raise RuntimeError("database gone")

    monkeypatch.setattr(jobs, "run_once", database_gone)

    with pytest.raises(RuntimeError, match="database gone"):
        worker.run(ScriptedStop(max_checks=5), session_factory=_in(db_session))


def test_the_default_session_is_the_applications_own(db_session: Session) -> None:
    with worker.open_session() as db:
        assert db.get_bind() is get_engine()


# --------------------------------------------------------------------------
# identity
# --------------------------------------------------------------------------


def test_a_worker_id_names_the_host_the_process_and_a_random_suffix() -> None:
    pattern = re.compile(rf"^{re.escape(socket.gethostname())}-{os.getpid()}-[0-9a-f]{{8}}$")

    assert pattern.match(worker.new_worker_id())


def test_two_workers_in_one_process_never_share_an_id(
    monkeypatch: pytest.MonkeyPatch, db_session: Session
) -> None:
    """Same host, same pid — only the random suffix tells them apart. Each
    worker keeps one id for its whole life."""
    seen: list[str] = []

    def record(db: Session, worker_id: str, handlers: object, **kwargs: object) -> Job | None:
        seen.append(worker_id)
        return None

    monkeypatch.setattr(jobs, "run_once", record)

    worker.run(ScriptedStop(max_checks=3), session_factory=_in(db_session))
    worker.run(ScriptedStop(max_checks=3), session_factory=_in(db_session))

    first, second = seen[:3], seen[3:]
    assert len(first) == len(second) == 3
    assert len(set(first)) == 1
    assert len(set(second)) == 1
    assert first[0] != second[0]


def test_ids_do_not_collide_across_many_workers() -> None:
    ids = {worker.new_worker_id() for _ in range(2000)}

    assert len(ids) == 2000


# --------------------------------------------------------------------------
# the process
# --------------------------------------------------------------------------


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_a_termination_signal_requests_a_stop(signum: signal.Signals) -> None:
    previous = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    stop = threading.Event()
    try:
        worker.install_signal_handlers(stop)
        assert not stop.is_set()

        os.kill(os.getpid(), signum)

        assert stop.wait(2)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def test_main_installs_the_handlers_and_runs_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, threading.Event]] = []

    def installs(stop: threading.Event) -> None:
        calls.append(("signals", stop))

    def runs(stop: threading.Event) -> None:
        calls.append(("run", stop))

    monkeypatch.setattr(worker, "install_signal_handlers", installs)
    monkeypatch.setattr(worker, "run", runs)

    worker.main()

    assert [name for name, _ in calls] == ["signals", "run"]
    assert calls[0][1] is calls[1][1]


# --------------------------------------------------------------------------
# ADR-0021 — the API process runs no job loop
# --------------------------------------------------------------------------


@pytest.fixture()
def job_runner_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Records any call into the runner. Declared before `client` in the test
    below, so it is in place when the app's lifespan starts."""
    calls: list[str] = []

    def recording(name: str) -> Any:
        def call(*args: object, **kwargs: object) -> None:
            calls.append(name)

        return call

    monkeypatch.setattr(jobs, "claim_one", recording("claim_one"))
    monkeypatch.setattr(jobs, "run_once", recording("run_once"))
    return calls


def test_the_api_process_runs_no_job_loop(
    job_runner_calls: list[str], client: TestClient, db_session: Session
) -> None:
    """The app is up, serving, with a job due — and nothing claims or runs
    anything, across more than one poll interval. A background loop in the
    API process would be calling into the runner by now."""
    due = make_job(db_session, job_type="work")

    assert client.get("/api/v1/health").status_code == 200
    time.sleep(jobs.POLL_INTERVAL_SECONDS * 1.5)

    assert job_runner_calls == []
    assert _state(db_session, due) == (JobState.pending, 0)


# --------------------------------------------------------------------------
# the production registry
# --------------------------------------------------------------------------


def test_the_production_registry_runs_start(db_session: Session) -> None:
    """`worker.run` with no registry given is the worker `main` starts. A `start` job whose run
    does not exist reaches the handler and is refused there by name; with no handler registered it
    would come back as the runner's `no handler registered` retry instead."""
    job = make_job(
        db_session,
        job_type=jobs.START_JOB_TYPE,
        business_key="no-such-run",
        payload={"run_id": str(uuid.uuid4()), "actor_user_id": str(uuid.uuid4())},
    )

    worker.run(ScriptedStop(max_checks=1), worker_id="w", session_factory=_in(db_session))

    db_session.refresh(job)
    assert job.state is JobState.dead
    assert (job.last_error or "").startswith("StartPreconditionError")


def test_the_api_process_does_not_import_the_start_handler() -> None:
    """The handler belongs to the worker (ADR-0021): an API process that imported it would carry
    the agent client and the health probe it never uses."""
    code = (
        "import sys; import gameframework.main; "
        "sys.exit(1 if 'gameframework.services.start_job' in sys.modules else 0)"
    )

    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("module", ["provisioning", "reconcile"])
def test_the_api_process_does_not_import_the_lifecycle_handlers_either(module: str) -> None:
    """Nor the provision and teardown handlers or the sweep: what the API reads of a minigame's
    sizing and manifest lives in modules it may import, and the `httpx` client to a minigame's
    management network stays with the worker."""
    code = (
        "import sys; import gameframework.main; "
        f"sys.exit(1 if 'gameframework.services.{module}' in sys.modules else 0)"
    )

    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
