"""M3-Task-Plan.md Task 10 Step 2: `start` as the three-step durable job
(api-surface.md §2.6; orchestrator-agent-contract.md §1, §4, §5.1, §5.6; ADR-0020;
data-model.md §3.15, §6).

Every test runs the job through the H1 executor against real PostgreSQL, with `FakeAgent` (H2)
standing in for the agent and a scripted probe standing in for the one call the agent cannot
answer: the minigame's own `/internal/health`, which only the worker can reach over the management
network. The preflight that gates a start is the real route's, so the rows the job reads — the
instances, the allocated ports, the pins — are the ones a preflight writes.

The route half of Task 10 (the `202`, the `409`s at the route) is Step 3 and not here.
"""

import os
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import Event
from typing import Literal

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.orm import Session, object_session

from gameframework.config import Settings, get_settings
from gameframework.db.models.authoring import Challenge
from gameframework.db.models.feedback import AuditLog
from gameframework.db.models.identity import Role, User
from gameframework.db.models.infrastructure import InstalledArtifact, Job, JobState
from gameframework.db.models.play import TeamChallenge, TeamChallengeState
from gameframework.db.models.runs import EventParticipation, EventRun, RunStatus, Team
from gameframework.db.models.runtime import InstanceHealth, MinigameInstance, MinigamePort
from gameframework.db.session import get_session
from gameframework.main import app
from gameframework.services import jobs, participants, start_job, teams
from gameframework.services.invariants import lock_run
from gameframework.services.orchestrator import AgentError
from gameframework.services.orchestrator_models import (
    ApplyProxyEntrypointsRequest,
    Callback,
    Container,
    Credentials,
    DeployInstanceRequest,
    InstanceRequest,
    QueryObservedStateRequest,
    Resources,
)
from gameframework.services.passwords import hash_password
from gameframework.services.preflight import PreflightResult, RunNotCreatedError, run_preflight
from gameframework.services.vault import VaultCrypto

from ..conftest import (
    JobExecutor,
    make_companion_block,
    make_event_run,
    make_installed_artifact,
    make_minigame_instance,
    make_minigame_manifest,
    make_participation,
    make_team,
    make_user,
)
from ..fake_agent import FakeAgent

ADMIN_PASSWORD = "Admin-Passw0rd!"
_FLAG_REWARDS: dict[str, object] = {"produces": [{"name": "flag", "type": "token"}]}
_DEADLINE = AgentError(504, "deadline_exceeded", None, transient=True)
_UNAVAILABLE = AgentError(503, "runtime_unavailable", None, transient=True)


@dataclass(frozen=True)
class Game:
    """One minigame as the store holds it: `web` is a single-container callback game, `tcp` a
    single-container flag game publishing one TCP port, `duo` a callback game with a companion."""

    id: str
    kind: Literal["web", "tcp", "duo"] = "web"
    char: str = "a"

    @property
    def digest(self) -> str:
        return "sha256:" + self.char * 64

    @property
    def companion_digest(self) -> str | None:
        return "sha256:" + "e" * 64 if self.kind == "duo" else None

    @property
    def ref(self) -> str:
        return f"ghcr.io/org/{self.id}@{self.digest}"

    @property
    def companion_ref(self) -> str:
        return f"ghcr.io/org/{self.id}-companion@{self.companion_digest}"


@dataclass
class Scenario:
    run: EventRun
    admin: User
    instances: dict[str, MinigameInstance]

    def hexid(self, minigame_id: str) -> str:
        return self.instances[minigame_id].id.hex


class Probe:
    """The worker's call to a minigame's `/internal/health`, scripted: every URL it was asked, and
    what to answer — or an error to raise, which is a worker dying mid-job."""

    def __init__(self) -> None:
        self.urls: list[str] = []
        self.unhealthy_containing: set[str] = set()
        self.error: Exception | None = None
        # Called with the URL when asked, before any answer: where a test acts at that moment.
        self.on_call: Callable[[str], None] | None = None

    def __call__(self, url: str) -> bool:
        self.urls.append(url)
        if self.on_call is not None:
            self.on_call(url)
        if self.error is not None:
            raise self.error
        return not any(part in url for part in self.unhealthy_containing)


@dataclass
class Env:
    agent: FakeAgent
    probe: Probe
    settings: Settings
    built_with: list[Settings]
    executor: JobExecutor
    db: Session

    def enqueue(self, scenario: Scenario) -> Job:
        job = jobs.enqueue(
            self.db,
            jobs.START_JOB_TYPE,
            str(scenario.run.id),
            {"run_id": str(scenario.run.id), "actor_user_id": str(scenario.admin.id)},
        )
        self.db.commit()
        return job

    def run(self, scenario: Scenario) -> Job:
        """Enqueue and run one tick; the job as it stands afterwards."""
        job = self.enqueue(scenario)
        self.executor.tick()
        self.db.refresh(job)
        return job

    def retry(self, job: Job) -> Job:
        """One more tick, past any backoff."""
        self.executor.tick(now=datetime.now(UTC) + timedelta(minutes=10))
        self.db.refresh(job)
        return job

    def lease_left(self, scenario: Scenario) -> float:
        """Seconds until the start job's lease lapses, as the database holds it right now."""
        expiry = self.db.execute(
            select(Job.lease_expires_at).where(
                Job.job_type == jobs.START_JOB_TYPE, Job.business_key == str(scenario.run.id)
            )
        ).scalar_one()
        assert expiry is not None
        return (expiry - datetime.now(UTC)).total_seconds()

    def steal_lease(self, job: Job) -> None:
        """Another worker claims the row, durably, while this one is mid-job."""
        self.db.execute(
            update(Job)
            .where(Job.id == job.id)
            .values(lease_owner="worker-2", lease_expires_at=datetime.now(UTC) + timedelta(hours=1))
        )
        self.db.commit()

    def commands(self) -> list[str]:
        return [name for name, _ in self.agent.calls]

    def requests(self, command: str) -> list[object]:
        return [request for name, request in self.agent.calls if name == command]

    def deploys(self) -> list[DeployInstanceRequest]:
        return [r for r in self.requests("deploy_instance") if isinstance(r, DeployInstanceRequest)]

    def held(self) -> list[str]:
        """The instance ids the agent holds, as the runtime reports them."""
        return [
            i.instance_id
            for i in self.agent.query_observed_state(
                QueryObservedStateRequest(instance_ids=None, image_refs=[])
            ).instances
        ]


