"""The `start` job: three ordered steps on the durable runner (M3-Task-Plan.md Task 10;
api-surface.md §2.6; ADR-0020; orchestrator-agent-contract.md §4, §5.1, §5.6).

1. **Proxy entrypoints.** `apply_proxy_entrypoints` with the run's complete host-port set, and the
   report judged here, not by the agent: the proxy healthy, no requested port unbound, and exactly
   the requested set configured.
2. **Instances.** Per instance: its two credentials drawn only where their column is null, stored
   under the vault envelope and *committed* before the first call that sends them, then
   `deploy_instance` with the stored values, then a wait for its health.
3. **The transition.** `services.runs.start_run`, the M2 transaction unchanged.

**What is a failure.** A *named* failure is a `StartJobError` (a `PermanentJobError`: the runner
parks the job `dead` at once, with the name and message as `last_error`): the proxy not coming
back with its entrypoints, an agent refusal of a deploy, an instance that does not become healthy
in time, a precondition that no longer holds. A named failure in step 2 first removes every
instance of the run and clears each one's credentials, so nothing is deployed when the run is left
`created`. Anything else — an exception, a transient agent error, a worker killed between two
statements — is not a failure of the start: the runner retries the job, the steps are idempotent,
and nothing is cleaned up.

**A `504` is an unknown outcome** (contract §1): the runtime call is not cancelled and may have
completed. A deploy or removal that answers it is judged from `query_observed_state`; a deploy that
turns out not to have happened, like any other transient error, is retried.

**Health is read in two places, because no single one says it.** Whether the containers run is the
agent's: `query_observed_state`. Whether the main container answers `/internal/health` is the
worker's alone — the agent cannot reach the management network (contract §5.1), and the observed
`health` field is the runtime's own healthcheck, "not the minigame's `/internal/health`" (§6). An
instance is healthy when both hold (ADR-0022): every container of it runs, and the probe answers
`200`. A companion that is not running therefore makes the instance unhealthy.

The commits inside the handler are deliberate: the credentials must be durable before the call
that sends them, and the cleanup must be durable before the error is raised (the runner rolls
back on every exception). They are outside the runner's lease fence by that very fact.
"""

import secrets
import time
import uuid
from typing import Any

import httpx
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from gameframework.config import Settings, get_settings
from gameframework.db.models.authoring import Challenge
from gameframework.db.models.infrastructure import ArtifactType, InstalledArtifact, Job
from gameframework.db.models.runs import EventRun
from gameframework.db.models.runtime import MinigameInstance, MinigamePort, SolveMode
from gameframework.services.jobs import PermanentJobError
from gameframework.services.orchestrator import (
    AgentError,
    Orchestrator,
    orchestrator_from_settings,
)
from gameframework.services.orchestrator_models import (
    ApplyProxyEntrypointsRequest,
    Callback,
    Container,
    Credentials,
    DeployInstanceRequest,
    InstanceRequest,
    ObservedInstance,
    QueryObservedStateRequest,
    Resources,
)
from gameframework.services.preflight import RunNotCreatedError, pinned_reference
from gameframework.services.runs import (
    ActiveRunExistsError,
    PreflightNotCurrentError,
    check_start_preconditions,
    start_run,
)
from gameframework.services.vault import VaultCrypto

JOB_TYPE = "start"

# SDK contract §2.1: the container PID limit a manifest may omit; the caller applies it so the
# agent never invents one (orchestrator-agent-contract.md §5.1).
_DEFAULT_PIDS = 256

# How long an instance has, after its deploy answered, to report healthy, and how often it is
# asked. Constants and not settings, like the other fixed deadlines of the framework: no
# installation has asked to configure them.
HEALTH_DEADLINE_SECONDS = 60.0
HEALTH_POLL_SECONDS = 1.0
HEALTH_REQUEST_TIMEOUT_SECONDS = 5.0


class StartJobError(PermanentJobError):
    """A named failure of the start: what `last_error` carries, and the run stays `created`."""


class StartPreconditionError(StartJobError):
    """A precondition no longer holds when the job runs: the run is not `created`, another run is
    `running` or `paused`, or the preflight is not current."""


