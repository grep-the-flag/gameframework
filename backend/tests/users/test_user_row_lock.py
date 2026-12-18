"""M3 Task 20, PR 4 review, CODE-010 and CODE-011: the invariant "staff hold no participations"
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
from threading import Event
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from gameframework.api import users
from gameframework.db.models.identity import Role, User
from gameframework.db.models.identity import Session as SessionModel
from gameframework.db.models.runs import EventParticipation, RunStatus
from gameframework.services import participants
from gameframework.services.passwords import hash_password

from ..conftest import make_event_run, make_user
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
