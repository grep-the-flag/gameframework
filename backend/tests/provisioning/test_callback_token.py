"""M3-Task-Plan.md Task 13 Step 2, minting: the callback token a `solve_mode: callback` game is
handed at `/internal/provision` (SDK contract §4.3, §5.3; api-surface.md §2.9; data-model.md
§3.12).

The token is built in this module a second time, independently, from the rows and the key file —
six claims in a fixed order, signed HS256 under the derived key — so a minted value is compared
with what it ought to be and never with the previous call's answer. What the verifier does with
it is `tests/solve/test_callback.py`'s.
"""

import base64
import json
import logging
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import jwt
import pytest

from gameframework.db.models.infrastructure import JobState
from gameframework.db.models.play import TeamChallengeState
from gameframework.services import jobs
from gameframework.services.secrets import callback_key, ensure_signing_key

from .conftest import T0, World

MakeWorld = Callable[..., World]
CLAIMS = ["event_id", "team_id", "challenge_id", "minigame_id", "jti", "exp"]
THIRTY_DAYS = 30 * 24 * 3600


def _expected_claims(world: World) -> dict[str, Any]:
    started_at = world.row.started_at
    assert started_at is not None and world.row.callback_jti is not None
    return {
        "event_id": str(world.run.id),
        "team_id": str(world.team.id),
        "challenge_id": str(world.challenge.id),
        "minigame_id": world.challenge.minigame_id,
        "jti": str(world.row.callback_jti),
        "exp": int(started_at.timestamp()) + THIRTY_DAYS,
    }


def _expected_token(world: World) -> str:
    key = callback_key(ensure_signing_key(world.settings))
    return jwt.encode(_expected_claims(world), key, algorithm="HS256")


def _handed(world: World, index: int = -1) -> dict[str, Any]:
    callback = world.body(index)["callback"]
    assert isinstance(callback, dict)
    return callback


def _token(world: World, index: int = -1) -> str:
    token = _handed(world, index)["token"]
    assert isinstance(token, str)
    return token


def _claim_names(token: str) -> list[str]:
    """The claim names in the order the payload carries them."""
    payload = token.split(".")[1]
    raw = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
    pairs = json.loads(raw, object_pairs_hook=list)
    return [name for name, _ in pairs]


def _claims(world: World, token: str) -> dict[str, Any]:
    key = callback_key(ensure_signing_key(world.settings))
    return jwt.decode(token, key, algorithms=["HS256"])  # type: ignore[no-any-return]


# =============================================================== the payload's callback object


def test_a_callback_game_is_handed_the_ingress_url_and_a_token(make_world: MakeWorld) -> None:
    world = make_world(solve_mode="callback")

    job = world.run_job()

    assert job.state is JobState.succeeded
    assert set(_handed(world)) == {"url", "token"}
    assert _handed(world)["url"] == (
        f"http://callback.{world.settings.event_domain}/api/v1/callback/solved"
    )


def test_the_url_follows_the_installations_event_domain(make_world: MakeWorld) -> None:
    world = make_world(solve_mode="callback", event_domain="games.other.example.org")

    world.run_job()

    expected = "http://callback.games.other.example.org/api/v1/callback/solved"
    assert _handed(world)["url"] == expected


def test_a_flag_game_is_handed_no_callback_and_needs_neither_key_nor_attempt(
    make_world: MakeWorld,
) -> None:
    """The negative case of every condition below: a flag game's provision touches none of it."""
    world = make_world(solve_mode="flag", signing_key=False)
    world.row.callback_jti = None
    world.db.commit()

    job = world.run_job()

    assert job.state is JobState.succeeded
    assert "callback" not in world.body()
    assert not world.settings.data_dir.exists()


# =============================================================== the token itself


def test_the_token_carries_exactly_the_six_claims_in_a_fixed_order(make_world: MakeWorld) -> None:
    world = make_world(solve_mode="callback")

    world.run_job()

    token = _token(world)
    assert _claim_names(token) == CLAIMS  # no iat, no nbf, nothing beside them
    assert jwt.get_unverified_header(token)["alg"] == "HS256"


@pytest.mark.parametrize("claim", CLAIMS)
def test_each_claim_comes_from_its_own_source(make_world: MakeWorld, claim: str) -> None:
    world = make_world(solve_mode="callback")

    world.run_job()

    claims = _claims(world, _token(world))
    assert claims[claim] == _expected_claims(world)[claim]


def test_the_minigame_id_is_the_manifests_and_not_the_instances(make_world: MakeWorld) -> None:
    world = make_world(solve_mode="callback")

    world.run_job()

    claims = _claims(world, _token(world))
    assert claims["minigame_id"] == world.challenge.minigame_id
    assert claims["minigame_id"] != str(world.instance.id)


