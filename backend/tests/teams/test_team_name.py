"""The bound on a team's name (data-model.md §3.11, api-surface.md §2.5; M4 Task 18): trimmed, then
1 to 64 characters and no control character, else `422 request_invalid` naming `body.name`, where a
team is created (`POST /runs/{id}/teams`) and where it is renamed (`PATCH /teams/{id}`) alike.
"""

import uuid

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from gameframework.db.models.feedback import AuditLog
from gameframework.db.models.identity import Role
from gameframework.db.models.runs import EventRun, RunStatus, Team
from gameframework.services.passwords import hash_password

from ..conftest import make_event_run, make_participation, make_team, make_user

ADMIN_PASSWORD = "Admin-Passw0rd!"

REFUSED = {
    "empty": "",
    "only-whitespace": " \t\n ",
    "65-characters": "n" * 65,
    "65-characters-inside-padding": f"  {'n' * 65}  ",
    "nul": "Horn\x00usser",
    "newline-inside": "Horn\nusser",
    "tab-inside": "Horn\tusser",
    "delete": "Horn\x7fusser",
    "c1-control": "Horn\x9fusser",
}

ACCEPTED = {
    "one-character": ("n", "n"),
    "64-characters": ("n" * 64, "n" * 64),
    "64-characters-inside-padding": (f"  {'n' * 64}\t\n", "n" * 64),
    "64-characters-beyond-ascii": ("é" * 64, "é" * 64),
    "inner-space-and-markup": (" Les <b>Hérissons</b> 🦔 ", "Les <b>Hérissons</b> 🦔"),
}


def _admin_and_run(client: TestClient, db_session: Session) -> EventRun:
    admin = make_user(
        db_session,
        role=Role.admin,
        must_change_password=False,
        password_hash=hash_password(ADMIN_PASSWORD),
    )
    response = client.post(
        "/api/v1/auth/login", json={"username": admin.username, "password": ADMIN_PASSWORD}
    )
    assert response.status_code == 200
    return make_event_run(db_session, status=RunStatus.created)


def _create(client: TestClient, db_session: Session, run: EventRun, name: str) -> httpx.Response:
    member = make_user(db_session)
    make_participation(db_session, user=member, run=run)
    return client.post(
        f"/api/v1/runs/{run.id}/teams",
        json={"name": name, "member_user_ids": [str(member.id)], "captain_user_id": str(member.id)},
    )


def _stored_names(db_session: Session, run_id: uuid.UUID) -> list[str]:
    db_session.expire_all()
    return list(db_session.execute(select(Team.name).where(Team.event_run_id == run_id)).scalars())


def _assert_refused(response: httpx.Response, submitted: str) -> None:
    assert response.status_code == 422, response.text
    body = response.json()
    assert body["code"] == "request_invalid"
    assert [entry["field"] for entry in body["fields"]] == ["body.name"]
    if submitted.strip():
        assert submitted.strip() not in response.text


@pytest.mark.parametrize("name", REFUSED.values(), ids=REFUSED.keys())
def test_a_team_is_not_created_under_a_name_outside_the_bound(
    client: TestClient, db_session: Session, name: str
) -> None:
    run = _admin_and_run(client, db_session)

    response = _create(client, db_session, run, name)

    _assert_refused(response, name)
    assert _stored_names(db_session, run.id) == []
    audit = select(AuditLog).where(
        AuditLog.event_run_id == run.id, AuditLog.action == "team_created"
    )
    assert db_session.execute(audit).scalars().all() == []


@pytest.mark.parametrize("name", REFUSED.values(), ids=REFUSED.keys())
def test_a_team_is_not_renamed_to_a_name_outside_the_bound(
    client: TestClient, db_session: Session, name: str
) -> None:
    run = _admin_and_run(client, db_session)
    team = make_team(db_session, run=run, name="Before")

    response = client.patch(f"/api/v1/teams/{team.id}", json={"name": name})

    _assert_refused(response, name)
    assert _stored_names(db_session, run.id) == ["Before"]


@pytest.mark.parametrize(("name", "stored"), ACCEPTED.values(), ids=ACCEPTED.keys())
def test_a_team_is_created_under_its_trimmed_name(
    client: TestClient, db_session: Session, name: str, stored: str
) -> None:
    run = _admin_and_run(client, db_session)

    response = _create(client, db_session, run, name)

    assert response.status_code == 200, response.text
    assert response.json()["name"] == stored
    assert _stored_names(db_session, run.id) == [stored]


@pytest.mark.parametrize(("name", "stored"), ACCEPTED.values(), ids=ACCEPTED.keys())
def test_a_team_is_renamed_to_the_trimmed_name(
    client: TestClient, db_session: Session, name: str, stored: str
) -> None:
    run = _admin_and_run(client, db_session)
    team = make_team(db_session, run=run, name="Before")

    response = client.patch(f"/api/v1/teams/{team.id}", json={"name": name})

    assert response.status_code == 200, response.text
    assert response.json()["name"] == stored
    assert _stored_names(db_session, run.id) == [stored]
