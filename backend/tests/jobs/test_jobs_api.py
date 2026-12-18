"""M3 Task 2 Step 4 — `GET /jobs` and `POST /jobs/{id}/retry`
(api-surface.md §2.8, ADR-0020).

Staff only by §2.8's Roles column. (§2.17 has no row for either route, so
`tests/authz/matrix.py` — transcribed from §2.17 — generates nothing for them;
the role gate is bound here.)

Every conditional rule carries its negative case: a dead row whose key no live
job holds *is* retried, a live row under a different type or key does not
block, and a refused retry changes and audits nothing.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from gameframework.api import jobs as jobs_api
from gameframework.db.models.feedback import AuditLog, AuditScope
from gameframework.db.models.identity import Role, User
from gameframework.db.models.infrastructure import Job, JobState
from gameframework.services import jobs
from gameframework.services.passwords import hash_password

from ..conftest import make_job, make_login_participation, make_user

PASSWORD = "Staff-Passw0rd!"
STAFF = [Role.admin, Role.gameadmin]


def _login_as(client: TestClient, db: Session, role: Role) -> User:
    user = make_user(
        db, role=role, must_change_password=False, password_hash=hash_password(PASSWORD)
    )
    if role is Role.player:
        # Logged in only to be refused: a player that belongs to no run cannot log in
        # (api-surface.md §2.2, M3 Task 20, item (f)), so this one belongs to a finished run.
        make_login_participation(db, user)
    response = client.post(
        "/api/v1/auth/login", json={"username": user.username, "password": PASSWORD}
    )
    assert response.status_code == 200, response.text
    return user


def _ids(body: dict[str, Any]) -> set[str]:
    return {item["id"] for item in body["items"]}


def _retry_audits(db: Session) -> list[AuditLog]:
    return list(db.execute(select(AuditLog).where(AuditLog.action == "job_retried")).scalars())


def _count_with_key(db: Session, job_type: str, business_key: str) -> int:
    return db.execute(
        select(func.count())
        .select_from(Job)
        .where(Job.job_type == job_type, Job.business_key == business_key)
    ).scalar_one()


# --------------------------------------------------------------------------
# who may call
# --------------------------------------------------------------------------


@pytest.mark.parametrize("role", STAFF)
def test_staff_may_list_jobs(client: TestClient, db_session: Session, role: Role) -> None:
    _login_as(client, db_session, role)

    response = client.get("/api/v1/jobs")

    assert response.status_code == 200
    assert response.json()["items"] == []
    assert response.json()["next_cursor"] is None


def test_a_player_is_refused_both_routes_role_denied(
    client: TestClient, db_session: Session
) -> None:
    _login_as(client, db_session, Role.player)
    dead = make_job(db_session, state=JobState.dead)

    listed = client.get("/api/v1/jobs")
    retried = client.post(f"/api/v1/jobs/{dead.id}/retry")

    assert (listed.status_code, listed.json()["code"]) == (403, "role_denied")
    assert (retried.status_code, retried.json()["code"]) == (403, "role_denied")
    db_session.refresh(dead)
    assert dead.state is JobState.dead


def test_an_unauthenticated_caller_is_refused_both_routes(client: TestClient) -> None:
    listed = client.get("/api/v1/jobs")
    retried = client.post(f"/api/v1/jobs/{uuid.uuid4()}/retry")

    assert (listed.status_code, listed.json()["code"]) == (401, "session_required")
    assert retried.status_code == 401


# --------------------------------------------------------------------------
# GET /jobs
# --------------------------------------------------------------------------


def test_a_job_is_listed_with_its_state_attempts_next_retry_and_last_error(
    client: TestClient, db_session: Session
) -> None:
    _login_as(client, db_session, Role.admin)
    due = datetime.now(UTC) + timedelta(seconds=30)
    job = make_job(
        db_session,
        job_type="provision",
        business_key="mini:team-1",
        payload={"team_id": "t-1"},
        state=JobState.pending,
        attempts=2,
        next_attempt_at=due,
        last_error="RuntimeError: agent unreachable",
    )

    body = client.get("/api/v1/jobs").json()

    (item,) = body["items"]
    assert item["id"] == str(job.id)
    assert item["job_type"] == "provision"
    assert item["business_key"] == "mini:team-1"
    assert item["state"] == "pending"
    assert item["attempts"] == 2
    assert item["max_attempts"] == jobs.max_attempts("provision")
    assert datetime.fromisoformat(item["next_attempt_at"]) == due
    assert item["lease_owner"] is None
    assert item["lease_expires_at"] is None
    assert item["last_error"] == "RuntimeError: agent unreachable"
    assert datetime.fromisoformat(item["created_at"]).tzinfo is not None
    # A payload holds ids for the handler, not for the operator's table.
    assert "payload" not in item


def test_the_list_filters_by_type_and_by_state(client: TestClient, db_session: Session) -> None:
    _login_as(client, db_session, Role.admin)
    provision_pending = make_job(db_session, job_type="provision", state=JobState.pending)
    provision_dead = make_job(db_session, job_type="provision", state=JobState.dead)
    teardown_dead = make_job(db_session, job_type="teardown", state=JobState.dead)
    teardown_pending = make_job(db_session, job_type="teardown", state=JobState.pending)

    def listed(query: str) -> set[str]:
        response = client.get(f"/api/v1/jobs{query}")
        assert response.status_code == 200
        return _ids(response.json())

    assert listed("?state=dead") == {str(provision_dead.id), str(teardown_dead.id)}
    assert listed("?job_type=provision") == {str(provision_pending.id), str(provision_dead.id)}
    assert listed("?job_type=provision&state=dead") == {str(provision_dead.id)}
    assert listed("?job_type=nonexistent") == set()
    assert listed("") == {
        str(job.id) for job in (provision_pending, provision_dead, teardown_dead, teardown_pending)
    }


def test_an_unknown_state_filter_is_refused_as_an_invalid_request(
    client: TestClient, db_session: Session
) -> None:
    _login_as(client, db_session, Role.admin)

    response = client.get("/api/v1/jobs?state=bogus")

    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "request_invalid"
    assert any(entry["field"] == "query.state" for entry in body["fields"])


def test_the_list_is_cursor_paginated_and_the_filter_holds_across_pages(
    client: TestClient, db_session: Session
) -> None:
    _login_as(client, db_session, Role.admin)
    dead = {str(make_job(db_session, state=JobState.dead).id) for _ in range(5)}
    for _ in range(3):
        make_job(db_session, state=JobState.pending)

    seen: list[str] = []
    cursor: str | None = None
    pages = 0
    while True:
        query = "?state=dead&limit=2" + (f"&cursor={cursor}" if cursor else "")
        body = client.get(f"/api/v1/jobs{query}").json()
        assert len(body["items"]) <= 2
        seen.extend(item["id"] for item in body["items"])
        pages += 1
        assert pages <= 5, "the cursor is not advancing"
        cursor = body["next_cursor"]
        if cursor is None:
            break

    assert pages == 3
    assert len(seen) == len(set(seen)) == 5
    assert set(seen) == dead
    assert seen == sorted(seen)


@pytest.mark.parametrize("limit", [0, 201])
def test_the_page_size_is_bounded(client: TestClient, db_session: Session, limit: int) -> None:
    _login_as(client, db_session, Role.admin)

    response = client.get(f"/api/v1/jobs?limit={limit}")

    assert response.status_code == 422
    assert any(entry["field"] == "query.limit" for entry in response.json()["fields"])


def test_the_response_carries_the_operating_constants_the_runner_uses(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _login_as(client, db_session, Role.admin)
    monkeypatch.setitem(jobs.MAX_ATTEMPTS, "provision", 7)
    make_job(db_session, job_type="provision")
    make_job(db_session, job_type="teardown")

    body = client.get("/api/v1/jobs").json()

    assert body["operating"] == {
        "poll_interval_seconds": 1,
        "lease_seconds": 60,
        "backoff": {"base_seconds": 1, "factor": 2, "cap_seconds": 60},
        "max_attempts": {"default": 5, "by_type": {"provision": 7, "start": 8, "finish": 8}},
    }
    by_type = {item["job_type"]: item["max_attempts"] for item in body["items"]}
    assert by_type == {"provision": 7, "teardown": 5}


def test_the_constants_shown_are_read_from_the_runners_module_not_copied(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One place: change the runner's constant and the endpoint follows."""
    _login_as(client, db_session, Role.admin)
    monkeypatch.setattr(jobs, "POLL_INTERVAL_SECONDS", 3)
    monkeypatch.setattr(jobs, "LEASE_SECONDS", 90)
    monkeypatch.setattr(jobs, "BACKOFF_BASE_SECONDS", 2)
    monkeypatch.setattr(jobs, "BACKOFF_FACTOR", 3)
    monkeypatch.setattr(jobs, "BACKOFF_CAP_SECONDS", 120)
    monkeypatch.setattr(jobs, "DEFAULT_MAX_ATTEMPTS", 9)

    operating = client.get("/api/v1/jobs").json()["operating"]

    assert operating == {
        "poll_interval_seconds": 3,
        "lease_seconds": 90,
        "backoff": {"base_seconds": 2, "factor": 3, "cap_seconds": 120},
        "max_attempts": {"default": 9, "by_type": {"provision": 5, "start": 8, "finish": 8}},
    }


