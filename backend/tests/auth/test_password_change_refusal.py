"""M4 Task 15, the backend step (M4-Plan-Findings.md, "Task 15, ruled at its section review",
PLAN-T15-001, 015, 020; api-surface.md §2.2, the `POST /auth/password` row).

`POST /auth/password` refuses a `new_password` that is empty, or that verifies against the account's
current password (the username, at a participant's first change), with `422 request_invalid` and
one field entry naming `body.new_password`. Nothing changes. The check runs after the old password
is verified and before the whole OTP block, the source check included, so that a refusal neither
consumes the OTP nor registers a failure, and a wrong old password stays `401 invalid_credentials`.
No other rule on a password is made here.

What "nothing changes" is read over: the password hash, `must_change_password`, the OTP's hash,
expiry and consumption, the source's failure counter, and the session, which stays valid and is
still renewed near its end (Task 3).
"""

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from gameframework.db.models.identity import BlockedAddress, Role, User
from gameframework.db.models.identity import Session as SessionModel
from gameframework.db.models.runs import RunStatus
from gameframework.services.passwords import hash_password

from ..conftest import make_event_run, make_participation, make_team, make_user

PASSWORD = "/api/v1/auth/password"
SOURCE = "127.0.0.1/32"
OTP = "ABCDEFGH"
WRONG_OTP = "WRONGCOD"
FRESH = "A-Fresh-Passw0rd!"
SESSION_COOKIE = "__Secure-gf_session"

# The two refused values: the empty one, and the one that verifies against the current password.
REFUSED = ["empty", "unchanged"]


def _refused_value(kind: str, current: str) -> str:
    return "" if kind == "empty" else current


def _staff(db_session: Session, *, initial: str) -> User:
    """A member of staff whose admin-set initial password is not the username."""
    return make_user(
        db_session,
        username=f"staff-{uuid.uuid4().hex[:8]}",
        role=Role.admin,
        must_change_password=True,
        password_hash=hash_password(initial),
    )


def _captain(db_session: Session) -> User:
    run = make_event_run(db_session, status=RunStatus.running)
    username = f"captain-{uuid.uuid4().hex[:8]}"
    user = make_user(
        db_session,
        username=username,
        role=Role.player,
        must_change_password=True,
        password_hash=hash_password(username),
    )
    participation = make_participation(db_session, user=user, run=run)
    team = make_team(db_session, run=run, captain=user)
    participation.team_id = team.id
    db_session.add(participation)
    db_session.commit()
    return user


def _player_with_otp(db_session: Session) -> User:
    run = make_event_run(db_session, status=RunStatus.running)
    username = f"player-{uuid.uuid4().hex[:8]}"
    user = make_user(
        db_session,
        username=username,
        role=Role.player,
        must_change_password=True,
        password_hash=hash_password(username),
        otp_hash=hash_password(OTP),
        otp_expires_at=datetime.now(UTC) + timedelta(minutes=5),
        otp_consumed_at=None,
    )
    make_participation(db_session, user=user, run=run)
    return user


def _log_in(client: TestClient, username: str, password: str) -> None:
    response = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


def _state(db_session: Session, user: User) -> tuple[object, ...]:
    """What a refusal must leave as it was."""
    db_session.expire_all()
    row = db_session.get(User, user.id)
    assert row is not None
    counter = db_session.execute(
        select(BlockedAddress.failed_attempts, BlockedAddress.blocked_at).where(
            BlockedAddress.address == SOURCE
        )
    ).first()
    sessions = sorted(
        str(sid)
        for sid in db_session.execute(
            select(SessionModel.id).where(SessionModel.user_id == user.id)
        ).scalars()
    )
    return (
        row.password_hash,
        row.must_change_password,
        row.otp_hash,
        row.otp_expires_at,
        row.otp_consumed_at,
        None if counter is None else tuple(counter),
        sessions,
    )


def _assert_refused(response: httpx.Response, bad: str) -> None:
    assert response.status_code == 422, response.text
    body = response.json()
    assert body["code"] == "request_invalid"
    assert [entry["field"] for entry in body["fields"]] == ["body.new_password"]
    if bad:
        assert bad not in response.text


@pytest.mark.parametrize("kind", REFUSED)
def test_a_captains_first_change_refuses_an_empty_or_the_username_and_changes_nothing(
    client: TestClient, db_session: Session, kind: str
) -> None:
    user = _captain(db_session)
    _log_in(client, user.username, user.username)
    before = _state(db_session, user)

    response = client.post(
        PASSWORD,
        json={"old_password": user.username, "new_password": _refused_value(kind, user.username)},
    )

    _assert_refused(response, _refused_value(kind, user.username))
    assert _state(db_session, user) == before
    # The session is still the restricted one it was, and the change still goes through.
    assert client.get("/api/v1/auth/session").json()["must_change_password"] is True
    control = client.post(PASSWORD, json={"old_password": user.username, "new_password": FRESH})
    assert control.status_code == 200, control.text


@pytest.mark.parametrize("kind", REFUSED)
def test_a_staff_members_current_password_is_the_one_compared_not_their_username(
    client: TestClient, db_session: Session, kind: str
) -> None:
    initial = "Handed-Over-By-An-Admin-1"
    user = _staff(db_session, initial=initial)
    _log_in(client, user.username, initial)
    before = _state(db_session, user)

    response = client.post(
        PASSWORD,
        json={"old_password": initial, "new_password": _refused_value(kind, initial)},
    )

    _assert_refused(response, _refused_value(kind, initial))
    assert _state(db_session, user) == before
    # The username is not this account's current password, so it is an acceptable new one.
    control = client.post(PASSWORD, json={"old_password": initial, "new_password": user.username})
    assert control.status_code == 200, control.text


