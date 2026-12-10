"""The `start` job: three ordered steps on the durable runner (M3-Task-Plan.md Task 10;
api-surface.md §2.6; ADR-0020; orchestrator-agent-contract.md §4, §5.1, §5.6).

A job whose run is missing is a named error; one whose run is no longer `created` ends `succeeded`
having done nothing — only a start job's step 3 moves a run out of `created`, so it is a retried or
resumed job whose work is done. Otherwise the preconditions (a current preflight, no other running
run, a configured vault key) are re-checked, and then:

1. **Proxy entrypoints.** `apply_proxy_entrypoints` with the run's complete host-port set, and the
   report judged here, not by the agent: the proxy healthy, no requested port unbound, and exactly
   the requested set configured.
2. **Instances.** Per instance: its two credentials drawn only where their column is null, stored
   under the vault envelope and *committed* before the first call that sends them, then
   `deploy_instance` with the stored values, then a wait for its health.
3. **The transition.** `services.runs.start_run`, the M2 transaction, which does not commit: the
   handler flushes it and the runner commits it with the job's outcome, under the lease fence.

**What is a failure.** A *named* failure is a `StartJobError` (a `PermanentJobError`: the runner
parks the job `dead` at once, with the name and message as `last_error`), from any of the above: the
proxy not coming back with its entrypoints, an agent refusal, an instance that does not become
healthy in time, one that cannot be specified, a precondition that no longer holds — step 3's own
included. Every one is followed by the same cleanup, in one place (`_remove_every_instance`), and
leaves the run `created`. Anything else — an exception, a transient agent error, a worker killed
between two statements — is not a failure of the start: the runner retries the job (eight
attempts), the steps are idempotent, and nothing is cleaned up.

**The cleanup** removes every instance of the run that holds credentials. A stored credential is the
framework's own record that an instance *may be deployed* (data-model.md §3.15): it is written
before the first deploy call and cleared only once the removal succeeded, so what a resumed job
deployed in an earlier attempt is found from the database and not guessed. An instance without one
gets no agent call. The cleanup does not stop at an instance it cannot remove and does not retry:
that instance keeps its credentials and is named, with the agent's code, after the cause in the
error's message. It never runs against a run that is not `created`.

**The lease.** A deploy may outlast one lease, so before every unit the job waits on — each agent
call, each health-poll iteration — it renews for that unit's bound plus one ordinary lease, then
commits, then acts: a renewal that finds the lease gone ends the job there (`LeaseLostError`), and
every commit the job makes is fenced like its outcome. A commit is never made without a renewal in
its transaction.

**A `504` is an unknown outcome** (contract §1): the runtime call is not cancelled and may have
completed. A deploy or removal that answers it is judged from `query_observed_state`; a deploy that
turns out not to have happened, like any other transient error, is retried.

**Health is read in two places, because no single one says it.** Whether the containers run is the
agent's: `query_observed_state`. Whether the main container answers `/internal/health` is the
worker's alone — the agent cannot reach the management network (contract §5.1), and the observed
`health` field is the runtime's own healthcheck, "not the minigame's `/internal/health`" (§6). An
instance is healthy when both hold (ADR-0022): every container of it runs, and the probe answers
`200`. A companion that is not running therefore makes the instance unhealthy.
"""

import secrets
import time
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import httpx
from pydantic import SecretStr, ValidationError
from sqlalchemy import select, update
from sqlalchemy.orm import InstrumentedAttribute, Session

