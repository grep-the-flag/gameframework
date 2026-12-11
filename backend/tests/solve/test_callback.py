"""M3-Task-Plan.md Task 13 Step 2, verifying: checks 1 to 3 of api-surface.md §2.9's ordered list
(the token and its binding, the solve mode, the attempt). Here the verifier raises; checks 4 to 7
and the `401` and `409` renderings are `test_callback_route.py`'s.

Every token in this module is signed by the test itself, from the rows and the key file, never by
the code under test — except the one test that takes what provision hands over and verifies it.

A binding case is built so that **only the check it names can refuse**: the foreign object it
points at exists, has a team row and an instance where the check would otherwise stop on their
absence, and carries the attempt's `jti`. A case that reddened through another guard would prove
that guard (Working Agreement, "A mutation that reddens through a different guard has not bound
its claim").
"""

import logging
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from gameframework.db.models.authoring import EventDefinition
from gameframework.db.models.runtime import SolveMode
from gameframework.services.callback_token import (
    CallbackTokenInvalid,
    SolveModeMismatch,
    verify_callback_token,
)
from gameframework.services.secrets import callback_key, csrf_key, ensure_signing_key

from ..conftest import (
    make_challenge,
    make_event_definition,
    make_event_run,
    make_minigame_instance,
    make_team,
    make_team_challenge,
)
from ..provisioning.conftest import World

MakeWorld = Callable[..., World]
CLAIMS = ["event_id", "team_id", "challenge_id", "minigame_id", "jti", "exp"]


def _claims(world: World, **override: Any) -> dict[str, Any]:
    assert world.row.callback_jti is not None
    claims: dict[str, Any] = {
        "event_id": str(world.run.id),
        "team_id": str(world.team.id),
        "challenge_id": str(world.challenge.id),
        "minigame_id": world.challenge.minigame_id,
        "jti": str(world.row.callback_jti),
        "exp": int(time.time()) + 3600,
    }
    claims.update(override)
    return claims


def _sign(world: World, claims: dict[str, Any], *, key: bytes | None = None) -> str:
    key = callback_key(ensure_signing_key(world.settings)) if key is None else key
    return jwt.encode(claims, key, algorithm="HS256")


def _token(world: World, **override: Any) -> str:
    return _sign(world, _claims(world, **override))


def _verify(world: World, token: str) -> Any:
    return verify_callback_token(world.db, token, world.settings)


def _refused(world: World, token: str) -> None:
    """`callback_token_invalid`: one exception type, and nothing in it that says which check."""
    with pytest.raises(CallbackTokenInvalid) as raised:
        _verify(world, token)
    error = raised.value
    assert error.args == ()
    assert str(error) == ""
    assert error.__cause__ is None
    assert error.__context__ is None or error.__suppress_context__


def _callback_world(make_world: MakeWorld) -> World:
    return make_world(solve_mode="callback", produces=())


def _attempt(world: World) -> uuid.UUID:
    assert world.row.callback_jti is not None
    return world.row.callback_jti


# =============================================================== accepted


def test_a_well_formed_token_under_the_derived_key_with_a_current_binding_is_accepted(
    make_world: MakeWorld,
) -> None:
    world = _callback_world(make_world)

    verified = _verify(world, _token(world))

    assert verified.run.id == world.run.id
    assert verified.team.id == world.team.id
    assert verified.challenge.id == world.challenge.id
    assert verified.row is world.row
    assert verified.instance.id == world.instance.id


def test_the_token_provision_hands_over_is_the_token_the_verifier_accepts(
    make_world: MakeWorld,
) -> None:
    world = make_world(solve_mode="callback")
    world.run_job()
    handed = world.body()["callback"]["token"]

    verified = _verify(world, handed)

    assert (verified.team.id, verified.challenge.id) == (world.team.id, world.challenge.id)


def test_the_two_refusals_are_two_types_neither_a_kind_of_the_other() -> None:
    assert not issubclass(CallbackTokenInvalid, SolveModeMismatch)
    assert not issubclass(SolveModeMismatch, CallbackTokenInvalid)


