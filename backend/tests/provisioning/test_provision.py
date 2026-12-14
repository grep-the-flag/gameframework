"""M3-Task-Plan.md Task 12 Step 3: the `provision` job (SDK contract §4.3–§4.6, §6; api-surface.md
§2.6, §2.7; data-model.md §3.12; ADR-0019).

Every test drives the job through the H1 executor against real PostgreSQL, with the H3 fake
minigame app where the minigame's container would be (`conftest.make_world`). What the job does to
the minigame is read off the calls the fake received; what it does to the framework is read off
the rows.

How the two attempt counters relate, because the tests bind it: the runner's `job.attempts` counts
claims, one per run of the handler; `team_challenge.provision_attempts` counts the calls made to
`/internal/provision` and is written, and committed, before each call, so a failed attempt's count
survives the rollback the runner makes. Within one job they advance together, once per attempt that
got as far as the call. Across jobs they part: the row's count accumulates over every job of its
challenge, where a job's own starts again at one.
"""

import json
import logging
import uuid
from collections.abc import Callable
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import delete, update

from gameframework.db.models.authoring import RewardType
from gameframework.db.models.infrastructure import InstalledArtifact, Job, JobState
from gameframework.db.models.play import TeamChallengeState, VaultEntry
from gameframework.db.models.runs import RunStatus
from gameframework.services import jobs, provisioning

from ..leaks import closed, holds, kept_log, logged
from .conftest import T0, World

State = TeamChallengeState
SSH, PASSWORD, TOKEN, CERT = (
    RewardType.ssh_keypair,
    RewardType.password,
    RewardType.token,
    RewardType.ssl_cert,
)
ALL_PROJECTIONS = (
    ("flag", TOKEN),
    ("loot_key", SSH),
    ("loot_password", PASSWORD),
    ("loot_cert", CERT),
)
MakeWorld = Callable[..., World]


def _parked(world: World, job: Job, fragment: str) -> None:
    """The one shape of a permanent failure: the job is dead and says why, the challenge parked."""
    assert job.state is JobState.dead
    assert fragment in (job.last_error or "")
    assert world.row.state is State.provision_failed


def _alerts(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.levelno >= logging.ERROR]


# =============================================================== the happy path and where it goes


def test_a_provision_moves_the_challenge_to_active_and_the_job_to_succeeded(
    make_world: MakeWorld,
) -> None:
    world = make_world()
    world.game.polls_before_ready = 2

    job = world.run_job()

    assert job.state is JobState.succeeded
    assert world.row.state is State.active
    assert len(world.calls("provision")) == 1
    assert len(world.calls("status")) == 3  # provisioning, provisioning, ready
    assert world.row.provision_attempts == 1


@pytest.mark.parametrize("port", [8000, 8123])
def test_the_calls_go_to_the_main_container_at_the_manifests_http_port(
    make_world: MakeWorld, port: int
) -> None:
    world = make_world(http_port=port)

    world.run_job()

    expected = f"gf-{world.instance.id.hex}-main:{port}"
    assert {call.host for call in world.game.calls} == {expected}
    assert [call.query for call in world.calls("status")] == [{"team_id": str(world.team.id)}]


@pytest.mark.parametrize("token", ["a" * 43, "b" * 43])
def test_the_bearer_token_is_the_one_stored_for_the_instance(
    make_world: MakeWorld, token: str
) -> None:
    world = make_world(token=token)

    job = world.run_job()

    assert job.state is JobState.succeeded  # the fake answers 401 to any other token
    assert {call.headers["authorization"] for call in world.game.calls} == {f"Bearer {token}"}


# =============================================================== the payload (ADR-0019)


