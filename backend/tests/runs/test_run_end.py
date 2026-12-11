"""M3-Task-Plan.md Task 13a Step 2: the end of a run frees its ports and enqueues the job that
removes its instances (api-surface.md §2.6, "The end of a run removes its instances";
data-model.md §3.16, `released_at`).

Every way a run reaches `finished` goes through `finish_run`, so what binds the claim is
`finish_run` itself: the admin transition drives it through the route, the final solve through
`tests/solve/test_solve.py`. What is asserted here is the transaction — the port rows, the job and
the status change are one commit, and the instant is the run's `finished_at`.
"""

from datetime import UTC, datetime

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from gameframework.db.models.feedback import AuditLog
from gameframework.db.models.identity import Role, User
from gameframework.db.models.infrastructure import Job, JobState
from gameframework.db.models.runs import EventRun, RunStatus
from gameframework.db.models.runtime import MinigamePort
from gameframework.services import jobs
from gameframework.services.passwords import hash_password
from gameframework.services.runs import InvalidTransitionError, finish_run

from ..conftest import (
    make_event_run,
    make_minigame_instance,
    make_minigame_port,
    make_user,
)

ADMIN_PASSWORD = "Admin-Passw0rd!"


def _login_as_admin(client: TestClient, db_session: Session) -> User:
    admin = make_user(
        db_session,
        role=Role.admin,
        must_change_password=False,
        password_hash=hash_password(ADMIN_PASSWORD),
    )
    response = client.post(
        "/api/v1/auth/login", json={"username": admin.username, "password": ADMIN_PASSWORD}
    )
    assert response.status_code == 200
    return admin


def _finish(client: TestClient, run: EventRun) -> httpx.Response:
    return client.post(f"/api/v1/runs/{run.id}/transition", json={"action": "finish"})


def _run_with_ports(
    db: Session, status: RunStatus, host_ports: tuple[int, ...] = (9100, 9101)
) -> tuple[EventRun, list[MinigamePort]]:
    """A run whose instances each publish one port: the rows a finish has to release."""
    run = make_event_run(db, status=status)
    ports = [
        make_minigame_port(db, make_minigame_instance(db, run), host_port=host_port)
        for host_port in host_ports
    ]
    return run, ports


def _finish_jobs(db: Session) -> list[Job]:
    return list(db.execute(select(Job).where(Job.job_type == jobs.FINISH_JOB_TYPE)).scalars())


@pytest.mark.parametrize("status", [RunStatus.running, RunStatus.paused])
def test_finish_releases_the_runs_ports_at_the_instant_it_finished_and_enqueues_one_job(
    client: TestClient, db_session: Session, status: RunStatus
) -> None:
    _login_as_admin(client, db_session)
    run, ports = _run_with_ports(db_session, status)

    response = _finish(client, run)

    assert response.status_code == 200, response.text
    db_session.expire_all()
    assert run.finished_at is not None
    assert [port.released_at for port in ports] == [run.finished_at, run.finished_at]
    [job] = _finish_jobs(db_session)
    assert job.business_key == str(run.id)
    assert job.payload == {"run_id": str(run.id)}
    assert job.state is JobState.pending


def test_the_finish_job_has_eight_attempts_like_start() -> None:
    """Long enough to ride out an agent being recreated: a removal that cannot reach the agent is
    retried for 123 s before the job is parked for an operator."""
    assert jobs.max_attempts(jobs.FINISH_JOB_TYPE) == 8


def test_finish_leaves_another_runs_ports_and_an_earlier_release_alone(
    client: TestClient, db_session: Session
) -> None:
    _login_as_admin(client, db_session)
    run, [mine, already_released] = _run_with_ports(db_session, RunStatus.running)
    earlier = datetime(2030, 1, 1, tzinfo=UTC)
    already_released.released_at = earlier
    other_run, [theirs] = _run_with_ports(db_session, RunStatus.created, (9200,))
    db_session.commit()

    assert _finish(client, run).status_code == 200

    db_session.expire_all()
    assert mine.released_at == run.finished_at
    assert already_released.released_at == earlier  # a release is never moved
    assert theirs.released_at is None  # another run's mapping is not this run's to free
    assert other_run.status is RunStatus.created


