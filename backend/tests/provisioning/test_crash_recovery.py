"""M3-Task-Plan.md Task 12 Step 4 (settled on its first report): the sweep reads the runtime and
brings a crashed game back (orchestrator-agent-contract.md §3.4: there is no restart policy, and
the reconcile interval is the downtime of a crashed game; §5.4 `start_instance`).

For the instances of a `running` or `paused` run the sweep asks the agent **once**, records each
instance's health and `last_health_at` — an observation — and enqueues a `start_instance` job for
an instance whose main or companion container is not running. The starting is the job's. An agent
that cannot be asked leaves the sweep recording nothing and enqueuing nothing, and saying so.
"""

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select

from gameframework import worker
from gameframework.db.models.infrastructure import InstalledArtifact, Job, JobState
from gameframework.db.models.runs import RunStatus
from gameframework.db.models.runtime import InstanceHealth
from gameframework.services import jobs, reconcile
from gameframework.services.orchestrator import AgentError
from gameframework.services.orchestrator_models import InstanceRequest, QueryObservedStateRequest

from .conftest import T0, World

MakeWorld = Callable[..., World]
FIRST = datetime(2000, 1, 1, tzinfo=UTC)
LONG_AGO = datetime(2020, 1, 1, tzinfo=UTC)


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The worker's call to the main container's `/internal/health`, answering 200 and recording
    the URL it was asked."""
    asked: list[str] = []

    def answer(url: str) -> bool:
        asked.append(url)
        return True

    monkeypatch.setattr(reconcile, "probe_health", answer)
    return asked


def _states(world: World) -> dict[str, str]:
    state = world.agent.query_observed_state(
        QueryObservedStateRequest(instance_ids=[str(world.instance.id)], image_refs=[])
    )
    [observed] = state.instances
    return {c.role: c.state for c in observed.containers}


def _stop(world: World, *roles: str) -> None:
    """The container is stopped — and was running first."""
    for role in roles:
        assert _states(world)[role] == "running"
        world.agent.script_container_state(str(world.instance.id), role, "exited")  # type: ignore[arg-type]
        assert _states(world)[role] == "exited"


def _forget_sweeps(world: World) -> None:
    world.db.execute(delete(Job).where(Job.job_type == jobs.RECONCILE_JOB_TYPE))
    world.db.commit()


def _sweep(world: World) -> Job:
    if world.job.state is JobState.pending:
        world.job.state = JobState.succeeded
        world.db.commit()
    jobs.enqueue(world.db, jobs.RECONCILE_JOB_TYPE, "sweep", {}, due=FIRST)
    world.db.commit()
    world.agent.calls.clear()
    return world.tick(T0 + timedelta(minutes=10))


def _starts(world: World) -> list[Job]:
    return list(
        world.db.execute(
            select(Job).where(
                Job.job_type == jobs.START_INSTANCE_JOB_TYPE, Job.state == JobState.pending
            )
        ).scalars()
    )


def _commands(world: World) -> list[str]:
    return [name for name, _ in world.agent.calls]


# ============================================================ what the sweep observes


def test_a_stopped_main_container_gets_a_start_job_and_the_sweep_starts_nothing(
    make_world: MakeWorld, probe: list[str]
) -> None:
    world = make_world(run_status=RunStatus.running)
    world.deploy()
    _stop(world, "main")

    _sweep(world)

    [start] = _starts(world)
    assert start.business_key == str(world.instance.id)
    assert start.payload == {
        "event_run_id": str(world.run.id),
        "instance_id": str(world.instance.id),
    }
    assert "start_instance" not in _commands(world)  # the job's, not the sweep's
    assert _states(world)["main"] == "exited"


def test_a_stopped_companion_gets_one_too(make_world: MakeWorld, probe: list[str]) -> None:
    world = make_world(companion=True)
    world.deploy()
    _stop(world, "companion")

    _sweep(world)

    assert len(_starts(world)) == 1


def test_an_instance_with_every_container_running_gets_none(
    make_world: MakeWorld, probe: list[str]
) -> None:
    world = make_world(companion=True)
    world.deploy()
    assert set(_states(world).values()) == {"running"}

    _sweep(world)

    assert _starts(world) == []


def test_the_sweep_asks_the_agent_once_for_all_the_instances(
    make_world: MakeWorld, probe: list[str]
) -> None:
    world = make_world()
    world.deploy()

    _sweep(world)

    assert _commands(world).count("query_observed_state") == 1


def test_the_same_crash_found_twice_is_one_job(make_world: MakeWorld, probe: list[str]) -> None:
    world = make_world()
    world.deploy()
    _stop(world, "main")
    _sweep(world)
    _forget_sweeps(world)

    _sweep(world)

    assert len(_starts(world)) == 1


def _start_job_in_state(world: World, state: JobState, created: datetime) -> Job:
    job = Job(
        job_type=jobs.START_INSTANCE_JOB_TYPE,
        business_key=str(world.instance.id),
        payload={},
        state=state,
        next_attempt_at=created,
        created_at=created,
    )
    world.db.add(job)
    world.db.commit()
    return job


def test_an_instance_whose_latest_start_job_is_dead_gets_no_new_one(
    make_world: MakeWorld, probe: list[str]
) -> None:
    # A missing container cannot be started: the job died on `instance_conflict`, and what is
    # done about it is the operator's, through /jobs.
    world = make_world()
    world.deploy()
    _stop(world, "main")
    dead = _start_job_in_state(world, JobState.dead, LONG_AGO)
    assert dead.state is JobState.dead

    _sweep(world)

    assert _starts(world) == []


def test_an_older_dead_start_job_does_not_stop_a_new_one(
    make_world: MakeWorld, probe: list[str]
) -> None:
    # The instance was started again since, and it has crashed again: only the latest job counts.
    world = make_world()
    world.deploy()
    _stop(world, "main")
    _start_job_in_state(world, JobState.dead, LONG_AGO)
    _start_job_in_state(world, JobState.succeeded, LONG_AGO + timedelta(days=1))

    _sweep(world)

    assert len(_starts(world)) == 1


@pytest.mark.parametrize("status", [RunStatus.running, RunStatus.paused])
def test_a_playing_run_is_observed(
    make_world: MakeWorld, probe: list[str], status: RunStatus
) -> None:
    world = make_world(run_status=status)
    world.deploy()
    _stop(world, "main")

    _sweep(world)

    assert len(_starts(world)) == 1


@pytest.mark.parametrize("status", [RunStatus.created, RunStatus.finished])
def test_a_run_that_is_not_playing_is_not_observed(
    make_world: MakeWorld, probe: list[str], status: RunStatus
) -> None:
    world = make_world(run_status=status)
    world.deploy()

    _sweep(world)

    assert "query_observed_state" not in _commands(world)
    assert _starts(world) == []


def test_an_instance_that_is_not_deployed_is_not_observed(
    make_world: MakeWorld, probe: list[str]
) -> None:
    world = make_world(instance_deployed=False)

    _sweep(world)

    assert "query_observed_state" not in _commands(world)


def test_an_instance_the_runtime_holds_nothing_of_is_unhealthy_and_gets_no_start(
    make_world: MakeWorld, probe: list[str]
) -> None:
    """`start_instance` would answer `instance_not_found`: the recovery is a remove and a deploy,
    which is not the sweep's to decide."""
    world = make_world()  # deployed in the database, never in the runtime
    assert world.held() == []

    _sweep(world)

    world.db.refresh(world.instance)
    assert world.instance.health is InstanceHealth.unhealthy
    assert _starts(world) == []