# --------------------------------------------------------------------------
# POST /jobs/{id}/retry
# --------------------------------------------------------------------------


def test_retrying_a_dead_job_puts_the_same_row_back_to_pending_due_now(
    client: TestClient, db_session: Session
) -> None:
    _login_as(client, db_session, Role.admin)
    long_ago = datetime.now(UTC) - timedelta(hours=1)
    dead = make_job(
        db_session,
        job_type="provision",
        business_key="mini:team-1",
        state=JobState.dead,
        attempts=5,
        next_attempt_at=long_ago,
        last_error="RuntimeError: agent unreachable",
    )
    before = datetime.now(UTC)

    response = client.post(f"/api/v1/jobs/{dead.id}/retry")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == str(dead.id)
    assert body["state"] == "pending"
    assert body["attempts"] == 0
    # Kept until the next attempt replaces it.
    assert body["last_error"] == "RuntimeError: agent unreachable"
    assert body["lease_owner"] is None
    assert before <= datetime.fromisoformat(body["next_attempt_at"]) <= datetime.now(UTC)
    db_session.refresh(dead)
    assert dead.state is JobState.pending
    assert dead.attempts == 0
    # One unit of work stays one row.
    assert _count_with_key(db_session, "provision", "mini:team-1") == 1
    # Due now: the runner claims it.
    claimed = jobs.claim_one(db_session, "worker-1", now=datetime.now(UTC))
    assert claimed is not None
    assert claimed.id == dead.id