@pytest.fixture
def env(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> Env:
    agent, probe, built_with = FakeAgent(), Probe(), list[Settings]()
    settings = get_settings().model_copy(update={"vault_key": (1, os.urandom(32))})

    def build(settings: Settings) -> FakeAgent:
        built_with.append(settings)
        return agent

    monkeypatch.setattr(start_job, "get_settings", lambda: settings)
    monkeypatch.setattr(start_job, "orchestrator_from_settings", build)
    monkeypatch.setattr(start_job, "probe_health", probe)
    monkeypatch.setattr(start_job, "HEALTH_DEADLINE_SECONDS", 0.05)
    monkeypatch.setattr(start_job, "HEALTH_POLL_SECONDS", 0.01)
    executor = JobExecutor(db_session)
    executor.register(jobs.START_JOB_TYPE, start_job.handle)
    return Env(agent, probe, settings, built_with, executor, db_session)


def _login_as_admin(client: TestClient, db: Session) -> User:
    admin = make_user(
        db,
        role=Role.admin,
        must_change_password=False,
        password_hash=hash_password(ADMIN_PASSWORD),
    )
    response = client.post(
        "/api/v1/auth/login", json={"username": admin.username, "password": ADMIN_PASSWORD}
    )
    assert response.status_code == 200
    return admin


def _install(db: Session, game: Game) -> None:
    overrides: dict[str, object] = {}
    if game.kind == "tcp":
        overrides = {
            "solve_mode": "flag",
            "http": {"port": 8000, "player_facing": False},
            "tcp_ports": [{"port": 22, "protocol": "tcp"}],
            "rewards": _FLAG_REWARDS,
        }
    if game.companion_digest is not None:
        overrides["companion"] = make_companion_block(game.id, game.companion_digest)
    make_installed_artifact(
        db,
        artifact_id=game.id,
        version="1.0.0",
        manifest=make_minigame_manifest(
            game.id, "1.0.0", image=f"ghcr.io/org/{game.id}", **overrides
        ),
        image_digest=game.digest,
        companion_image_digest=game.companion_digest,
    )


def _scenario(client: TestClient, db: Session, env: Env, *games: Game, teams: int = 1) -> Scenario:
    """Games installed, a definition of one challenge each published, a run of it with `teams`
    teamed participants, and a preflight passed through the real route; the agent's store stocked
    with every pinned image, so a deploy finds them."""
    admin = _login_as_admin(client, db)
    for game in games:
        _install(db, game)
    challenges: list[dict[str, object]] = []
    for order, game in enumerate(games, start=1):
        challenge: dict[str, object] = {
            "id": f"chal-{order}",
            "order": order,
            "title": {"en": game.id},
            "text": {"en": game.id},
            "minigame": {"id": game.id, "version": ">=1.0,<2.0"},
            "points": 10,
        }
        if game.kind == "tcp":
            challenge["text"] = {"en": "ssh p@{{minigame.host}} -p {{minigame.port.22}}"}
            challenge["rewards"] = _FLAG_REWARDS
        challenges.append(challenge)
    draft = client.post("/api/v1/event-definitions")
    assert draft.status_code == 201, draft.text
    patched = client.patch(
        f"/api/v1/event-definitions/{draft.json()['id']}",
        json={"challenges": challenges},
        headers={"If-Match": "1"},
    )
    assert patched.status_code == 200, patched.text
    published = client.post(f"/api/v1/event-definitions/{patched.json()['id']}/publish")
    assert published.status_code == 200, published.text
    created = client.post(f"/api/v1/event-definitions/{published.json()['id']}/runs")
    assert created.status_code == 201, created.text
    run = db.get(EventRun, uuid.UUID(created.json()["id"]))
    assert run is not None
    for _ in range(teams):
        make_participation(db, run=run, team_id=make_team(db, run=run).id)
    preflight = client.post(f"/api/v1/runs/{run.id}/preflight")
    assert preflight.status_code == 200, preflight.text
    assert preflight.json()["passed"] is True, preflight.json()["errors"]
    for game in games:
        env.agent.set_image(game.ref)
        if game.companion_digest is not None:
            env.agent.set_image(game.companion_ref)
    db.refresh(run)
    instances = {
        i.minigame_id: i
        for i in db.execute(select(MinigameInstance).where(MinigameInstance.event_run_id == run.id))
        .scalars()
        .all()
    }
    return Scenario(run, admin, instances)


def _host_ports(db: Session, run: EventRun) -> list[int]:
    return sorted(
        db.execute(
            select(MinigamePort.host_port)
            .join(MinigameInstance, MinigameInstance.id == MinigamePort.minigame_instance_id)
            .where(MinigameInstance.event_run_id == run.id, MinigamePort.released_at.is_(None))
        )
        .scalars()
        .all()
    )


def _credential(env: Env, instance: MinigameInstance, column: bytes | None) -> str | None:
    if column is None:
        return None
    return VaultCrypto(env.settings).decrypt(column, instance.id).decode()


def _assert_left_created(db: Session, scenario: Scenario) -> None:
    """api-surface.md §2.6: a failed step leaves the run `created` and materializes nothing."""
    db.refresh(scenario.run)
    assert scenario.run.status is RunStatus.created
    assert db.execute(select(TeamChallenge)).scalars().all() == []


def _reset_state(instance: MinigameInstance) -> tuple[object, ...]:
    """What a removal resets, together (data-model.md §3.15): both credentials, both container
    handles, the health and its timestamp."""
    return (
        instance.management_token_encrypted,
        instance.peer_token_encrypted,
        instance.container_ref,
        instance.companion_container_ref,
        instance.health,
        instance.last_health_at,
    )


_RESET = (None, None, None, None, InstanceHealth.unknown, None)


def _assert_instances_reset(db: Session, scenario: Scenario) -> None:
    for instance in scenario.instances.values():
        db.refresh(instance)
        assert _reset_state(instance) == _RESET, instance.minigame_id


# ---------------------------------------------------------------------------
# the whole job
# ---------------------------------------------------------------------------


def test_the_three_steps_run_in_order_and_the_last_is_the_m2_transaction(
    client: TestClient, db_session: Session, env: Env
) -> None:
    web, ssh = Game("mini-web", "web", "a"), Game("mini-ssh", "tcp", "b")
    scenario = _scenario(client, db_session, env, web, ssh, teams=2)
    ports = _host_ports(db_session, scenario.run)
    assert len(ports) == 1

    job = env.run(scenario)

    assert job.state is JobState.succeeded, job.last_error
    # Step 1 first, with the run's complete port set; step 2 after it, one deploy per instance.
    assert env.commands()[0] == "apply_proxy_entrypoints"
    [apply] = env.requests("apply_proxy_entrypoints")
    assert isinstance(apply, ApplyProxyEntrypointsRequest)
    assert (apply.run_id, apply.ports) == (str(scenario.run.id), ports)
    assert sorted(d.minigame_id for d in env.deploys()) == ["mini-ssh", "mini-web"]
    assert sorted(env.held()) == sorted(str(i.id) for i in scenario.instances.values())
    # Step 3, the M2 transaction: `running`, one row per team and challenge, audited by the actor.
    db_session.refresh(scenario.run)
    assert scenario.run.status is RunStatus.running
    assert len(db_session.execute(select(TeamChallenge)).scalars().all()) == 4  # 2 teams x 2
    audit = (
        db_session.execute(
            select(AuditLog).where(
                AuditLog.target_id == scenario.run.id, AuditLog.action == "event_run_started"
            )
        )
        .scalars()
        .all()
    )
    assert [a.actor_user_id for a in audit] == [scenario.admin.id]


def test_the_handler_builds_its_orchestrator_from_the_settings(
    client: TestClient, db_session: Session, env: Env
) -> None:
    scenario = _scenario(client, db_session, env, Game("mini-web"))

    job = env.run(scenario)

    assert job.state is JobState.succeeded, job.last_error
    assert env.built_with == [env.settings]


def test_the_deploy_request_is_built_from_the_pin_and_the_manifest(
    client: TestClient, db_session: Session, env: Env
) -> None:
    web, ssh, duo = (
        Game("mini-web", "web", "a"),
        Game("mini-ssh", "tcp", "b"),
        Game("mini-duo", "duo", "c"),
    )
    scenario = _scenario(client, db_session, env, web, ssh, duo)
    scenario.instances["mini-duo"].resources_override = {
        "cpu": "1",
        "memory": "1G",
        "pids": 512,
        "companion": {"cpu": "0.5", "memory": "256M"},
    }
    db_session.commit()

    job = env.run(scenario)

    assert job.state is JobState.succeeded, job.last_error
    by_game = {d.minigame_id: d for d in env.deploys()}
    manifest = Resources(cpu="0.5", memory="512M", pids=256)
    # A callback game names its ingress host; a flag game has none. The image is the repository at
    # the pinned digest, the resources the manifest's with the contract's default PID limit.
    assert by_game["mini-web"].callback == Callback(host=f"callback.{env.settings.event_domain}")
    assert by_game["mini-web"].main == Container(
        image=web.ref, alias=None, publishes=True, resources=manifest
    )
    assert by_game["mini-web"].companion is None
    # A game with no web surface still publishes what it declares as TCP.
    assert by_game["mini-ssh"].callback is None
    assert by_game["mini-ssh"].main.publishes is True
    # A two-container game: both aliases, the operator's override on both, and a companion that
    # publishes nothing because the manifest gives it no port.
    assert by_game["mini-duo"].main == Container(
        image=duo.ref,
        alias="main",
        publishes=True,
        resources=Resources(cpu="1", memory="1G", pids=512),
    )
    assert by_game["mini-duo"].companion == Container(
        image=duo.companion_ref,
        alias="companion",
        publishes=False,
        resources=Resources(cpu="0.5", memory="256M", pids=256),
    )


# ---------------------------------------------------------------------------
# the preconditions, re-checked in the job
# ---------------------------------------------------------------------------


def _assert_refused_before_anything_happens(
    db: Session, env: Env, scenario: Scenario, job: Job
) -> None:
    assert job.state is JobState.dead
    assert (job.last_error or "").startswith("StartPreconditionError")
    assert env.agent.calls == []
    db.refresh(scenario.run)
    assert scenario.run.status is RunStatus.created


def test_a_preflight_gone_stale_is_refused_by_the_job_before_step_1(
    client: TestClient, db_session: Session, env: Env
) -> None:
    scenario = _scenario(client, db_session, env, Game("mini-web"))
    team = make_team(db_session, run=scenario.run)
    make_participation(db_session, user=make_user(db_session), run=scenario.run, team_id=team.id)

    job = env.run(scenario)

    _assert_refused_before_anything_happens(db_session, env, scenario, job)


def test_another_running_run_is_refused_by_the_job_before_step_1(
    client: TestClient, db_session: Session, env: Env
) -> None:
    scenario = _scenario(client, db_session, env, Game("mini-web"))
    make_event_run(db_session, status=RunStatus.running)

    job = env.run(scenario)

    _assert_refused_before_anything_happens(db_session, env, scenario, job)


def test_a_previous_runs_instance_still_holding_a_credential_is_refused_by_the_job_before_step_1(
    client: TestClient, db_session: Session, env: Env
) -> None:
    """The route refuses it `409 previous_run_not_removed`; a start that was enqueued before the
    previous run finished, or a scheduled one, meets it here, as a named precondition."""
    scenario = _scenario(client, db_session, env, Game("mini-web"))
    old = make_event_run(db_session, status=RunStatus.finished)
    make_minigame_instance(db_session, old, management_token_encrypted=b"stored")

    job = env.run(scenario)

    _assert_refused_before_anything_happens(db_session, env, scenario, job)
    assert "previous run" in (job.last_error or "")


def test_a_run_that_does_not_exist_is_a_named_error(db_session: Session, env: Env) -> None:
    job = jobs.enqueue(
        db_session,
        jobs.START_JOB_TYPE,
        "ghost",
        {"run_id": str(uuid.uuid4()), "actor_user_id": str(uuid.uuid4())},
    )
    db_session.commit()

    env.executor.tick()

    db_session.refresh(job)
    assert job.state is JobState.dead
    assert (job.last_error or "").startswith("StartPreconditionError")
    assert "does not exist" in (job.last_error or "")
    assert env.agent.calls == []


def test_a_missing_vault_key_is_a_named_precondition_and_nothing_is_applied(
    client: TestClient, db_session: Session, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = _scenario(client, db_session, env, Game("mini-web"))
    unkeyed = env.settings.model_copy(update={"vault_key": None})
    monkeypatch.setattr(start_job, "get_settings", lambda: unkeyed)

    job = env.run(scenario)

    # Named, and before step 1: the proxy was not restarted for a start that could not deploy.
    assert job.state is JobState.dead
    assert (job.last_error or "").startswith("StartPreconditionError")
    assert "GF_VAULT_KEY" in (job.last_error or "")
    assert env.agent.calls == []
    _assert_left_created(db_session, scenario)


@pytest.mark.parametrize("status", [RunStatus.running, RunStatus.finished])
def test_a_run_that_is_no_longer_created_ends_the_job_succeeded_having_done_nothing(
    status: RunStatus, client: TestClient, db_session: Session, env: Env
) -> None:
    """Only a start job's step 3 moves a run out of `created`, so a job that finds it elsewhere is
    a resumed or retried one whose work is done — and what it finds standing is not its to remove,
    credentials left on an instance of a running event included."""
    scenario = _scenario(client, db_session, env, Game("mini-web"))
    instance = scenario.instances["mini-web"]
    instance.management_token_encrypted = b"stored by the attempt that finished the start"
    scenario.run.status = status
    db_session.commit()

    job = env.run(scenario)

    assert job.state is JobState.succeeded, job.last_error
    assert env.agent.calls == []
    db_session.refresh(scenario.run)
    db_session.refresh(instance)
    assert scenario.run.status is status
    assert instance.management_token_encrypted == b"stored by the attempt that finished the start"


# ---------------------------------------------------------------------------
# step 1: the proxy entrypoints
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("failure", ["missing", "unhealthy", "configured", "refused"])
def test_a_proxy_that_does_not_come_back_with_the_entrypoints_fails_the_job_deploying_nothing(
    failure: str, client: TestClient, db_session: Session, env: Env
) -> None:
    web, ssh = Game("mini-web", "web", "a"), Game("mini-ssh", "tcp", "b")
    scenario = _scenario(client, db_session, env, web, ssh)
    [port] = _host_ports(db_session, scenario.run)
    match failure:
        case "missing":
            env.agent.script_unbound_ports({port})
        case "unhealthy":
            env.agent.script_proxy(healthy=False)
        case "configured":
            env.agent.script_proxy(configured=[])
        case _:
            env.agent.fail_next(
                "apply_proxy_entrypoints",
                AgentError(409, "instances_present", None, transient=False),
            )

    job = env.run(scenario)

    assert job.state is JobState.dead
    error = job.last_error or ""
    assert error.startswith("ProxyEntrypointsError")
    if failure == "missing":
        assert str(port) in error
    if failure == "refused":
        assert "instances_present" in error
    assert "deploy_instance" not in env.commands()
    assert env.held() == []
    _assert_left_created(db_session, scenario)


def test_an_agent_that_cannot_be_reached_in_step_1_is_retried_not_failed(
    client: TestClient, db_session: Session, env: Env
) -> None:
    scenario = _scenario(client, db_session, env, Game("mini-web"))
    env.agent.fail_next("apply_proxy_entrypoints", _UNAVAILABLE)

    job = env.run(scenario)

    assert job.state is JobState.pending
    assert "deploy_instance" not in env.commands()
    _assert_left_created(db_session, scenario)
    assert env.retry(job).state is JobState.succeeded


# ---------------------------------------------------------------------------
# step 2: credentials
# ---------------------------------------------------------------------------


def test_credentials_are_drawn_when_null_and_stored_under_the_envelope_before_the_deploy(
    client: TestClient, db_session: Session, env: Env
) -> None:
    duo, web = Game("a-duo", "duo", "a"), Game("b-web", "web", "b")
    scenario = _scenario(client, db_session, env, duo, web)
    env.agent.fail_next("deploy_instance", _UNAVAILABLE)

    job = env.run(scenario)

    # The deploy failed transiently and the runner rolled the handler back: what survives is what
    # was committed before the call.
    assert job.state is JobState.pending
    [sent] = env.deploys()
    assert sent.credentials.peer_token is not None
    instance, other = scenario.instances["a-duo"], scenario.instances["b-web"]
    db_session.refresh(instance)
    db_session.refresh(other)
    management = _credential(env, instance, instance.management_token_encrypted)
    peer = _credential(env, instance, instance.peer_token_encrypted)
    assert management == sent.credentials.management_token.get_secret_value()
    assert peer == sent.credentials.peer_token.get_secret_value()
    assert peer != management
    # Under the envelope: the column is not the token.
    assert instance.management_token_encrypted is not None
    assert management is not None and management.encode() not in instance.management_token_encrypted
    # Nothing was drawn for an instance the job had not reached.
    assert (other.management_token_encrypted, other.peer_token_encrypted) == (None, None)


def test_a_single_container_instance_draws_no_peer_credential(
    client: TestClient, db_session: Session, env: Env
) -> None:
    scenario = _scenario(client, db_session, env, Game("mini-web"))
    env.agent.fail_next("deploy_instance", _UNAVAILABLE)

    env.run(scenario)

    instance = scenario.instances["mini-web"]
    db_session.refresh(instance)
    assert instance.management_token_encrypted is not None
    assert instance.peer_token_encrypted is None
    [sent] = env.deploys()
    assert sent.credentials.peer_token is None


def test_a_repeat_sends_the_stored_credentials_and_an_instance_already_deployed_is_done(
    client: TestClient, db_session: Session, env: Env
) -> None:
    web, duo = Game("a-web", "web", "a"), Game("b-duo", "duo", "b")
    scenario = _scenario(client, db_session, env, web, duo)
    # A worker that dies after the first instance is deployed and before anything else.
    env.probe.error = RuntimeError("worker killed")
    job = env.run(scenario)
    assert job.state is JobState.pending

    env.probe.error = None
    job = env.retry(job)

    # The agent compares the whole request, credentials included: a freshly drawn value would be
    # an `instance_conflict` on the instance it already holds.
    assert job.state is JobState.succeeded, job.last_error
    first, repeat = [d for d in env.deploys() if d.minigame_id == "a-web"]
    assert first == repeat


# ---------------------------------------------------------------------------
# step 2: health
# ---------------------------------------------------------------------------


def test_an_instance_that_never_answers_health_names_it_and_every_instance_of_the_run_is_removed(
    client: TestClient, db_session: Session, env: Env
) -> None:
    ok, stuck = Game("a-ok", "web", "a"), Game("b-stuck", "duo", "b")
    scenario = _scenario(client, db_session, env, ok, stuck)
    env.probe.unhealthy_containing = {scenario.hexid("b-stuck")}

    job = env.run(scenario)

    assert job.state is JobState.dead
    error = job.last_error or ""
    assert error.startswith("InstanceUnhealthyError")
    assert "b-stuck" in error and str(scenario.instances["b-stuck"].id) in error
    # The probe went to the main container's handle, over the management network, on `http.port`.
    assert f"http://gf-{scenario.hexid('a-ok')}-main:8000/internal/health" in env.probe.urls
    # Every instance of the run is removed, the healthy one too, and nothing is left behind.
    removed = {
        r.instance_id for r in env.requests("remove_instance") if isinstance(r, InstanceRequest)
    }
    assert removed == {str(i.id) for i in scenario.instances.values()}
    assert env.held() == []
    _assert_instances_reset(db_session, scenario)
    _assert_left_created(db_session, scenario)


def test_a_companion_that_did_not_come_up_counts_as_unhealthy(
    client: TestClient, db_session: Session, env: Env
) -> None:
    ok, duo = Game("a-ok", "web", "a"), Game("b-duo", "duo", "b")
    scenario = _scenario(client, db_session, env, ok, duo)
    env.agent.script_container_state(
        str(scenario.instances["b-duo"].id), "companion", "exited", exit_code=1
    )

    job = env.run(scenario)

    # The main container answers health (the probe says so), and the instance is still unhealthy.
    assert job.state is JobState.dead
    error = job.last_error or ""
    assert error.startswith("InstanceUnhealthyError")
    assert str(scenario.instances["b-duo"].id) in error and "companion" in error
    assert env.held() == []
    _assert_left_created(db_session, scenario)


def test_an_instance_that_vanishes_while_it_is_waited_for_is_unhealthy(
    client: TestClient, db_session: Session, env: Env
) -> None:
    scenario = _scenario(client, db_session, env, Game("mini-web"))
    instance = scenario.instances["mini-web"]
    # The runtime loses it between the deploy's answer and the first look at its state.

    def lose_it(command: str) -> None:
        if command == "query_observed_state":
            env.agent.remove_instance(InstanceRequest(instance_id=str(instance.id)))

    env.agent.on_command(lose_it)

    job = env.run(scenario)

    assert job.state is JobState.dead
    error = job.last_error or ""
    assert error.startswith("InstanceUnhealthyError")
    assert "main container does not exist" in error


# ---------------------------------------------------------------------------
# step 2: what the agent refuses
# ---------------------------------------------------------------------------


def test_a_refused_deploy_is_a_named_error_and_removes_every_instance(
    client: TestClient, db_session: Session, env: Env
) -> None:
    ok, bare = Game("a-ok", "web", "a"), Game("b-bare", "web", "b")
    scenario = _scenario(client, db_session, env, ok, bare)
    env.agent.set_image(bare.ref, present=False)

    job = env.run(scenario)

    assert job.state is JobState.dead
    error = job.last_error or ""
    assert error.startswith("InstanceDeployError")
    assert "image_not_present" in error and str(scenario.instances["b-bare"].id) in error
    assert env.held() == []
    _assert_instances_reset(db_session, scenario)
    _assert_left_created(db_session, scenario)


def test_an_instance_conflict_is_a_named_error(
    client: TestClient, db_session: Session, env: Env
) -> None:
    game = Game("mini-web")
    scenario = _scenario(client, db_session, env, game)
    instance = scenario.instances["mini-web"]
    # An instance of this id the agent already holds, from a request the job would not send.
    env.agent.deploy_instance(
        DeployInstanceRequest(
            instance_id=str(instance.id),
            run_id=str(scenario.run.id),
            minigame_id="mini-web",
            callback=None,
            main=Container(
                image=game.ref,
                alias=None,
                publishes=False,
                resources=Resources(cpu="1", memory="64M", pids=16),
            ),
            companion=None,
            credentials=Credentials(management_token=SecretStr("s" * 43), peer_token=None),
        )
    )
    env.agent.calls.clear()

    job = env.run(scenario)

    assert job.state is JobState.dead
    error = job.last_error or ""
    assert error.startswith("InstanceDeployError") and "instance_conflict" in error
    assert env.held() == []  # the named failure removed it, the recovery the contract names


# ---------------------------------------------------------------------------
# a killed worker is not a failure
# ---------------------------------------------------------------------------


def test_a_worker_killed_mid_job_resumes_and_converges_without_removing_anything(
    client: TestClient, db_session: Session, env: Env
) -> None:
    web, duo = Game("a-web", "web", "a"), Game("b-duo", "duo", "b")
    scenario = _scenario(client, db_session, env, web, duo)
    env.probe.error = RuntimeError("worker killed")

    job = env.run(scenario)

    # Not a named failure: the job goes back to `pending`, what was deployed stays, nothing is
    # cleaned up, and the run is still `created`.
    assert job.state is JobState.pending
    assert "remove_instance" not in env.commands()
    assert len(env.held()) == 1
    instance = scenario.instances["a-web"]
    db_session.refresh(instance)
    assert instance.management_token_encrypted is not None
    _assert_left_created(db_session, scenario)

    env.probe.error = None
    job = env.retry(job)

    assert job.state is JobState.succeeded, job.last_error
    assert "remove_instance" not in env.commands()
    assert sorted(env.held()) == sorted(str(i.id) for i in scenario.instances.values())
    db_session.refresh(scenario.run)
    assert scenario.run.status is RunStatus.running
    assert len(db_session.execute(select(TeamChallenge)).scalars().all()) == 2


# ---------------------------------------------------------------------------
# a 504 is an unknown outcome
# ---------------------------------------------------------------------------


def test_a_deploy_that_answered_504_but_completed_is_read_from_the_observed_state_not_redone(
    client: TestClient, db_session: Session, env: Env
) -> None:
    scenario = _scenario(client, db_session, env, Game("mini-web"))
    env.agent.fail_next("deploy_instance", _DEADLINE, after_effect=True)

    job = env.run(scenario)

    assert job.state is JobState.succeeded, job.last_error
    assert len(env.deploys()) == 1
    commands = env.commands()
    assert commands[commands.index("deploy_instance") + 1] == "query_observed_state"
    # The handles are the observed state's: the deploy's own answer never arrived.
    instance = scenario.instances["mini-web"]
    db_session.refresh(instance)
    assert instance.container_ref == f"gf-{instance.id.hex}-main"


def test_a_deploy_that_answered_504_and_left_nothing_is_retried_not_failed(
    client: TestClient, db_session: Session, env: Env
) -> None:
    scenario = _scenario(client, db_session, env, Game("mini-web"))
    env.agent.fail_next("deploy_instance", _DEADLINE)

    job = env.run(scenario)

    assert job.state is JobState.pending
    assert "remove_instance" not in env.commands()
    _assert_left_created(db_session, scenario)
    assert env.retry(job).state is JobState.succeeded


def test_a_removal_that_answered_504_but_completed_still_ends_in_the_named_error(
    client: TestClient, db_session: Session, env: Env
) -> None:
    scenario = _scenario(client, db_session, env, Game("mini-web"))
    env.probe.unhealthy_containing = {scenario.hexid("mini-web")}
    env.agent.fail_next("remove_instance", _DEADLINE, after_effect=True)

    job = env.run(scenario)

    assert job.state is JobState.dead
    assert (job.last_error or "").startswith("InstanceUnhealthyError")
    assert env.held() == []
    _assert_instances_reset(db_session, scenario)


# ---------------------------------------------------------------------------
# the probe itself
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "healthy"),
    [
        (httpx.Response(200, json={"status": "ok"}), True),
        (httpx.Response(503), False),
        (httpx.Response(302, headers={"Location": "http://elsewhere/"}), False),
        (httpx.ConnectError("refused"), False),
        (httpx.ReadTimeout("no answer"), False),
    ],
)
def test_the_health_probe_is_200_or_nothing(
    answer: httpx.Response | Exception, healthy: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SDK contract §4.6: "`200` or nothing. Any non-`200`, timeout or refused connection marks the
    instance unhealthy." A redirect is not a `200` and is not followed."""
    seen: dict[str, object] = {}

    def get(url: str, **kwargs: object) -> httpx.Response:
        seen.update(url=url, **kwargs)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(httpx, "get", get)

    assert start_job.probe_health("http://gf-x-main:8000/internal/health") is healthy
    assert seen["url"] == "http://gf-x-main:8000/internal/health"
    assert seen["follow_redirects"] is False
    assert isinstance(seen["timeout"], float)


# ---------------------------------------------------------------------------
# the lease: renewed before every unit the job waits on
# ---------------------------------------------------------------------------

# Contract §1, the agent's own deadlines: a renewal must outlast the command it precedes.
_AGENT_DEADLINES = {
    "apply_proxy_entrypoints": 90,
    "deploy_instance": 120,
    "remove_instance": 60,
    "query_observed_state": 10,
}


@pytest.mark.parametrize("outcome", ["succeeds", "fails and removes"])
def test_the_lease_is_renewed_before_every_agent_call_and_health_poll_for_that_units_bound(
    outcome: str, client: TestClient, db_session: Session, env: Env
) -> None:
    """The lease at the moment of each call is that call's bound (the agent's deadline, a margin,
    the connect timeout) plus one ordinary lease — neither short of it nor left over from an
    earlier, longer unit, which is what a renewal skipped would look like."""
    ok, other = Game("a-ok", "web", "a"), Game("b-other", "duo", "b")
    scenario = _scenario(client, db_session, env, ok, other)
    if outcome == "fails and removes":
        env.probe.unhealthy_containing = {scenario.hexid("b-other")}
    left: list[tuple[str, float]] = []
    env.agent.on_command(lambda command: left.append((command, env.lease_left(scenario))))
    env.probe.on_call = lambda url: left.append(("probe", env.lease_left(scenario)))

    job = env.run(scenario)

    assert (job.state is JobState.succeeded) == (outcome == "succeeds"), job.last_error
    seen = {command for command, _ in left}
    expected = {"apply_proxy_entrypoints", "deploy_instance", "query_observed_state", "probe"}
    assert expected <= seen
    assert ("remove_instance" in seen) == (outcome == "fails and removes")
    for command, remaining in left:
        if command == "probe":
            low, high = jobs.LEASE_SECONDS + start_job.HEALTH_REQUEST_TIMEOUT_SECONDS, 100.0
        else:
            low = _AGENT_DEADLINES[command] + jobs.LEASE_SECONDS
            high = low + 30
        assert low - 1 <= remaining <= high, (command, remaining)


def test_a_lease_lost_between_two_calls_ends_the_job_before_the_next_one(
    client: TestClient, db_session: Session, env: Env
) -> None:
    scenario = _scenario(client, db_session, env, Game("mini-web"))
    job = env.enqueue(scenario)
    env.agent.on_command(lambda c: env.steal_lease(job) if c == "apply_proxy_entrypoints" else None)

    env.executor.tick()

    # The renewal before the deploy found the row gone: no deploy, nothing recorded, and the row is
    # left to the worker that holds it.
    db_session.refresh(job)
    assert env.commands() == ["apply_proxy_entrypoints"]
    assert (job.state, job.lease_owner, job.last_error) == (JobState.leased, "worker-2", None)
    _assert_left_created(db_session, scenario)


def test_a_lease_lost_during_the_last_health_probe_ends_the_job_before_step_3(
    client: TestClient, db_session: Session, env: Env
) -> None:
    """What step 2 wrote last is committed under the fence before step 3 begins, so a lease lost
    while the last instance answers is found out there. One that is lost later, during step 3
    itself: `TestBesideAnotherSession`."""
    web, duo = Game("b-web", "web", "a"), Game("a-duo", "duo", "b")
    scenario = _scenario(client, db_session, env, web, duo, teams=2)
    job = env.enqueue(scenario)
    last = scenario.hexid("b-web")
    env.probe.on_call = lambda url: env.steal_lease(job) if last in url else None

    env.executor.tick()

    db_session.refresh(job)
    assert (job.state, job.lease_owner, job.last_error) == (JobState.leased, "worker-2", None)
    _assert_left_created(db_session, scenario)
    assert (
        db_session.execute(select(AuditLog).where(AuditLog.action == "event_run_started"))
        .scalars()
        .all()
        == []
    )
    # What the job had written since its last renewal went with it: the last instance is not
    # recorded healthy, while the first, committed with a later renewal, is.
    first, second = scenario.instances["a-duo"], scenario.instances["b-web"]
    db_session.refresh(first)
    db_session.refresh(second)
    assert first.health is InstanceHealth.healthy
    assert (second.health, second.last_health_at) == (InstanceHealth.unknown, None)


# ---------------------------------------------------------------------------
# one cleanup, after every named failure
# ---------------------------------------------------------------------------


def test_a_precondition_that_stops_holding_removes_what_an_earlier_attempt_deployed(
    client: TestClient, db_session: Session, env: Env
) -> None:
    web, duo = Game("a-web", "web", "a"), Game("b-duo", "duo", "b")
    scenario = _scenario(client, db_session, env, web, duo)
    env.probe.error = RuntimeError("worker killed")
    job = env.run(scenario)
    assert job.state is JobState.pending
    assert len(env.held()) == 1
    # Between the attempts the roster changes and the preflight goes stale.
    team = make_team(db_session, run=scenario.run)
    make_participation(db_session, user=make_user(db_session), run=scenario.run, team_id=team.id)
    env.probe.error = None

    job = env.retry(job)

    assert job.state is JobState.dead
    assert (job.last_error or "").startswith("StartPreconditionError")
    assert env.held() == []
    _assert_instances_reset(db_session, scenario)
    _assert_left_created(db_session, scenario)


def test_the_preconditions_step_3_checks_for_itself_are_named_errors_followed_by_the_cleanup(
    client: TestClient, db_session: Session, env: Env
) -> None:
    scenario = _scenario(client, db_session, env, Game("mini-web"))

    def go_stale(url: str) -> None:
        team = make_team(db_session, run=scenario.run)
        make_participation(
            db_session, user=make_user(db_session), run=scenario.run, team_id=team.id
        )

    env.probe.on_call = go_stale

    job = env.run(scenario)

    assert job.state is JobState.dead
    assert (job.last_error or "").startswith("StartPreconditionError")
    assert "preflight" in (job.last_error or "")
    assert env.held() == []
    _assert_instances_reset(db_session, scenario)
    assert db_session.execute(select(TeamChallenge)).scalars().all() == []


def test_the_cleanup_never_runs_against_a_run_that_is_no_longer_created(
    client: TestClient, db_session: Session, env: Env
) -> None:
    """The failure is named — step 3 finds the run not `created` — and the instances are the
    running event's: they stay."""
    scenario = _scenario(client, db_session, env, Game("mini-web"))

    def start_elsewhere(url: str) -> None:
        scenario.run.status = RunStatus.running
        db_session.commit()

    env.probe.on_call = start_elsewhere

    job = env.run(scenario)

    assert job.state is JobState.dead
    assert (job.last_error or "").startswith("StartPreconditionError")
    assert "remove_instance" not in env.commands()
    assert len(env.held()) == 1
    instance = scenario.instances["mini-web"]
    db_session.refresh(instance)
    assert instance.management_token_encrypted is not None


@pytest.mark.parametrize(
    ("failure", "shown"),
    [
        (_UNAVAILABLE, "runtime_unavailable"),
        (_DEADLINE, "deadline_exceeded"),
        (AgentError(502, None, None, transient=True), "status 502"),
        (AgentError(None, None, "ConnectError", transient=True), "ConnectError"),
    ],
    ids=["code", "504 that left it standing", "status only", "no answer"],
)
def test_the_cleanup_goes_on_past_an_instance_it_could_not_remove_and_names_it_after_the_cause(
    failure: AgentError, shown: str, client: TestClient, db_session: Session, env: Env
) -> None:
    first, stuck, never = (
        Game("a-first", "web", "a"),
        Game("b-stuck", "web", "b"),
        Game("c-never", "web", "c"),
    )
    scenario = _scenario(client, db_session, env, first, stuck, never)
    env.probe.unhealthy_containing = {scenario.hexid("b-stuck")}
    # The first removal fails — a 504 that left the instance standing is as much a failure to
    # remove it as a refusal — and the job neither stops there nor retries.
    env.agent.fail_next("remove_instance", failure)

    job = env.run(scenario)

    assert job.state is JobState.dead
    error = job.last_error or ""
    first_id, stuck_id = (str(scenario.instances[m].id) for m in ("a-first", "b-stuck"))
    assert error.startswith("InstanceUnhealthyError")
    cause_ends, note_starts = error.index(stuck_id), error.index("not removed")
    assert cause_ends < note_starts
    note = error[note_starts:]
    assert first_id in note and shown in note
    assert stuck_id not in note
    # One removal attempted per instance holding credentials: the third was never deployed, so it
    # has none and gets no call.
    removals = [r for r in env.requests("remove_instance") if isinstance(r, InstanceRequest)]
    assert [r.instance_id for r in removals] == [first_id, stuck_id]
    assert env.held() == [first_id]
    kept, cleared, untouched = (scenario.instances[m] for m in ("a-first", "b-stuck", "c-never"))
    for instance in (kept, cleared, untouched):
        db_session.refresh(instance)
    assert kept.management_token_encrypted is not None  # may still be deployed: keeps its marker
    assert _reset_state(cleared) == _RESET
    assert _reset_state(untouched) == _RESET


def test_a_removal_that_answered_504_and_cannot_be_read_back_is_not_known_to_have_happened(
    client: TestClient, db_session: Session, env: Env
) -> None:
    scenario = _scenario(client, db_session, env, Game("mini-web"))
    env.probe.unhealthy_containing = {scenario.hexid("mini-web")}
    env.agent.fail_next("remove_instance", _DEADLINE, after_effect=True)
    unreadable = AgentError(503, "runtime_unavailable", None, transient=True)
    env.agent.on_command(
        lambda command: (
            env.agent.fail_next("query_observed_state", unreadable)
            if command == "remove_instance"
            else None
        )
    )

    job = env.run(scenario)

    assert job.state is JobState.dead
    error = job.last_error or ""
    assert error.startswith("InstanceUnhealthyError")
    assert (
        "not removed" in error and "deadline_exceeded" in error and "runtime_unavailable" in error
    )
    # It was removed, as it happens, but nothing the job could read said so: it keeps its marker.
    instance = scenario.instances["mini-web"]
    db_session.refresh(instance)
    assert instance.management_token_encrypted is not None


# ---------------------------------------------------------------------------
# credentials: one stored value, whoever draws
# ---------------------------------------------------------------------------


def test_two_writers_converge_on_the_credential_stored_first(
    client: TestClient, db_session: Session, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = _scenario(client, db_session, env, Game("mini-web"))
    instance = scenario.instances["mini-web"]
    competing = "c" * 43
    stored_by_the_other = VaultCrypto(env.settings).encrypt(competing.encode(), instance.id)

    def draw_while_another_writer_stores() -> str:
        db_session.execute(
            update(MinigameInstance)
            .where(MinigameInstance.id == instance.id)
            .values(management_token_encrypted=stored_by_the_other)
        )
        return "d" * 43

    monkeypatch.setattr(start_job, "_draw", draw_while_another_writer_stores)

    job = env.run(scenario)

    assert job.state is JobState.succeeded, job.last_error
    # What was sent is what is stored, and what is stored is what got there first.
    [sent] = env.deploys()
    assert sent.credentials.management_token.get_secret_value() == competing
    db_session.refresh(instance)
    assert _credential(env, instance, instance.management_token_encrypted) == competing


# ---------------------------------------------------------------------------
# what the job records of an instance
# ---------------------------------------------------------------------------


def test_the_job_records_the_containers_it_deployed_and_the_health_it_waited_for(
    client: TestClient, db_session: Session, env: Env
) -> None:
    web, duo = Game("a-web", "web", "a"), Game("b-duo", "duo", "b")
    scenario = _scenario(client, db_session, env, web, duo)
    started = datetime.now(UTC)

    job = env.run(scenario)

    assert job.state is JobState.succeeded, job.last_error
    for game, companion in ((web, None), (duo, "companion")):
        instance = scenario.instances[game.id]
        db_session.refresh(instance)
        handle = f"gf-{instance.id.hex}"
        assert instance.container_ref == f"{handle}-main"
        assert instance.companion_container_ref == (f"{handle}-companion" if companion else None)
        assert instance.health is InstanceHealth.healthy
        assert instance.last_health_at is not None
        assert started <= instance.last_health_at <= datetime.now(UTC)


# ---------------------------------------------------------------------------
# what cannot be specified is a named error, not a crash
# ---------------------------------------------------------------------------


def test_a_pinned_artifact_that_no_longer_resolves_is_a_named_error(
    client: TestClient, db_session: Session, env: Env
) -> None:
    ok, gone = Game("a-ok", "web", "a"), Game("b-gone", "web", "b")
    scenario = _scenario(client, db_session, env, ok, gone)

    def uninstall(command: str) -> None:
        # After the preflight and the job's own re-check, in the window between them and step 2.
        if command == "apply_proxy_entrypoints":
            db_session.execute(
                delete(InstalledArtifact).where(InstalledArtifact.artifact_id == "b-gone")
            )
            db_session.commit()

    env.agent.on_command(uninstall)

    job = env.run(scenario)

    assert job.state is JobState.dead
    error = job.last_error or ""
    assert error.startswith("InstanceSpecError")
    assert "b-gone" in error and "pinned" in error
    assert [d.minigame_id for d in env.deploys()] == ["a-ok"]
    assert env.held() == []
    _assert_instances_reset(db_session, scenario)
    _assert_left_created(db_session, scenario)


@pytest.mark.parametrize(
    "override",
    [
        {"cpu": "1"},
        {"cpu": "1", "memory": "1G", "pids": "many"},
        {"cpu": "1", "memory": "1G", "companion": {"memory": "1G"}},
    ],
    ids=["no memory", "pids not a number", "companion without cpu"],
)
def test_a_resources_override_the_model_refuses_is_a_named_error(
    override: dict[str, object], client: TestClient, db_session: Session, env: Env
) -> None:
    ok, duo = Game("a-ok", "web", "a"), Game("b-duo", "duo", "b")
    scenario = _scenario(client, db_session, env, ok, duo)
    scenario.instances["b-duo"].resources_override = override
    db_session.commit()

    job = env.run(scenario)

    assert job.state is JobState.dead
    error = job.last_error or ""
    assert error.startswith("InstanceSpecError")
    assert "b-duo" in error and "resources_override" in error
    # Refused before anything was drawn or sent for it.
    assert [d.minigame_id for d in env.deploys()] == ["a-ok"]
    assert env.held() == []
    _assert_instances_reset(db_session, scenario)
    _assert_left_created(db_session, scenario)


def test_a_refusal_of_any_other_command_is_a_named_error_too(
    client: TestClient, db_session: Session, env: Env
) -> None:
    scenario = _scenario(client, db_session, env, Game("mini-web"))
    env.agent.fail_next(
        "query_observed_state", AgentError(422, "invalid_request", None, transient=False)
    )

    job = env.run(scenario)

    assert job.state is JobState.dead
    error = job.last_error or ""
    assert error.startswith("StartJobError") and "invalid_request" in error
    assert env.held() == []
    _assert_instances_reset(db_session, scenario)


# ---------------------------------------------------------------------------
# step 3 is inside the handler
# ---------------------------------------------------------------------------


def test_a_constraint_violation_in_step_3_surfaces_inside_the_handler(
    client: TestClient, db_session: Session, env: Env
) -> None:
    """The handler flushes after the transition, so the violation is an ordinary handler failure —
    retried — and not an exception out of the runner's own outcome write."""
    scenario = _scenario(client, db_session, env, Game("mini-web"))
    team = db_session.execute(select(Team).where(Team.event_run_id == scenario.run.id)).scalar_one()
    challenge = db_session.execute(select(Challenge)).scalars().one()
    db_session.add(
        TeamChallenge(
            team_id=team.id,
            challenge_id=challenge.id,
            state=TeamChallengeState.startable,
            provision_attempts=0,
        )
    )
    db_session.commit()

    job = env.run(scenario)

    assert job.state is JobState.pending
    assert (job.last_error or "").startswith("IntegrityError")
    db_session.refresh(scenario.run)
    assert scenario.run.status is RunStatus.created


# ---------------------------------------------------------------------------
# the run's row, locked first by whoever decides about the start (data-model.md §6)
# ---------------------------------------------------------------------------


ROSTER_WRITES = ("import", "participant", "team", "members")


class TestBesideAnotherSession:
    """A start job and a preflight, or two preflights, each on a connection of its own. What one
    has not committed the other does not see, and who waits for whom is read from PostgreSQL and
    not guessed from the time. On a database of its own, because here everything is committed."""

    @pytest.fixture
    def db_session(self, fresh_install_db: Session) -> Session:
        """In place of the shared one, for every fixture these tests ask for."""
        return fresh_install_db

    @pytest.fixture
    def others(self, db_session: Session) -> Iterator[ThreadPoolExecutor]:
        """Where the others do their part."""
        with ThreadPoolExecutor() as pool:
            yield pool

    def test_a_preflight_that_fails_before_the_transition_commits_stops_it(
        self, client: TestClient, db_session: Session, env: Env, others: ThreadPoolExecutor
    ) -> None:
        """It began while step 2 was still going on, and the pass it takes back is the one the
        start was accepted on. Step 3 waits for it and then reads the pass as it is."""
        scenario = _scenario(client, db_session, env, Game("mini-web"))
        looks = Preflight(db_session, scenario, env.settings, fails=True)
        ends: list[Future[None]] = []
        answers: list[Future[bool]] = []

        def look_and_wait(url: str) -> None:
            ends.append(others.submit(looks.run))
            assert looks.asks.wait(WAIT_SECONDS)
            answers.append(others.submit(looks.answer_once_somebody_waits))

        env.probe.on_call = look_and_wait

        job = env.run(scenario)

        ends[0].result(WAIT_SECONDS)
        assert isinstance(looks.outcome, PreflightResult) and not looks.outcome.passed
        _assert_left_created(db_session, scenario)
        assert job.state is JobState.dead
        assert (job.last_error or "").startswith("StartPreconditionError")
        assert "is not current" in (job.last_error or "")
        assert env.held() == []
        _assert_instances_reset(db_session, scenario)
        assert answers[0].result(WAIT_SECONDS), "step 3 was never seen waiting for the preflight"

    def test_a_preflight_that_comes_after_the_transition_writes_nothing(
        self, client: TestClient, db_session: Session, env: Env, others: ThreadPoolExecutor,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:  # fmt: skip
        """It read a run that was `created`, waited for the start, and has to look again."""
        scenario = _scenario(client, db_session, env, Game("mini-web"))
        passed_at = scenario.run.preflight_passed_at
        looks = Preflight(db_session, scenario, env.settings, fails=True)
        looks.may_answer.set()
        ends: list[Future[None]] = []
        waited: list[bool] = []
        real = start_job.start_run

        def start_and_be_waited_for(
            db: Session, run: EventRun, settings: Settings, actor: uuid.UUID
        ) -> None:
            real(db, run, settings, actor)
            db.flush()
            ends.append(others.submit(looks.run))
            waited.append(await_waiting(db, backend_of(db)))

        monkeypatch.setattr(start_job, "start_run", start_and_be_waited_for)

        job = env.run(scenario)

        ends[0].result(WAIT_SECONDS)
        assert isinstance(looks.outcome, RunNotCreatedError)
        db_session.refresh(scenario.run)
        assert job.state is JobState.succeeded
        assert scenario.run.status is RunStatus.running
        assert scenario.run.preflight_passed_at == passed_at is not None
        assert waited == [True], "the preflight was never seen waiting for the transition"

    def test_of_two_preflights_the_last_to_look_is_the_last_to_write(
        self, client: TestClient, db_session: Session, env: Env, others: ThreadPoolExecutor
    ) -> None:
        """The first is still asking the agent, and will pass, when the second begins and fails."""
        scenario = _scenario(client, db_session, env, Game("mini-web"))
        first = Preflight(db_session, scenario, env.settings, fails=False)
        second = Preflight(db_session, scenario, env.settings, fails=True)
        second.may_answer.set()

        passes = others.submit(first.run)
        assert first.asks.wait(WAIT_SECONDS)
        fails = others.submit(second.run)
        eventually(lambda: fails.done() or is_waited_for(db_session, first.backend))
        waited = is_waited_for(db_session, first.backend)
        first.may_answer.set()
        passes.result(WAIT_SECONDS)
        fails.result(WAIT_SECONDS)

        assert isinstance(first.outcome, PreflightResult) and first.outcome.passed
        assert isinstance(second.outcome, PreflightResult) and not second.outcome.passed
        db_session.refresh(scenario.run)
        assert scenario.run.preflight_passed_at is None
        assert waited, "the second preflight was never seen waiting for the first"

    def test_step_3_holds_no_instance_while_it_waits_for_the_run(
        self, client: TestClient, db_session: Session, env: Env, others: ThreadPoolExecutor
    ) -> None:
        """A preflight that passes holds the run and writes the instances. If the job held one of
        those and waited for the run, each would wait for the other."""
        scenario = _scenario(client, db_session, env, Game("mini-web"))
        run, instance = scenario.run.id, scenario.instances["mini-web"].id
        holds = Event()

        def hold_the_run_and_write_the_instance() -> None:
            with Session(db_session.get_bind()) as db:
                # Below PostgreSQL's deadlock timeout of 1 s, so that it is this statement that
                # fails and not the job's.
                db.execute(text("set lock_timeout = '500ms'"))
                db.execute(select(EventRun.id).where(EventRun.id == run).with_for_update())
                holds.set()
                assert await_waiting(db, backend_of(db)), "step 3 was never seen waiting"
                db.execute(
                    update(MinigameInstance)
                    .where(MinigameInstance.id == instance)
                    .values(health=InstanceHealth.unknown)
                )
                db.commit()

        writes: list[Future[None]] = []

        def hold(url: str) -> None:
            writes.append(others.submit(hold_the_run_and_write_the_instance))
            assert holds.wait(WAIT_SECONDS)

        env.probe.on_call = hold

        job = env.run(scenario)

        writes[0].result(WAIT_SECONDS)
        assert job.state is JobState.succeeded, job.last_error

    def test_a_lease_lost_during_step_3_loses_the_transition_with_the_outcome(
        self, client: TestClient, db_session: Session, env: Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Step 3 commits with the job's outcome, under the same fence: the run is not `running`
        behind a job that never recorded it. What step 2 wrote was committed before and stays."""
        scenario = _scenario(client, db_session, env, Game("mini-web"), teams=2)
        job = env.enqueue(scenario)
        job_id, real = job.id, start_job.start_run

        def start_and_lose_the_lease(
            db: Session, run: EventRun, settings: Settings, actor: uuid.UUID
        ) -> None:
            real(db, run, settings, actor)
            with Session(db.get_bind()) as worker:
                worker.execute(
                    update(Job)
                    .where(Job.id == job_id)
                    .values(
                        lease_owner="worker-2",
                        lease_expires_at=datetime.now(UTC) + timedelta(hours=1),
                    )
                )
                worker.commit()

        monkeypatch.setattr(start_job, "start_run", start_and_lose_the_lease)

        env.executor.tick()

        db_session.refresh(job)
        assert (job.state, job.lease_owner, job.last_error) == (JobState.leased, "worker-2", None)
        _assert_left_created(db_session, scenario)
        started = select(AuditLog).where(AuditLog.action == "event_run_started")
        assert db_session.execute(started).scalars().all() == []
        instance = scenario.instances["mini-web"]
        db_session.refresh(instance)
        assert instance.health is InstanceHealth.healthy

    @pytest.mark.parametrize("write", ROSTER_WRITES)
    def test_a_roster_write_behind_the_last_step_is_refused_having_written_nothing(
        self, client: TestClient, db_session: Session, env: Env, others: ThreadPoolExecutor,
        monkeypatch: pytest.MonkeyPatch, write: str,
    ) -> None:  # fmt: skip
        """It read a run that was `created`, waited for the start, and has to look again."""
        scenario = _scenario(client, db_session, env, Game("mini-web"))
        method, url, body = _roster_write(db_session, scenario, write)
        before = _roster(db_session)
        _on_sessions_of_their_own(monkeypatch, db_session)
        answers: list[Future[httpx.Response]] = []
        waited: list[bool] = []
        real = start_job.start_run

        def start_and_be_waited_for(
            db: Session, run: EventRun, settings: Settings, actor: uuid.UUID
        ) -> None:
            real(db, run, settings, actor)
            db.flush()
            answers.append(others.submit(client.request, method, url, json=body))
            waited.append(await_waiting(db, backend_of(db)))

        monkeypatch.setattr(start_job, "start_run", start_and_be_waited_for)

        job = env.run(scenario)

        answer = answers[0].result(WAIT_SECONDS)
        assert (answer.status_code, answer.json().get("code")) == (409, "roster_frozen")
        assert _roster(db_session) == before
        assert job.state is JobState.succeeded, job.last_error
        assert waited == [True], "the roster write was never seen waiting for the transition"

    @pytest.mark.parametrize("write", ROSTER_WRITES)
    def test_a_roster_write_that_holds_the_run_first_makes_the_last_step_refuse(
        self, client: TestClient, db_session: Session, env: Env, others: ThreadPoolExecutor,
        monkeypatch: pytest.MonkeyPatch, write: str,
    ) -> None:  # fmt: skip
        """It has looked at the status and not yet written when step 3 arrives: step 3 waits for
        it and then finds a roster the preflight did not see."""
        scenario = _scenario(client, db_session, env, Game("mini-web"))
        method, url, body = _roster_write(db_session, scenario, write)
        _on_sessions_of_their_own(monkeypatch, db_session)
        looked = Event()
        answers: list[Future[httpx.Response]] = []
        waited: list[bool] = []
        real = teams.ensure_roster_open

        def look_and_stay(*args: object) -> None:
            real(*args)  # type: ignore[arg-type]
            db = object_session(args[-1])
            assert db is not None
            looked.set()
            waited.append(await_waiting(db, backend_of(db)))

        monkeypatch.setattr(teams, "ensure_roster_open", look_and_stay)
        monkeypatch.setattr(participants, "ensure_roster_open", look_and_stay)

        def write_while_step_2_goes_on(url_asked: str) -> None:
            answers.append(others.submit(client.request, method, url, json=body))
            assert looked.wait(WAIT_SECONDS)

        env.probe.on_call = write_while_step_2_goes_on

        job = env.run(scenario)

        assert answers[0].result(WAIT_SECONDS).status_code == 200
        _assert_left_created(db_session, scenario)
        assert job.state is JobState.dead
        assert "is not current" in (job.last_error or "")
        assert waited == [True], "step 3 was never seen waiting for the roster write"

    def test_a_member_edit_that_waited_for_another_sees_the_captain_it_left(
        self, client: TestClient, db_session: Session, others: ThreadPoolExecutor,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:  # fmt: skip
        """The second loaded the team while its first captain still was one. It waits for the run,
        and then has to look again at whom it may not drop."""
        _login_as_admin(client, db_session)
        run = make_event_run(db_session)
        first, second = make_user(db_session), make_user(db_session)
        team = make_team(db_session, run=run, captain=first)
        for user in (first, second):
            make_participation(db_session, user=user, run=run, team_id=team.id)
        url = f"/api/v1/teams/{team.id}/members"
        swap = {
            "member_user_ids": [str(first.id), str(second.id)],
            "new_captain_user_id": str(second.id),
        }
        drop_the_new_captain = {"member_user_ids": [str(first.id)]}
        _on_sessions_of_their_own(monkeypatch, db_session)
        holds = Event()
        waited: list[bool] = []
        real = teams.write_audit

        def write_and_stay(db: Session, **entry: object) -> object:
            if entry["action"] == "team_members_changed" and not holds.is_set():
                holds.set()
                waited.append(await_waiting(db, backend_of(db)))
            return real(db, **entry)  # type: ignore[arg-type]

        monkeypatch.setattr(teams, "write_audit", write_and_stay)

        swaps = others.submit(client.put, url, json=swap)
        assert holds.wait(WAIT_SECONDS)
        drops = others.submit(client.put, url, json=drop_the_new_captain)

        assert swaps.result(WAIT_SECONDS).status_code == 200
        answer = drops.result(WAIT_SECONDS)
        assert (answer.status_code, answer.json().get("code")) == (409, "captain_not_a_member")
        db_session.refresh(team)
        assert team.captain_user_id == second.id
        assert (
            db_session.execute(
                select(EventParticipation.team_id).where(EventParticipation.user_id == second.id)
            ).scalar_one()
            == team.id
        )
        assert waited == [True], "the second edit was never seen waiting for the first"

    @pytest.mark.parametrize("holder", ("member_change", "team_creation"))
    def test_a_captain_change_waits_for_the_write_that_takes_its_member_away(
        self, client: TestClient, db_session: Session, others: ThreadPoolExecutor,
        monkeypatch: pytest.MonkeyPatch, holder: str,
    ) -> None:  # fmt: skip
        """It checked the member against a team the other write was changing, and has to check
        again what that write left."""
        _login_as_admin(client, db_session)
        run = make_event_run(db_session)
        first, chosen, other = make_user(db_session), make_user(db_session), make_user(db_session)
        team = make_team(db_session, run=run, captain=first)
        for user in (first, chosen):
            make_participation(db_session, user=user, run=run, team_id=team.id)
        make_participation(db_session, user=other, run=run)
        method, url, body, action = {
            "member_change": (
                "PUT",
                f"/api/v1/teams/{team.id}/members",
                {"member_user_ids": [str(first.id)]},
                "team_members_changed",
            ),
            "team_creation": (
                "POST",
                f"/api/v1/runs/{run.id}/teams",
                {
                    "name": "Late",
                    "member_user_ids": [str(chosen.id), str(other.id)],
                    "captain_user_id": str(other.id),
                },
                "team_created",
            ),
        }[holder]
        _on_sessions_of_their_own(monkeypatch, db_session)
        holds = Event()
        waited: list[bool] = []
        real = teams.write_audit

        def write_and_stay(db: Session, **entry: object) -> object:
            if entry["action"] == action and not holds.is_set():
                holds.set()
                waited.append(await_waiting(db, backend_of(db)))
            return real(db, **entry)  # type: ignore[arg-type]

        monkeypatch.setattr(teams, "write_audit", write_and_stay)

        takes_away = others.submit(client.request, method, url, json=body)
        assert holds.wait(WAIT_SECONDS)
        names = others.submit(
            client.put, f"/api/v1/teams/{team.id}/captain", json={"captain_user_id": str(chosen.id)}
        )

        assert takes_away.result(WAIT_SECONDS).status_code in (200, 201)
        answer = names.result(WAIT_SECONDS)
        assert (answer.status_code, answer.json().get("code")) == (409, "captain_not_a_member")
        db_session.refresh(team)
        assert team.captain_user_id == first.id
        assert waited == [True], "the captain change was never seen waiting for the other write"

    def test_an_import_waiting_for_the_run_leaves_the_api_answering(
        self, client: TestClient, db_session: Session, others: ThreadPoolExecutor,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:  # fmt: skip
        """The import route runs on the event loop, and whoever holds the run may need that loop to
        let go of it: what waits for the lock must not wait there."""
        _login_as_admin(client, db_session)
        run = make_event_run(db_session)
        url = f"/api/v1/runs/{run.id}/users/import"
        _on_sessions_of_their_own(monkeypatch, db_session)

        with Session(db_session.get_bind()) as holder:
            lock_run(holder, run.id)
            imports = others.submit(client.post, url, json=[{"username": "late", "name": "Late"}])
            waited = await_waiting(db_session, backend_of(holder))
            health = others.submit(client.get, "/api/v1/health")
            answered = eventually(health.done)
            holder.rollback()

        assert imports.result(WAIT_SECONDS).status_code == 200
        assert health.result(WAIT_SECONDS).status_code == 200
        assert waited, "the import was never seen waiting for the run"
        assert answered, "no other request was answered while the import waited"


def _roster_write(db: Session, scenario: Scenario, write: str) -> tuple[str, str, object]:
    """One of the four roster writes against the scenario's run, each of which changes the roster
    its preflight passed on: method, path and body."""
    run = scenario.run.id
    member, team = db.execute(
        select(EventParticipation.user_id, EventParticipation.team_id).where(
            EventParticipation.event_run_id == run
        )
    ).one()
    newcomer = {"username": "late", "name": "Late"}
    new_team = {"name": "Late", "member_user_ids": [str(member)], "captain_user_id": str(member)}
    return {
        "import": ("POST", f"/api/v1/runs/{run}/users/import", [newcomer]),
        "participant": ("POST", f"/api/v1/runs/{run}/users", newcomer),
        "team": ("POST", f"/api/v1/runs/{run}/teams", new_team),
        "members": ("PUT", f"/api/v1/teams/{team}/members", {"member_user_ids": []}),
    }[write]


def _roster(db: Session) -> list[list[str]]:
    """Everything a roster write writes: accounts, participations, teams and audit rows, but the
    one the start writes for itself."""
    return [
        sorted(str(tuple(row)) for row in db.execute(query).all())
        for query in (
            select(User.id),
            select(EventParticipation.user_id, EventParticipation.team_id),
            select(Team.id, Team.captain_user_id),
            select(AuditLog.id).where(AuditLog.action != "event_run_started"),
        )
    ]


def _on_sessions_of_their_own(monkeypatch: pytest.MonkeyPatch, db: Session) -> None:
    """From here on every request has a session of its own on the test's database, as in
    production, so that it can wait for the job and for the test."""

    def own_session() -> Iterator[Session]:
        with Session(db.get_bind()) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_session, own_session)


# How long one waits for the other, and how long is looked for somebody who waits: shorter, so that
# where nobody does the test goes on, and fails first on what came of it.
WAIT_SECONDS, LOOK_SECONDS = 10.0, 3.0


def eventually(done: Callable[[], bool]) -> bool:
    """Whether it came to that within the time."""
    deadline = time.monotonic() + LOOK_SECONDS
    while not (came := done()) and time.monotonic() < deadline:
        time.sleep(0.01)
    return came


def backend_of(db: Session) -> int:
    return db.execute(select(func.pg_backend_pid())).scalar_one()


def is_waited_for(db: Session, backend: int) -> bool:
    """Whether some session waits for a lock this backend holds, asked on a connection of its own:
    a transaction sees the activity as it was at its first look."""
    waits = text("select count(*) from pg_stat_activity where :held = any(pg_blocking_pids(pid))")
    with Session(db.get_bind()) as asks:
        return asks.execute(waits, {"held": backend}).scalar_one() > 0


def await_waiting(db: Session, backend: int) -> bool:
    """Until somebody does, and whether anybody did. Where nobody ever does it goes on all the
    same: the test looks at what came of it first, and then fails for this."""
    return eventually(lambda: is_waited_for(db, backend))


class Preflight:
    """A preflight on a connection of its own, which has read the run as the route does and stays
    with the agent until it may have its answer."""

    def __init__(self, db: Session, scenario: Scenario, settings: Settings, *, fails: bool) -> None:
        self._db, self._run, self._settings = db, scenario.run.id, settings
        self._agent = FakeAgent(all_images_present=True)
        if fails:
            self._agent.script_callback_ingress(state="exited", health="unhealthy")
        self._agent.on_command(self._asked)
        self.asks, self.may_answer = Event(), Event()
        self.backend = 0
        self.outcome: PreflightResult | RunNotCreatedError | None = None

    def _asked(self, command: str) -> None:
        self.asks.set()
        assert self.may_answer.wait(WAIT_SECONDS)

    def answer_once_somebody_waits(self) -> bool:
        waited = await_waiting(self._db, self.backend)
        self.may_answer.set()
        return waited

    def run(self) -> None:
        with Session(self._db.get_bind()) as db:
            self.backend = backend_of(db)
            run = db.get(EventRun, self._run)
            assert run is not None and run.status is RunStatus.created
            try:
                self.outcome = run_preflight(db, run, self._settings, self._agent)
            except RunNotCreatedError as error:
                self.outcome = error
