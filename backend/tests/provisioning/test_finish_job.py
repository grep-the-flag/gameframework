"""M3-Task-Plan.md Task 13a Step 2: the `finish` job (api-surface.md §2.6, "The end of a run
removes its instances"; orchestrator-agent-contract.md §5.2, §5.6; data-model.md §3.15).

The handler removes every instance of a `finished` run that may be deployed — one holding a stored
credential — through the start job's own removal, and nothing else: it stops no instance, touches no
port and does not talk to the proxy. It is idempotent by the credential it clears, and a failure of
one instance does not keep it from the others. Driven on the H2 fake agent through the H1 executor.
"""

import uuid
from collections.abc import Callable
from datetime import timedelta

import pytest
from pydantic import SecretStr
from sqlalchemy import update

from gameframework.db.models.infrastructure import Job, JobState
from gameframework.db.models.runs import RunStatus
from gameframework.db.models.runtime import InstanceHealth, MinigameInstance
from gameframework.services import jobs
from gameframework.services.orchestrator import AgentError
from gameframework.services.orchestrator_models import (
    ApplyProxyEntrypointsRequest,
    Container,
    Credentials,
    DeployInstanceRequest,
    Resources,
)
from gameframework.services.preflight import pinned_reference
from gameframework.services.vault import VaultCrypto

from ..conftest import make_minigame_instance
from .conftest import T0, World

MakeWorld = Callable[..., World]
BEFORE_ANYTHING = T0 - timedelta(days=365)


def _unavailable() -> AgentError:
    return AgentError(503, "runtime_unavailable", None, transient=True)


def _timed_out() -> AgentError:
    return AgentError(504, "deadline_exceeded", None, transient=True)


def _finish(world: World) -> Job:
    """The `finish` job of the world's run, run once, ahead of the world's own provision job."""
    jobs.enqueue(
        world.db,
        jobs.FINISH_JOB_TYPE,
        str(world.run.id),
        {"run_id": str(world.run.id)},
        due=BEFORE_ANYTHING,
    )
    if world.job.state is JobState.pending:
        world.job.state = JobState.succeeded
    world.db.commit()
    return world.tick(T0)


def _another_instance(world: World) -> MinigameInstance:
    """A second instance of the run, holding a stored credential and held by the runtime."""
    instance_id = uuid.uuid4()
    instance = make_minigame_instance(
        world.db,
        world.run,
        id=instance_id,
        # sorts after the world's own, so the order of removal is the order they are made in
        minigame_id=f"zz-{world.instance.minigame_id}",
        image_ref="ghcr.io/org/second",
        image_digest="sha256:" + "2" * 64,
        management_token_encrypted=VaultCrypto(world.settings).encrypt(b"t" * 43, instance_id),
    )
    reference = pinned_reference(instance.image_ref, instance.image_digest)
    world.agent.set_image(reference)
    world.agent.deploy_instance(
        DeployInstanceRequest(
            instance_id=str(instance.id),
            run_id=str(world.run.id),
            minigame_id=instance.minigame_id,
            callback=None,
            main=Container(
                image=reference,
                alias=None,
                publishes=False,
                resources=Resources(cpu="0.5", memory="512M", pids=256),
            ),
            companion=None,
            credentials=Credentials(management_token=SecretStr("t" * 43), peer_token=None),
        )
    )
    return instance


def _commands(world: World) -> list[str]:
    return [command for command, _request in world.agent.calls]


def _removed(world: World) -> list[str]:
    return [
        getattr(request, "instance_id")  # noqa: B009
        for command, request in world.agent.calls
        if command == "remove_instance"
    ]


def _two_instances(make_world: MakeWorld) -> tuple[World, MinigameInstance, MinigameInstance]:
    world = make_world(run_status=RunStatus.finished)
    world.deploy()
    first = world.instance
    first.container_ref = "gf-first"
    first.health = InstanceHealth.healthy
    second = _another_instance(world)
    second.container_ref = "gf-second"
    world.db.commit()
    assert sorted(world.held()) == sorted([str(first.id), str(second.id)])  # they existed first
    world.agent.calls.clear()
    return world, first, second


# ======================================================== what it removes


def test_every_instance_that_may_be_deployed_is_removed_and_what_marked_it_cleared(
    make_world: MakeWorld,
) -> None:
    world, first, second = _two_instances(make_world)

    job = _finish(world)

    assert job.state is JobState.succeeded
    assert world.held() == []
    world.db.expire_all()
    for instance in (first, second):
        assert instance.management_token_encrypted is None
        assert instance.container_ref is None
        assert instance.health is InstanceHealth.unknown
    assert _removed(world) == [str(first.id), str(second.id)]


def test_it_removes_and_never_stops_and_never_touches_the_proxy(make_world: MakeWorld) -> None:
    """A stopped instance is still held by the agent (contract §5.3, §6), which is what refuses the
    next run's entrypoints (§5.6); and nothing names the proxy as the finish's to change."""
    world, _first, _second = _two_instances(make_world)

    _finish(world)

    assert set(_commands(world)) == {"remove_instance"}


def test_the_next_runs_entrypoint_set_is_accepted_once_the_instances_are_gone(
    make_world: MakeWorld,
) -> None:
    world = make_world(run_status=RunStatus.finished)
    # the proxy carries what the finished run started with, set before any instance existed
    world.agent.apply_proxy_entrypoints(
        ApplyProxyEntrypointsRequest(run_id=str(world.run.id), ports=[62001])
    )
    world.deploy()
    next_set = ApplyProxyEntrypointsRequest(run_id=str(uuid.uuid4()), ports=[62010])
    with pytest.raises(AgentError) as refused:
        world.agent.apply_proxy_entrypoints(next_set)
    assert refused.value.code == "instances_present"  # while the instance is held

    _finish(world)

    assert world.agent.apply_proxy_entrypoints(next_set).configured == [62010]