@pytest.mark.parametrize("role", STAFF)
def test_a_retry_is_audited_at_installation_scope_by_the_acting_staff_member(
    client: TestClient, db_session: Session, role: Role
) -> None:
    actor = _login_as(client, db_session, role)
    dead = make_job(db_session, job_type="provision", state=JobState.dead, attempts=4)

    assert client.post(f"/api/v1/jobs/{dead.id}/retry").status_code == 200

    (entry,) = _retry_audits(db_session)
    assert entry.scope is AuditScope.installation
    assert entry.event_run_id is None
    assert entry.actor_user_id == actor.id
    assert entry.target_type == "job"
    assert entry.target_id == dead.id
    assert entry.details == {"job_type": "provision", "attempts": 4}


def test_the_audit_row_carries_nothing_a_run_or_team_could_own(
    client: TestClient, db_session: Session
) -> None:
    """A job's payload and business key may name a run or a team. The
    audit row is installation-scope and outlives the run, so none of it goes in."""
    _login_as(client, db_session, Role.admin)
    run_id, team_id = uuid.uuid4(), uuid.uuid4()
    dead = make_job(
        db_session,
        job_type="provision",
        business_key=f"mini-solo:{team_id}",
        payload={"event_run_id": str(run_id), "team_id": str(team_id)},
        state=JobState.dead,
    )

    assert client.post(f"/api/v1/jobs/{dead.id}/retry").status_code == 200

    (entry,) = _retry_audits(db_session)
    assert entry.event_run_id is None
    serialized = json.dumps(entry.details)
    assert str(run_id) not in serialized
    assert str(team_id) not in serialized


