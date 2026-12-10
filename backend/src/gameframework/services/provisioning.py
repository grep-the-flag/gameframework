"""The `provision` job: one team onto one minigame instance (M3-Task-Plan.md Task 12; SDK contract
§4.3–§4.6 and §6; api-surface.md §2.6, §2.7; data-model.md §3.12; ADR-0009, ADR-0018, ADR-0019,
ADR-0020).

`start_challenge` writes the job in the transaction that sets the challenge `provisioning`. The
handler builds the payload, calls the instance's `/internal/provision` and polls its
`/internal/status`, and ends with the challenge `active` or `provision_failed`.

**Nothing to do.** A run that is neither `running` nor `paused`, or a challenge that is no longer
`provisioning`, ends the job `succeeded` having done nothing: a finished run's containers are gone,
and a challenge that was solved, cancelled or already parked is not this job's to move. A paused run
still provisions — "provisioning and teardown work already in flight runs to completion"
(api-surface.md §2.6).

**The payload** is data-minimized (ADR-0019): opaque ids and framework-generated handles, and a
team's and players' names only where the pinned manifest declares `provision_identity: names`. A
reward is generated here, when the producing challenge is started (SDK contract §6) — every
produced slot the event wired, through `generate_reward`, which converges on the value the vault
already holds — and projected as `produces`; every consumed slot is read from the vault and
projected as `consumes`. The producing challenge was solved by the dependency rule, so a value that
is missing there is a named failure and never a generation. A `solve_mode: callback` game would be
handed a callback token, and nothing yet mints one (M3 Task 13): such a game is refused by name.

**Failures** follow SDK contract §4.6. A `4xx` — any, on provision; any but `404`, on status —
is permanent: the same call cannot succeed, so the challenge is parked at once. A `5xx`, a timeout
or a refused connection is transient, and so is a state `error` from the minigame, a `404` on
status (the instance was recreated and lost the team: the next attempt provisions it again, a
routine repair) and a team still `provisioning` after `PROVISION_DEADLINE_SECONDS`. A transient
failure is retried by the runner with its backoff; on the last attempt of the job's budget — or on
any unexpected error then — the challenge is parked as well, so it never stays `provisioning`
behind a dead job.

**The two counters.** The runner's `job.attempts` counts claims. `team_challenge.provision_attempts`
counts the calls made to `/internal/provision`: it is written and committed, with a renewal, just
before each call, so an attempt's count survives the rollback the runner makes of a failed
handler. Within one job they advance together; across jobs the row's accumulates.

**Parking** is the operator alert of M3: the challenge `provision_failed`, the job `dead` with
`last_error` naming the cause (`GET /jobs`), and one ERROR log line naming the run, the team, the
challenge, the minigame, the attempts and the cause. No value is ever in any of them — a reward,
the management token, what a minigame put in a response body: only our own words and a status code.

**The lease** is renewed, and the transaction committed under it, before every call and every poll
(`start_job` does the same), so a worker that lost its lease stops at the next unit and records
nothing.
"""

import json
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from gameframework.config import Settings, get_settings
from gameframework.db.models.authoring import Challenge, RewardConsumption, RewardDefinition
from gameframework.db.models.identity import User
from gameframework.db.models.infrastructure import Job
from gameframework.db.models.play import TeamChallenge, TeamChallengeState
from gameframework.db.models.runs import EventParticipation, EventRun, RunStatus, Team
from gameframework.db.models.runtime import MinigameInstance, SolveMode
from gameframework.services import jobs
from gameframework.services.definitions import pinned_resolver
from gameframework.services.jobs import Lease, LeaseLostError, PermanentJobError
from gameframework.services.rewards import Direction, generate_reward, project
from gameframework.services.vault import VaultCrypto, VaultUnavailableError, read_vault_value

_logger = logging.getLogger(__name__)

# One call to a minigame, and how long a team has, once its provision was accepted, to report ready
# and how often it is asked. Constants and not settings, like the fixed deadlines of `start_job`.
REQUEST_TIMEOUT_SECONDS = 10.0
POLL_SECONDS = 1.0
PROVISION_DEADLINE_SECONDS = 60.0