@pytest.mark.parametrize("declared", [None, "handles"])
def test_the_payload_carries_handles_only_unless_the_manifest_declares_names(
    make_world: MakeWorld, declared: str | None
) -> None:
    world = make_world(provision_identity=declared)

    world.run_job()

    body = world.body()
    assert set(body) == {"team_id", "team_handle", "players", "rewards"}
    assert body["team_id"] == str(world.team.id)
    assert body["team_handle"] == world.team.handle
    assert body["players"] == [
        {"user_id": str(user.id), "handle": participation.handle}
        for user, participation in zip(world.users, world.participations, strict=True)
    ]
    sent = json.dumps(body)
    for name in [world.team.name, *(u.username for u in world.users)]:
        assert name not in sent
    display_names = [u.display_name for u in world.users if u.display_name is not None]
    assert display_names  # the world gave them one, so there is something to find
    for display_name in display_names:
        assert display_name not in sent


def test_a_game_declaring_names_receives_them(make_world: MakeWorld) -> None:
    world = make_world(provision_identity="names")

    world.run_job()

    body = world.body()
    assert body["team_name"] == world.team.name
    assert body["players"] == [
        {
            "user_id": str(user.id),
            "handle": participation.handle,
            "username": user.username,
            "display_name": user.display_name,
        }
        for user, participation in zip(world.users, world.participations, strict=True)
    ]


def test_an_erased_players_missing_display_name_is_left_out_not_sent_as_null(
    make_world: MakeWorld,
) -> None:
    world = make_world(provision_identity="names")
    world.users[1].display_name = None
    world.db.commit()

    world.run_job()

    first, second = world.body()["players"]
    assert first["display_name"] == world.users[0].display_name
    assert "display_name" not in second
    assert second["username"] == world.users[1].username


def test_only_the_teams_own_players_are_sent(make_world: MakeWorld) -> None:
    world = make_world(players=3)

    world.run_job()

    assert [p["user_id"] for p in world.body()["players"]] == [str(u.id) for u in world.users]


def test_a_flag_game_is_handed_no_callback_object(make_world: MakeWorld) -> None:
    world = make_world(solve_mode="flag")

    world.run_job()

    assert "callback" not in world.body()
    assert "callback" not in json.dumps(world.body())


# =============================================================== the rewards (SDK §6)


def test_every_produced_slot_the_event_wires_is_generated_and_projected_as_produces(
    make_world: MakeWorld,
) -> None:
    world = make_world(produces=ALL_PROJECTIONS)
    assert world.vault_entries() == 0  # nothing existed before the provision

    world.run_job()

    assert world.vault_entries() == 4
    rewards = world.body()["rewards"]
    stored = {name: world.stored(reward) for name, reward in world.produced.items()}
    assert rewards["flag"] == {
        "type": "token",
        "direction": "produces",
        "value": stored["flag"]["token"],
    }
    assert rewards["loot_key"] == {
        "type": "ssh_keypair",
        "direction": "produces",
        "value": {
            "private_key": stored["loot_key"]["private_key"],
            "public_key": stored["loot_key"]["public_key"],
        },
    }
    assert rewards["loot_password"] == {
        "type": "password",
        "direction": "produces",
        "value": {"password": stored["loot_password"]["password"]},
    }
    assert rewards["loot_cert"] == {
        "type": "ssl_cert",
        "direction": "produces",
        "value": {
            "certificate": stored["loot_cert"]["certificate"],
            "ca_certificate": stored["loot_cert"]["ca_certificate"],
        },
    }


def test_a_slot_the_manifest_offers_and_the_event_did_not_wire_is_absent(
    make_world: MakeWorld,
) -> None:
    world = make_world(unwired=(("spare_token", TOKEN),))

    world.run_job()

    assert set(world.body()["rewards"]) == {"flag"}
    assert world.vault_entries() == 1


