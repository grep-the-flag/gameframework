"""M3-Task-Plan.md Task 12 Step 4: the `teardown` job — one team's integration removed from a shared
instance (SDK contract §4.5, §4.6; api-surface.md §2.6, §2.7; ADR-0018).

The job is only the removal. Who enqueues it — a solve, a cancel — is Tasks 13 onward; these tests
enqueue it themselves, for the team that is on the instance because its provision job ran first.
"""

import logging
from collections.abc import Callable
from datetime import timedelta

import pytest

from gameframework.db.models.authoring import RewardType
from gameframework.db.models.infrastructure import Job, JobState
from gameframework.db.models.play import TeamChallengeState
from gameframework.db.models.runs import RunStatus
from gameframework.services import jobs

from ..leaks import kept_log, logged
from .conftest import T0, World

MakeWorld = Callable[..., World]


def _teardown(world: World) -> Job:
    """A teardown job of the world's team, run once, at a fixed instant."""
    if world.job.state is JobState.pending:  # the world's provision job is not the subject here
        world.job.state = JobState.succeeded
        world.db.commit()
    world.enqueue(jobs.TEARDOWN_JOB_TYPE)
    return world.tick(T0 + timedelta(minutes=5))


def _alerts(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.levelno >= logging.ERROR]


def test_a_teardown_removes_the_team_from_the_instance(make_world: MakeWorld) -> None:
    world = make_world()
    world.provisioned()
    team = str(world.team.id)
    assert team in world.game.teams  # it was there before

    job = _teardown(world)

    assert job.state is JobState.succeeded
    assert team not in world.game.teams
    [call] = world.calls("teardown")
    assert call.body == {"team_id": team}
    assert call.host == f"gf-{world.instance.id.hex}-main:8000"
    assert call.headers["authorization"] == f"Bearer {world.token}"


def test_a_second_teardown_is_a_200_and_a_success(make_world: MakeWorld) -> None:
    world = make_world()
    world.provisioned()
    _teardown(world)
    assert str(world.team.id) not in world.game.teams  # gone already

    job = _teardown(world)

    assert job.state is JobState.succeeded
    assert [call.status for call in world.calls("teardown")] == [200, 200]


def test_a_team_the_instance_never_held_is_torn_down_all_the_same(make_world: MakeWorld) -> None:
    world = make_world()
    assert world.game.teams == {}

    job = _teardown(world)

    assert job.state is JobState.succeeded
    assert [call.status for call in world.calls("teardown")] == [200]


def test_a_teardown_leaves_the_rows_and_the_loot_alone(make_world: MakeWorld) -> None:
    """Access ends on the instance; what the team earned stays in the vault, and the challenge's
    state is its solve's to set, not this job's."""
    world = make_world(row_state=TeamChallengeState.provisioning)
    world.provisioned()
    world.row.state = TeamChallengeState.solved
    world.db.commit()
    entries = world.vault_entries()
    assert entries == 1

    _teardown(world)

    assert world.row.state is TeamChallengeState.solved
    assert world.vault_entries() == entries


