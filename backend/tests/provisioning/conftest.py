"""The world a provision job runs in (M3-Task-Plan.md Task 12): a `running` run, a team with a
roster, a challenge on a pinned minigame whose instance holds a stored management token, the
team's `provisioning` row and the `provision` job — all real rows on real PostgreSQL — with the
H3 fake minigame app standing where the minigame's container would, and the H1 executor driving
the one tick.

A test says what is different about its world and nothing else. Every name that identifies a team
or a player is unique to the world that built it, so a test that asserts a value came from the row
cannot be satisfied by a constant (Working Agreement, "A value asserted against a configured
source").
"""

import json
import os
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from gameframework.config import Settings, get_settings
from gameframework.db.models.authoring import (
    Challenge,
    DependencySource,
    RewardConsumption,
    RewardDefinition,
    RewardType,
)
from gameframework.db.models.identity import Role, User
from gameframework.db.models.infrastructure import Job
from gameframework.db.models.play import TeamChallenge, TeamChallengeState, VaultEntry
from gameframework.db.models.runs import EventParticipation, EventRun, RunStatus, Team
from gameframework.db.models.runtime import MinigameInstance, SolveMode
from gameframework.services import finish_job, jobs, provisioning, reconcile
from gameframework.services.orchestrator_models import (
    Container,
    Credentials,
    DeployInstanceRequest,
    QueryObservedStateRequest,
    Resources,
)
from gameframework.services.passwords import hash_password
from gameframework.services.preflight import pinned_reference
from gameframework.services.rewards import generate_reward
from gameframework.services.secrets import ensure_signing_key
from gameframework.services.vault import VaultCrypto

from ..conftest import (
    JobExecutor,
    make_challenge,
    make_challenge_dependency,
    make_companion_block,
    make_event_definition,
    make_event_run,
    make_installed_artifact,
    make_minigame_instance,
    make_minigame_manifest,
    make_participation,
    make_reward_definition,
    make_team,
    make_team_challenge,
    make_user,
)
from ..fake_agent import FakeAgent
from ..fixtures.minigame_app import FakeMinigame

Slots = Sequence[tuple[str, RewardType]]
T0 = datetime(2030, 1, 1, tzinfo=UTC)


@dataclass
class World:
    db: Session
    settings: Settings
    executor: JobExecutor
    game: FakeMinigame
    token: str
    run: EventRun
    team: Team
    challenge: Challenge
    instance: MinigameInstance
    row: TeamChallenge
    users: list[User]
    participations: list[EventParticipation]
    job: Job
    agent: FakeAgent
    produced: dict[str, RewardDefinition] = field(default_factory=dict)
    consumed: dict[str, RewardDefinition] = field(default_factory=dict)

    # -------------------------------------------------------------- driving the job

    def tick(self, now: datetime | None = None) -> Job:
        """One tick of the runner, and the job as it stands afterwards."""
        ran = self.executor.tick(now=now)
        assert ran is not None, "no job was due"
        self.db.refresh(ran)
        self.db.refresh(self.row)
        return ran

    def enqueue(self, job_type: str, **payload: Any) -> Job:
        """A job of this team and challenge, due now."""
        job = jobs.enqueue(
            self.db,
            job_type,
            f"{self.challenge.minigame_id}:{self.team.id}",
            {
                "event_run_id": str(self.run.id),
                "team_id": str(self.team.id),
                "challenge_id": str(self.challenge.id),
                **payload,
            },
        )
        self.db.commit()
        return job

    def deploy(self) -> None:
        """The instance exists in the runtime, as the `start` job leaves it: both containers where
        the manifest declares a companion."""
        instance = self.instance
        main_ref = pinned_reference(instance.image_ref, instance.image_digest)
        resources = Resources(cpu="0.5", memory="512M", pids=256)
        self.agent.set_image(main_ref)
        companion = None
        if instance.companion_image_ref and instance.companion_image_digest:
            companion_ref = pinned_reference(
                instance.companion_image_ref, instance.companion_image_digest
            )
            self.agent.set_image(companion_ref)
            companion = Container(
                image=companion_ref, alias="companion", publishes=False, resources=resources
            )
        self.agent.deploy_instance(
            DeployInstanceRequest(
                instance_id=str(instance.id),
                run_id=str(self.run.id),
                minigame_id=instance.minigame_id,
                callback=None,
                main=Container(
                    image=main_ref,
                    alias="main" if companion else None,
                    publishes=False,
                    resources=resources,
                ),
                companion=companion,
                credentials=Credentials(
                    management_token=SecretStr(self.token),
                    peer_token=SecretStr("p" * 43) if companion else None,
                ),
            )
        )

    def held(self) -> list[str]:
        """The instance ids the runtime holds."""
        state = self.agent.query_observed_state(
            QueryObservedStateRequest(instance_ids=None, image_refs=[])
        )
        return [i.instance_id for i in state.instances]

    def provisioned(self) -> None:
        """The team is on the instance, as the minigame holds it: the provision job has run."""
        assert self.run_job().state.value == "succeeded"
        assert str(self.team.id) in self.game.teams

    def run_job(self) -> Job:
        """The first tick, at a fixed instant so a backoff can be asserted exactly."""
        return self.tick(T0)

    def retry(self, previous: Job) -> Job:
        """The tick after the backoff the job is waiting on."""
        assert previous.next_attempt_at is not None
        return self.tick(previous.next_attempt_at)

    # -------------------------------------------------------------- reading what happened

    def calls(self, endpoint: str) -> list[Any]:
        return self.game.calls_to(endpoint)  # type: ignore[arg-type]

    def body(self, index: int = -1) -> dict[str, Any]:
        """The `index`-th provision payload the minigame received."""
        body = self.calls("provision")[index].body
        assert isinstance(body, dict)
        return body

    def _entry(self, reward: RewardDefinition) -> VaultEntry | None:
        return self.db.execute(
            select(VaultEntry).where(
                VaultEntry.team_id == self.team.id, VaultEntry.reward_definition_id == reward.id
            )
        ).scalar_one_or_none()

    def stored(self, reward: RewardDefinition) -> dict[str, str]:
        """What the vault holds for this team and reward, decrypted: the truth a projection is a
        selection from."""
        entry = self._entry(reward)
        assert entry is not None, f"the vault holds nothing for {reward.name}"
        plaintext = VaultCrypto(self.settings).decrypt(entry.encrypted_value, entry.id)
        stored: dict[str, str] = json.loads(plaintext)
        return stored

    def has_stored(self, reward: RewardDefinition) -> bool:
        return self._entry(reward) is not None

    def vault_entries(self) -> int:
        return len(
            self.db.execute(select(VaultEntry).where(VaultEntry.team_id == self.team.id))
            .scalars()
            .all()
        )

    def secrets(self) -> dict[str, str]:
        """Every secret string this world can leak, by a name that says which: the management
        token and every member of every stored reward value."""
        found = {"management token": self.token}
        for name, reward in {**self.produced, **self.consumed}.items():
            if self.has_stored(reward):
                for member, value in self.stored(reward).items():
                    found[f"reward {name} {member}"] = value
        return found