def test_every_consumed_slot_is_read_from_the_vault_and_projected_as_consumes(
    make_world: MakeWorld,
) -> None:
    world = make_world(
        consumes=(
            ("player_ssh_keypair", SSH),
            ("vault_admin_password", PASSWORD),
            ("gate_token", TOKEN),
            ("tls_endpoint", CERT),
        )
    )
    seeded = world.vault_entries()
    assert seeded == 4  # the producing challenges' values exist before this one provisions
    stored = {name: world.stored(reward) for name, reward in world.consumed.items()}

    world.run_job()

    # Compared closed: a failure here shows which member differs, and none of the values.
    rewards = closed(world.body()["rewards"])
    assert isinstance(rewards, dict)
    consumed = {
        "player_ssh_keypair": (
            "ssh_keypair",
            {"public_key": stored["player_ssh_keypair"]["public_key"]},
        ),
        "vault_admin_password": (
            "password",
            {
                "password_hash": stored["vault_admin_password"]["password_hash"],
                "scheme": "sha512-crypt",
            },
        ),
        "gate_token": ("token", stored["gate_token"]["token"]),
    }
    expected = closed(
        {
            name: {"type": kind, "direction": "consumes", "value": value}
            for name, (kind, value) in consumed.items()
        }
    )
    assert isinstance(expected, dict)
    projected = {name: rewards[name] for name in expected}
    assert projected == expected
    # the one recorded exception: the consumer operates the endpoint, so it holds the private key
    endpoint = rewards["tls_endpoint"]["value"]
    held = closed(
        {
            "private_key": stored["tls_endpoint"]["private_key"],
            "certificate": stored["tls_endpoint"]["certificate"],
            "ca_certificate": stored["tls_endpoint"]["ca_certificate"],
        }
    )
    assert endpoint == held
    assert world.vault_entries() == seeded + 1  # only this challenge's own flag was generated


def test_a_consumer_never_receives_private_player_material(make_world: MakeWorld) -> None:
    world = make_world(consumes=(("player_ssh_keypair", SSH), ("vault_admin_password", PASSWORD)))
    keypair = world.stored(world.consumed["player_ssh_keypair"])
    password = world.stored(world.consumed["vault_admin_password"])

    world.run_job()

    private = {"private_key": keypair["private_key"], "password": password["password"]}
    sent = [label for label, value in private.items() if holds(world.body(), value)]
    assert sent == []


def test_a_consumed_value_missing_from_the_vault_is_a_named_permanent_error_not_a_generation(
    make_world: MakeWorld,
) -> None:
    world = make_world(consumes=(("player_ssh_keypair", SSH),), seed_consumed=False)

    job = world.run_job()

    _parked(world, job, "player_ssh_keypair")
    assert world.game.calls == []
    assert not world.has_stored(world.consumed["player_ssh_keypair"])


# =============================================================== a repeat converges


def test_a_repeat_provision_sends_the_same_payload_and_the_same_values(
    make_world: MakeWorld,
) -> None:
    world = make_world(
        produces=(("flag", TOKEN), ("loot_key", SSH)), consumes=(("player_ssh_keypair", SSH),)
    )
    world.run_job()
    truth = {n: world.stored(r) for n, r in {**world.produced, **world.consumed}.items()}
    entries = world.vault_entries()
    created = list(world.game.teams[str(world.team.id)].created)

    # The challenge goes back to provisioning (what a manual retry does) and a second job is due.
    world.row.state = State.provisioning
    world.db.commit()
    second = jobs.enqueue(
        world.db, jobs.PROVISION_JOB_TYPE, world.job.business_key, dict(world.job.payload)
    )
    world.db.commit()
    assert second.id != world.job.id
    world.job = second
    world.tick(T0 + timedelta(minutes=1))

    assert second.state is JobState.succeeded
    assert world.body(1) == world.body(0)
    # the values are the vault's, compared with what it held — not with the first call's payload
    assert {n: world.stored(r) for n, r in {**world.produced, **world.consumed}.items()} == truth
    assert world.body(1)["rewards"]["flag"]["value"] == truth["flag"]["token"]
    assert world.vault_entries() == entries
    assert world.game.teams[str(world.team.id)].created == created  # nothing created twice
    # the two counters, apart: the row's accumulates, this job's own began again at one
    assert (world.row.provision_attempts, second.attempts) == (2, 1)