# api-surface.md §2.6: a pause suspends play and leaves work in flight to finish.
_PLAYING = (RunStatus.running, RunStatus.paused)
_STATES = frozenset({"provisioning", "ready", "error"})


class ProvisionError(PermanentJobError):
    """A named failure no retry can fix: the runner parks the job `dead` at once, and the handler
    parks the challenge `provision_failed`. What `last_error` carries is our own words."""


class ProvisionTransientError(Exception):
    """A failure a retry may clear. Retried with backoff; on the last attempt, parked."""


@dataclass
class _Context:
    run: EventRun
    team: Team
    challenge: Challenge
    row: TeamChallenge


def open_client() -> httpx.Client:
    """The one place a client to a minigame is built. A redirect is a status the contract does not
    name, so it is not followed."""
    return httpx.Client(timeout=REQUEST_TIMEOUT_SECONDS, follow_redirects=False)


def handle(db: Session, job: Job, lease: Lease) -> None:
    context = _load(db, job)
    if (
        context.run.status not in _PLAYING
        or context.row.state is not TeamChallengeState.provisioning
    ):
        return
    try:
        _provision(db, lease, context)
    except LeaseLostError:
        raise
    except ProvisionError as exc:
        _park(db, lease, context, str(exc))
        raise
    except Exception as exc:
        # Retried by the runner, until its budget for this job type is spent: then parked, whatever
        # raised, so the challenge is not left `provisioning` behind a dead job.
        if job.attempts >= jobs.max_attempts(job.job_type):
            _park(db, lease, context, _reason(exc))
        raise


def _reason(exc: Exception) -> str:
    return str(exc) if isinstance(exc, ProvisionTransientError) else type(exc).__name__


def _load(db: Session, job: Job) -> _Context:
    run_id, team_id, challenge_id = (
        uuid.UUID(job.payload[key]) for key in ("event_run_id", "team_id", "challenge_id")
    )
    run = db.get(EventRun, run_id)
    team = db.get(Team, team_id)
    challenge = db.get(Challenge, challenge_id)
    row = db.get(TeamChallenge, (team_id, challenge_id))
    if run is None or team is None or challenge is None or row is None:
        raise ProvisionError(
            f"run {run_id}, team {team_id} or challenge {challenge_id} of the job does not exist"
        )
    return _Context(run, team, challenge, row)


# ---------------------------------------------------------------------------
# the provision, step by step
# ---------------------------------------------------------------------------


def _provision(db: Session, lease: Lease, context: _Context) -> None:
    settings = get_settings()
    instance = _instance(db, context)
    token = _management_token(settings, instance)
    manifest = _manifest(db, context.challenge)
    payload = _payload(db, settings, context, instance, manifest)
    base = f"http://gf-{instance.id.hex}-main:{manifest['http']['port']}/internal"
    headers = {"Authorization": f"Bearer {token}"}
    with open_client() as client:
        _count_attempt(db, context)
        _fence(db, lease, REQUEST_TIMEOUT_SECONDS)
        _classify("provision", _send(client, "POST", f"{base}/provision", headers, json=payload))
        _await_ready(db, lease, client, context, f"{base}/status", headers)
    _set_state(db, context, TeamChallengeState.provisioning, TeamChallengeState.active)


def _instance(db: Session, context: _Context) -> MinigameInstance:
    return db.execute(
        select(MinigameInstance).where(
            MinigameInstance.event_run_id == context.run.id,
            MinigameInstance.minigame_id == context.challenge.minigame_id,
        )
    ).scalar_one()


def _management_token(settings: Settings, instance: MinigameInstance) -> str:
    """The instance's stored management credential (data-model.md §3.15), decrypted for the one
    header it goes into."""
    try:
        crypto = VaultCrypto(settings)
    except VaultUnavailableError:
        raise ProvisionError(
            "the vault is not available: no vault key is configured (GF_VAULT_KEY)"
        ) from None
    if instance.management_token_encrypted is None:
        raise ProvisionError(
            f"instance {instance.id} holds no management credential: it is not deployed"
        )
    return crypto.decrypt(instance.management_token_encrypted, instance.id).decode()