from gameframework.config import Settings, get_settings
from gameframework.db.models.authoring import Challenge
from gameframework.db.models.infrastructure import ArtifactType, InstalledArtifact, Job
from gameframework.db.models.runs import EventRun, RunStatus
from gameframework.db.models.runtime import (
    InstanceHealth,
    MinigameInstance,
    MinigamePort,
    SolveMode,
)
from gameframework.services import jobs
from gameframework.services.jobs import Lease, PermanentJobError
from gameframework.services.orchestrator import (
    AgentError,
    Orchestrator,
    command_bound_seconds,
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
from gameframework.services.preflight import (
    VAULT_KEY_MISSING,
    RunNotCreatedError,
    pinned_reference,
)
from gameframework.services.runs import (
    ActiveRunExistsError,
    PreflightNotCurrentError,
    check_start_preconditions,
    start_run,
)
from gameframework.services.vault import VaultCrypto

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
    """A precondition does not hold when the job runs, or stops holding while it does: the run does
    not exist, another run is `running` or `paused`, or the preflight is not current."""


class ProxyEntrypointsError(StartJobError):
    """Step 1: the agent refused the entrypoint set, or the proxy did not come back healthy
    carrying exactly it."""


class InstanceSpecError(StartJobError):
    """Step 2: an instance cannot be specified — the artifact its run pinned no longer resolves, or
    the resources it is to run with are refused."""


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


def handle(db: Session, job: Job, lease: Lease) -> None:
    run_id = uuid.UUID(job.payload["run_id"])
    actor_user_id = uuid.UUID(job.payload["actor_user_id"])
    run = db.get(EventRun, run_id)
    if run is None:
        raise StartPreconditionError(f"run {run_id} does not exist")
    if run.status is not RunStatus.created:
        return
    settings = get_settings()
    orchestrator = orchestrator_from_settings(settings)
    try:
        _start(db, lease, settings, orchestrator, run, actor_user_id)
    except StartJobError as exc:
        _remove_every_instance(db, lease, run, orchestrator, exc)
        raise


def _start(
    db: Session,
    lease: Lease,
    settings: Settings,
    orchestrator: Orchestrator,
    run: EventRun,
    actor_user_id: uuid.UUID,
) -> None:
    try:
        with _precondition_errors(run):
            check_start_preconditions(db, run, settings)
        if settings.vault_key is None:
            # Step 2 stores every credential under the envelope: a start that cannot is refused
            # before step 1 restarts the proxy for it.
            raise StartPreconditionError(VAULT_KEY_MISSING)
        _apply_entrypoints(db, lease, run, orchestrator)
        _deploy_instances(db, lease, settings, run, orchestrator)
        with _precondition_errors(run):
            start_run(db, run, settings, actor_user_id)
        # So a constraint violation is raised here, an ordinary failure of the handler, and not
        # out of the runner's write of the outcome.
        db.flush()
    except AgentError as exc:
        if exc.transient:
            raise
        raise StartJobError(f"the agent refused a command: {_cause(exc)}") from exc


def _cause(exc: AgentError) -> str:
    """The agent's code, else its status, else what the client recorded of a failed transport —
    never a body, which the client does not keep."""
    if exc.code is not None:
        return exc.code
    if exc.status is not None:
        return f"status {exc.status}"
    return exc.detail or "no answer"


@contextmanager
def _precondition_errors(run: EventRun) -> Generator[None]:
    """The preconditions' own errors, as the named failure the job reports."""
    try:
        yield
    except RunNotCreatedError:
        raise StartPreconditionError(f"run {run.id} is {run.status.value}, not created") from None
    except ActiveRunExistsError:
        raise StartPreconditionError("another run is running or paused") from None
    except PreflightNotCurrentError:
        raise StartPreconditionError(f"the preflight of run {run.id} is not current") from None


def _renew(lease: Lease, bound_seconds: float) -> None:
    lease.renew(bound_seconds + jobs.LEASE_SECONDS)


def _fence(db: Session, lease: Lease, bound_seconds: float) -> None:
    """Renew for a unit's bound, then commit: the renewal and everything written since become
    durable together, under the fence, before the call that follows."""
    _renew(lease, bound_seconds)
    db.commit()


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
# step 1: the proxy entrypoints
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


def _apply_entrypoints(
    db: Session, lease: Lease, run: EventRun, orchestrator: Orchestrator
) -> None:
    """Contract §5.6: the agent reports and the caller judges. A proxy that is not healthy, a
    requested port it did not bind, or a configured set other than exactly the requested one fails
    the start before any instance is deployed."""
    ports = _run_ports(db, run)
    _fence(db, lease, command_bound_seconds("apply_proxy_entrypoints"))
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
# step 2: the instances
# ---------------------------------------------------------------------------


def _deploy_instances(
    db: Session, lease: Lease, settings: Settings, run: EventRun, orchestrator: Orchestrator
) -> None:
    crypto = VaultCrypto(settings)
    for instance in _instances(db, run):
        manifest = _pinned_manifest(db, run, instance)
        main, companion = _sizing(instance, manifest)
        management, peer = _credentials(db, lease, crypto, instance)
        request = _deploy_request(
            settings, run, instance, manifest, main, companion, management, peer
        )
        _deploy(db, lease, orchestrator, instance, request)
        _wait_healthy(db, lease, orchestrator, instance, manifest)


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
    ).scalar_one_or_none()
    if artifact is None:
        raise InstanceSpecError(
            f"minigame {instance.minigame_id} (instance {instance.id}): the artifact the run "
            f"pinned ({challenge.minigame_version}, {challenge.minigame_image_digest}) no longer "
            "resolves in the local store"
        )
    return artifact.manifest


