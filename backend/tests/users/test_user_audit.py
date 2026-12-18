"""M3 Task 20, PR 4 review, CODE-013: api-surface.md §2.17's rule says of a staff route that changes
another person's data that it is audited, and its users row says `PATCH /users/{id}` and
`POST /users/{id}/deactivate` are, a change of `role` among them (`installation` scope as ever),
and the two reads are not.

The scope of the other two is the scope of what staff do to a participant, `participant`
(data-model.md §3.23): the row carries the run the participant is in, the participant's current
run (§2.6), and is deleted with it. An account that no run owns, a staff account or a player in no
roster, has no run to carry, and the schema ties `installation` to exactly that.
"""

from collections.abc import Callable

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from gameframework.db.models.feedback import AuditLog, AuditScope
from gameframework.db.models.identity import Role, User
from gameframework.db.models.runs import RunStatus
from gameframework.services.passwords import hash_password

from ..conftest import make_event_run, make_participation, make_user

ADMIN_PASSWORD = "Admin-Passw0rd!"


def _log_in_as_admin(client: TestClient, db: Session) -> User:
    admin = make_user(
        db,
        role=Role.admin,
        must_change_password=False,
        password_hash=hash_password(ADMIN_PASSWORD),
    )
    response = client.post(
        "/api/v1/auth/login", json={"username": admin.username, "password": ADMIN_PASSWORD}
    )
    assert response.status_code == 200
    return admin


def _rows(db: Session, action: str) -> list[AuditLog]:
    return list(db.execute(select(AuditLog).where(AuditLog.action == action)).scalars().all())


def _edit(client: TestClient, user: User) -> httpx.Response:
    return client.patch(
        f"/api/v1/users/{user.id}", json={"display_name": "Renamed", "email": "r@example.com"}
    )


def _deactivate(client: TestClient, user: User) -> httpx.Response:
    return client.post(f"/api/v1/users/{user.id}/deactivate")


Write = Callable[[TestClient, User], httpx.Response]

WRITES = [
    pytest.param(_edit, "user_edited", {"fields": ["display_name", "email"]}, id="edit"),
    pytest.param(_deactivate, "user_deactivated", {}, id="deactivate"),
]


@pytest.mark.parametrize(("write", "action", "details"), WRITES)
def test_a_write_to_a_participant_is_audited_in_the_run_the_participant_is_in(
    client: TestClient, db_session: Session, write: Write, action: str, details: dict[str, object]
) -> None:
    """A participant's account is what the destruction job removes with the run, so the row that
    says what was done to it goes with the run: `participant` scope, and the run's id. Of two
    participations the current one is meant (§2.6): the running run's, not the finished one's."""
    admin = _log_in_as_admin(client, db_session)
    target = make_user(db_session, role=Role.player)
    make_participation(
        db_session, user=target, run=make_event_run(db_session, status=RunStatus.finished)
    )
    current = make_event_run(db_session, status=RunStatus.running)
    make_participation(db_session, user=target, run=current)

    response = write(client, target)

    assert response.status_code == 200, response.text
    [row] = _rows(db_session, action)
    assert (row.scope, row.event_run_id) == (AuditScope.participant, current.id)
    assert (row.actor_user_id, row.target_type, row.target_id) == (admin.id, "user", target.id)
    assert row.details == details


@pytest.mark.parametrize(("write", "action", "details"), WRITES)
@pytest.mark.parametrize("held", ["staff", "no_participation"])
def test_a_write_to_an_account_no_run_owns_is_audited_in_installation_scope(
    client: TestClient,
    db_session: Session,
    write: Write,
    action: str,
    details: dict[str, object],
    held: str,
) -> None:
    """A staff account belongs to no run, and neither does a player in no roster: the row has no
    run to carry, and is kept like the other rows of what happens to the installation's accounts."""
    _log_in_as_admin(client, db_session)
    target = make_user(db_session, role=Role.gameadmin if held == "staff" else Role.player)
    make_event_run(db_session, status=RunStatus.running)

    response = write(client, target)

    assert response.status_code == 200, response.text
    [row] = _rows(db_session, action)
    assert (row.scope, row.event_run_id) == (AuditScope.installation, None)
    assert row.target_id == target.id
    assert row.details == details


def test_an_edit_that_changes_a_role_and_a_name_writes_the_role_row_and_the_edit_row(
    client: TestClient, db_session: Session
) -> None:
    """The role row is the one it always was, `installation`, naming the new role; the edit row is
    the other fields'. A name is not in either: the row says what was changed, not to what."""
    _log_in_as_admin(client, db_session)
    target = make_user(db_session, role=Role.player)

    response = client.patch(
        f"/api/v1/users/{target.id}", json={"role": "gameadmin", "display_name": "Renamed"}
    )

    assert response.status_code == 200, response.text
    [role_row] = _rows(db_session, "user_role_changed")
    assert (role_row.scope, role_row.event_run_id) == (AuditScope.installation, None)
    assert role_row.details == {"new_role": "gameadmin"}
    [edit_row] = _rows(db_session, "user_edited")
    assert edit_row.details == {"fields": ["display_name"]}


def test_an_edit_that_changes_nothing_writes_no_row(
    client: TestClient, db_session: Session
) -> None:
    """The control of the rows above: it is a field that was sent that is audited, and not the
    call. The role sent is the account's own."""
    _log_in_as_admin(client, db_session)
    target = make_user(db_session, role=Role.player)

    first = client.patch(f"/api/v1/users/{target.id}", json={})
    second = client.patch(f"/api/v1/users/{target.id}", json={"role": "player"})

    assert (first.status_code, second.status_code) == (200, 200)
    assert _rows(db_session, "user_edited") == []
    assert _rows(db_session, "user_role_changed") == []


def test_the_two_reads_write_no_audit_row(client: TestClient, db_session: Session) -> None:
    """§2.17's users row: "— for the two reads". Listing and reading the accounts is not the
    export, which is the one audited read."""
    _log_in_as_admin(client, db_session)
    target = make_user(db_session, role=Role.player)
    before = db_session.execute(select(AuditLog.id)).all()

    listed = client.get("/api/v1/users")
    read = client.get(f"/api/v1/users/{target.id}")

    assert (listed.status_code, read.status_code) == (200, 200)
    assert db_session.execute(select(AuditLog.id)).all() == before