def _manifest(db: Session, challenge: Challenge) -> dict[str, Any]:
    """The manifest of exactly what the run pinned, looked up by the pin and not re-resolved."""
    artifact = pinned_resolver(db, [challenge]).resolve_row(challenge.minigame_id, "")
    if artifact is None:
        raise ProvisionError(
            f"the artifact the run pinned for minigame {challenge.minigame_id} "
            f"({challenge.minigame_version}) no longer resolves in the local store"
        )
    return artifact.manifest


def _payload(
    db: Session,
    settings: Settings,
    context: _Context,
    instance: MinigameInstance,
    manifest: dict[str, Any],
) -> dict[str, Any]:
    """SDK contract §4.3. The roster is frozen for the run (api-surface.md §2.5), so every call for
    a team carries the same list, in the same order."""
    if instance.solve_mode is SolveMode.callback:
        raise ProvisionError(
            "the minigame is a callback game, and no callback token can be minted yet (Task 13)"
        )
    names = manifest.get("provision_identity", "handles") == "names"
    roster = db.execute(
        select(EventParticipation, User)
        .join(User, User.id == EventParticipation.user_id)
        .where(
            EventParticipation.event_run_id == context.run.id,
            EventParticipation.team_id == context.team.id,
        )
        .order_by(EventParticipation.handle)
    ).all()
    players: list[dict[str, str]] = []
    for participation, user in roster:
        player: dict[str, str] = {"user_id": str(user.id), "handle": participation.handle}
        if names:
            player["username"] = user.username
            # Erased in place (data-model.md §3.1), a display name is null: no string to send.
            if user.display_name is not None:
                player["display_name"] = user.display_name
        players.append(player)
    body: dict[str, Any] = {
        "team_id": str(context.team.id),
        "team_handle": context.team.handle,
        "players": players,
        "rewards": _rewards(db, settings, context),
    }
    if names:
        body["team_name"] = context.team.name
    return body


def _rewards(db: Session, settings: Settings, context: _Context) -> dict[str, Any]:
    """Consumed slots first: a value missing from the vault fails before anything is generated."""
    rewards: dict[str, Any] = {}
    consumed = db.execute(
        select(RewardDefinition)
        .join(RewardConsumption, RewardConsumption.reward_definition_id == RewardDefinition.id)
        .where(RewardConsumption.consumer_challenge_id == context.challenge.id)
        .order_by(RewardDefinition.name)
    ).scalars()
    for reward in consumed:
        stored = read_vault_value(
            db, team=context.team, reward_definition=reward, settings=settings
        )
        if stored is None:
            raise ProvisionError(
                f"the reward {reward.name} is consumed by this challenge and the vault holds no "
                "value for the team"
            )
        rewards[reward.name] = {
            "type": reward.type.value,
            "direction": Direction.consumes.value,
            "value": project(json.loads(stored), reward.type, Direction.consumes),
        }
    produced = db.execute(
        select(RewardDefinition)
        .where(RewardDefinition.producer_challenge_id == context.challenge.id)
        .order_by(RewardDefinition.name)
    ).scalars()
    for reward in produced:
        value = generate_reward(db, context.run, context.team, reward, settings)
        rewards[reward.name] = {
            "type": reward.type.value,
            "direction": Direction.produces.value,
            "value": project(value, reward.type, Direction.produces),
        }
    return rewards


def _count_attempt(db: Session, context: _Context) -> None:
    db.execute(
        update(TeamChallenge)
        .where(
            TeamChallenge.team_id == context.team.id,
            TeamChallenge.challenge_id == context.challenge.id,
        )
        .values(provision_attempts=TeamChallenge.provision_attempts + 1),
        execution_options={"synchronize_session": False},
    )


