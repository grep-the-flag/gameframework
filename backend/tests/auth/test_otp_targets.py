"""`POST /auth/otp`: the code's expiry and who may be given one (api-surface.md §2.2, its codes
table, §2.6, §2.17; data-model.md §3.1; ADR-0007; M4-Task-Plan.md Task 9 Step 3 with the record's
"Task 9, ruled at its section review": PLAN-027, 040, 041 and T9-002 to T9-007).

A code gates the first login of a player who is no captain, and nothing else. The route refuses,
after its scope checks and for every caller, a target who captains a team, who is activated
(`must_change_password` false), who is erased, or who has no current run — `409 otp_not_applicable`.
The lifetime and the captaincy are those of the target's current run, whoever asks; a captain
reaches only a member of their own team in that run.

Every refusal is shown to leave the account's three OTP columns and the `otp_issued` audit rows as
they were, read fresh from the database: both `issue_otp` and `write_audit` commit, so an
implementation that refused after issuing would answer the same status and code.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from gameframework.api import security as security_api
from gameframework.db.models.feedback import AuditLog
from gameframework.db.models.identity import Role, User
from gameframework.db.models.runs import EventRun, RunStatus, Team
from gameframework.services.otp import issue_otp
from gameframework.services.passwords import hash_password
from gameframework.services.users import tombstone_user

from ..conftest import (
    make_event_run,
    make_participation,
    make_team,
    make_user,
    sign_in_directly,
)

_URL = "/api/v1/auth/otp"
_OLD_CODE = "OLDCODE1"


def _staff(db: Session, role: Role = Role.admin) -> User:
    return make_user(db, role=role, must_change_password=False)


def _captain(db: Session, run: EventRun, *, activated: bool = True) -> tuple[User, Team]:
    captain = make_user(db, must_change_password=not activated, password_hash=hash_password("x"))
    team = make_team(db, run=run, captain=captain)
    make_participation(db, user=captain, run=run, team_id=team.id)
    return captain, team


def _member(
    db: Session,
    run: EventRun,
    team: Team | None,
    *,
    activated: bool = False,
    **overrides: object,
) -> User:
    """A player of `team` (of no team when `None`). Not activated by default, which is the one
    state a code may be issued to."""
    user = make_user(db, must_change_password=not activated, **overrides)
    make_participation(db, user=user, run=run, team_id=team.id if team is not None else None)
    return user


def _holding_a_code(consumed: bool = False) -> dict[str, Any]:
    """An outstanding code, which an issuance would overwrite: the refusal tests show it stays."""
    return dict(
        otp_hash=hash_password(_OLD_CODE),
        otp_expires_at=datetime.now(UTC) + timedelta(minutes=3),
        otp_consumed_at=datetime.now(UTC) if consumed else None,
    )


def _state(db: Session, user: User) -> tuple[Any, ...]:
    """The three OTP columns and the number of `otp_issued` rows naming `user`, read fresh."""
    db.expire_all()
    columns = db.execute(
        select(User.otp_hash, User.otp_expires_at, User.otp_consumed_at).where(User.id == user.id)
    ).one()
    issued = db.execute(
        select(func.count())
        .select_from(AuditLog)
        .where(AuditLog.action == "otp_issued", AuditLog.target_id == user.id)
    ).scalar_one()
    return (*columns, issued)


def _issue(client: TestClient, target: User) -> Any:
    return client.post(_URL, json={"user_id": str(target.id)})


def _refused(client: TestClient, db: Session, target: User, *, status: int, code: str) -> None:
    before = _state(db, target)

    response = _issue(client, target)

    assert response.status_code == status, response.text
    assert response.json()["code"] == code
    assert "otp" not in response.json()
    assert _state(db, target) == before, "the refusal changed the account's code or the audit"


def _as(client: TestClient, db: Session, caller: User) -> None:
    sign_in_directly(client, db, caller)


# ---------------------------------------------------------------------------
# the answer's expiry
# ---------------------------------------------------------------------------


def test_expires_at_is_the_accounts_otp_expires_at(client: TestClient, db_session: Session) -> None:
    run = make_event_run(db_session, status=RunStatus.running)
    target = _member(db_session, run, None)
    _as(client, db_session, _staff(db_session))

    response = _issue(client, target)

    assert response.status_code == 200, response.text
    stored = _state(db_session, target)[1]
    assert stored is not None
    assert datetime.fromisoformat(response.json()["expires_at"]) == stored


def test_expires_at_is_bound_to_the_runs_lifetime_by_a_second_value(
    client: TestClient, db_session: Session
) -> None:
    """Two runs with two lifetimes, neither the model's default of 5: one value could be a
    constant, two cannot."""
    short_run = make_event_run(db_session, status=RunStatus.running, otp_lifetime_minutes=7)
    long_run = make_event_run(db_session, status=RunStatus.finished, otp_lifetime_minutes=41)
    short_target = _member(db_session, short_run, None)
    long_target = _member(db_session, long_run, None)
    _as(client, db_session, _staff(db_session))

    for target, minutes in ((short_target, 7), (long_target, 41)):
        before = datetime.now(UTC)
        response = _issue(client, target)
        after = datetime.now(UTC)

        assert response.status_code == 200, response.text
        expires = datetime.fromisoformat(response.json()["expires_at"])
        assert before + timedelta(minutes=minutes) <= expires <= after + timedelta(minutes=minutes)


def test_the_answer_carries_the_expiry_of_its_own_code(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T9-006: `issue_otp` and `write_audit` both commit, and a commit expires the account's
    attributes. Another issuance for the same account lands after this one's commit and before its
    answer is built; the answer must still carry the expiry its own code was given, which the
    account no longer holds."""
    run = make_event_run(db_session, status=RunStatus.running, otp_lifetime_minutes=5)
    target = _member(db_session, run, None)
    _as(client, db_session, _staff(db_session))
    real_write_audit = security_api.write_audit

    def with_a_replacement_first(db: Session, **kwargs: Any) -> Any:
        replaced_run = db.get(EventRun, run.id)
        replaced_target = db.get(User, target.id)
        assert replaced_run is not None and replaced_target is not None
        replaced_run.otp_lifetime_minutes = 90
        db.commit()
        issue_otp(db, replaced_target, replaced_run)
        return real_write_audit(db, **kwargs)

    monkeypatch.setattr(security_api, "write_audit", with_a_replacement_first)

    before = datetime.now(UTC)
    response = _issue(client, target)
    after = datetime.now(UTC)

    assert response.status_code == 200, response.text
    expires = datetime.fromisoformat(response.json()["expires_at"])
    assert before + timedelta(minutes=5) <= expires <= after + timedelta(minutes=5)
    held = _state(db_session, target)[1]
    assert held >= before + timedelta(minutes=90), "the replacement did not land"


