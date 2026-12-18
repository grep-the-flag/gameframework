"""Run preflight — the database half (M2-Task-Plan.md Task 13;
api-surface.md §2.6; data-model.md §3.9, §3.15, §3.16).

REUSE, DO NOT REBUILD: the reserved-label re-check and the pinned-artifact
presence check are both the SDK's own canonical pipeline
(`services.definitions.validate_definition`), re-run here with the
installation's CURRENT `reserved_host_labels` and a `PinnedResolver` built
from the definition's own already-recorded pins — never a hand-written
label comparison and never a fresh `StoreResolver` resolution.
"""

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

import gameframework_sdk.validation as sdk_validation
from sqlalchemy import select
from sqlalchemy.orm import Session

from gameframework.config import Settings
from gameframework.db.models.authoring import Challenge, EventDefinition
from gameframework.db.models.identity import User
from gameframework.db.models.infrastructure import ArtifactType, InstalledArtifact
from gameframework.db.models.runs import EventParticipation, EventRun, RunStatus
from gameframework.db.models.runtime import (
    InstanceHealth,
    MinigameInstance,
    PortContainer,
    SolveMode,
)
from gameframework.services.definitions import (
    build_document,
    existing_challenges_document,
    pinned_resolver,
    validate_definition,
)
from gameframework.services.invariants import lock_run
from gameframework.services.orchestrator import AgentError, Orchestrator
from gameframework.services.orchestrator_models import (
    ContainerDiskLimit,
    QueryObservedStateRequest,
)
from gameframework.services.ports import PortRangeTooSmallError, apply_allocations, plan_allocations


class RunNotCreatedError(Exception):
    """The run is not `created`, so neither the preflight nor `start` may
    act on it. Answered as `invalid_status_transition` (api-surface.md
    §1): the same code `definitions.py` uses for "a lifecycle action
    called from a status it does not accept", reused here beyond its
    literal name — nothing "transitions" at a preflight call, but the
    remedy for a client reading this code is identical either way ("this
    run's current status does not allow what you asked"), and Task 12
    already set the precedent of one code for one remedy across two call
    sites (`run_active`, for both a second concurrent run and the archive
    guard). Do not read the code's name as license to invent a second,
    status-mismatch-specific one — that was considered and rejected here.
    """


@dataclass
class PreflightResult:
    passed: bool
    errors: list[str] = field(default_factory=list[str])
    warnings: list[str] = field(default_factory=list[str])


def _load_challenges(db: Session, event_definition_id: uuid.UUID) -> list[Challenge]:
    return list(
        db.execute(
            select(Challenge)
            .where(Challenge.event_definition_id == event_definition_id)
            .order_by(Challenge.order_num)
        )
        .scalars()
        .all()
    )