# =============================================================== a failed call: transient


@pytest.mark.parametrize("failure", [500, 502, 503, "timeout", "refused"])
def test_a_transient_provision_failure_retries_with_backoff_and_counts_the_attempt(
    make_world: MakeWorld, failure: int | str
) -> None:
    world = make_world()
    if isinstance(failure, int):
        world.game.respond("provision", failure)
    else:
        world.game.transport_fault("provision", failure)  # type: ignore[arg-type]

    job = world.run_job()

    assert job.state is JobState.pending
    assert job.attempts == 1
    assert job.next_attempt_at == T0 + timedelta(seconds=jobs.backoff_seconds(1))
    assert world.row.state is State.provisioning
    assert world.row.provision_attempts == 1  # committed before the call, so the rollback kept it

    job = world.retry(job)

    assert job.state is JobState.succeeded
    assert world.row.state is State.active
    assert world.row.provision_attempts == 2
    assert job.attempts == 2
    assert world.body(0) == world.body(-1)  # the retry carries the same values


def test_provision_has_its_own_attempt_budget() -> None:
    assert jobs.PROVISION_JOB_TYPE in jobs.MAX_ATTEMPTS


def test_attempts_that_run_out_park_the_challenge_and_not_before(make_world: MakeWorld) -> None:
    world = make_world()
    budget = jobs.max_attempts(jobs.PROVISION_JOB_TYPE)
    world.game.respond("provision", 503, times=budget)

    job = world.run_job()
    for attempt in range(1, budget):
        assert (job.state, job.attempts) == (JobState.pending, attempt)
        assert world.row.state is State.provisioning  # still being retried: not parked yet
        assert world.row.provision_attempts == attempt
        job = world.retry(job)

    _parked(world, job, "503")
    assert job.attempts == budget
    assert world.row.provision_attempts == budget


# =============================================================== a failed call: permanent


@pytest.mark.parametrize("status", [400, 403, 404, 409, 422])
def test_a_4xx_on_provision_is_not_retried_and_parks_the_challenge(
    make_world: MakeWorld, status: int
) -> None:
    world = make_world()
    world.game.respond("provision", status)

    job = world.run_job()

    _parked(world, job, str(status))
    assert job.attempts == 1
    assert world.row.provision_attempts == 1
    assert len(world.calls("provision")) == 1
    assert world.calls("status") == []


def test_a_wrong_token_is_a_401_the_job_does_not_retry(make_world: MakeWorld) -> None:
    world = make_world()
    world.game.token = "someone-elses-token-" + "x" * 23  # the instance answers 401 to ours

    job = world.run_job()

    _parked(world, job, "401")
    assert len(world.calls("provision")) == 1


def test_a_status_the_contract_does_not_name_is_permanent_too(make_world: MakeWorld) -> None:
    world = make_world()
    world.game.respond("provision", 302)

    job = world.run_job()

    _parked(world, job, "302")


# =============================================================== a failed poll


def test_a_state_error_is_a_failed_provision_retried_and_its_detail_is_kept_out_of_the_error(
    make_world: MakeWorld,
) -> None:
    world = make_world()
    reason = "disk-is-on-fire-" + uuid.uuid4().hex
    world.game.queue_status("error", {"reason": reason})

    job = world.run_job()

    assert job.state is JobState.pending
    assert world.row.state is State.provisioning
    assert reason not in (job.last_error or "")
    job = world.retry(job)
    assert job.state is JobState.succeeded
    assert world.row.state is State.active


def test_a_404_on_status_is_a_routine_repair_not_a_failure(make_world: MakeWorld) -> None:
    """The instance was recreated and lost the team: the next attempt provisions it again."""
    world = make_world()
    world.game.respond("status", 404)

    job = world.run_job()

    assert job.state is JobState.pending
    assert world.row.state is State.provisioning  # never parked for it
    job = world.retry(job)
    assert job.state is JobState.succeeded
    assert len(world.calls("provision")) == 2
    assert world.row.state is State.active
    assert world.row.provision_attempts == 2