def test_a_released_port_returns_to_the_pool(client: TestClient, db_session: Session) -> None:
    """The point of the release: the partial unique index counts live rows only, so the next run
    can hold the same host port."""
    _login_as_admin(client, db_session)
    run, [port, _second] = _run_with_ports(db_session, RunStatus.running, (9300, 9301))
    assert _finish(client, run).status_code == 200

    next_run = make_event_run(db_session, status=RunStatus.created)
    reused = make_minigame_port(
        db_session, make_minigame_instance(db_session, next_run), host_port=port.host_port
    )

    assert reused.released_at is None


def test_the_ports_the_job_and_the_status_change_are_one_commit(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The savepoint isolation lets a commit through whatever it holds, so what binds "in the
    finishing transaction" is what each commit carries: the one `finish_run` makes holds the new
    status, the released ports, the job and the audit row together, and is the only one."""
    run, ports = _run_with_ports(db_session, RunStatus.running)
    real_commit = db_session.commit
    carried: list[dict[str, int]] = []

    def commit() -> None:
        db_session.flush()
        carried.append(
            {
                "finished": int(run.status is RunStatus.finished),
                "released": sum(1 for port in ports if port.released_at is not None),
                "jobs": len(_finish_jobs(db_session)),
                "audits": db_session.scalar(
                    select(func.count())
                    .select_from(AuditLog)
                    .where(AuditLog.action == "event_run_finished")
                )
                or 0,
            }
        )
        real_commit()

    monkeypatch.setattr(db_session, "commit", commit)

    finish_run(db_session, run, None)

    assert carried == [{"finished": 1, "released": 2, "jobs": 1, "audits": 1}]


def test_a_finish_that_does_not_commit_leaves_the_commit_to_its_caller(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The final solve owns its transaction and passes `commit=False`: the ports and the job are
    written into it and nothing commits before the caller does."""
    run, ports = _run_with_ports(db_session, RunStatus.running)
    commits: list[None] = []
    monkeypatch.setattr(db_session, "commit", lambda: commits.append(None))

    finish_run(db_session, run, None, commit=False)

    assert commits == []
    db_session.flush()
    assert all(port.released_at == run.finished_at for port in ports)
    assert len(_finish_jobs(db_session)) == 1


@pytest.mark.parametrize("status", [RunStatus.created, RunStatus.finished, RunStatus.destroyed])
def test_a_finish_the_status_refuses_frees_nothing_and_enqueues_nothing(
    db_session: Session, status: RunStatus
) -> None:
    run, ports = _run_with_ports(db_session, status)

    with pytest.raises(InvalidTransitionError):
        finish_run(db_session, run, None)

    db_session.expire_all()
    assert all(port.released_at is None for port in ports)
    assert _finish_jobs(db_session) == []


def test_finishing_twice_leaves_one_job(client: TestClient, db_session: Session) -> None:
    _login_as_admin(client, db_session)
    run, _ports = _run_with_ports(db_session, RunStatus.running)

    assert _finish(client, run).status_code == 200
    assert _finish(client, run).status_code == 409

    assert len(_finish_jobs(db_session)) == 1


def test_a_run_with_no_instances_still_gets_its_job(
    client: TestClient, db_session: Session
) -> None:
    """The job is the run's, not the ports': a run is finished with whatever it holds, and the
    handler finds there is nothing to remove."""
    _login_as_admin(client, db_session)
    run = make_event_run(db_session, status=RunStatus.running)

    assert _finish(client, run).status_code == 200

    [job] = _finish_jobs(db_session)
    assert job.business_key == str(run.id)