def _resources(raw: dict[str, Any]) -> Resources:
    """One container's effective resources, a full replacement of the manifest's (data-model.md
    §3.15): `pids` is optional and defaults to the SDK contract's 256. The model refuses anything
    else — a missing `cpu`, a `pids` that is not a number, a key it does not know."""
    own = {key: value for key, value in raw.items() if key != "companion"}
    return Resources.model_validate({"pids": _DEFAULT_PIDS, **own})


def _sizing(
    instance: MinigameInstance, manifest: dict[str, Any]
) -> tuple[Resources, Resources | None]:
    """The effective resources of the main container and, where the manifest declares one, the
    companion: the instance's override where it carries one, the manifest's otherwise. Refused
    here, before anything is drawn or sent for the instance."""
    override: dict[str, Any] | None = instance.resources_override
    companion: dict[str, Any] | None = manifest.get("companion")
    source = "resources_override" if override is not None else "the manifest's resources"
    try:
        main = _resources(override if override is not None else manifest["resources"])
        second = None
        if companion is not None:
            second = _resources((override or {}).get("companion", companion["resources"]))
    except ValidationError as exc:
        reasons = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
        raise InstanceSpecError(
            f"minigame {instance.minigame_id} (instance {instance.id}): "
            f"{source} is refused: {reasons}"
        ) from exc
    return main, second


def _draw() -> str:
    # 43 characters of `[A-Za-z0-9_-]` from a CSPRNG: inside the contract's `{32,128}` pattern.
    return secrets.token_urlsafe(32)


def _store(
    db: Session,
    crypto: VaultCrypto,
    instance: MinigameInstance,
    column: InstrumentedAttribute[bytes | None],
) -> None:
    """Draw a credential and store it under the envelope — only if the column is still null when
    the statement runs, so two writers converge on the one stored value."""
    db.execute(
        update(MinigameInstance)
        .where(MinigameInstance.id == instance.id, column.is_(None))
        .values({column: crypto.encrypt(_draw().encode(), instance.id)}),
        execution_options={"synchronize_session": False},
    )


def _credentials(
    db: Session, lease: Lease, crypto: VaultCrypto, instance: MinigameInstance
) -> tuple[str, str | None]:
    """Contract §4: a credential is drawn only where its column is null, and committed before it is
    sent; what is sent, on every call, is what is read back from the row. The renewal for the
    deploy that follows is in the same transaction as that commit."""
    _renew(lease, command_bound_seconds("deploy_instance"))
    if instance.management_token_encrypted is None:
        _store(db, crypto, instance, MinigameInstance.management_token_encrypted)
    if instance.companion_image_ref is not None and instance.peer_token_encrypted is None:
        _store(db, crypto, instance, MinigameInstance.peer_token_encrypted)
    db.commit()
    stored_management = instance.management_token_encrypted
    assert stored_management is not None  # written above, or by the writer that got there first
    stored_peer = instance.peer_token_encrypted
    management = crypto.decrypt(stored_management, instance.id).decode()
    peer = crypto.decrypt(stored_peer, instance.id).decode() if stored_peer is not None else None
    return management, peer


def _deploy_request(
    settings: Settings,
    run: EventRun,
    instance: MinigameInstance,
    manifest: dict[str, Any],
    main_resources: Resources,
    companion_resources: Resources | None,
    management: str,
    peer: str | None,
) -> DeployInstanceRequest:
    """Contract §5.1, from the pin and the manifest (SDK contract §2.1)."""
    companion: dict[str, Any] | None = manifest.get("companion")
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
        assert companion_resources is not None  # sized with the manifest, which declares it
        second = Container(
            image=pinned_reference(instance.companion_image_ref, instance.companion_image_digest),
            alias=companion.get("alias", "companion"),
            publishes=bool(companion.get("http_port") or companion.get("tcp_ports")),
            resources=companion_resources,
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
    lease: Lease,
    orchestrator: Orchestrator,
    instance: MinigameInstance,
    request: DeployInstanceRequest,
) -> None:
    """Deploy, and record the handles of the containers it left: from the deploy's answer, or from
    the observed state when the answer was a `504` and the instance turned out to be complete."""
    try:
        response = orchestrator.deploy_instance(request)
    except AgentError as exc:
        if exc.status == 504:
            # The outcome is unknown: complete means done, anything else is a retry.
            observed = _observe(db, lease, orchestrator, instance)
            if observed is None or _not_running(observed, instance):
                raise
            handles = {c.role: c.handle for c in observed.containers}
        elif exc.transient:
            raise
        else:
            raise InstanceDeployError(
                f"minigame {instance.minigame_id} (instance {instance.id}): "
                f"the agent refused the deploy: {_cause(exc)}"
            ) from exc
    else:
        handles = {c.role: c.handle for c in response.containers}
    instance.container_ref = handles["main"]
    instance.companion_container_ref = handles.get("companion")