@pytest.mark.parametrize("failure", [500, 503, "timeout", "refused"])
def test_a_transient_failure_is_retried_with_backoff(
    make_world: MakeWorld, failure: int | str
) -> None:
    world = make_world()
    world.provisioned()
    if isinstance(failure, int):
        world.game.respond("teardown", failure)
    else:
        world.game.transport_fault("teardown", failure)  # type: ignore[arg-type]

    job = _teardown(world)

    assert job.state is JobState.pending
    assert job.next_attempt_at == T0 + timedelta(minutes=5, seconds=jobs.backoff_seconds(1))
    assert str(world.team.id) in world.game.teams  # still there: access has not ended
    job = world.tick(job.next_attempt_at)
    assert job.state is JobState.succeeded
    assert str(world.team.id) not in world.game.teams


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422])
def test_a_4xx_is_not_retried_and_raises_the_alert(
    make_world: MakeWorld, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    world = make_world()
    world.provisioned()
    world.game.respond("teardown", status)
    caplog.set_level(logging.DEBUG)

    job = _teardown(world)

    assert job.state is JobState.dead
    assert str(status) in (job.last_error or "")
    assert len(world.calls("teardown")) == 1
    [alert] = _alerts(caplog)
    text = alert.getMessage()
    for fact in (str(world.run.id), str(world.team.id), world.challenge.minigame_id, str(status)):
        assert fact in text
    assert "teardown" in text


def test_attempts_that_run_out_raise_the_alert_on_the_last_one_only(
    make_world: MakeWorld, caplog: pytest.LogCaptureFixture
) -> None:
    world = make_world()
    world.provisioned()
    budget = jobs.max_attempts(jobs.TEARDOWN_JOB_TYPE)
    world.game.respond("teardown", 503, times=budget)
    caplog.set_level(logging.DEBUG)

    job = _teardown(world)
    for attempt in range(1, budget):
        assert (job.state, job.attempts) == (JobState.pending, attempt)
        assert _alerts(caplog) == []
        assert job.next_attempt_at is not None
        job = world.tick(job.next_attempt_at)

    assert job.state is JobState.dead
    assert len(_alerts(caplog)) == 1
    assert str(world.team.id) in world.game.teams  # and the team is still on the instance


@pytest.mark.parametrize("status", [RunStatus.finished, RunStatus.created])
def test_a_run_that_is_not_playing_ends_the_job_succeeded_doing_nothing(
    make_world: MakeWorld, status: RunStatus
) -> None:
    """A finished run's containers are removed with it (SDK contract §4.1): there is no instance."""
    world = make_world(run_status=status)

    job = _teardown(world)

    assert job.state is JobState.succeeded
    assert world.game.calls == []


def test_a_paused_run_still_tears_down_what_is_in_flight(make_world: MakeWorld) -> None:
    world = make_world(run_status=RunStatus.paused)

    job = _teardown(world)

    assert job.state is JobState.succeeded
    assert len(world.calls("teardown")) == 1


def test_an_instance_with_no_stored_credential_is_a_named_permanent_error(
    make_world: MakeWorld,
) -> None:
    world = make_world(instance_deployed=False)

    job = _teardown(world)

    assert job.state is JobState.dead
    assert "credential" in (job.last_error or "")
    assert world.game.calls == []


def test_the_lease_is_renewed_before_the_call(
    make_world: MakeWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = make_world()
    events: list[str] = []
    real_renew = jobs.Lease.renew

    def renew(self: jobs.Lease, seconds: float) -> None:
        events.append("renew")
        real_renew(self, seconds)

    monkeypatch.setattr(jobs.Lease, "renew", renew)
    world.game.on_request = events.append

    _teardown(world)

    assert events[events.index("teardown") - 1] == "renew"


def test_no_secret_reaches_a_log_line_or_the_job_error(make_world: MakeWorld) -> None:
    world = make_world(produces=(("flag", RewardType.token), ("loot_key", RewardType.ssh_keypair)))
    world.provisioned()
    secrets = world.secrets()
    world.game.respond("teardown", 422)

    with kept_log() as lines:
        job = _teardown(world)

    given, written = bool(secrets), bool(lines)  # something to look for, and lines to look in
    assert (given, written) == (True, True)
    log = "\n".join(lines)
    in_the_log = [label for label, value in secrets.items() if logged(log, value)]
    in_the_job = [label for label, value in secrets.items() if logged(job.last_error or "", value)]
    assert (in_the_log, in_the_job) == ([], [])


def test_a_lost_lease_ends_the_teardown_at_once_and_raises_no_alert(
    make_world: MakeWorld, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The work is another worker's now, and so is the verdict on it."""
    world = make_world()
    world.provisioned()

    def lost(self: jobs.Lease, seconds: float) -> None:
        raise jobs.LeaseLostError("taken")

    monkeypatch.setattr(jobs.Lease, "renew", lost)
    caplog.set_level(logging.DEBUG)

    _teardown(world)

    assert world.calls("teardown") == []
    assert _alerts(caplog) == []