class ProxyEntrypointsError(StartJobError):
    """Step 1: the agent refused the entrypoint set, or the proxy did not come back healthy
    carrying exactly it."""


class InstanceDeployError(StartJobError):
    """Step 2: the agent refused to deploy an instance, `instance_conflict` among the reasons."""


class InstanceUnhealthyError(StartJobError):
    """Step 2: an instance did not report healthy within the deadline."""


def probe_health(url: str) -> bool:
    """SDK contract §4.6: `200` or nothing — any other status, a timeout and a refused connection
    all mean the instance is not healthy. A redirect is not a `200` and is not followed."""
    try:
        response = httpx.get(url, timeout=HEALTH_REQUEST_TIMEOUT_SECONDS, follow_redirects=False)
    except httpx.TransportError:
        return False
    return response.status_code == 200


def handle(db: Session, job: Job) -> None:
    run_id = uuid.UUID(job.payload["run_id"])
    actor_user_id = uuid.UUID(job.payload["actor_user_id"])
    settings = get_settings()
    run = db.get(EventRun, run_id)
    if run is None:
        raise StartPreconditionError(f"run {run_id} does not exist")
    _recheck_preconditions(db, run, settings)

    orchestrator = orchestrator_from_settings(settings)
    try:
        _apply_entrypoints(db, run, orchestrator)
        _deploy_instances(db, run, settings, orchestrator)
    except AgentError as exc:
        if exc.transient:
            raise
        raise StartJobError(f"the agent refused a command: {_cause(exc)}") from exc
    start_run(db, run, settings, actor_user_id)


def _cause(exc: AgentError) -> str:
    """The agent's code, else its status, else what the client recorded of a failed transport —
    never a body, which the client does not keep."""
    if exc.code is not None:
        return exc.code
    if exc.status is not None:
        return f"status {exc.status}"
    return exc.detail or "no answer"


def _recheck_preconditions(db: Session, run: EventRun, settings: Settings) -> None:
    try:
        check_start_preconditions(db, run, settings)
    except RunNotCreatedError:
        raise StartPreconditionError(f"run {run.id} is {run.status.value}, not created") from None
    except ActiveRunExistsError:
        raise StartPreconditionError("another run is running or paused") from None
    except PreflightNotCurrentError:
        raise StartPreconditionError(f"the preflight of run {run.id} is not current") from None


def _instances(db: Session, run: EventRun) -> list[MinigameInstance]:
    return list(
        db.execute(
            select(MinigameInstance)
            .where(MinigameInstance.event_run_id == run.id)
            .order_by(MinigameInstance.minigame_id)
        )
        .scalars()
        .all()
    )


# ---------------------------------------------------------------------------
# step 1
# ---------------------------------------------------------------------------


def _run_ports(db: Session, run: EventRun) -> list[int]:
    """The run's complete host-port set: every live `minigame_port` row (data-model.md §3.16)."""
    return sorted(
        db.execute(
            select(MinigamePort.host_port)
            .join(MinigameInstance, MinigameInstance.id == MinigamePort.minigame_instance_id)
            .where(MinigameInstance.event_run_id == run.id, MinigamePort.released_at.is_(None))
        )
        .scalars()
        .all()
    )


def _apply_entrypoints(db: Session, run: EventRun, orchestrator: Orchestrator) -> None:
    """Contract §5.6: the agent reports and the caller judges. A proxy that is not healthy, a
    requested port it did not bind, or a configured set other than exactly the requested one fails
    the start before any instance is deployed."""
    ports = _run_ports(db, run)
    try:
        report = orchestrator.apply_proxy_entrypoints(
            ApplyProxyEntrypointsRequest(run_id=str(run.id), ports=ports)
        )
    except AgentError as exc:
        if exc.transient:
            raise
        raise ProxyEntrypointsError(
            f"the agent refused the entrypoint set {ports}: {_cause(exc)}"
        ) from exc
    problems: list[str] = []
    if not report.proxy.healthy:
        problems.append("the proxy did not answer health")
    if report.missing:
        problems.append(f"ports {sorted(report.missing)} are not bound")
    if sorted(report.configured) != ports:
        problems.append(f"it carries the entrypoints {sorted(report.configured)}, not {ports}")
    if problems:
        raise ProxyEntrypointsError(
            f"the proxy did not come back with the entrypoints of run {run.id}: "
            + "; ".join(problems)
        )