def compute_config_hash(db: Session, run: EventRun, settings: Settings) -> str:
    """SHA-256 over a canonical serialization of exactly the inputs
    data-model.md §3.9 enumerates for M2's own half of the preflight: the
    run's pinned `definition_revision`, the roster, the operator's
    addressing config (port range, player-facing TCP host, event domain,
    reserved host labels), and the pinned artifact set — each pin's
    companion image digest included where the minigame has one — together
    with each pin's presence in the local store. Canonical, so that two
    implementations cannot disagree about a value `start` compares: build
    a mapping holding exactly those inputs, every collection sorted by a
    stable key (participations by `id`, pins by `(artifact_id, version)`,
    reserved labels lexicographically), then
    `json.dumps(payload, sort_keys=True, separators=(",", ":"),
    ensure_ascii=False)`, UTF-8 encoded, hex digest. An absent optional
    value is serialized as `null` rather than omitted, so "unset" and
    "missing" cannot hash alike.

    Signature note: the plan's own Interfaces line writes this as
    `compute_config_hash(run) -> str`. `db` and `settings` are added here
    because the prescribed inputs are not reachable from `run` alone — no
    ORM relationships exist on this model layer (every sibling service
    function takes an explicit `Session`), and none of the addressing
    config lives on the row. What is prescribed to the byte is the
    serialization below, not the parameter list.

    M2 scope: the gamemaster configuration of a `gamemaster_enabled` run
    is *not* an input here, even though data-model.md §3.9 lists it —
    that sealing exists because "this same preflight checks that
    provider's reachability", and the reachability check is M3's
    (api-surface.md §2.6's M2/M3 split). M3 adds it to this payload
    alongside the check it seals, per "M3 adds checks to it rather than
    replacing it" — not before.

    Each pin's `artifact_id` and main `image_digest` are hashed but not
    independently mutation-bound the way `version` and the companion's
    digest are: no live route ever varies either one without also moving
    the `present` lookup they feed (it is keyed on all four together), so
    no real path exercises them on their own. Hashing them separately buys
    nothing observable through this codebase's own write paths — this is a
    deliberately untested corner, not an oversight.
    """
    participations = sorted(
        db.execute(select(EventParticipation).where(EventParticipation.event_run_id == run.id))
        .scalars()
        .all(),
        key=lambda p: str(p.id),
    )
    roster = [
        {"id": str(p.id), "team_id": str(p.team_id) if p.team_id is not None else None}
        for p in participations
    ]

    challenges = sorted(
        _load_challenges(db, run.event_definition_id),
        key=lambda c: (c.minigame_id, c.minigame_version),
    )
    pins: list[dict[str, str | bool | None]] = []
    for challenge in challenges:
        present = (
            db.execute(
                select(InstalledArtifact.id)
                .where(
                    InstalledArtifact.type == ArtifactType.minigame,
                    InstalledArtifact.artifact_id == challenge.minigame_id,
                    InstalledArtifact.version == challenge.minigame_version,
                    InstalledArtifact.image_digest == challenge.minigame_image_digest,
                    InstalledArtifact.companion_image_digest
                    == challenge.minigame_companion_image_digest,
                )
                .limit(1)
            )
            .scalars()
            .first()
            is not None
        )
        pins.append(
            {
                "artifact_id": challenge.minigame_id,
                "version": challenge.minigame_version,
                "image_digest": challenge.minigame_image_digest,
                "companion_image_digest": challenge.minigame_companion_image_digest,
                "present": present,
            }
        )

    payload = {
        "definition_revision": run.definition_revision,
        "roster": roster,
        "port_range": list(settings.tcp_port_range),
        "player_tcp_host": settings.player_tcp_host,
        "event_domain": settings.event_domain,
        "reserved_host_labels": sorted(settings.reserved_host_labels),
        "pins": pins,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _teamless_errors(db: Session, run_id: uuid.UUID) -> list[str]:
    """api-surface.md §2.6: "a participation still carrying `team_id =
    NULL` fails the preflight and is named in the result" — named by the
    account (`user.username`), since that is what the operator building
    the roster recognizes."""
    usernames = (
        db.execute(
            select(User.username)
            .join(EventParticipation, EventParticipation.user_id == User.id)
            .where(EventParticipation.event_run_id == run_id, EventParticipation.team_id.is_(None))
            .order_by(User.username)
        )
        .scalars()
        .all()
    )
    return [f"participant '{username}' has no team" for username in usernames]


def _declared_tcp_ports(manifest: dict[str, Any]) -> dict[int, PortContainer]:
    """Every TCP container port the manifest publishes, mapped to the
    container that listens on it — `tcp_ports[]` is the main container's and
    `companion.tcp_ports[]` the companion's (data-model.md §3.16; the
    manifest keeps them distinct, SDK contract §2.1)."""
    ports = {port["port"]: PortContainer.main for port in manifest.get("tcp_ports", [])}
    ports.update(
        {
            port["port"]: PortContainer.companion
            for port in manifest.get("companion", {}).get("tcp_ports", [])
        }
    )
    return ports


def _materialize_instances(
    db: Session,
    run: EventRun,
    challenges: list[Challenge],
    manifest_by_minigame_id: dict[str, dict[str, Any]],
    settings: Settings,
) -> dict[str, MinigameInstance]:
    """data-model.md §3.15: "hostname, solve_mode, image_ref and
    image_digest are resolved out of the manifest here and not at
    deploy". `image_digest` is copied from `challenge.minigame_image_
    digest` (the pin import validated), never re-read off the store row —
    the store's own digest column is only what proves the pin is still
    present (checked before this function is ever reached).
    """
    instances: dict[str, MinigameInstance] = {}
    for challenge in challenges:
        manifest = manifest_by_minigame_id[challenge.minigame_id]
        companion: dict[str, Any] | None = manifest.get("companion")
        # data-model.md §3.15: null only when the minigame has no web surface
        # at all — a companion serving one makes the instance player-facing
        # exactly as the main container would.
        has_web_surface: bool = manifest.get("http", {}).get("player_facing", True) or (
            companion is not None and "http_port" in companion
        )
        hostname = (
            f"{challenge.minigame_host_label}.{settings.event_domain}" if has_web_surface else None
        )
        solve_mode = SolveMode(manifest.get("solve_mode", "flag"))
        image_ref = manifest["image"]
        companion_image_ref = companion["image"] if companion is not None else None

        instance = db.execute(
            select(MinigameInstance).where(
                MinigameInstance.event_run_id == run.id,
                MinigameInstance.minigame_id == challenge.minigame_id,
            )
        ).scalar_one_or_none()
        if instance is None:
            instance = MinigameInstance(
                event_run_id=run.id,
                minigame_id=challenge.minigame_id,
                hostname=hostname,
                solve_mode=solve_mode,
                image_ref=image_ref,
                image_digest=challenge.minigame_image_digest,
                companion_image_ref=companion_image_ref,
                companion_image_digest=challenge.minigame_companion_image_digest,
                health=InstanceHealth.unknown,
            )
            db.add(instance)
        else:
            instance.hostname = hostname
            instance.solve_mode = solve_mode
            instance.image_ref = image_ref
            instance.image_digest = challenge.minigame_image_digest
            instance.companion_image_ref = companion_image_ref
            instance.companion_image_digest = challenge.minigame_companion_image_digest
        db.flush()
        instances[challenge.minigame_id] = instance
    return instances


@dataclass(frozen=True)
class _PinnedImage:
    minigame_id: str
    role: Literal["main", "companion"]
    reference: str


def pinned_reference(image: str, digest: str) -> str:
    """The reference the agent is asked about: the manifest's repository at the digest the run
    pinned. The pin is the authority, so a digest the manifest's own `image` may carry is dropped
    rather than compared (orchestrator-agent-contract.md §3.5: a digest-pinned reference)."""
    return f"{image.split('@', 1)[0]}@{digest}"


def _pinned_images(
    challenges: list[Challenge], manifest_by_minigame_id: dict[str, dict[str, Any]]
) -> list[_PinnedImage]:
    """Every image the run deploys: each minigame's main image and, where its manifest declares a
    `companion`, the companion's (ADR-0022). A definition names a minigame once (the SDK's
    pipeline refuses a duplicate id), so no image appears twice."""
    images: list[_PinnedImage] = []
    for challenge in challenges:
        manifest = manifest_by_minigame_id[challenge.minigame_id]
        images.append(
            _PinnedImage(
                challenge.minigame_id,
                "main",
                pinned_reference(manifest["image"], challenge.minigame_image_digest),
            )
        )
        companion: dict[str, Any] | None = manifest.get("companion")
        if companion is not None:
            digest = challenge.minigame_companion_image_digest
            assert (
                digest is not None
            )  # data-model.md §3.15: non-null exactly when there is a companion
            images.append(
                _PinnedImage(
                    challenge.minigame_id,
                    "companion",
                    pinned_reference(companion["image"], digest),
                )
            )
    return images


# The start job stores every instance's credentials under the vault envelope before it deploys it,
# so a run cannot start without a key: the preflight names it, and so does the job.
VAULT_KEY_MISSING = "the vault key is not configured (GF_VAULT_KEY)"
# The two things a daemon may lack without failing a preflight (agent contract §3.4).
NO_USER_NAMESPACE = "the container runtime reports no user-namespace remap and is not rootless"
NO_MANDATORY_ACCESS = "the container runtime reports neither AppArmor nor SELinux"
# What an installation may switch off without failing one (agent contract §3.4, §6; M3 Task 20,
# item (h), ruled Q16 and S2): named at every run, since one player with a shell can then fill the
# host's disk.
NO_DISK_BOUND = (
    "the disk bound is switched off (GF_AGENT_CONTAINER_DISK_LIMIT is empty): a game can fill the "
    "host's disk"
)


def _agent_error_message(exc: AgentError) -> str:
    """A transient error (no answer, or a `5xx`) is the agent unreachable; a permanent one is the
    agent answering an error. Either way the cause is the agent's code, else its status, else what
    the client recorded of a failed transport — never a body, which the client does not keep."""
    cause = exc.code or (
        f"status {exc.status}" if exc.status is not None else exc.detail or "no answer"
    )
    if exc.transient:
        return f"orchestrator agent unreachable ({cause})"
    return f"orchestrator agent answered an error ({cause})"


def _confinement(security_options: list[str]) -> tuple[list[str], list[str]]:
    """Errors and warnings from what the daemon says of its own confinement (agent contract §3.4).

    Each entry is `name=<option>[,<key>=<value>]...` (§6); one that is not names nothing, so a
    daemon that reports differently fails for want of seccomp. A profile of the operator's own is
    confinement, `unconfined` is none, whichever option carries it. A rootless daemon runs inside a
    user namespace as a whole, which is what the remap is for."""
    entries = [
        (entry, dict(part.split("=", 1) for part in entry.split(",") if "=" in part))
        for entry in security_options
    ]
    named = {fields.get("name") for _, fields in entries}
    errors = [
        f"the container runtime reports an unconfined profile ({entry})"
        for entry, fields in entries
        if fields.get("profile") == "unconfined"
    ]
    if "seccomp" not in named:
        errors.append("the container runtime reports no seccomp confinement")
    warnings: list[str] = []
    if named.isdisjoint({"userns", "rootless"}):
        warnings.append(NO_USER_NAMESPACE)
    if named.isdisjoint({"apparmor", "selinux"}):
        warnings.append(NO_MANDATORY_ACCESS)
    return errors, warnings


def _disk_bound(limit: ContainerDiskLimit | None) -> tuple[list[str], list[str]]:
    """Errors and warnings from what the agent says of the disk bound (agent contract §3.4, §6;
    M3 Task 20, item (h)). A bound configured and not enforced fails: the agent then gives no game
    container the bound, and a High does not stand behind a warning (S2). A bound switched off is
    the operator's choice, and is warned of."""
    if limit is None:
        return [], [NO_DISK_BOUND]
    if not limit.enforced:
        return [
            f"the container runtime does not enforce the disk bound of {limit.bytes} bytes "
            "(GF_AGENT_CONTAINER_DISK_LIMIT): the agent's probe at its start saw no quota enforced"
        ], []
    return [], []


def _runtime_findings(
    orchestrator: Orchestrator, images: list[_PinnedImage], settings: Settings
) -> tuple[list[str], list[str]]:
    """M3's three checks (api-surface.md §2.6), as errors and warnings: the pinned images are in the
    agent's local store, the callback route is sound, and the daemon confines what it runs
    (`_confinement`, the one that can warn). All of it comes from one `query_observed_state` for
    the whole run (orchestrator-agent-contract.md §5.5, §6), which only looks: the dry-run pulls,
    the preflight never does.

    The reserved-label half of the callback check needs no agent. SDK contract §3.4 check 14 makes
    `callback` the floor of the reserved list; the effective set is that floor together with the
    installation's labels, read the way `validate_event` reads it.
    """
    errors: list[str] = []
    if "callback" not in sdk_validation.RESERVED_HOST_LABELS.union(settings.reserved_host_labels):
        errors.append("'callback' is not among the reserved host labels")
    try:
        observed = orchestrator.query_observed_state(
            QueryObservedStateRequest(
                instance_ids=[], image_refs=[image.reference for image in images]
            )
        )
    except AgentError as exc:
        # Nothing could be read, so nothing but that is reported as failing, or warned of.
        return [*errors, _agent_error_message(exc)], []

    present = {image.image_ref: image.present for image in observed.images}
    errors += [
        f"minigame '{image.minigame_id}': {image.role} image {image.reference} "
        "is not present in the local store"
        for image in images
        if not present.get(image.reference, False)
    ]
    ingress = observed.services.callback_ingress
    if ingress.state != "running":
        errors.append(f"callback ingress is not running (state: {ingress.state})")
    elif ingress.health != "healthy":
        errors.append(f"callback ingress is not healthy (health: {ingress.health})")
    unconfined, warnings = _confinement(observed.runtime.security_options)
    unbounded, unbounded_warnings = _disk_bound(observed.runtime.container_disk_limit)
    return errors + unconfined + unbounded, warnings + unbounded_warnings


def run_preflight(
    db: Session, run: EventRun, settings: Settings, orchestrator: Orchestrator
) -> PreflightResult:
    """api-surface.md §2.6, data-model.md §3.15/§3.16: the run-scoped half
    of Phase 0, available while the run is `created` and repeatable.

    M2's four checks: roster complete and teamed; the pinned artifact set
    present in the local store, looked up rather than re-resolved; no
    effective `minigame_host_label` colliding with the CURRENT reserved
    list (both via one re-run of the canonical pipeline,
    `services.definitions.validate_definition`, against a `PinnedResolver`
    built from the definition's own recorded pins — never a hand-written
    label comparison); and port/container capacity, naming the range size
    it would need rather than merely refusing. The gamemaster provider/
    reachability check is M3's (api-surface.md §2.6's M2/M3 split) and is
    deliberately not implemented here.

    M3 adds three runtime checks to the same route (`_runtime_findings`):
    every pinned image — a two-container minigame's companion included — is
    present in the agent's local store, the callback ingress is running and
    healthy with `callback` among the effective reserved labels, and the
    daemon confines what it runs. Nothing they read enters
    `compute_config_hash`.

    Success materializes `minigame_instance` rows, allocates
    `minigame_port` rows and records the pass and its hash. Failure clears
    an earlier pass, `preflight_passed_at`, and writes nothing else
    (data-model.md §3.9): the last preflight is the one that counts. The
    hash stays, and opens nothing without the timestamp.

    The run's row is locked before the first check and until the one
    commit, for either verdict (data-model.md §6), so of two preflights the
    last to look is the last to write, and one that had to wait for a
    `start` finds the run `running`. While the agent is asked, whoever
    writes to the run waits with it.
    """
    run = lock_run(db, run.id)
    if run.status is not RunStatus.created:
        raise RunNotCreatedError()

    errors = _teamless_errors(db, run.id)

    definition = db.get(EventDefinition, run.event_definition_id)
    assert definition is not None  # ON DELETE RESTRICT: a run's definition cannot vanish

    challenges = _load_challenges(db, definition.id)
    resolver = pinned_resolver(db, challenges)
    document = build_document(definition, existing_challenges_document(db, definition))
    pipeline_errors, _ = validate_definition(document, resolver, settings)
    errors += pipeline_errors

    plan: list[tuple[str, int, PortContainer]] | None = None
    manifest_by_minigame_id: dict[str, dict[str, Any]] = {}
    if not pipeline_errors:
        for challenge in challenges:
            row = resolver.resolve_row(challenge.minigame_id, challenge.minigame_version_range)
            assert row is not None  # the pipeline above already confirmed presence
            manifest_by_minigame_id[challenge.minigame_id] = row.manifest
        tcp_ports_by_minigame_id = {
            minigame_id: _declared_tcp_ports(manifest)
            for minigame_id, manifest in manifest_by_minigame_id.items()
        }
        try:
            plan = plan_allocations(db, run, tcp_ports_by_minigame_id, settings.tcp_port_range)
        except PortRangeTooSmallError as exc:
            errors.append(str(exc))

    # The pins are known only where the pipeline resolved every manifest; where it did not, the
    # missing pin is already reported and there is no image to ask about.
    images = [] if pipeline_errors else _pinned_images(challenges, manifest_by_minigame_id)
    runtime_errors, warnings = _runtime_findings(orchestrator, images, settings)
    errors += runtime_errors
    if settings.vault_key is None:
        errors.append(VAULT_KEY_MISSING)

    if errors:
        run.preflight_passed_at = None
        db.commit()
        return PreflightResult(passed=False, errors=errors, warnings=warnings)

    assert plan is not None  # pipeline had no errors, so the port check ran and set this
    instances = _materialize_instances(db, run, challenges, manifest_by_minigame_id, settings)
    apply_allocations(db, instances, plan, settings.tcp_port_range)

    run.preflight_passed_at = datetime.now(UTC)
    run.preflight_config_hash = compute_config_hash(db, run, settings)
    db.commit()
    return PreflightResult(passed=True, warnings=warnings)
