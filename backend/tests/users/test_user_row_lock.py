"""M3 Task 20, item (f): the invariant "staff hold no participations"
(data-model.md §6) is checked by three writers that each read the account and then write: the
import adds a participation to an account it has read as a `player`, the role change gives an
account it has read as holding none a staff role, and the login issues a session to an account it
has read as it was. Read without a lock, two of them overlapping both commit what the other would
have refused. Each takes the user's row `FOR UPDATE` before it reads it, so the second reads what
the first left.

Every test here has the two transactions meet on a real lock, on connections of their own (the
mechanism of `tests/runs/test_start_job.py`, in `tests/two_sessions.py`): the first is held where
it has written and not yet committed, the second is started, and PostgreSQL is asked whether the
second waits for the first. Nothing here sleeps for a time.
"""

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from gameframework.api import auth, users
from gameframework.db.models.identity import Role, User
from gameframework.db.models.identity import Session as SessionModel
from gameframework.db.models.runs import EventParticipation, RunStatus
from gameframework.services import participants, runs
from gameframework.services.passwords import hash_password

from ..conftest import make_event_run, make_participation, make_user, sign_in_directly
from ..two_sessions import WAIT_SECONDS, await_waiting, backend_of, on_sessions_of_their_own

ADMIN_PASSWORD = "Admin-Passw0rd!"
TARGET_PASSWORD = "Target-Passw0rd!"


@pytest.fixture
def db_session(fresh_install_db: Session) -> Session:
    """In place of the shared one, for every fixture these tests ask for: here everything is
    committed, as two connections must see it."""
    return fresh_install_db


@pytest.fixture
def others(db_session: Session) -> Iterator[ThreadPoolExecutor]:
    """Where the second request is made, while the test holds the first."""
    with ThreadPoolExecutor() as pool:
        yield pool


def _staff(db: Session, role: Role, password: str) -> User:
    return make_user(
        db, role=role, must_change_password=False, password_hash=hash_password(password)
    )


def _log_in_as_admin(client: TestClient, db: Session) -> User:
    admin = _staff(db, Role.admin, ADMIN_PASSWORD)
    response = client.post(
        "/api/v1/auth/login", json={"username": admin.username, "password": ADMIN_PASSWORD}
    )
    assert response.status_code == 200
    return admin


def _hold_at(
    monkeypatch: pytest.MonkeyPatch, module: Any, action: str, waited: list[bool], holds: Event
) -> None:
    """Holds the writer of `action` at its audit row, after what it wrote and before it commits,
    until somebody waits for it (or looks for one in vain), and records whether somebody did."""
    real = module.write_audit

    def write_and_stay(db: Session, **entry: object) -> object:
        if entry["action"] == action and not holds.is_set():
            holds.set()
            waited.append(await_waiting(db, backend_of(db)))
        return real(db, **entry)

    monkeypatch.setattr(module, "write_audit", write_and_stay)


def _import(client: TestClient, run_id: object, username: str) -> Callable[[], httpx.Response]:
    def post() -> httpx.Response:
        return client.post(
            f"/api/v1/runs/{run_id}/users/import", json=[{"username": username, "name": "Late"}]
        )

    return post