# ---------------------------------------------------------------------------
# step 2
# ---------------------------------------------------------------------------


def _deploy_instances(
    db: Session, run: EventRun, settings: Settings, orchestrator: Orchestrator
) -> None:
    crypto = VaultCrypto(settings)
    instances = _instances(db, run)
    try:
        for instance in instances:
            manifest = _pinned_manifest(db, run, instance)
            _deploy(db, settings, crypto, run, instance, manifest, orchestrator)
            _wait_healthy(orchestrator, instance, manifest)
    except (InstanceDeployError, InstanceUnhealthyError):
        _remove_every_instance(db, instances, orchestrator)
        raise


def _pinned_manifest(db: Session, run: EventRun, instance: MinigameInstance) -> dict[str, Any]:
    """The manifest of exactly what the run pinned for this minigame, looked up by the pin and not
    re-resolved (the same lookup `compute_config_hash` makes)."""
    challenge = db.execute(
        select(Challenge).where(
            Challenge.event_definition_id == run.event_definition_id,
            Challenge.minigame_id == instance.minigame_id,
        )
    ).scalar_one()
    artifact = db.execute(
        select(InstalledArtifact).where(
            InstalledArtifact.type == ArtifactType.minigame,
            InstalledArtifact.artifact_id == challenge.minigame_id,
            InstalledArtifact.version == challenge.minigame_version,
            InstalledArtifact.image_digest == challenge.minigame_image_digest,
            InstalledArtifact.companion_image_digest == challenge.minigame_companion_image_digest,
        )
    ).scalar_one()
    return artifact.manifest


def _draw() -> str:
    # 43 characters of `[A-Za-z0-9_-]` from a CSPRNG: inside the contract's `{32,128}` pattern.
    return secrets.token_urlsafe(32)


def _credentials(
    db: Session, crypto: VaultCrypto, instance: MinigameInstance
) -> tuple[str, str | None]:
    """Contract §4: a credential is drawn only where its column is null, and committed before it is
    sent; what is sent, on every call, is what is stored."""
    if instance.management_token_encrypted is None:
        instance.management_token_encrypted = crypto.encrypt(_draw().encode(), instance.id)
    if instance.companion_image_ref is not None and instance.peer_token_encrypted is None:
        instance.peer_token_encrypted = crypto.encrypt(_draw().encode(), instance.id)
    db.commit()
    management = crypto.decrypt(instance.management_token_encrypted, instance.id).decode()
    peer = (
        crypto.decrypt(instance.peer_token_encrypted, instance.id).decode()
        if instance.peer_token_encrypted is not None
        else None
    )
    return management, peer


def _resources(raw: dict[str, Any]) -> Resources:
    return Resources(cpu=raw["cpu"], memory=raw["memory"], pids=raw.get("pids", _DEFAULT_PIDS))


def _deploy_request(
    settings: Settings,
    run: EventRun,
    instance: MinigameInstance,
    manifest: dict[str, Any],
    management: str,
    peer: str | None,
) -> DeployInstanceRequest:
    """Contract §5.1, from the pin and the manifest (SDK contract §2.1): the effective resources are
    the instance's override where it carries one and the manifest's otherwise, the container PID
    limit defaulting to 256 where neither names one."""
    companion: dict[str, Any] | None = manifest.get("companion")
    override: dict[str, Any] | None = instance.resources_override
    main_resources = _resources(override if override is not None else manifest["resources"])
    main = Container(
        image=pinned_reference(instance.image_ref, instance.image_digest),
        alias=manifest.get("alias", "main") if companion is not None else None,
        publishes=bool(
            manifest.get("http", {}).get("player_facing", True) or manifest.get("tcp_ports")
        ),
        resources=main_resources,
    )
    second: Container | None = None
    if companion is not None:
        assert instance.companion_image_ref is not None  # data-model.md §3.15
        assert instance.companion_image_digest is not None
        second = Container(
            image=pinned_reference(instance.companion_image_ref, instance.companion_image_digest),
            alias=companion.get("alias", "companion"),
            publishes=bool(companion.get("http_port") or companion.get("tcp_ports")),
            resources=_resources((override or {}).get("companion", companion["resources"])),
        )
    return DeployInstanceRequest(
        instance_id=str(instance.id),
        run_id=str(run.id),
        minigame_id=instance.minigame_id,
        callback=(
            Callback(host=f"callback.{settings.event_domain}")
            if instance.solve_mode is SolveMode.callback
            else None
        ),
        main=main,
        companion=second,
        credentials=Credentials(
            management_token=SecretStr(management),
            peer_token=SecretStr(peer) if peer is not None else None,
        ),
    )