# ============================================================ the health it records


def test_an_instance_whose_containers_run_and_whose_main_answers_is_healthy(
    make_world: MakeWorld, probe: list[str]
) -> None:
    world = make_world(http_port=8123)
    world.deploy()
    world.instance.last_health_at = LONG_AGO
    world.db.commit()
    assert world.instance.health is InstanceHealth.unknown

    _sweep(world)

    world.db.refresh(world.instance)
    assert world.instance.health is InstanceHealth.healthy
    seen = world.instance.last_health_at
    assert seen is not None and seen > LONG_AGO
    assert probe == [f"http://gf-{world.instance.id.hex}-main:8123/internal/health"]


def test_a_main_that_does_not_answer_is_unhealthy(
    make_world: MakeWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = make_world()
    world.deploy()

    def unanswered(url: str) -> bool:
        return False

    monkeypatch.setattr(reconcile, "probe_health", unanswered)

    _sweep(world)

    world.db.refresh(world.instance)
    assert world.instance.health is InstanceHealth.unhealthy
    assert world.instance.last_health_at is not None


def test_an_instance_whose_pinned_artifact_has_left_the_store_has_no_main_to_ask(
    make_world: MakeWorld, probe: list[str]
) -> None:
    world = make_world()
    world.deploy()
    world.db.execute(delete(InstalledArtifact))
    world.db.commit()

    _sweep(world)

    world.db.refresh(world.instance)
    assert world.instance.health is InstanceHealth.unhealthy
    assert probe == []


def test_a_container_that_is_not_running_is_unhealthy_without_asking_the_main(
    make_world: MakeWorld, probe: list[str]
) -> None:
    world = make_world(companion=True)
    world.deploy()
    world.instance.health = InstanceHealth.healthy
    world.db.commit()
    _stop(world, "companion")

    _sweep(world)

    world.db.refresh(world.instance)
    assert world.instance.health is InstanceHealth.unhealthy
    assert probe == []


def test_a_recovered_instance_is_healthy_again_on_the_next_sweep(
    make_world: MakeWorld, probe: list[str]
) -> None:
    world = make_world()
    world.deploy()
    _stop(world, "main")
    _sweep(world)
    world.db.refresh(world.instance)
    assert world.instance.health is InstanceHealth.unhealthy
    world.agent.start_instance(InstanceRequest(instance_id=str(world.instance.id)))
    _forget_sweeps(world)

    _sweep(world)

    world.db.refresh(world.instance)
    assert world.instance.health is InstanceHealth.healthy


# ============================================================ the agent that cannot be asked


def test_an_agent_that_cannot_be_asked_leaves_the_sweep_recording_nothing_and_saying_so(
    make_world: MakeWorld, probe: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    world = make_world()
    world.deploy()
    _stop(world, "main")
    world.instance.health = InstanceHealth.healthy
    world.instance.last_health_at = LONG_AGO
    world.db.commit()
    world.agent.fail_next(
        "query_observed_state", AgentError(503, "runtime_unavailable", None, transient=True)
    )
    caplog.set_level(logging.DEBUG)

    job = _sweep(world)

    assert job.state is JobState.succeeded  # the sweep's other findings do not wait on the agent
    world.db.refresh(world.instance)
    assert world.instance.health is InstanceHealth.healthy  # as it was
    assert world.instance.last_health_at == LONG_AGO
    assert _starts(world) == []
    assert probe == []
    [warning] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "agent" in warning.getMessage() and "runtime_unavailable" in warning.getMessage()


# ============================================================ the job that starts it


def _start(world: World) -> Job:
    jobs.enqueue(
        world.db,
        jobs.START_INSTANCE_JOB_TYPE,
        str(world.instance.id),
        {"event_run_id": str(world.run.id), "instance_id": str(world.instance.id)},
        due=FIRST,
    )
    world.db.commit()
    if world.job.state is JobState.pending:
        world.job.state = JobState.succeeded
        world.db.commit()
    return world.tick(T0 + timedelta(minutes=11))


def test_the_job_starts_the_containers(make_world: MakeWorld) -> None:
    world = make_world(companion=True)
    world.deploy()
    _stop(world, "main", "companion")

    job = _start(world)

    assert job.state is JobState.succeeded
    assert set(_states(world).values()) == {"running"}


def test_the_job_renews_its_lease_before_the_command(
    make_world: MakeWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = make_world()
    world.deploy()
    _stop(world, "main")
    events: list[str] = []
    real_renew = jobs.Lease.renew

    def renew(self: jobs.Lease, seconds: float) -> None:
        events.append("renew")
        real_renew(self, seconds)

    monkeypatch.setattr(jobs.Lease, "renew", renew)
    world.agent.on_command(events.append)

    _start(world)

    assert events[events.index("start_instance") - 1] == "renew"


def test_a_missing_container_is_a_named_error_that_removes_nothing(make_world: MakeWorld) -> None:
    world = make_world()
    world.deploy()
    _stop(world, "main")
    world.agent.fail_next(
        "start_instance", AgentError(409, "instance_conflict", None, transient=False)
    )

    job = _start(world)

    assert job.state is JobState.dead
    assert "instance_conflict" in (job.last_error or "")
    assert "missing" in (job.last_error or "")
    assert world.held() == [str(world.instance.id)]  # the instance is still there
    assert "remove_instance" not in _commands(world)
    world.db.refresh(world.instance)
    assert world.instance.management_token_encrypted is not None


def test_any_other_refusal_is_permanent_and_named(make_world: MakeWorld) -> None:
    world = make_world()
    world.deploy()
    _stop(world, "main")
    world.agent.fail_next(
        "start_instance", AgentError(404, "instance_not_found", None, transient=False)
    )

    job = _start(world)

    assert job.state is JobState.dead
    assert "instance_not_found" in (job.last_error or "")
    assert "remove_instance" not in _commands(world)


def test_a_transient_failure_is_retried(make_world: MakeWorld) -> None:
    world = make_world()
    world.deploy()
    _stop(world, "main")
    world.agent.fail_next(
        "start_instance", AgentError(503, "runtime_unavailable", None, transient=True)
    )

    job = _start(world)

    assert job.state is JobState.pending
    assert job.next_attempt_at is not None
    job = world.tick(job.next_attempt_at)
    assert job.state is JobState.succeeded
    assert _states(world)["main"] == "running"


@pytest.mark.parametrize("status", [RunStatus.created, RunStatus.finished])
def test_a_run_that_is_not_playing_ends_the_job_doing_nothing(
    make_world: MakeWorld, status: RunStatus
) -> None:
    world = make_world(run_status=status)
    world.deploy()
    _stop(world, "main")

    job = _start(world)

    assert job.state is JobState.succeeded
    assert _states(world)["main"] == "exited"


def test_an_instance_holding_no_credential_is_left_alone(make_world: MakeWorld) -> None:
    world = make_world(instance_deployed=False)
    world.deploy()
    _stop(world, "main")

    job = _start(world)

    assert job.state is JobState.succeeded
    assert _states(world)["main"] == "exited"


def test_the_production_worker_runs_it() -> None:
    handler = worker.production_handlers()[jobs.START_INSTANCE_JOB_TYPE]

    assert handler is reconcile.start_instance_handle