@pytest.mark.parametrize("status", [400, 401, 409, 422])
def test_any_other_4xx_on_status_parks_the_challenge(make_world: MakeWorld, status: int) -> None:
    world = make_world()
    world.game.respond("status", status)

    job = world.run_job()

    _parked(world, job, str(status))
    assert len(world.calls("provision")) == 1


@pytest.mark.parametrize("failure", [500, 503, "timeout", "refused"])
def test_a_5xx_timeout_or_refusal_on_status_is_retried(
    make_world: MakeWorld, failure: int | str
) -> None:
    world = make_world()
    if isinstance(failure, int):
        world.game.respond("status", failure)
    else:
        world.game.transport_fault("status", failure)  # type: ignore[arg-type]

    job = world.run_job()

    assert job.state is JobState.pending
    assert world.row.state is State.provisioning
    assert world.retry(job).state is JobState.succeeded


def test_a_status_that_is_not_one_of_the_three_states_is_permanent(make_world: MakeWorld) -> None:
    world = make_world()
    world.game.respond("status", 200, body={"team_id": str(world.team.id), "state": "weird"})

    job = world.run_job()

    _parked(world, job, "outside the contract")
    assert "weird" not in (job.last_error or "")  # a game's own words are not copied into ours


@pytest.mark.parametrize("body", [None, [], {"team_id": "x"}], ids=["empty", "array", "no-state"])
def test_a_status_answer_that_is_not_a_state_object_is_permanent(
    make_world: MakeWorld, body: object
) -> None:
    world = make_world()
    world.game.respond("status", 200, body=body)

    job = world.run_job()

    _parked(world, job, "outside the contract")