def _deploy(
    db: Session,
    settings: Settings,
    crypto: VaultCrypto,
    run: EventRun,
    instance: MinigameInstance,
    manifest: dict[str, Any],
    orchestrator: Orchestrator,
) -> None:
    management, peer = _credentials(db, crypto, instance)
    request = _deploy_request(settings, run, instance, manifest, management, peer)
    try:
        orchestrator.deploy_instance(request)
    except AgentError as exc:
        if exc.status == 504:
            # The outcome is unknown: complete means done, anything else is a retry.
            if not _is_complete(orchestrator, instance):
                raise
        elif exc.transient:
            raise
        else:
            raise InstanceDeployError(
                f"minigame {instance.minigame_id} (instance {instance.id}): "
                f"the agent refused the deploy: {_cause(exc)}"
            ) from exc


def _observed(orchestrator: Orchestrator, instance: MinigameInstance) -> ObservedInstance | None:
    state = orchestrator.query_observed_state(
        QueryObservedStateRequest(instance_ids=[str(instance.id)], image_refs=[])
    )
    return next((i for i in state.instances if i.instance_id == str(instance.id)), None)


def _not_running(observed: ObservedInstance | None, instance: MinigameInstance) -> list[str]:
    """What keeps an instance from being complete: each container it should have that is not
    `running`, named by role and state. Both containers must run (ADR-0022)."""
    roles = ["main", "companion"] if instance.companion_image_ref is not None else ["main"]
    if observed is None:
        return [f"{role} container does not exist" for role in roles]
    states = {container.role: container.state for container in observed.containers}
    return [
        f"{role} container is {states.get(role, 'missing')}"
        for role in roles
        if states.get(role, "missing") != "running"
    ]


def _is_complete(orchestrator: Orchestrator, instance: MinigameInstance) -> bool:
    return not _not_running(_observed(orchestrator, instance), instance)


def _wait_healthy(
    orchestrator: Orchestrator, instance: MinigameInstance, manifest: dict[str, Any]
) -> None:
    # The main container's handle (contract §3.2) on the management network, at `http.port`.
    url = f"http://gf-{instance.id.hex}-main:{manifest['http']['port']}/internal/health"
    deadline = time.monotonic() + HEALTH_DEADLINE_SECONDS
    while True:
        problems = _not_running(_observed(orchestrator, instance), instance)
        if not problems and not probe_health(url):
            problems = ["the main container did not answer /internal/health with 200"]
        if not problems:
            return
        if time.monotonic() >= deadline:
            raise InstanceUnhealthyError(
                f"minigame {instance.minigame_id} (instance {instance.id}) is not healthy after "
                f"{HEALTH_DEADLINE_SECONDS:g} s: " + "; ".join(problems)
            )
        time.sleep(HEALTH_POLL_SECONDS)


def _remove_every_instance(
    db: Session, instances: list[MinigameInstance], orchestrator: Orchestrator
) -> None:
    """A named failure leaves nothing deployed (api-surface.md §2.6): every instance of the run is
    removed through the agent, and each one's credentials are cleared once its removal succeeded
    (contract §4, data-model.md §3.15), committed at once because the runner rolls back on the
    error that follows."""
    for instance in instances:
        try:
            orchestrator.remove_instance(InstanceRequest(instance_id=str(instance.id)))
        except AgentError as exc:
            # The outcome is unknown: gone means removed, anything else is a retry.
            if exc.status != 504 or _observed(orchestrator, instance) is not None:
                raise
        instance.management_token_encrypted = None
        instance.peer_token_encrypted = None
        db.commit()