def _query(orchestrator: Orchestrator, instance: MinigameInstance) -> ObservedInstance | None:
    state = orchestrator.query_observed_state(
        QueryObservedStateRequest(instance_ids=[str(instance.id)], image_refs=[])
    )
    return next((i for i in state.instances if i.instance_id == str(instance.id)), None)


def _observe(
    db: Session, lease: Lease, orchestrator: Orchestrator, instance: MinigameInstance
) -> ObservedInstance | None:
    """One observed-state read as a unit of its own, with its own renewal."""
    _fence(db, lease, command_bound_seconds("query_observed_state"))
    return _query(orchestrator, instance)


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


def _wait_healthy(
    db: Session,
    lease: Lease,
    orchestrator: Orchestrator,
    instance: MinigameInstance,
    manifest: dict[str, Any],
) -> None:
    # The main container's handle (contract §3.2) on the management network, at `http.port`.
    url = f"http://gf-{instance.id.hex}-main:{manifest['http']['port']}/internal/health"
    deadline = time.monotonic() + HEALTH_DEADLINE_SECONDS
    while True:
        # One iteration waits for an observed-state call, a probe and the pause after them.
        _fence(
            db,
            lease,
            HEALTH_REQUEST_TIMEOUT_SECONDS
            + HEALTH_POLL_SECONDS
            + command_bound_seconds("query_observed_state"),
        )
        problems = _not_running(_query(orchestrator, instance), instance)
        if not problems and not probe_health(url):
            problems = ["the main container did not answer /internal/health with 200"]
        if not problems:
            instance.health = InstanceHealth.healthy
            instance.last_health_at = datetime.now(UTC)
            return
        if time.monotonic() >= deadline:
            raise InstanceUnhealthyError(
                f"minigame {instance.minigame_id} (instance {instance.id}) is not healthy after "
                f"{HEALTH_DEADLINE_SECONDS:g} s: " + "; ".join(problems)
            )
        time.sleep(HEALTH_POLL_SECONDS)


# ---------------------------------------------------------------------------
# the cleanup, after every named failure
# ---------------------------------------------------------------------------


def _remove_every_instance(
    db: Session, lease: Lease, run: EventRun, orchestrator: Orchestrator, cause: StartJobError
) -> None:
    """api-surface.md §2.6: a named failure leaves nothing deployed. Every instance of the run that
    holds credentials — the framework's record that it may be deployed — is removed through the
    agent; one without gets no call. It goes on past an instance it could not remove, and does not
    retry: that instance keeps its credentials and is named after the cause, which stays first.
    Nothing happens to a run that is no longer `created`: what stands there is not this job's."""
    db.refresh(run)
    if run.status is not RunStatus.created:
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
    stuck = [
        problem
        for instance in holding
        if (problem := _remove_one(db, lease, orchestrator, instance)) is not None
    ]
    if holding:
        # The runner rolls back on the error that follows: what the removals cleared is committed
        # here, with a renewal of its own.
        _fence(db, lease, 0)
    if stuck:
        cause.args = (f"{cause}; not removed: " + "; ".join(stuck),)


def _remove_one(
    db: Session, lease: Lease, orchestrator: Orchestrator, instance: MinigameInstance
) -> str | None:
    """Remove one instance and reset what the job recorded of it, or say why it was not removed."""
    name = f"minigame {instance.minigame_id} (instance {instance.id})"
    _fence(db, lease, command_bound_seconds("remove_instance"))
    try:
        orchestrator.remove_instance(InstanceRequest(instance_id=str(instance.id)))
    except AgentError as exc:
        if exc.status != 504:
            return f"{name}: {_cause(exc)}"
        # The outcome is unknown: gone means removed, anything else — still there, or not to be
        # read — means it is not known to be.
        try:
            still_there = _observe(db, lease, orchestrator, instance) is not None
        except AgentError as unread:
            return f"{name}: {_cause(exc)}, then {_cause(unread)} reading its state"
        if still_there:
            return f"{name}: {_cause(exc)}"
    instance.management_token_encrypted = None
    instance.peer_token_encrypted = None
    instance.container_ref = None
    instance.companion_container_ref = None
    instance.health = InstanceHealth.unknown
    instance.last_health_at = None
    return None