def test_a_team_that_stays_provisioning_past_the_deadline_is_retried(
    make_world: MakeWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = make_world()
    world.game.polls_before_ready = 10_000
    monkeypatch.setattr(provisioning, "PROVISION_DEADLINE_SECONDS", 0.05)

    job = world.run_job()

    assert job.state is JobState.pending
    assert world.row.state is State.provisioning
    assert len(world.calls("status")) > 1  # it did poll, and then gave up


# =============================================================== the lease


def test_the_lease_is_renewed_before_every_call_and_poll(
    make_world: MakeWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = make_world()
    world.game.polls_before_ready = 2
    events: list[str] = []
    renewals: list[float] = []
    real_renew = jobs.Lease.renew

    def renew(self: jobs.Lease, seconds: float) -> None:
        events.append("renew")
        renewals.append(seconds)
        real_renew(self, seconds)

    monkeypatch.setattr(jobs.Lease, "renew", renew)
    world.game.on_request = events.append

    world.run_job()

    assert events.count("provision") == 1 and events.count("status") == 3
    for index, event in enumerate(events):
        if event in ("provision", "status"):
            assert events[index - 1] == "renew", f"{event} at {index} had no renewal before it"
    assert all(seconds > jobs.LEASE_SECONDS for seconds in renewals)  # its bound plus a lease


def test_a_lost_lease_ends_the_job_at_once_and_records_nothing(make_world: MakeWorld) -> None:
    world = make_world()
    world.game.polls_before_ready = 5

    def steal(endpoint: str) -> None:
        if endpoint == "status":
            world.db.execute(
                update(Job)
                .where(Job.id == world.job.id)
                .values(lease_owner="worker-2", lease_expires_at=T0 + timedelta(hours=1))
            )
            world.db.commit()

    world.game.on_request = steal

    world.run_job()

    assert len(world.calls("status")) == 1  # the next poll never happened
    assert world.job.state is JobState.leased and world.job.lease_owner == "worker-2"
    assert world.row.state is State.provisioning


def test_an_unexpected_error_is_retried_and_parks_the_challenge_when_attempts_run_out(
    make_world: MakeWorld,
) -> None:
    """Whatever raised, the challenge does not stay `provisioning` behind a dead job. A stored
    value that no longer decrypts is the realistic one: it raises, every attempt, and it is not one
    of our own errors."""
    world = make_world(consumes=(("player_ssh_keypair", SSH),))
    world.db.execute(update(VaultEntry).values(encrypted_value=b"\x00" * 40))
    world.db.commit()
    budget = jobs.max_attempts(jobs.PROVISION_JOB_TYPE)

    job = world.run_job()
    for _ in range(budget - 1):
        assert job.state is JobState.pending
        assert world.row.state is State.provisioning
        job = world.retry(job)

    _parked(world, job, "VaultEnvelopeError")
    assert world.game.calls == []


def test_a_challenge_that_leaves_provisioning_during_a_failed_call_is_not_parked(
    make_world: MakeWorld,
) -> None:
    world = make_world()
    world.game.respond("provision", 422)

    def cancel(endpoint: str) -> None:
        world.row.state = State.startable
        world.db.commit()

    world.game.on_request = cancel

    world.run_job()

    assert world.row.state is State.startable  # not resurrected as occupying the team


# =============================================================== nothing to do


@pytest.mark.parametrize("status", [RunStatus.finished, RunStatus.created])
def test_a_run_that_is_not_playing_ends_the_job_succeeded_doing_nothing(
    make_world: MakeWorld, status: RunStatus
) -> None:
    world = make_world(run_status=status)

    job = world.run_job()

    assert job.state is JobState.succeeded
    assert world.game.calls == []
    assert world.row.state is State.provisioning
    assert world.vault_entries() == 0


def test_a_paused_run_still_provisions_what_was_in_flight(make_world: MakeWorld) -> None:
    """api-surface.md §2.6: "provisioning and teardown work already in flight runs to completion"
    — a pause suspends play at the proxy, not the work already started."""
    world = make_world(run_status=RunStatus.paused)

    job = world.run_job()

    assert job.state is JobState.succeeded
    assert world.row.state is State.active


@pytest.mark.parametrize(
    "state",
    [State.locked, State.startable, State.active, State.solved, State.provision_failed],
)
def test_a_challenge_no_longer_provisioning_ends_the_job_succeeded_doing_nothing(
    make_world: MakeWorld, state: TeamChallengeState
) -> None:
    world = make_world(row_state=state)

    job = world.run_job()

    assert job.state is JobState.succeeded
    assert world.game.calls == []
    assert world.row.state is state
    assert world.vault_entries() == 0


def test_a_challenge_that_leaves_provisioning_while_polled_is_not_activated(
    make_world: MakeWorld,
) -> None:
    world = make_world()
    world.game.polls_before_ready = 1

    def cancel(endpoint: str) -> None:
        if endpoint == "status" and world.row.state is State.provisioning:
            world.row.state = State.startable
            world.db.commit()

    world.game.on_request = cancel

    job = world.run_job()

    assert job.state is JobState.succeeded
    assert world.row.state is State.startable


# =============================================================== what it cannot start without


def test_an_instance_with_no_stored_credential_is_a_named_permanent_error(
    make_world: MakeWorld,
) -> None:
    world = make_world(instance_deployed=False)

    job = world.run_job()

    _parked(world, job, "credential")
    assert world.game.calls == []


def test_a_pin_that_has_left_the_store_is_a_named_permanent_error(
    make_world: MakeWorld,
) -> None:
    world = make_world()
    world.db.execute(delete(InstalledArtifact))
    world.db.commit()

    job = world.run_job()

    _parked(world, job, "no longer resolves")
    assert world.game.calls == []


def test_a_job_naming_rows_that_do_not_exist_is_a_named_permanent_error(
    make_world: MakeWorld,
) -> None:
    world = make_world()
    world.job.payload = {**world.job.payload, "team_id": str(uuid.uuid4())}
    world.db.commit()

    job = world.run_job()

    assert job.state is JobState.dead
    assert "does not exist" in (job.last_error or "")
    assert world.row.state is State.provisioning  # there is nothing it could name to park
    assert world.game.calls == []


def test_the_client_it_builds_for_a_minigame_follows_no_redirect_and_times_out() -> None:
    with provisioning.open_client() as client:
        assert client.follow_redirects is False
        assert client.timeout == httpx.Timeout(provisioning.REQUEST_TIMEOUT_SECONDS)


def test_a_missing_vault_key_is_a_named_permanent_error(make_world: MakeWorld) -> None:
    world = make_world(vault_key=False)

    job = world.run_job()

    _parked(world, job, "GF_VAULT_KEY")
    assert world.game.calls == []


# =============================================================== the operator alert


def test_a_parked_challenge_raises_one_alert_naming_what_to_look_at(
    make_world: MakeWorld, caplog: pytest.LogCaptureFixture
) -> None:
    world = make_world()
    world.game.respond("provision", 422)
    caplog.set_level(logging.DEBUG)

    world.run_job()

    [alert] = _alerts(caplog)
    text = alert.getMessage()
    for fact in (
        str(world.run.id),
        str(world.team.id),
        str(world.challenge.id),
        world.challenge.minigame_id,
        "422",
    ):
        assert fact in text


def test_no_alert_is_raised_while_attempts_remain(
    make_world: MakeWorld, caplog: pytest.LogCaptureFixture
) -> None:
    world = make_world()
    world.game.respond("provision", 503)
    caplog.set_level(logging.DEBUG)

    world.run_job()

    assert _alerts(caplog) == []


def test_an_exhausted_challenge_raises_its_alert_on_the_last_attempt_only(
    make_world: MakeWorld, caplog: pytest.LogCaptureFixture
) -> None:
    world = make_world()
    budget = jobs.max_attempts(jobs.PROVISION_JOB_TYPE)
    world.game.respond("provision", 503, times=budget)
    caplog.set_level(logging.DEBUG)

    job = world.run_job()
    for _ in range(budget - 1):
        assert job.state is JobState.pending
        assert _alerts(caplog) == []
        job = world.retry(job)

    assert job.state is JobState.dead
    assert len(_alerts(caplog)) == 1


# =============================================================== values are never logged


def _permanent(world: World) -> None:
    world.game.respond("provision", 422)


def _flaky(world: World) -> None:
    world.game.respond("provision", 503)
    world.game.queue_status("error", {"reason": "x"})


def _exhausted(world: World) -> None:
    world.game.respond("provision", 503, times=jobs.max_attempts(jobs.PROVISION_JOB_TYPE))


@pytest.mark.parametrize(
    "script",
    [None, _permanent, _flaky, _exhausted],
    ids=["success", "permanent-failure", "transient-then-error-then-success", "exhausted"],
)
def test_no_secret_reaches_a_log_line_or_the_job_error(
    make_world: MakeWorld,
    script: Callable[[World], None] | None,
) -> None:
    """Per operation — generation, the vault read, the call, the poll, the park — and per secret:
    each is asserted on its own, so a leak in one place is not hidden by a line elsewhere."""
    world = make_world(
        produces=ALL_PROJECTIONS, consumes=(("player_ssh_keypair", SSH), ("gate_token", TOKEN))
    )
    if script is not None:
        script(world)

    with kept_log() as lines:
        job = world.run_job()
        while job.state is JobState.pending:
            job = world.retry(job)

    secrets = world.secrets()
    count = len(secrets)
    assert count > 10  # the management token and every member of every stored value
    log = "\n".join(lines)
    in_the_log = [label for label, value in secrets.items() if logged(log, value)]
    in_the_job = [label for label, value in secrets.items() if logged(job.last_error or "", value)]
    assert (in_the_log, in_the_job) == ([], [])