@pytest.mark.parametrize("kind", REFUSED)
def test_a_players_activation_refused_keeps_the_otp_usable(
    client: TestClient, db_session: Session, kind: str
) -> None:
    user = _player_with_otp(db_session)
    _log_in(client, user.username, user.username)
    before = _state(db_session, user)

    response = client.post(
        PASSWORD,
        json={
            "old_password": user.username,
            "otp": OTP,
            "new_password": _refused_value(kind, user.username),
        },
    )

    _assert_refused(response, _refused_value(kind, user.username))
    assert _state(db_session, user) == before
    db_session.refresh(user)
    assert user.otp_consumed_at is None
    assert user.must_change_password is True
    # The same code, once, with a value that is a change: the activation completes.
    control = client.post(
        PASSWORD, json={"old_password": user.username, "otp": OTP, "new_password": FRESH}
    )
    assert control.status_code == 200, control.text
    db_session.refresh(user)
    assert user.otp_consumed_at is not None
    assert user.must_change_password is False


@pytest.mark.parametrize("kind", REFUSED)
def test_a_wrong_old_password_is_still_invalid_credentials(
    client: TestClient, db_session: Session, kind: str
) -> None:
    initial = "Handed-Over-By-An-Admin-2"
    user = _staff(db_session, initial=initial)
    _log_in(client, user.username, initial)
    before = _state(db_session, user)

    response = client.post(
        PASSWORD,
        json={"old_password": "not-the-password", "new_password": _refused_value(kind, initial)},
    )

    assert response.status_code == 401
    assert response.json()["code"] == "invalid_credentials"
    assert _state(db_session, user) == before


@pytest.mark.parametrize("kind", REFUSED)
def test_an_invalid_code_with_a_refused_value_is_the_refusal_and_the_counter_stays(
    client: TestClient, db_session: Session, kind: str
) -> None:
    user = _player_with_otp(db_session)
    _log_in(client, user.username, user.username)
    db_session.add(
        BlockedAddress(address=SOURCE, failed_attempts=3, last_attempt_at=datetime.now(UTC))
    )
    db_session.commit()
    before = _state(db_session, user)

    response = client.post(
        PASSWORD,
        json={
            "old_password": user.username,
            "otp": WRONG_OTP,
            "new_password": _refused_value(kind, user.username),
        },
    )

    _assert_refused(response, _refused_value(kind, user.username))
    after = _state(db_session, user)
    assert after == before
    assert after[5] == (3, None)
    # The control: with an acceptable value the same wrong code is the failure, and it is counted.
    control = client.post(
        PASSWORD, json={"old_password": user.username, "otp": WRONG_OTP, "new_password": FRESH}
    )
    assert control.status_code == 403
    assert control.json()["code"] == "otp_invalid"
    assert _state(db_session, user)[5] == (4, None)


@pytest.mark.parametrize("kind", REFUSED)
def test_a_blocked_source_is_refused_the_value_first_and_the_block_after(
    client: TestClient, db_session: Session, kind: str
) -> None:
    user = _player_with_otp(db_session)
    _log_in(client, user.username, user.username)
    now = datetime.now(UTC)
    db_session.add(
        BlockedAddress(
            address=SOURCE,
            failed_attempts=5,
            blocked_at=now,
            expires_at=now + timedelta(minutes=15),
            last_attempt_at=now,
        )
    )
    db_session.commit()
    before = _state(db_session, user)

    response = client.post(
        PASSWORD,
        json={
            "old_password": user.username,
            "otp": WRONG_OTP,
            "new_password": _refused_value(kind, user.username),
        },
    )

    _assert_refused(response, _refused_value(kind, user.username))
    assert _state(db_session, user) == before
    # The control: an acceptable value on the same blocked source is the block's own answer.
    control = client.post(
        PASSWORD, json={"old_password": user.username, "otp": WRONG_OTP, "new_password": FRESH}
    )
    assert control.status_code == 429
    assert control.json()["code"] == "source_blocked"
    assert "Retry-After" in control.headers
    assert _state(db_session, user) == before


def test_a_refusal_near_the_end_of_a_session_is_still_renewed(
    client: TestClient, db_session: Session
) -> None:
    initial = "Handed-Over-By-An-Admin-3"
    user = _staff(db_session, initial=initial)
    _log_in(client, user.username, initial)
    row = db_session.execute(
        select(SessionModel).where(SessionModel.user_id == user.id)
    ).scalar_one()
    old_expiry = datetime.now(UTC) + timedelta(hours=1)
    row.expires_at = old_expiry
    db_session.commit()

    response = client.post(PASSWORD, json={"old_password": initial, "new_password": ""})

    assert response.status_code == 422
    assert any(
        header.startswith(f"{SESSION_COOKIE}=")
        for header in response.headers.get_list("set-cookie")
    )
    db_session.expire_all()
    renewed = db_session.get(SessionModel, row.id)
    assert renewed is not None
    assert renewed.expires_at > old_expiry + timedelta(hours=5)