@pytest.fixture
def make_world(
    db_session: Session,
    executor: JobExecutor,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> Callable[..., World]:
    def build(
        *,
        solve_mode: str = "flag",
        provision_identity: str | None = None,
        http_port: int = 8000,
        players: int = 2,
        run_status: RunStatus = RunStatus.running,
        row_state: TeamChallengeState = TeamChallengeState.provisioning,
        produces: Slots = (("flag", RewardType.token),),
        consumes: Slots = (),
        unwired: Slots = (),
        companion: bool = False,
        seed_consumed: bool = True,
        token: str | None = None,
        vault_key: bool = True,
        instance_deployed: bool = True,
        signing_key: bool = True,
        event_domain: str | None = None,
    ) -> World:
        db = db_session
        unique = uuid.uuid4().hex[:8]
        key = (1, os.urandom(32)) if vault_key else None
        # The worker's own data directory: the API's signing key is in it when `signing_key`, as
        # the worker finds it on the volume the API created it on, and absent otherwise.
        update: dict[str, Any] = {"vault_key": key, "data_dir": tmp_path / f"data-{unique}"}
        if event_domain is not None:
            update["event_domain"] = event_domain
        settings = get_settings().model_copy(update=update)
        if signing_key:
            ensure_signing_key(settings)
        stored_token = token or uuid.uuid4().hex + uuid.uuid4().hex[:11]

        game_id = f"game-{unique}"
        manifest_overrides: dict[str, Any] = {
            "solve_mode": solve_mode,
            "http": {"port": http_port},
            "rewards": {
                # `unwired` slots are ones the manifest offers and this event never wired.
                "produces": [{"name": n, "type": t.value} for n, t in [*produces, *unwired]],
                "consumes": [{"name": n, "type": t.value} for n, t in consumes],
            },
        }
        if provision_identity is not None:
            manifest_overrides["provision_identity"] = provision_identity
        digest = "sha256:" + unique.ljust(64, "a")
        companion_digest = "sha256:" + unique.ljust(64, "c") if companion else None
        if companion:
            manifest_overrides["companion"] = make_companion_block(game_id, companion_digest or "")
        make_installed_artifact(
            db,
            artifact_id=game_id,
            version="1.0.0",
            image_digest=digest,
            companion_image_digest=companion_digest,
            manifest=make_minigame_manifest(game_id, "1.0.0", **manifest_overrides),
        )

        definition = make_event_definition(db)
        run = make_event_run(db, definition, status=run_status)
        challenge = make_challenge(
            db,
            definition,
            minigame_id=game_id,
            minigame_version="1.0.0",
            minigame_image_digest=digest,
            minigame_companion_image_digest=companion_digest,
            order_num=1,
        )

        users = [
            make_user(
                db,
                username=f"player-{unique}-{i}",
                display_name=f"Display {unique} {i}",
            )
            for i in range(players)
        ]
        team = make_team(db, run, name=f"Team {unique}", captain=users[0])
        participations = [
            make_participation(db, user, run, team_id=team.id, handle=f"p-{unique[:5]}{i}")
            for i, user in enumerate(users)
        ]
        # Another team of the same run, whose players must never reach this team's payload.
        stranger = make_user(db, username=f"stranger-{unique}", display_name=f"Stranger {unique}")
        other = make_team(db, run, name=f"Other {unique}", captain=stranger)
        make_participation(db, stranger, run, team_id=other.id, handle=f"p-{unique[:5]}x")

        instance_id = uuid.uuid4()
        instance = make_minigame_instance(
            db,
            run,
            id=instance_id,
            minigame_id=game_id,
            solve_mode=SolveMode(solve_mode),
            image_ref=f"ghcr.io/org/{game_id}",
            image_digest=digest,
            companion_image_ref=f"ghcr.io/org/{game_id}-companion" if companion else None,
            companion_image_digest=companion_digest,
            management_token_encrypted=(
                VaultCrypto(settings).encrypt(stored_token.encode(), instance_id)
                if instance_deployed and vault_key
                else None
            ),
        )

        row = make_team_challenge(
            db,
            team,
            challenge,
            state=row_state,
            started_at=T0 - timedelta(seconds=5),
            # What `start` draws with `started_at`, for every challenge (data-model.md §3.12).
            callback_jti=uuid.uuid4(),
        )
        produced = {
            name: make_reward_definition(db, challenge, name=name, type=reward_type)
            for name, reward_type in produces
        }

        consumed: dict[str, RewardDefinition] = {}
        for index, (name, reward_type) in enumerate(consumes):
            producer = make_challenge(
                db, definition, minigame_id=f"producer-{unique}-{index}", order_num=10 + index
            )
            reward = make_reward_definition(db, producer, name=name, type=reward_type)
            db.add(
                RewardConsumption(
                    reward_definition_id=reward.id, consumer_challenge_id=challenge.id
                )
            )
            make_challenge_dependency(db, challenge, producer, source=DependencySource.reward)
            make_team_challenge(db, team, producer, state=TeamChallengeState.solved)
            if seed_consumed:
                generate_reward(db, run, team, reward, settings)
            consumed[name] = reward
        db.commit()

        game = FakeMinigame(stored_token, solve_mode=solve_mode)  # type: ignore[arg-type]
        job = jobs.enqueue(
            db,
            jobs.PROVISION_JOB_TYPE,
            f"{challenge.minigame_id}:{team.id}",
            {
                "event_run_id": str(run.id),
                "team_id": str(team.id),
                "challenge_id": str(challenge.id),
            },
        )
        db.commit()

        agent = FakeAgent()
        monkeypatch.setattr(reconcile, "get_settings", lambda: settings)

        def agent_for(_settings: Settings) -> FakeAgent:
            return agent

        monkeypatch.setattr(reconcile, "orchestrator_from_settings", agent_for)
        executor.register(jobs.RECONCILE_JOB_TYPE, reconcile.handle)
        executor.register(jobs.REMOVE_INSTANCE_JOB_TYPE, reconcile.remove_instance_handle)
        executor.register(jobs.START_INSTANCE_JOB_TYPE, reconcile.start_instance_handle)
        monkeypatch.setattr(finish_job, "get_settings", lambda: settings)
        monkeypatch.setattr(finish_job, "orchestrator_from_settings", agent_for)
        executor.register(jobs.FINISH_JOB_TYPE, finish_job.handle)
        monkeypatch.setattr(provisioning, "get_settings", lambda: settings)
        monkeypatch.setattr(provisioning, "open_client", game.client)
        monkeypatch.setattr(provisioning, "POLL_SECONDS", 0.001)
        executor.register(jobs.PROVISION_JOB_TYPE, provisioning.handle)
        executor.register(jobs.TEARDOWN_JOB_TYPE, provisioning.teardown)
        return World(
            db=db,
            settings=settings,
            executor=executor,
            game=game,
            token=stored_token,
            run=run,
            team=team,
            challenge=challenge,
            instance=instance,
            row=row,
            users=users,
            participations=participations,
            job=job,
            agent=agent,
            produced=produced,
            consumed=consumed,
        )

    return build


def login(client: TestClient, db: Session, role: Role) -> User:
    """A staff session on `client`."""
    password = "Staff-Passw0rd!"
    user = make_user(
        db, role=role, must_change_password=False, password_hash=hash_password(password)
    )
    response = client.post(
        "/api/v1/auth/login", json={"username": user.username, "password": password}
    )
    assert response.status_code == 200, response.text
    return user