# =============================================================== the signature and the algorithm


def test_a_token_signed_with_a_key_of_nobodys_is_refused(make_world: MakeWorld) -> None:
    world = _callback_world(make_world)

    _refused(world, _sign(world, _claims(world), key=b"f" * 32))


def test_a_token_signed_under_another_installations_derived_key_is_refused(
    make_world: MakeWorld, tmp_path: Path
) -> None:
    world = _callback_world(make_world)
    foreign = world.settings.model_copy(update={"data_dir": tmp_path / "another-installation"})

    _refused(world, _sign(world, _claims(world), key=callback_key(ensure_signing_key(foreign))))


def test_a_token_signed_with_the_session_signing_key_itself_is_refused(
    make_world: MakeWorld,
) -> None:
    world = _callback_world(make_world)

    _refused(world, _sign(world, _claims(world), key=ensure_signing_key(world.settings)))


def test_a_token_signed_with_the_csrf_key_is_refused(make_world: MakeWorld) -> None:
    world = _callback_world(make_world)

    _refused(world, _sign(world, _claims(world), key=csrf_key(ensure_signing_key(world.settings))))


def test_a_valid_token_with_its_payload_swapped_is_refused(make_world: MakeWorld) -> None:
    world = _callback_world(make_world)
    genuine = _token(world)
    other = _token(world, minigame_id="someone-elses")
    header, _, signature = genuine.split(".")
    swapped = ".".join([header, other.split(".")[1], signature])

    _refused(world, swapped)


def test_alg_none_is_refused(make_world: MakeWorld) -> None:
    world = _callback_world(make_world)

    _refused(world, jwt.encode(_claims(world), key="", algorithm="none"))


def test_an_rs256_header_is_refused(make_world: MakeWorld) -> None:
    world = _callback_world(make_world)
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )

    _refused(world, jwt.encode(_claims(world), pem, algorithm="RS256"))


@pytest.mark.filterwarnings("ignore:The HMAC key is:jwt.warnings.InsecureKeyLengthWarning")
@pytest.mark.parametrize("algorithm", ["HS384", "HS512"])
def test_another_hmac_algorithm_is_refused_even_under_the_right_key(
    make_world: MakeWorld, algorithm: str
) -> None:
    """The signature is genuine, made with the derived key: only the pinned algorithm list
    refuses it, so the verifier is shown not to read the algorithm out of the token."""
    world = _callback_world(make_world)
    key = callback_key(ensure_signing_key(world.settings))

    _refused(world, jwt.encode(_claims(world), key, algorithm=algorithm))


@pytest.mark.parametrize("token", ["", "garbage", "a.b.c"], ids=["empty", "word", "three-parts"])
def test_something_that_is_not_a_token_is_refused(make_world: MakeWorld, token: str) -> None:
    _refused(_callback_world(make_world), token)


# =============================================================== expiry and the six claims


def test_an_expired_token_is_refused(make_world: MakeWorld) -> None:
    world = _callback_world(make_world)

    _refused(world, _token(world, exp=int(time.time()) - 1))


def test_a_token_that_has_not_expired_is_accepted(make_world: MakeWorld) -> None:
    """The conditional's negative case: the expiry refuses by the clock and by nothing else."""
    world = _callback_world(make_world)

    _verify(world, _token(world, exp=int(time.time()) + 60))


@pytest.mark.parametrize("claim", CLAIMS)
def test_a_token_missing_any_one_of_the_six_claims_is_refused(
    make_world: MakeWorld, claim: str
) -> None:
    world = _callback_world(make_world)
    claims = _claims(world)
    del claims[claim]

    _refused(world, _sign(world, claims))


@pytest.mark.parametrize("claim", ["event_id", "team_id", "challenge_id", "jti"])
def test_a_claim_that_is_not_a_uuid_is_refused(make_world: MakeWorld, claim: str) -> None:
    world = _callback_world(make_world)

    _refused(world, _token(world, **{claim: "not-a-uuid"}))