def test_a_role_change_waits_for_an_import_that_gives_the_account_a_participation(
    client: TestClient,
    db_session: Session,
    others: ThreadPoolExecutor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The import has added the participation to an account it read as a `player` and has not
    committed. The role change that arrives reads the participations only after the import's: it
    finds the one, and refuses (`participation_held`) a staff role for it. Unlocked, it reads none,
    and an admin that holds a participation is what commits."""
    _log_in_as_admin(client, db_session)
    target = make_user(db_session, role=Role.player)
    run = make_event_run(db_session, status=RunStatus.created)
    on_sessions_of_their_own(monkeypatch, db_session)
    holds, waited = Event(), []
    _hold_at(monkeypatch, participants, "participants_imported", waited, holds)

    imports = others.submit(_import(client, run.id, target.username))
    assert holds.wait(WAIT_SECONDS)
    promotes = others.submit(client.patch, f"/api/v1/users/{target.id}", json={"role": "admin"})

    assert imports.result(WAIT_SECONDS).status_code == 200
    answer = promotes.result(WAIT_SECONDS)
    assert (answer.status_code, answer.json().get("code")) == (409, "participation_held")
    db_session.expire_all()
    assert target.role is Role.player
    held = db_session.execute(
        select(EventParticipation).where(EventParticipation.user_id == target.id)
    )
    assert len(held.all()) == 1
    assert waited == [True], "the role change was never seen waiting for the import"


def test_an_import_waits_for_a_role_change_that_gives_the_account_a_staff_role(
    client: TestClient,
    db_session: Session,
    others: ThreadPoolExecutor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The role change has made the account a staff account and has not committed. The import that
    arrives reads the account after it, and refuses it (`staff_account`). Unlocked, it reads a
    `player` and gives it a participation."""
    _log_in_as_admin(client, db_session)
    target = make_user(db_session, role=Role.player)
    run = make_event_run(db_session, status=RunStatus.created)
    on_sessions_of_their_own(monkeypatch, db_session)
    holds, waited = Event(), []
    _hold_at(monkeypatch, users, "user_role_changed", waited, holds)

    promotes = others.submit(client.patch, f"/api/v1/users/{target.id}", json={"role": "admin"})
    assert holds.wait(WAIT_SECONDS)
    imports = others.submit(_import(client, run.id, target.username))

    assert promotes.result(WAIT_SECONDS).status_code == 200
    answer = imports.result(WAIT_SECONDS)
    assert (answer.status_code, answer.json().get("code")) == (409, "staff_account")
    db_session.expire_all()
    assert target.role is Role.admin
    assert db_session.execute(select(EventParticipation)).scalars().all() == []
    assert waited == [True], "the import was never seen waiting for the role change"


def test_a_login_waits_for_a_demotion_and_reads_the_account_it_left(
    client: TestClient,
    raw_client: TestClient,
    db_session: Session,
    others: ThreadPoolExecutor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The demotion of an admin to `player` has revoked the account's sessions and has not
    committed. The login that arrives reads the account after it: a `player` in no run's roster,
    answered where a login of one is, and no session is issued. Unlocked, it reads the admin it
    was, passes, and issues a session after the revocation that ended the others."""
    _log_in_as_admin(client, db_session)
    target = _staff(db_session, Role.admin, TARGET_PASSWORD)
    make_event_run(db_session, status=RunStatus.running)
    on_sessions_of_their_own(monkeypatch, db_session)
    holds, waited = Event(), []
    _hold_at(monkeypatch, users, "user_role_changed", waited, holds)

    def log_in() -> Any:
        csrf = raw_client.get("/api/v1/auth/csrf").json()["csrf_token"]
        return raw_client.post(
            "/api/v1/auth/login",
            json={"username": target.username, "password": TARGET_PASSWORD},
            headers={"X-CSRF-Token": csrf},
        )

    demotes = others.submit(client.patch, f"/api/v1/users/{target.id}", json={"role": "player"})
    assert holds.wait(WAIT_SECONDS)
    logs_in = others.submit(log_in)

    assert demotes.result(WAIT_SECONDS).status_code == 200
    answer = logs_in.result(WAIT_SECONDS)
    assert (answer.status_code, answer.json().get("code")) == (409, "run_not_started")
    db_session.expire_all()
    assert target.role is Role.player
    issued = db_session.execute(select(SessionModel).where(SessionModel.user_id == target.id))
    assert issued.all() == []
    assert waited == [True], "the login was never seen waiting for the demotion"


# ---------------------------------------------------------------------------
# Round 2 of the review (ruled 2026-12-18): one lock order for every write to a user's account, the
# run's row first where the write touches a run (its audit row included), then the user's row,
# `FOR NO KEY UPDATE`; and the two writes that read the account without it.
# ---------------------------------------------------------------------------

NEW_PASSWORD = "Brand-New-Passw0rd!"


def _signed_in_as(raw_client: TestClient, db: Session, user: User) -> Callable[..., httpx.Response]:
    """`raw_client` carrying a session of `user` that the test issues itself, and the call it makes
    with the CSRF token that session binds."""
    sign_in_directly(raw_client, db, user)

    def call(method: str, url: str, **kwargs: Any) -> httpx.Response:
        token = raw_client.get("/api/v1/auth/csrf").json()["csrf_token"]
        return raw_client.request(method, url, headers={"X-CSRF-Token": token}, **kwargs)

    return call


def test_a_password_change_is_not_followed_by_a_session_that_a_demotion_could_not_revoke(
    client: TestClient,
    raw_client: TestClient,
    db_session: Session,
    others: ThreadPoolExecutor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The password change has deleted the sessions the account held and is about to issue
    the one it answers with. A demotion that arrives now finds nothing to revoke when the change has
    committed in between, and the account ends the demotion holding a session. Revoking and issuing
    are one transaction under the account's row: the demotion waits, then revokes the new one."""
    _log_in_as_admin(client, db_session)
    target = _staff(db_session, Role.admin, TARGET_PASSWORD)
    changes = _signed_in_as(raw_client, db_session, target)
    on_sessions_of_their_own(monkeypatch, db_session)
    holds, waited = Event(), []
    real = auth.issue_session

    def issue_and_stay(db: Session, *args: Any, **kwargs: Any) -> Any:
        holds.set()
        waited.append(await_waiting(db, backend_of(db)))
        return real(db, *args, **kwargs)

    monkeypatch.setattr(auth, "issue_session", issue_and_stay)

    password = others.submit(
        changes,
        "POST",
        "/api/v1/auth/password",
        json={"old_password": TARGET_PASSWORD, "new_password": NEW_PASSWORD},
    )
    assert holds.wait(WAIT_SECONDS)
    demotes = others.submit(client.patch, f"/api/v1/users/{target.id}", json={"role": "player"})

    assert password.result(WAIT_SECONDS).status_code == 200
    assert demotes.result(WAIT_SECONDS).status_code == 200
    db_session.expire_all()
    assert target.role is Role.player
    held = db_session.execute(select(SessionModel).where(SessionModel.user_id == target.id))
    assert held.all() == [], "the demoted account holds a session"
    assert waited == [True], "the demotion was never seen waiting for the password change"


def test_a_password_change_whose_session_a_demotion_has_revoked_is_refused(
    client: TestClient,
    raw_client: TestClient,
    db_session: Session,
    others: ThreadPoolExecutor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The demotion has revoked the session the request stands on and has not committed.
    The request that waits for the account's row finds it gone, and is refused as any request of a
    revoked session is: no new password, no new session."""
    _log_in_as_admin(client, db_session)
    target = _staff(db_session, Role.admin, TARGET_PASSWORD)
    changes = _signed_in_as(raw_client, db_session, target)
    before = target.password_hash
    on_sessions_of_their_own(monkeypatch, db_session)
    holds, waited = Event(), []
    _hold_at(monkeypatch, users, "user_role_changed", waited, holds)

    demotes = others.submit(client.patch, f"/api/v1/users/{target.id}", json={"role": "player"})
    assert holds.wait(WAIT_SECONDS)
    password = others.submit(
        changes,
        "POST",
        "/api/v1/auth/password",
        json={"old_password": TARGET_PASSWORD, "new_password": NEW_PASSWORD},
    )

    assert demotes.result(WAIT_SECONDS).status_code == 200
    answer = password.result(WAIT_SECONDS)
    assert (answer.status_code, answer.json().get("code")) == (401, "session_invalid")
    db_session.expire_all()
    assert target.password_hash == before
    held = db_session.execute(select(SessionModel).where(SessionModel.user_id == target.id))
    assert held.all() == [], "the demoted account holds a session"
    assert waited == [True], "the password change was never seen waiting for the demotion"


@pytest.mark.parametrize("write", ["edit", "deactivate"])
def test_a_gameadmins_write_to_an_account_an_admin_has_just_promoted_is_refused(
    client: TestClient,
    raw_client: TestClient,
    db_session: Session,
    others: ThreadPoolExecutor,
    monkeypatch: pytest.MonkeyPatch,
    write: str,
) -> None:
    """A gameadmin's user write reaches participant accounts only, and the account is read
    for that under the lock the promotion holds: it waits, and reads the staff account the promotion
    leaves, answered `404` as any staff target is. Unlocked, it authorizes the player it was."""
    _log_in_as_admin(client, db_session)
    gameadmin = _staff(db_session, Role.gameadmin, TARGET_PASSWORD)
    target = make_user(db_session, role=Role.player, display_name="Before")
    writes = _signed_in_as(raw_client, db_session, gameadmin)
    on_sessions_of_their_own(monkeypatch, db_session)
    holds, waited = Event(), []
    _hold_at(monkeypatch, users, "user_role_changed", waited, holds)
    method, url, body = {
        "edit": ("PATCH", f"/api/v1/users/{target.id}", {"display_name": "After"}),
        "deactivate": ("POST", f"/api/v1/users/{target.id}/deactivate", None),
    }[write]

    promotes = others.submit(client.patch, f"/api/v1/users/{target.id}", json={"role": "admin"})
    assert holds.wait(WAIT_SECONDS)
    refused = others.submit(writes, method, url, json=body)

    assert promotes.result(WAIT_SECONDS).status_code == 200
    answer = refused.result(WAIT_SECONDS)
    assert (answer.status_code, answer.json().get("code")) == (404, "object_not_found")
    db_session.expire_all()
    assert (target.role, target.display_name, target.is_active) == (Role.admin, "Before", True)
    assert waited == [True], "the gameadmin's write was never seen waiting for the promotion"


def test_a_renewing_admin_demoted_while_waiting_for_the_target_is_refused(
    client: TestClient,
    raw_client: TestClient,
    db_session: Session,
    others: ThreadPoolExecutor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M4 Task 3, CODE-006: the caller's session renews before the route runs, and the renewal's
    commit leaves the caller's row to be read again. The gameadmin-target rule reads it under the
    target's lock: a demotion to gameadmin that commits while the deactivation waits for that lock
    is the role it reads, and the staff target answers `404`. Read before the lock, the deactivation
    goes ahead as the admin the caller no longer is. Without the renewal the role is read before the
    lock either way, so this passes only on the renewing path."""
    _log_in_as_admin(client, db_session)
    target = _staff(db_session, Role.gameadmin, TARGET_PASSWORD)
    sign_in_directly(raw_client, db_session, target)
    targets_sessions = select(SessionModel.id).where(SessionModel.user_id == target.id)
    before = db_session.scalars(targets_sessions).all()
    caller = _staff(db_session, Role.admin, ADMIN_PASSWORD)
    sign_in_directly(raw_client, db_session, caller)
    token = raw_client.get("/api/v1/auth/csrf").json()["csrf_token"]
    near_its_end = datetime.now(UTC) + timedelta(hours=1)
    db_session.execute(
        update(SessionModel)
        .where(SessionModel.user_id == caller.id)
        .values(expires_at=near_its_end)
    )
    db_session.commit()
    on_sessions_of_their_own(monkeypatch, db_session)

    with Session(db_session.get_bind()) as holds:
        holds.execute(select(User).where(User.id == target.id).with_for_update())
        deactivates = others.submit(
            raw_client.post,
            f"/api/v1/users/{target.id}/deactivate",
            headers={"X-CSRF-Token": token},
        )
        waited = await_waiting(holds, backend_of(holds))
        demotes = client.patch(f"/api/v1/users/{caller.id}", json={"role": "gameadmin"})
        holds.rollback()

    assert demotes.status_code == 200
    answer = deactivates.result(WAIT_SECONDS)
    assert (answer.status_code, answer.json().get("code")) == (404, "object_not_found")
    db_session.expire_all()
    assert (caller.role, target.is_active) == (Role.gameadmin, True)
    assert before != []
    assert db_session.scalars(targets_sessions).all() == before
    assert waited, "the deactivation was never seen waiting for the target's row"


def test_a_participant_write_and_an_import_into_the_same_run_do_not_wait_for_each_other(
    client: TestClient,
    db_session: Session,
    others: ThreadPoolExecutor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The audit row of a write to a participant refers to the run, and the import holds
    the run's row while it waits for the account's. Whoever takes the account's row first and the
    run's second waits for the other for ever, and PostgreSQL ends one of them. The run's row comes
    first for both: the import waits for the write, and then refuses the participant it finds."""
    _log_in_as_admin(client, db_session)
    run = make_event_run(db_session, status=RunStatus.created)
    target = make_user(db_session, role=Role.player)
    make_participation(db_session, user=target, run=run)
    on_sessions_of_their_own(monkeypatch, db_session)
    holds, waited = Event(), []
    _hold_at(monkeypatch, users, "user_deactivated", waited, holds)

    deactivates = others.submit(client.post, f"/api/v1/users/{target.id}/deactivate")
    assert holds.wait(WAIT_SECONDS)
    imports = others.submit(_import(client, run.id, target.username))

    assert deactivates.result(WAIT_SECONDS).status_code == 200
    answer = imports.result(WAIT_SECONDS)
    assert (answer.status_code, answer.json().get("code")) == (409, "duplicate_participation")
    assert waited == [True], "the import was never seen waiting for the write"


def test_a_participant_write_holds_nothing_when_it_goes_for_the_run(
    client: TestClient,
    db_session: Session,
    others: ThreadPoolExecutor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The order itself. The write is held where it is about to take the run's row. It
    holds the account's row there if it took it first, and the import that takes the run's row in
    the meantime waits for it, while the write waits for the import: PostgreSQL ends one of them.
    The run's row is the first it takes, so it holds nothing, and the import passes."""
    _log_in_as_admin(client, db_session)
    run = make_event_run(db_session, status=RunStatus.created)
    target = make_user(db_session, role=Role.player)
    make_participation(db_session, user=target, run=run)
    on_sessions_of_their_own(monkeypatch, db_session)
    holds = Event()
    real = runs.lock_run

    def stay_before_the_run(db: Session, run_id: object) -> object:
        if not holds.is_set():
            holds.set()
            await_waiting(db, backend_of(db))
        return real(db, run_id)  # type: ignore[arg-type]

    monkeypatch.setattr(runs, "lock_run", stay_before_the_run)

    deactivates = others.submit(client.post, f"/api/v1/users/{target.id}/deactivate")
    assert holds.wait(WAIT_SECONDS)
    imports = others.submit(_import(client, run.id, target.username))

    answer = imports.result(WAIT_SECONDS)
    assert (answer.status_code, answer.json().get("code")) == (409, "duplicate_participation")
    assert deactivates.result(WAIT_SECONDS).status_code == 200


def test_two_admins_changing_each_others_roles_do_not_wait_for_each_other(
    client: TestClient,
    raw_client: TestClient,
    db_session: Session,
    others: ThreadPoolExecutor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each role change holds its target's row and writes an audit row that refers to its
    actor's, which the other holds. `FOR NO KEY UPDATE` serializes the writers of an account and
    lets a row refer to it, so neither waits: both succeed. Both are held where they hold their
    target and have not written, so that neither can finish first."""
    first = _log_in_as_admin(client, db_session)
    second = _staff(db_session, Role.admin, TARGET_PASSWORD)
    second_changes = _signed_in_as(raw_client, db_session, second)
    on_sessions_of_their_own(monkeypatch, db_session)
    both_hold = Barrier(2)
    real = users.write_audit

    def write_when_both_hold(db: Session, **entry: Any) -> object:
        if entry["action"] == "user_role_changed":
            both_hold.wait(WAIT_SECONDS)
        return real(db, **entry)

    monkeypatch.setattr(users, "write_audit", write_when_both_hold)

    changes_second = others.submit(
        client.patch, f"/api/v1/users/{second.id}", json={"role": "gameadmin"}
    )
    changes_first = others.submit(
        second_changes, "PATCH", f"/api/v1/users/{first.id}", json={"role": "gameadmin"}
    )

    assert changes_second.result(WAIT_SECONDS).status_code == 200
    assert changes_first.result(WAIT_SECONDS).status_code == 200
    db_session.expire_all()
    assert (first.role, second.role) == (Role.gameadmin, Role.gameadmin)