@pytest.mark.parametrize(
    "started_at",
    [T0, T0 + timedelta(days=3, hours=7), T0.replace(microsecond=999_999)],
    ids=["t0", "later", "fractional"],
)
def test_exp_is_thirty_days_after_the_challenge_was_started(
    make_world: MakeWorld, started_at: datetime
) -> None:
    """`exp` moves with `started_at` and with nothing else, and the fractional second is
    truncated the way the ruling's `int(started_at.timestamp())` is."""
    world = make_world(solve_mode="callback")
    world.row.started_at = started_at
    world.db.commit()

    world.run_job()

    assert _claims(world, _token(world))["exp"] == int(started_at.timestamp()) + THIRTY_DAYS


def test_the_token_is_signed_under_the_derived_key_and_not_the_signing_key(
    make_world: MakeWorld,
) -> None:
    world = make_world(solve_mode="callback")

    world.run_job()

    token = _token(world)
    assert _claims(world, token)["jti"] == str(world.row.callback_jti)
    with pytest.raises(jwt.InvalidSignatureError):
        jwt.decode(token, ensure_signing_key(world.settings), algorithms=["HS256"])


def test_the_token_is_the_string_the_claims_and_the_key_make(make_world: MakeWorld) -> None:
    world = make_world(solve_mode="callback")

    world.run_job()

    assert _token(world) == _expected_token(world)


# =============================================================== one attempt, one string


def _provision_again(world: World) -> None:
    """The challenge goes back to provisioning, as a manual retry does, and a second job is due."""
    world.row.state = TeamChallengeState.provisioning
    world.db.commit()
    second = jobs.enqueue(
        world.db, jobs.PROVISION_JOB_TYPE, world.job.business_key, dict(world.job.payload)
    )
    world.db.commit()
    world.job = second
    world.tick(T0 + timedelta(minutes=1))
    assert second.state is JobState.succeeded


def test_two_provisions_of_one_attempt_carry_one_string(make_world: MakeWorld) -> None:
    world = make_world(solve_mode="callback")
    world.run_job()
    expected = _expected_token(world)

    _provision_again(world)

    assert len(world.calls("provision")) == 2
    assert _token(world, 0) == expected
    assert _token(world, 1) == expected


def test_another_attempts_token_differs_by_its_jti(make_world: MakeWorld) -> None:
    world = make_world(solve_mode="callback")
    world.run_job()
    first = _token(world)

    # What a cancel and a fresh start leave: a new draw, the same start time.
    world.row.callback_jti = uuid.uuid4()
    world.db.commit()
    _provision_again(world)

    second = _token(world, 1)
    assert second != first
    assert second == _expected_token(world)
    assert _claims(world, second)["jti"] == str(world.row.callback_jti)


def test_another_attempts_token_differs_by_its_exp(make_world: MakeWorld) -> None:
    world = make_world(solve_mode="callback")
    world.run_job()
    first = _token(world)

    assert world.row.started_at is not None
    world.row.started_at = world.row.started_at + timedelta(hours=1)
    world.db.commit()
    _provision_again(world)

    second = _token(world, 1)
    assert second != first
    assert second == _expected_token(world)


# =============================================================== what a callback game needs


@pytest.mark.parametrize("missing", ["callback_jti", "started_at"])
def test_a_callback_game_whose_row_lacks_its_attempt_is_a_named_permanent_error(
    make_world: MakeWorld, missing: str
) -> None:
    world = make_world(solve_mode="callback")
    setattr(world.row, missing, None)
    world.db.commit()

    job = world.run_job()

    assert job.state is JobState.dead
    assert missing in (job.last_error or "")
    assert world.row.state is TeamChallengeState.provision_failed
    assert world.game.calls == []


def test_a_missing_signing_key_is_transient_and_creates_nothing(make_world: MakeWorld) -> None:
    """The worker reads the key the API created on the shared volume; it never makes one. The
    data directory is the evidence: it does not exist after the attempt, and a key that appears
    later is the one the retry signs with."""
    world = make_world(solve_mode="callback", signing_key=False)
    assert not world.settings.data_dir.exists()

    job = world.run_job()

    assert job.state is JobState.pending
    assert job.attempts == 1
    assert world.row.state is TeamChallengeState.provisioning
    assert world.game.calls == []
    assert not world.settings.data_dir.exists()

    ensure_signing_key(world.settings)  # the API starts
    retried = world.retry(job)

    assert retried.state is JobState.succeeded
    assert _token(world) == _expected_token(world)


# =============================================================== no token in any log line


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
def test_the_token_and_its_segments_reach_no_log_line_or_the_job_error(
    make_world: MakeWorld,
    caplog: pytest.LogCaptureFixture,
    script: Callable[[World], None] | None,
) -> None:
    """Per operation — mint, the call, the poll, the park — and per value: the whole token and
    each of its three segments, so a header or a signature alone is not hidden by a line that
    leaves the whole out."""
    world = make_world(solve_mode="callback")
    if script is not None:
        script(world)
    caplog.set_level(logging.DEBUG)

    job = world.run_job()
    while job.state is JobState.pending:
        job = world.retry(job)

    token = _token(world, 0)
    header, payload, signature = token.split(".")
    leaks = {"token": token, "header": header, "payload": payload, "signature": signature}
    for label, value in leaks.items():
        assert value not in caplog.text, f"the {label} reached a log line"
        assert value not in (job.last_error or ""), f"the {label} reached the job's last_error"