def _fence(db: Session, lease: Lease, bound_seconds: float) -> None:
    """Renew for a unit's bound plus one ordinary lease, then commit: the renewal and everything
    written since become durable together, under the fence, before the call that follows."""
    lease.renew(bound_seconds + jobs.LEASE_SECONDS)
    db.commit()


def _send(
    client: httpx.Client, method: str, url: str, headers: dict[str, str], **kwargs: Any
) -> httpx.Response:
    try:
        return client.request(method, url, headers=headers, **kwargs)
    except httpx.TransportError as exc:
        # Only the kind of failure: a timeout and a refused connection are one class (§4.6), and
        # nothing in an exception is ours to copy into a log.
        raise ProvisionTransientError(
            f"the minigame could not be reached ({type(exc).__name__})"
        ) from None


def _classify(endpoint: str, response: httpx.Response) -> None:
    """SDK contract §4.6: a `2xx` is success, a `5xx` transient, and anything else — every `4xx`,
    and a status the contract does not name — permanent."""
    status = response.status_code
    if 200 <= status < 300:
        return
    if status >= 500:
        raise ProvisionTransientError(f"the minigame answered {status} to {endpoint}")
    raise ProvisionError(f"the minigame answered {status} to {endpoint}")


def _await_ready(
    db: Session,
    lease: Lease,
    client: httpx.Client,
    context: _Context,
    url: str,
    headers: dict[str, str],
) -> None:
    deadline = time.monotonic() + PROVISION_DEADLINE_SECONDS
    while True:
        _fence(db, lease, REQUEST_TIMEOUT_SECONDS + POLL_SECONDS)
        state = _poll(client, url, headers, context.team.id)
        if state == "ready":
            return
        if state == "error":
            raise ProvisionTransientError("the minigame reports the team's provisioning as error")
        if time.monotonic() >= deadline:
            raise ProvisionTransientError(
                f"the team was still provisioning after {PROVISION_DEADLINE_SECONDS:g} s"
            )
        time.sleep(POLL_SECONDS)


def _poll(client: httpx.Client, url: str, headers: dict[str, str], team_id: uuid.UUID) -> str:
    response = _send(client, "GET", url, headers, params={"team_id": str(team_id)})
    if response.status_code == 404:
        raise ProvisionTransientError("the minigame holds no state for the team (404 on status)")
    _classify("status", response)
    try:
        state = response.json()["state"]
    except (ValueError, KeyError, TypeError):
        state = None
    if state not in _STATES:
        raise ProvisionError("the status answer is outside the contract")
    assert isinstance(state, str)
    return state


# ---------------------------------------------------------------------------
# the end of the job, either way
# ---------------------------------------------------------------------------


def _set_state(
    db: Session, context: _Context, expected: TeamChallengeState, state: TeamChallengeState
) -> None:
    """Move the challenge only if it is still in `expected`: a solve, a cancel or a force-solve
    that came in the meantime owns the row, and this job does not overwrite it."""
    db.execute(
        update(TeamChallenge)
        .where(
            TeamChallenge.team_id == context.team.id,
            TeamChallenge.challenge_id == context.challenge.id,
            TeamChallenge.state == expected,
        )
        .values(state=state),
        execution_options={"synchronize_session": False},
    )


def _park(db: Session, lease: Lease, context: _Context, reason: str) -> None:
    """The operator alert: the challenge `provision_failed`, committed under the lease before the
    failure is raised to the runner, which will roll back whatever else the attempt wrote. What the
    failed attempt had not committed — a value it generated, a half-written roster — goes first."""
    db.rollback()
    _set_state(db, context, TeamChallengeState.provisioning, TeamChallengeState.provision_failed)
    _fence(db, lease, 0)
    db.refresh(context.row)
    _logger.error(
        "provision failed, challenge parked: run=%s team=%s challenge=%s minigame=%s "
        "provision_attempts=%d reason=%s",
        context.run.id,
        context.team.id,
        context.challenge.id,
        context.challenge.minigame_id,
        context.row.provision_attempts,
        reason,
    )