@pytest.mark.parametrize("claim", ["event_id", "team_id", "challenge_id", "minigame_id", "jti"])
def test_a_claim_of_the_wrong_type_is_refused(make_world: MakeWorld, claim: str) -> None:
    world = _callback_world(make_world)

    _refused(world, _token(world, **{claim: 12345}))


# =============================================================== the binding in the database


def test_a_token_whose_event_id_names_another_run_is_refused(make_world: MakeWorld) -> None:
    """The other run is of the same definition and holds the instance, so the team's own run is
    the only thing that can refuse."""
    world = _callback_world(make_world)
    definition = world.db.get(EventDefinition, world.run.event_definition_id)
    assert definition is not None
    other = make_event_run(world.db, definition)
    make_minigame_instance(
        world.db, other, minigame_id=world.challenge.minigame_id, solve_mode=SolveMode.callback
    )

    _refused(world, _token(world, event_id=str(other.id)))


def test_a_token_whose_event_id_names_no_run_is_refused(make_world: MakeWorld) -> None:
    world = _callback_world(make_world)

    _refused(world, _token(world, event_id=str(uuid.uuid4())))


def test_a_token_whose_team_is_not_in_that_run_is_refused(make_world: MakeWorld) -> None:
    """The stranger team of another run holds a row for this challenge and this attempt."""
    world = _callback_world(make_world)
    other_run = make_event_run(world.db, make_event_definition(world.db))
    stranger = make_team(world.db, other_run)
    make_team_challenge(world.db, stranger, world.challenge, callback_jti=_attempt(world))

    _refused(world, _token(world, team_id=str(stranger.id)))


def test_a_token_whose_team_does_not_exist_is_refused(make_world: MakeWorld) -> None:
    world = _callback_world(make_world)

    _refused(world, _token(world, team_id=str(uuid.uuid4())))


def test_a_token_whose_challenge_is_not_in_the_runs_definition_is_refused(
    make_world: MakeWorld,
) -> None:
    """A challenge of another definition, played by this team in this run, on an instance of
    this run, under the attempt's `jti`: the definition is the only thing left to refuse."""
    world = _callback_world(make_world)
    foreign = make_challenge(world.db, make_event_definition(world.db), minigame_id="foreign-game")
    make_minigame_instance(
        world.db, world.run, minigame_id="foreign-game", solve_mode=SolveMode.callback
    )
    make_team_challenge(world.db, world.team, foreign, callback_jti=_attempt(world))

    _refused(world, _token(world, challenge_id=str(foreign.id), minigame_id="foreign-game"))


def test_a_token_whose_challenge_does_not_exist_is_refused(make_world: MakeWorld) -> None:
    world = _callback_world(make_world)

    _refused(world, _token(world, challenge_id=str(uuid.uuid4())))


def test_a_token_whose_minigame_is_not_the_challenges_is_refused(make_world: MakeWorld) -> None:
    """The other minigame has an instance in the run that declares `callback`: only the manifest
    id of the challenge can refuse."""
    world = _callback_world(make_world)
    make_minigame_instance(
        world.db, world.run, minigame_id="another-game", solve_mode=SolveMode.callback
    )

    _refused(world, _token(world, minigame_id="another-game"))


def test_a_token_for_a_team_with_no_row_for_the_challenge_is_refused(
    make_world: MakeWorld,
) -> None:
    world = _callback_world(make_world)
    token = _token(world)
    world.db.delete(world.row)
    world.db.commit()

    _refused(world, token)


def test_a_token_for_a_challenge_whose_minigame_has_no_instance_in_the_run_is_refused(
    make_world: MakeWorld,
) -> None:
    world = _callback_world(make_world)
    token = _token(world)
    world.db.delete(world.instance)
    world.db.commit()

    _refused(world, token)


# =============================================================== the solve mode