# ======================================================== idempotent


def test_a_repeat_asks_the_agent_nothing(make_world: MakeWorld) -> None:
    world, _first, _second = _two_instances(make_world)
    _finish(world)
    world.agent.calls.clear()

    job = _finish(world)

    assert job.state is JobState.succeeded
    assert world.agent.calls == []


def test_an_instance_holding_no_credential_is_not_asked_about(make_world: MakeWorld) -> None:
    world = make_world(run_status=RunStatus.finished, instance_deployed=False)

    job = _finish(world)

    assert job.state is JobState.succeeded
    assert world.agent.calls == []


def test_an_instance_the_agent_no_longer_holds_is_a_success_that_clears_its_credential(
    make_world: MakeWorld,
) -> None:
    """A worker killed between the removal and the commit: the repeat finds `already_absent`."""
    world = make_world(run_status=RunStatus.finished)  # never deployed on the agent

    job = _finish(world)

    assert job.state is JobState.succeeded
    assert _commands(world) == ["remove_instance"]
    world.db.refresh(world.instance)
    assert world.instance.management_token_encrypted is None


# ======================================================== failure and retry


def test_a_failure_does_not_keep_the_others_from_being_removed_and_only_the_rest_is_retried(
    make_world: MakeWorld,
) -> None:
    world, first, second = _two_instances(make_world)
    world.agent.fail_next("remove_instance", _unavailable())

    job = _finish(world)

    assert job.state is JobState.pending
    assert str(first.id) in (job.last_error or "")
    assert "runtime_unavailable" in (job.last_error or "")
    assert world.held() == [str(first.id)]  # the second went
    world.db.expire_all()
    assert first.management_token_encrypted is not None  # still marked: may be deployed
    assert second.management_token_encrypted is None  # committed, not rolled back with the raise
    world.agent.calls.clear()
    assert job.next_attempt_at is not None

    job = world.tick(job.next_attempt_at)

    assert job.state is JobState.succeeded
    assert _removed(world) == [str(first.id)]
    assert world.held() == []


def test_an_agent_that_cannot_be_reached_parks_the_job_after_its_attempts_for_an_operator(
    make_world: MakeWorld,
) -> None:
    world = make_world(run_status=RunStatus.finished)
    world.deploy()
    for _ in range(jobs.max_attempts(jobs.FINISH_JOB_TYPE)):
        world.agent.fail_next("remove_instance", _unavailable())
    job = _finish(world)

    while job.state is JobState.pending:
        assert job.next_attempt_at is not None
        job = world.tick(job.next_attempt_at)

    assert job.state is JobState.dead
    assert job.attempts == jobs.max_attempts(jobs.FINISH_JOB_TYPE)
    world.db.refresh(world.instance)
    assert world.instance.management_token_encrypted is not None


def test_a_removal_that_answered_504_but_completed_is_read_from_the_observed_state(
    make_world: MakeWorld,
) -> None:
    world = make_world(run_status=RunStatus.finished)
    world.deploy()
    world.agent.fail_next("remove_instance", _timed_out(), after_effect=True)

    job = _finish(world)

    assert job.state is JobState.succeeded
    assert _commands(world)[-2:] == ["remove_instance", "query_observed_state"]
    world.db.refresh(world.instance)
    assert world.instance.management_token_encrypted is None


def test_a_removal_that_answered_504_and_left_the_instance_is_not_known_to_have_happened(
    make_world: MakeWorld,
) -> None:
    world = make_world(run_status=RunStatus.finished)
    world.deploy()
    world.agent.fail_next("remove_instance", _timed_out())

    job = _finish(world)

    assert job.state is JobState.pending
    world.db.refresh(world.instance)
    assert world.instance.management_token_encrypted is not None


# ======================================================== only a finished run


@pytest.mark.parametrize(
    "status", [RunStatus.created, RunStatus.running, RunStatus.paused, RunStatus.destroyed]
)
def test_a_run_that_is_not_finished_is_left_as_it_stands(
    make_world: MakeWorld, status: RunStatus
) -> None:
    world = make_world(run_status=status)
    world.deploy()
    world.agent.calls.clear()

    job = _finish(world)

    assert job.state is JobState.succeeded
    assert world.agent.calls == []
    assert world.held() == [str(world.instance.id)]
    world.db.refresh(world.instance)
    assert world.instance.management_token_encrypted is not None


def test_a_run_that_does_not_exist_is_a_named_error(make_world: MakeWorld) -> None:
    world = make_world(run_status=RunStatus.finished)
    ghost = uuid.uuid4()
    jobs.enqueue(
        world.db, jobs.FINISH_JOB_TYPE, str(ghost), {"run_id": str(ghost)}, due=BEFORE_ANYTHING
    )
    world.job.state = JobState.succeeded
    world.db.commit()

    job = world.tick(T0)

    assert job.state is JobState.dead
    assert (job.last_error or "").startswith("FinishJobError")
    assert str(ghost) in (job.last_error or "")
    assert world.agent.calls == []


def test_a_lease_lost_between_two_removals_ends_the_job_before_the_next_one(
    make_world: MakeWorld,
) -> None:
    world, _first, _second = _two_instances(make_world)

    def steal(command: str) -> None:
        world.db.execute(
            update(Job)
            .where(Job.job_type == jobs.FINISH_JOB_TYPE)
            .values(lease_owner="another-worker")
        )
        world.db.commit()  # another worker's claim is durable, as it would be

    world.agent.on_command(steal)

    job = _finish(world)

    assert _commands(world) == ["remove_instance"]  # the second was never asked
    assert job.lease_owner == "another-worker"  # nothing recorded over the other worker's claim