def test_the_reset_and_its_audit_row_commit_together(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the audit write fails the job is still `dead`: the reset was never
    committed on its own, so there is no retried job with no record of who
    retried it."""
    _login_as(client, db_session, Role.admin)
    dead = make_job(db_session, state=JobState.dead, attempts=5)

    def failing_audit(*args: object, **kwargs: object) -> None:
        raise RuntimeError("audit store unavailable")

    monkeypatch.setattr(jobs_api, "write_audit", failing_audit)

    with pytest.raises(RuntimeError, match="audit store unavailable"):
        client.post(f"/api/v1/jobs/{dead.id}/retry")
    db_session.rollback()  # what the request's session does on an unhandled error

    db_session.refresh(dead)
    assert (dead.state, dead.attempts) == (JobState.dead, 5)


@pytest.mark.parametrize(
    "state", [JobState.pending, JobState.leased, JobState.succeeded, JobState.failed]
)
def test_a_job_that_is_not_dead_is_refused_and_left_alone(
    client: TestClient, db_session: Session, state: JobState
) -> None:
    _login_as(client, db_session, Role.admin)
    job = make_job(db_session, state=state, attempts=3, last_error="earlier")

    response = client.post(f"/api/v1/jobs/{job.id}/retry")

    assert response.status_code == 409
    assert response.json()["code"] == "job_not_dead"
    db_session.refresh(job)
    assert (job.state, job.attempts, job.last_error) == (state, 3, "earlier")
    assert _retry_audits(db_session) == []


@pytest.mark.parametrize("live_state", [JobState.pending, JobState.leased])
def test_a_dead_job_whose_key_a_live_job_holds_is_refused_naming_the_live_job(
    client: TestClient, db_session: Session, live_state: JobState
) -> None:
    _login_as(client, db_session, Role.admin)
    dead = make_job(
        db_session,
        job_type="provision",
        business_key="mini:team-1",
        state=JobState.dead,
        attempts=5,
    )
    live = make_job(db_session, job_type="provision", business_key="mini:team-1", state=live_state)

    response = client.post(f"/api/v1/jobs/{dead.id}/retry")

    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "job_key_live"
    assert body["live_job_id"] == str(live.id)
    assert body["status"] == 409  # the extension did not shadow a reserved member
    db_session.refresh(dead)
    assert (dead.state, dead.attempts) == (JobState.dead, 5)
    assert _retry_audits(db_session) == []


def test_a_live_job_under_another_type_or_key_does_not_block_the_retry(
    client: TestClient, db_session: Session
) -> None:
    """Negative case of `job_key_live`: only the same `(job_type,
    business_key)` holds the key, and only while pending or leased."""
    _login_as(client, db_session, Role.admin)
    dead = make_job(
        db_session, job_type="provision", business_key="mini:team-1", state=JobState.dead
    )
    make_job(db_session, job_type="teardown", business_key="mini:team-1", state=JobState.pending)
    make_job(db_session, job_type="provision", business_key="mini:team-2", state=JobState.leased)
    make_job(db_session, job_type="provision", business_key="mini:team-1", state=JobState.succeeded)

    response = client.post(f"/api/v1/jobs/{dead.id}/retry")

    assert response.status_code == 200, response.text
    assert response.json()["state"] == "pending"


def test_a_live_job_enqueued_between_the_check_and_the_write_still_refuses(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check can lose a race with a concurrent `enqueue`; the partial
    unique index is what cannot. Here the check is made blind to a live row
    that exists, so the write reaches the index — and the answer is the same
    `job_key_live`, not a 500."""
    _login_as(client, db_session, Role.admin)
    dead = make_job(
        db_session,
        job_type="provision",
        business_key="mini:team-1",
        state=JobState.dead,
        attempts=5,
    )
    live = make_job(
        db_session, job_type="provision", business_key="mini:team-1", state=JobState.pending
    )
    real = jobs_api._live_holder  # pyright: ignore[reportPrivateUsage]
    calls: list[uuid.UUID] = []

    def blind_the_first_time(db: Session, job: Job) -> Job | None:
        calls.append(job.id)
        return None if len(calls) == 1 else real(db, job)

    monkeypatch.setattr(jobs_api, "_live_holder", blind_the_first_time)

    response = client.post(f"/api/v1/jobs/{dead.id}/retry")

    assert len(calls) == 2
    assert response.status_code == 409
    assert response.json()["code"] == "job_key_live"
    assert response.json()["live_job_id"] == str(live.id)
    db_session.refresh(dead)
    assert (dead.state, dead.attempts) == (JobState.dead, 5)
    assert _retry_audits(db_session) == []


def test_an_unknown_job_is_not_found(client: TestClient, db_session: Session) -> None:
    _login_as(client, db_session, Role.admin)

    response = client.post(f"/api/v1/jobs/{uuid.uuid4()}/retry")

    assert response.status_code == 404
    assert response.json()["code"] == "object_not_found"
    assert _retry_audits(db_session) == []


def test_a_malformed_job_id_is_an_invalid_request(client: TestClient, db_session: Session) -> None:
    _login_as(client, db_session, Role.admin)

    response = client.post("/api/v1/jobs/not-a-uuid/retry")

    assert response.status_code == 422
    assert response.json()["code"] == "request_invalid"