def test_a_valid_token_for_a_flag_challenge_is_a_solve_mode_mismatch(
    make_world: MakeWorld,
) -> None:
    world = make_world(solve_mode="flag")

    with pytest.raises(SolveModeMismatch):
        _verify(world, _token(world))


def test_the_solve_mode_is_decided_before_the_jti(make_world: MakeWorld) -> None:
    """A flag challenge's row may hold any attempt, or none: the answer is the mismatch, never
    the token-invalid a `jti` check would give."""
    world = make_world(solve_mode="flag")
    token = _token(world)
    world.row.callback_jti = None
    world.db.commit()

    with pytest.raises(SolveModeMismatch):
        _verify(world, token)


def test_the_token_is_judged_before_the_solve_mode(make_world: MakeWorld) -> None:
    """Check 1 first: a forged token for a flag challenge learns nothing of the mode."""
    world = make_world(solve_mode="flag")

    _refused(world, _sign(world, _claims(world), key=b"f" * 32))


def test_the_binding_is_judged_before_the_solve_mode(make_world: MakeWorld) -> None:
    world = make_world(solve_mode="flag")

    _refused(world, _token(world, minigame_id="another-game"))


# =============================================================== the attempt


def test_the_token_of_an_earlier_attempt_is_refused(make_world: MakeWorld) -> None:
    world = _callback_world(make_world)
    earlier = _token(world)

    world.row.callback_jti = uuid.uuid4()  # cancelled, and started again
    world.db.commit()

    _refused(world, earlier)
    _verify(world, _token(world))  # the current attempt's own token is accepted


def test_a_row_with_no_attempt_refuses_every_token(make_world: MakeWorld) -> None:
    world = _callback_world(make_world)
    token = _token(world)
    world.row.callback_jti = None
    world.db.commit()

    _refused(world, token)


# =============================================================== no token in any log line


def _forged(world: World) -> str:
    return _sign(world, _claims(world), key=b"f" * 32)


def _expired(world: World) -> str:
    return _token(world, exp=int(time.time()) - 1)


def _wrong_minigame(world: World) -> str:
    return _token(world, minigame_id="another-game")


def _earlier_attempt(world: World) -> str:
    return _token(world, jti=str(uuid.uuid4()))


def _assert_unlogged(token: str, caplog: pytest.LogCaptureFixture, operation: str) -> None:
    header, payload, signature = token.split(".")
    leaks = {"token": token, "header": header, "payload": payload, "signature": signature}
    for label, value in leaks.items():
        assert value not in caplog.text, f"the {label} reached a log line ({operation})"


@pytest.mark.parametrize(
    ("operation", "make_token", "outcome"),
    [
        ("accepted", _token, None),
        ("forged", _forged, CallbackTokenInvalid),
        ("expired", _expired, CallbackTokenInvalid),
        ("wrong-minigame", _wrong_minigame, CallbackTokenInvalid),
        ("earlier-attempt", _earlier_attempt, CallbackTokenInvalid),
    ],
)
def test_no_token_or_segment_reaches_a_log_line_in_any_verification(
    make_world: MakeWorld,
    caplog: pytest.LogCaptureFixture,
    operation: str,
    make_token: Callable[[World], str],
    outcome: type[Exception] | None,
) -> None:
    world = _callback_world(make_world)
    token = make_token(world)
    caplog.set_level(logging.DEBUG)

    if outcome is None:
        _verify(world, token)
    else:
        with pytest.raises(outcome):
            _verify(world, token)

    _assert_unlogged(token, caplog, operation)


def test_a_flag_mismatch_logs_no_token_either(
    make_world: MakeWorld, caplog: pytest.LogCaptureFixture
) -> None:
    world = make_world(solve_mode="flag")
    token = _token(world)
    caplog.set_level(logging.DEBUG)

    with pytest.raises(SolveModeMismatch):
        _verify(world, token)

    _assert_unlogged(token, caplog, "solve-mode mismatch")