def test_the_one_run_the_route_selected_decides_the_refusal_as_well(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CODE-T9-001: the target captains a team in run A, their only run when the route selects it
    (lifetime 41). A newer participation of theirs, as an ordinary member of run B (lifetime 7),
    lands right after: a captaincy read through a second resolution of "the current run" would find
    them in B, no captain, and issue a code with A's lifetime and A's audit row that neither run
    would have allowed. The refusal is decided in A, the run selected."""
    run_a = make_event_run(db_session, status=RunStatus.created, otp_lifetime_minutes=41)
    run_b = make_event_run(db_session, status=RunStatus.created, otp_lifetime_minutes=7)
    target = make_user(db_session, must_change_password=True, **_holding_a_code())
    team_a = make_team(db_session, run=run_a, captain=target)
    # Explicit times: `now()` is the transaction's, and the resolver orders by creation.
    make_participation(
        db_session,
        user=target,
        run=run_a,
        team_id=team_a.id,
        created_at=datetime.now(UTC) - timedelta(hours=1),
    )
    _captain_b, team_b = _captain(db_session, run_b)
    _as(client, db_session, _staff(db_session))
    real_resolve = security_api.resolve_current_run

    def then_a_newer_participation_lands(db: Session, user: User | None) -> EventRun | None:
        selected = real_resolve(db, user)
        if user is not None and user.id == target.id:
            make_participation(
                db, user=target, run=run_b, team_id=team_b.id, created_at=datetime.now(UTC)
            )
        return selected

    monkeypatch.setattr(security_api, "resolve_current_run", then_a_newer_participation_lands)

    _refused(client, db_session, target, status=409, code="otp_not_applicable")


# ---------------------------------------------------------------------------
# who may be given a code (PLAN-027)
# ---------------------------------------------------------------------------


def test_a_captain_naming_themself_is_refused(client: TestClient, db_session: Session) -> None:
    run = make_event_run(db_session, status=RunStatus.running)
    captain = make_user(db_session, must_change_password=False, **_holding_a_code())
    team = make_team(db_session, run=run, captain=captain)
    make_participation(db_session, user=captain, run=run, team_id=team.id)
    _as(client, db_session, captain)

    _refused(client, db_session, captain, status=409, code="otp_not_applicable")


def test_the_captain_of_a_team_of_one_naming_themself_is_refused_in_solo_mode(
    client: TestClient, db_session: Session
) -> None:
    run = make_event_run(db_session, status=RunStatus.running, participation_mode="solo")
    captain = make_user(db_session, must_change_password=False, **_holding_a_code())
    team = make_team(db_session, run=run, captain=captain)
    make_participation(db_session, user=captain, run=run, team_id=team.id)
    _as(client, db_session, captain)

    _refused(client, db_session, captain, status=409, code="otp_not_applicable")


def test_a_teammate_not_yet_activated_is_issued_a_code(
    client: TestClient, db_session: Session
) -> None:
    run = make_event_run(db_session, status=RunStatus.running)
    captain, team = _captain(db_session, run)
    teammate = _member(db_session, run, team)
    _as(client, db_session, captain)

    response = _issue(client, teammate)

    assert response.status_code == 200, response.text
    assert response.json()["otp"]
    otp_hash, expires_at, consumed_at, issued = _state(db_session, teammate)
    assert otp_hash is not None and expires_at is not None and consumed_at is None
    assert issued == 1


def test_an_activated_teammate_is_refused(client: TestClient, db_session: Session) -> None:
    run = make_event_run(db_session, status=RunStatus.running)
    captain, team = _captain(db_session, run)
    teammate = _member(db_session, run, team, activated=True, **_holding_a_code(consumed=True))
    _as(client, db_session, captain)

    _refused(client, db_session, teammate, status=409, code="otp_not_applicable")


def test_a_member_of_another_team_is_not_found_before_any_refusal(
    client: TestClient, db_session: Session
) -> None:
    """The member is activated, so a refusal checked before the scope would answer `409`: the `404`
    is what shows the scope came first."""
    run = make_event_run(db_session, status=RunStatus.running)
    captain, _team = _captain(db_session, run)
    _other_captain, other_team = _captain(db_session, run)
    outsider = _member(db_session, run, other_team, activated=True, **_holding_a_code(True))
    _as(client, db_session, captain)

    _refused(client, db_session, outsider, status=404, code="object_not_found")


def test_staff_naming_a_captain_not_yet_activated_is_refused(
    client: TestClient, db_session: Session
) -> None:
    """The captain's refusal shown apart from the activated one: `must_change_password` still
    holds here, so only the captaincy can refuse."""
    run = make_event_run(db_session, status=RunStatus.running)
    captain = make_user(db_session, must_change_password=True, **_holding_a_code())
    team = make_team(db_session, run=run, captain=captain)
    make_participation(db_session, user=captain, run=run, team_id=team.id)
    _as(client, db_session, _staff(db_session))

    _refused(client, db_session, captain, status=409, code="otp_not_applicable")


# ---------------------------------------------------------------------------
# an erased account (PLAN-040)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("activated", [False, True], ids=["erased_before", "erased_after"])
@pytest.mark.parametrize("by", ["staff", "captain"])
def test_an_erased_account_is_refused(
    client: TestClient, db_session: Session, activated: bool, by: str
) -> None:
    """Erasure keeps `must_change_password` and clears the code, so an account erased before its
    activation would otherwise pass every other check — and an issuance would write a code onto a
    tombstone."""
    run = make_event_run(db_session, status=RunStatus.running)
    captain, team = _captain(db_session, run)
    erased = _member(db_session, run, team, activated=activated, **_holding_a_code())
    tombstone_user(db_session, erased)
    assert erased.deleted_at is not None
    assert erased.must_change_password is (not activated)
    _as(client, db_session, captain if by == "captain" else _staff(db_session))

    _refused(client, db_session, erased, status=409, code="otp_not_applicable")


# ---------------------------------------------------------------------------
# a code held at a promotion (PLAN-041)
# ---------------------------------------------------------------------------


def test_a_code_held_at_a_promotion_is_left_and_not_asked_for(
    client: TestClient, db_session: Session
) -> None:
    """A code is issued, the account is made captain: its hash and expiry are what they were, and
    it logs in and changes its password without the code — a captain is asked for none. The code
    has run out by then, so that being asked for it would show as a refusal."""
    run = make_event_run(db_session, status=RunStatus.running)
    _captain_row, team = _captain(db_session, run)
    username = "promoted-teammate"
    teammate = _member(
        db_session, run, team, username=username, password_hash=hash_password(username)
    )
    _as(client, db_session, _staff(db_session))
    assert _issue(client, teammate).status_code == 200
    # The code ends by its lifetime: aged past it, so that a login or a change that asked the
    # account for it would be refused, as it is for any player holding no usable code.
    teammate.otp_expires_at = datetime.now(UTC) - timedelta(minutes=1)
    db_session.commit()
    held = _state(db_session, teammate)

    promoted = client.put(
        f"/api/v1/teams/{team.id}/captain", json={"captain_user_id": str(teammate.id)}
    )
    assert promoted.status_code == 200, promoted.text
    assert _state(db_session, teammate) == held

    client.cookies.clear()
    login = client.post("/api/v1/auth/login", json={"username": username, "password": username})
    assert login.status_code == 200, login.text
    changed = client.post(
        "/api/v1/auth/password", json={"old_password": username, "new_password": "New-Passw0rd!"}
    )
    assert changed.status_code == 200, changed.text

    assert _state(db_session, teammate)[:3] == held[:3], (
        "the promotion or the change moved the code"
    )
    db_session.refresh(teammate)
    assert teammate.must_change_password is False


# ---------------------------------------------------------------------------
# the run the answer is read in (PLAN-T9-002, T9-005, T9-004, T9-007)
# ---------------------------------------------------------------------------


def test_a_former_captain_of_a_finished_team_is_not_reached_through_the_old_membership(
    client: TestClient, db_session: Session
) -> None:
    """T9-007: the caller captains a finished team, and their teammate has since moved on to play in
    the running run as an ordinary member. The target's current run is the running one: the
    caller's team has no member in it, so the caller gets `404` — and staff, for the same account,
    get a code with the running run's lifetime."""
    finished = make_event_run(db_session, status=RunStatus.finished, otp_lifetime_minutes=11)
    running = make_event_run(db_session, status=RunStatus.running, otp_lifetime_minutes=29)
    captain, finished_team = _captain(db_session, finished)
    target = _member(db_session, finished, finished_team)
    _running_captain, running_team = _captain(db_session, running)
    make_participation(db_session, user=target, run=running, team_id=running_team.id)
    _as(client, db_session, captain)

    _refused(client, db_session, target, status=404, code="object_not_found")

    _as(client, db_session, _staff(db_session))
    before = datetime.now(UTC)
    response = _issue(client, target)
    after = datetime.now(UTC)
    assert response.status_code == 200, response.text
    expires = datetime.fromisoformat(response.json()["expires_at"])
    assert before + timedelta(minutes=29) <= expires <= after + timedelta(minutes=29)


def test_a_captain_names_nobody_who_has_no_participation(
    client: TestClient, db_session: Session
) -> None:
    """T9-007: a stored player with no participation is in no team: the captain's scope refuses
    before the no-run refusal that staff get."""
    run = make_event_run(db_session, status=RunStatus.running)
    captain, _team = _captain(db_session, run)
    stranger = make_user(db_session, must_change_password=True)
    _as(client, db_session, captain)

    _refused(client, db_session, stranger, status=404, code="object_not_found")


@pytest.mark.parametrize("state", ["unactivated", "activated", "erased"])
def test_staff_naming_a_player_with_no_current_run_get_otp_not_applicable(
    client: TestClient, db_session: Session, state: str
) -> None:
    """T9-005: a former member of staff made a player belongs to no run's roster. After the scope
    checks, the refusal is `409`, not the `404` a run that does not resolve answered before."""
    player = make_user(db_session, must_change_password=state != "activated")
    if state == "erased":
        tombstone_user(db_session, player)
    _as(client, db_session, _staff(db_session))

    _refused(client, db_session, player, status=409, code="otp_not_applicable")


def test_a_target_who_captained_a_finished_team_and_plays_in_the_running_one_is_issued_a_code(
    client: TestClient, db_session: Session
) -> None:
    """T9-002: the target captains in the finished run, which is not their current run: they are
    an ordinary member of the running one, and the code is theirs to be given, with the running
    run's lifetime."""
    finished = make_event_run(db_session, status=RunStatus.finished, otp_lifetime_minutes=11)
    running = make_event_run(db_session, status=RunStatus.running, otp_lifetime_minutes=29)
    target, _finished_team = _captain(db_session, finished, activated=False)
    _running_captain, running_team = _captain(db_session, running)
    make_participation(db_session, user=target, run=running, team_id=running_team.id)
    _as(client, db_session, _staff(db_session))

    before = datetime.now(UTC)
    response = _issue(client, target)
    after = datetime.now(UTC)

    assert response.status_code == 200, response.text
    expires = datetime.fromisoformat(response.json()["expires_at"])
    assert before + timedelta(minutes=29) <= expires <= after + timedelta(minutes=29)


def test_a_target_who_captains_the_running_team_and_was_a_member_of_a_finished_one_is_refused(
    client: TestClient, db_session: Session
) -> None:
    """T9-002, the converse: the current run's captaincy refuses, whatever the old run held."""
    finished = make_event_run(db_session, status=RunStatus.finished)
    running = make_event_run(db_session, status=RunStatus.running)
    _finished_captain, finished_team = _captain(db_session, finished)
    target = make_user(db_session, must_change_password=True, **_holding_a_code())
    make_participation(db_session, user=target, run=finished, team_id=finished_team.id)
    running_team = make_team(db_session, run=running, captain=target)
    make_participation(db_session, user=target, run=running, team_id=running_team.id)
    _as(client, db_session, _staff(db_session))

    _refused(client, db_session, target, status=409, code="otp_not_applicable")


def test_staff_may_issue_a_code_in_a_created_run_and_it_ends_by_its_lifetime(
    client: TestClient, db_session: Session
) -> None:
    """T9-004: the row's lifecycle is any. A captain of the same run is refused all the same, and
    nobody logs in while the run is `created`, code or no code."""
    run = make_event_run(db_session, status=RunStatus.created)
    username = "pre-start-player"
    player = _member(
        db_session, run, None, username=username, password_hash=hash_password(username)
    )
    captain = make_user(db_session, must_change_password=True)
    team = make_team(db_session, run=run, captain=captain)
    make_participation(db_session, user=captain, run=run, team_id=team.id)
    _as(client, db_session, _staff(db_session))

    issued = _issue(client, player)
    assert issued.status_code == 200, issued.text
    _refused(client, db_session, captain, status=409, code="otp_not_applicable")

    client.cookies.clear()
    login = client.post("/api/v1/auth/login", json={"username": username, "password": username})
    assert login.status_code == 409, login.text
    assert login.json()["code"] == "run_not_started"
