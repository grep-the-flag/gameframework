"""M4 Task 3: the sliding renewal survives a refusal (Q9, PLAN-009, and M4-Plan-Findings.md,
"Task 3, ruled at its section review").

ADR-0007 "Session model": a request made with less than 2 hours of validity left is answered with
a re-issued cookie carrying the same `sid` and a fresh `exp`, and the one place that builds the
session cookie builds its binding beside it (api-surface.md §2.2). Position (8) of
`current_session` commits the renewal before the route runs, so every answer the request ends in
afterwards carries it: a success the framework builds, a response the route returns as its own, a
Problem the route raises, the `422` of the route's own parameters, the `400` of a body the
framework cannot parse, and the `500` of an unhandled exception.

What each test reads:

- the committed row, by a fresh query after `rollback()`: the fixture's session is the app's, so
  an attribute it already holds proves nothing about what was committed;
- the raw `Set-Cookie` headers, in order and per name, never the client's jar: one response can
  carry two headers for one name, and the jar keeps only what it decides to.

A renewed pair: the session cookie's JWT verifies, keeps the `sid`, has an `exp` equal to the
committed `expires_at` in whole seconds and the session's full `Max-Age`; the binding keeps its
value (the same `sid`, PLAN-009) and gets the same `Max-Age`. Each cookie is its own test, so a
binding lost on its own never hides behind a session cookie lost with it.

A route that ends or replaces the caller's own session answers with its own cookies only, one
header per name, and a `500` after such a route has committed carries no renewal; a route that
fails before its commit answers with the original session's renewal; acting on another account
drops nothing of the actor's own renewal.

The `500`s go through a client of their own with `raise_server_exceptions=False`, as
`tests/api/test_error_contract.py` does: the shared clients re-raise the exception into the test.
A mutating request on that client fetches its CSRF token first, from `GET /auth/csrf`, which runs
no renewal of its own.
"""

import uuid
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.orm import ORMExecuteState, Session

from gameframework.api import auth as auth_api
from gameframework.api import users as users_api
from gameframework.config import get_settings
from gameframework.db.models.authoring import DefinitionStatus
from gameframework.db.models.identity import Role, User
from gameframework.db.models.identity import Session as SessionModel
from gameframework.db.models.runs import RunStatus
from gameframework.main import app
from gameframework.services.passwords import hash_password
from gameframework.services.preflight import compute_config_hash
from gameframework.services.secrets import ensure_signing_key
from gameframework.services.sessions import session_binding

from ..conftest import (
    make_event_definition,
    make_event_run,
    make_participation,
    make_team,
    make_user,
    present_session,
)

SESSION_COOKIE = "__Secure-gf_session"
BINDING_COOKIE = "__Host-gf_binding"
_ALGORITHM = "HS256"
# ADR-0007 "Session model": a session lives 12 hours, and its cookies' `Max-Age` mirrors that.
_FULL_MAX_AGE = "43200"
_NEAR = 1  # hours left: under the 2-hour threshold
_FAR = 11  # hours left: over it
_PASSWORD = "Old-Passw0rd!"
_NEW_PASSWORD = "New-Passw0rd!"


@dataclass(frozen=True)
class _Presented:
    """The session a test's client carries, as committed before the request."""

    user_id: uuid.UUID
    sid: uuid.UUID
    expires_at: datetime
    binding: str


def _mint_session(db_session: Session, user: User, *, hours_left: int) -> tuple[uuid.UUID, str]:
    """A committed session row of `user` and a signed token whose `exp` is the row's
    `expires_at`, as `test_session_lifecycle.py` mints them."""
    now = datetime.now(UTC)
    row = SessionModel(
        user_id=user.id, restricted=False, expires_at=now + timedelta(hours=hours_left)
    )
    db_session.add(row)
    db_session.commit()
    claims = {
        "sub": str(user.id),
        "role": user.role.value,
        "sid": str(row.id),
        "iat": int(now.timestamp()),
        "exp": int(row.expires_at.timestamp()),
    }
    token = jwt.encode(claims, ensure_signing_key(get_settings()), algorithm=_ALGORITHM)
    return row.id, token


def _present(
    client: TestClient, db_session: Session, *, hours_left: int, password_hash: str = "hash"
) -> _Presented:
    """An admin with a session `hours_left` from its end, in `client`'s jar with its binding."""
    user = make_user(
        db_session, role=Role.admin, must_change_password=False, password_hash=password_hash
    )
    sid, token = _mint_session(db_session, user, hours_left=hours_left)
    present_session(client, token, sid)
    expires_at = _committed_expires_at(db_session, sid)
    assert expires_at is not None
    return _Presented(
        user_id=user.id,
        sid=sid,
        expires_at=expires_at,
        binding=session_binding(sid, get_settings()),
    )


# -- what was committed ---------------------------------------------------------------------------


def _committed_session(db_session: Session, sid: uuid.UUID) -> tuple[uuid.UUID, datetime] | None:
    """The committed row's owner and `expires_at`, read by a fresh query."""
    db_session.rollback()
    row = db_session.execute(
        select(SessionModel.user_id, SessionModel.expires_at).where(SessionModel.id == sid)
    ).one_or_none()
    return None if row is None else (row.user_id, row.expires_at)


def _committed_expires_at(db_session: Session, sid: uuid.UUID) -> datetime | None:
    found = _committed_session(db_session, sid)
    return None if found is None else found[1]


def _committed_sessions_of(db_session: Session, user_id: uuid.UUID) -> list[uuid.UUID]:
    db_session.rollback()
    return list(
        db_session.execute(select(SessionModel.id).where(SessionModel.user_id == user_id))
        .scalars()
        .all()
    )


def _committed_deleted_at(db_session: Session, user_id: uuid.UUID) -> datetime | None:
    db_session.rollback()
    return db_session.execute(select(User.deleted_at).where(User.id == user_id)).scalar_one()


# -- what the response carries --------------------------------------------------------------------


def _set_cookies(response: httpx.Response, name: str) -> list[str]:
    """Every `Set-Cookie` header of `name`, in the order the response sends them."""
    return [h for h in response.headers.get_list("set-cookie") if h.partition("=")[0] == name]


def _value(header: str) -> str:
    return header.split(";", 1)[0].partition("=")[2]


def _attribute(header: str, name: str) -> str | None:
    for part in header.split(";")[1:]:
        key, _, value = part.strip().partition("=")
        if key.strip().lower() == name.lower():
            return value.strip()
    return None


def _verified_claims(header: str) -> dict[str, object]:
    key = ensure_signing_key(get_settings())
    claims: dict[str, object] = jwt.decode(_value(header), key, algorithms=[_ALGORITHM])
    return claims


def _assert_problem(response: httpx.Response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    assert response.json()["code"] == code, response.text


def _assert_no_session_cookies(response: httpx.Response) -> None:
    assert _set_cookies(response, SESSION_COOKIE) == []
    assert _set_cookies(response, BINDING_COOKIE) == []


def _assert_moved(db_session: Session, presented: _Presented) -> datetime:
    """The pre-assertion: the renewal was committed — the row lives on, with a later expiry."""
    committed = _committed_expires_at(db_session, presented.sid)
    assert committed is not None, "the session row is gone"
    assert committed > presented.expires_at, (committed, presented.expires_at)
    return committed


def _assert_renewed_session_cookie(
    response: httpx.Response, presented: _Presented, committed: datetime
) -> None:
    headers = _set_cookies(response, SESSION_COOKIE)
    assert len(headers) == 1, response.headers.get_list("set-cookie")
    claims = _verified_claims(headers[0])
    assert claims["sid"] == str(presented.sid)
    assert claims["exp"] == int(committed.timestamp())
    assert _attribute(headers[0], "Max-Age") == _FULL_MAX_AGE


def _assert_renewed_binding(response: httpx.Response, presented: _Presented) -> None:
    headers = _set_cookies(response, BINDING_COOKIE)
    assert len(headers) == 1, response.headers.get_list("set-cookie")
    assert _value(headers[0]) == presented.binding
    assert _attribute(headers[0], "Max-Age") == _FULL_MAX_AGE


@contextmanager
def _own_client(client: TestClient) -> Generator[TestClient]:
    """A client that answers an unhandled exception with the `500` instead of raising it into the
    test, carrying `client`'s cookies; `client`'s fixture keeps the `get_session` override in
    place (`tests/api/test_error_contract.py`, `_get_users_made_to_raise`)."""
    with TestClient(
        app,
        base_url="https://app.event.example.com",
        client=("127.0.0.1", 50000),
        raise_server_exceptions=False,
    ) as own_client:
        for cookie in client.cookies.jar:
            own_client.cookies.jar.set_cookie(cookie)
        yield own_client


def _csrf_headers(own_client: TestClient) -> dict[str, str]:
    response = own_client.get("/api/v1/auth/csrf")
    assert response.status_code == 200, response.text
    return {"X-CSRF-Token": response.json()["csrf_token"]}


# -- every answer once the pipeline has passed ----------------------------------------------------

_Answer = Callable[[TestClient, Session, pytest.MonkeyPatch], httpx.Response]


def _framework_built_success(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> httpx.Response:
    response = client.get("/api/v1/auth/session")
    assert response.status_code == 200, response.text
    return response


def _route_own_response(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> httpx.Response:
    """The accepted `start`: `transition_route` returns a `JSONResponse` it built itself
    (`api/runs.py`). The run is what `start` requires, as `tests/authz/test_generated.py` builds
    it: published, created, a team with a participation, a current preflight."""
    definition = make_event_definition(db_session, status=DefinitionStatus.published)
    run = make_event_run(db_session, definition=definition, status=RunStatus.created)
    team = make_team(db_session, run=run)
    make_participation(db_session, run=run, team_id=team.id)
    run.preflight_config_hash = compute_config_hash(db_session, run, get_settings())
    run.preflight_passed_at = datetime.now(UTC)
    db_session.commit()

    response = client.post(f"/api/v1/runs/{run.id}/transition", json={"action": "start"})
    assert response.status_code == 202, response.text
    return response


def _problem_the_route_raises(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> httpx.Response:
    response = client.get(f"/api/v1/challenges/{uuid.uuid4()}")
    _assert_problem(response, 404, "object_not_found")
    return response


def _route_parameter_invalid(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> httpx.Response:
    """The session dependency runs before the route's own path parameter is validated."""
    response = client.get("/api/v1/challenges/not-a-uuid")
    _assert_problem(response, 422, "request_invalid")
    return response


def _body_the_framework_cannot_parse(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> httpx.Response:
    """A multipart body without a boundary, refused inside `request.form()` after the session
    dependency ran (`api/definitions.py`, the import route)."""
    response = client.post(
        "/api/v1/event-definitions/import",
        content=b"not a multipart body",
        headers={"Content-Type": "multipart/form-data"},
    )
    _assert_problem(response, 400, "request_invalid")
    return response


def _unhandled_exception(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> httpx.Response:
    ran: list[bool] = []

    def raising_paginate(*args: object, **kwargs: object) -> None:
        ran.append(True)
        raise RuntimeError("raised inside the route, after the session check")

    monkeypatch.setattr("gameframework.api.users.paginate", raising_paginate)
    with _own_client(client) as own_client:
        response = own_client.get("/api/v1/users")
    assert ran == [True]
    _assert_problem(response, 500, "internal_error")
    return response


_ANSWERS: dict[str, _Answer] = {
    "framework-built-200": _framework_built_success,
    "route-own-202": _route_own_response,
    "route-raises-404": _problem_the_route_raises,
    "route-parameter-422": _route_parameter_invalid,
    "unparseable-body-400": _body_the_framework_cannot_parse,
    "unhandled-exception-500": _unhandled_exception,
}


@pytest.mark.parametrize("answer", list(_ANSWERS.values()), ids=list(_ANSWERS))
def test_near_its_end_every_answer_carries_the_renewed_session_cookie(
    answer: _Answer, client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    presented = _present(client, db_session, hours_left=_NEAR)

    response = answer(client, db_session, monkeypatch)

    committed = _assert_moved(db_session, presented)
    _assert_renewed_session_cookie(response, presented, committed)


@pytest.mark.parametrize("answer", list(_ANSWERS.values()), ids=list(_ANSWERS))
def test_near_its_end_every_answer_carries_the_renewed_binding(
    answer: _Answer, client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    presented = _present(client, db_session, hours_left=_NEAR)

    response = answer(client, db_session, monkeypatch)

    _assert_moved(db_session, presented)
    _assert_renewed_binding(response, presented)


@pytest.mark.parametrize("answer", list(_ANSWERS.values()), ids=list(_ANSWERS))
def test_far_from_its_end_no_answer_renews(
    answer: _Answer, client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    presented = _present(client, db_session, hours_left=_FAR)

    response = answer(client, db_session, monkeypatch)

    assert _committed_expires_at(db_session, presented.sid) == presented.expires_at
    _assert_no_session_cookies(response)


@pytest.mark.parametrize("hours_left", [_NEAR, _FAR], ids=["near", "far"])
def test_a_refusal_before_the_renewal_sets_no_cookie(
    hours_left: int, raw_client: TestClient, db_session: Session
) -> None:
    """Position (6), the CSRF check, refuses before position (8) is reached: no renewal is
    committed and none is sent, whatever the session's age."""
    presented = _present(raw_client, db_session, hours_left=hours_left)

    response = raw_client.post("/api/v1/auth/logout")

    _assert_problem(response, 403, "csrf_token_invalid")
    assert _committed_expires_at(db_session, presented.sid) == presented.expires_at
    _assert_no_session_cookies(response)


def test_a_renewal_whose_cookies_cannot_be_built_is_not_committed(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CODE-002: the renewal's cookies are built before its commit. Where building them fails, as
    a key that cannot be read makes it fail, the request ends in a `500` and the session keeps the
    expiry its cookie carries, not a renewal the browser never hears of."""
    presented = _present(client, db_session, hours_left=_NEAR)
    ran: list[bool] = []

    def failing_set_session_cookie(*args: object, **kwargs: object) -> None:
        ran.append(True)
        raise OSError("the key cannot be read")

    monkeypatch.setattr("gameframework.api.deps.set_session_cookie", failing_set_session_cookie)
    with _own_client(client) as own_client:
        response = own_client.get("/api/v1/auth/session")

    assert ran == [True]
    _assert_problem(response, 500, "internal_error")
    _assert_no_session_cookies(response)
    assert _committed_expires_at(db_session, presented.sid) == presented.expires_at


# -- a route that ends or replaces the caller's own session, or acts on another's ---------------


def test_a_logout_near_its_end_answers_only_its_own_expired_pair(
    client: TestClient, db_session: Session
) -> None:
    presented = _present(client, db_session, hours_left=_NEAR)

    response = client.post("/api/v1/auth/logout")

    assert response.status_code == 200, response.text
    for name in (SESSION_COOKIE, BINDING_COOKIE):
        headers = _set_cookies(response, name)
        assert len(headers) == 1, response.headers.get_list("set-cookie")
        assert _attribute(headers[0], "Max-Age") == "0"
    assert _committed_session(db_session, presented.sid) is None


def test_a_password_change_near_its_end_answers_only_the_new_sessions_pair(
    client: TestClient, db_session: Session
) -> None:
    presented = _present(
        client, db_session, hours_left=_NEAR, password_hash=hash_password(_PASSWORD)
    )

    response = client.post(
        "/api/v1/auth/password",
        json={"old_password": _PASSWORD, "new_password": _NEW_PASSWORD},
    )

    assert response.status_code == 200, response.text
    session_headers = _set_cookies(response, SESSION_COOKIE)
    binding_headers = _set_cookies(response, BINDING_COOKIE)
    assert len(session_headers) == 1, response.headers.get_list("set-cookie")
    assert len(binding_headers) == 1, response.headers.get_list("set-cookie")
    claims = _verified_claims(session_headers[0])
    new_sid = uuid.UUID(str(claims["sid"]))
    assert new_sid != presented.sid
    new_session = _committed_session(db_session, new_sid)
    assert new_session is not None, "the new session was not committed"
    new_owner, new_expires_at = new_session
    assert new_owner == presented.user_id
    assert claims["exp"] == int(new_expires_at.timestamp())
    assert _attribute(session_headers[0], "Max-Age") == _FULL_MAX_AGE
    assert _value(binding_headers[0]) == session_binding(new_sid, get_settings())
    assert _attribute(binding_headers[0], "Max-Age") == _FULL_MAX_AGE
    assert _committed_session(db_session, presented.sid) is None


def test_an_admin_deactivating_their_own_account_near_its_end_gets_no_renewal(
    client: TestClient, db_session: Session
) -> None:
    presented = _present(client, db_session, hours_left=_NEAR)

    response = client.post(f"/api/v1/users/{presented.user_id}/deactivate")

    assert response.status_code == 200, response.text
    _assert_no_session_cookies(response)
    assert _committed_sessions_of(db_session, presented.user_id) == []


def test_an_admin_erasing_their_own_account_near_its_end_gets_no_renewal(
    client: TestClient, db_session: Session
) -> None:
    presented = _present(client, db_session, hours_left=_NEAR)

    response = client.delete(f"/api/v1/users/{presented.user_id}")

    assert response.status_code == 200, response.text
    _assert_no_session_cookies(response)
    assert _committed_deleted_at(db_session, presented.user_id) is not None
    assert _committed_sessions_of(db_session, presented.user_id) == []


def test_an_admin_deactivating_another_account_near_its_end_keeps_their_own_renewal(
    client: TestClient, db_session: Session
) -> None:
    presented = _present(client, db_session, hours_left=_NEAR)
    target = make_user(db_session)
    _mint_session(db_session, target, hours_left=_FAR)

    response = client.post(f"/api/v1/users/{target.id}/deactivate")

    assert response.status_code == 200, response.text
    committed = _assert_moved(db_session, presented)
    _assert_renewed_session_cookie(response, presented, committed)
    _assert_renewed_binding(response, presented)
    assert _committed_sessions_of(db_session, target.id) == []


def test_an_admin_erasing_another_account_near_its_end_keeps_their_own_renewal(
    client: TestClient, db_session: Session
) -> None:
    presented = _present(client, db_session, hours_left=_NEAR)
    target = make_user(db_session)
    _mint_session(db_session, target, hours_left=_FAR)

    response = client.delete(f"/api/v1/users/{target.id}")

    assert response.status_code == 200, response.text
    committed = _assert_moved(db_session, presented)
    _assert_renewed_session_cookie(response, presented, committed)
    _assert_renewed_binding(response, presented)
    assert _committed_deleted_at(db_session, target.id) is not None
    assert _committed_sessions_of(db_session, target.id) == []


def test_a_500_after_a_password_change_has_committed_carries_no_renewal(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`register_full_success` runs after the route's commit and before it sets the new pair: the
    old session is gone and the new one committed, and the `500` carries neither."""
    presented = _present(
        client, db_session, hours_left=_NEAR, password_hash=hash_password(_PASSWORD)
    )
    ran: list[bool] = []

    def raising_register_full_success(*args: object, **kwargs: object) -> None:
        ran.append(True)
        raise RuntimeError("raised after the password change committed")

    monkeypatch.setattr(
        "gameframework.api.auth.register_full_success", raising_register_full_success
    )
    with _own_client(client) as own_client:
        response = own_client.post(
            "/api/v1/auth/password",
            json={"old_password": _PASSWORD, "new_password": _NEW_PASSWORD},
            headers=_csrf_headers(own_client),
        )

    assert ran == [True]
    _assert_problem(response, 500, "internal_error")
    assert _committed_session(db_session, presented.sid) is None
    [new_sid] = _committed_sessions_of(db_session, presented.user_id)
    assert new_sid != presented.sid
    _assert_no_session_cookies(response)


def test_a_500_after_an_admins_own_erasure_has_committed_carries_no_renewal(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`tombstone_user` commits the erasure before the route writes its audit row: the account is
    erased and its sessions gone, and the `500` carries no renewal."""
    presented = _present(client, db_session, hours_left=_NEAR)
    ran: list[bool] = []

    def raising_write_audit(*args: object, **kwargs: object) -> None:
        ran.append(True)
        raise RuntimeError("raised after the erasure committed")

    monkeypatch.setattr("gameframework.api.users.write_audit", raising_write_audit)
    with _own_client(client) as own_client:
        response = own_client.delete(
            f"/api/v1/users/{presented.user_id}", headers=_csrf_headers(own_client)
        )

    assert ran == [True]
    _assert_problem(response, 500, "internal_error")
    assert _committed_deleted_at(db_session, presented.user_id) is not None
    assert _committed_sessions_of(db_session, presented.user_id) == []
    _assert_no_session_cookies(response)


def test_a_password_change_failing_before_its_commit_answers_with_the_original_renewal(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route's deletes are flushed but never committed: the original session lives on with
    its renewal committed at position (8), so the `500` carries that renewal."""
    presented = _present(
        client, db_session, hours_left=_NEAR, password_hash=hash_password(_PASSWORD)
    )
    ran: list[bool] = []

    def flushing_then_raising_issue_session(db: Session, *args: object, **kwargs: object) -> None:
        db.flush()
        ran.append(True)
        raise RuntimeError("raised after the deletes were flushed, before the commit")

    monkeypatch.setattr("gameframework.api.auth.issue_session", flushing_then_raising_issue_session)
    with _own_client(client) as own_client:
        response = own_client.post(
            "/api/v1/auth/password",
            json={"old_password": _PASSWORD, "new_password": _NEW_PASSWORD},
            headers=_csrf_headers(own_client),
        )

    assert ran == [True]
    _assert_problem(response, 500, "internal_error")
    committed = _assert_moved(db_session, presented)
    _assert_renewed_session_cookie(response, presented, committed)
    _assert_renewed_binding(response, presented)


def test_a_password_change_whose_commit_fails_answers_with_the_original_renewal(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CODE-004: the new session is issued and the commit itself fails. Nothing of the change
    stands, the original session lives on with its renewal committed at position (8), and the `500`
    carries that renewal; a drop placed before this commit would send none."""
    presented = _present(
        client, db_session, hours_left=_NEAR, password_hash=hash_password(_PASSWORD)
    )
    issued: list[bool] = []
    real_issue_session = auth_api.issue_session

    def issuing(db: Session, *args: Any, **kwargs: Any) -> Any:
        result = real_issue_session(db, *args, **kwargs)
        issued.append(True)
        return result

    def fail_once_issued(session: Session) -> None:
        if issued:
            raise RuntimeError("the password change's commit fails")

    monkeypatch.setattr("gameframework.api.auth.issue_session", issuing)
    event.listen(db_session, "before_commit", fail_once_issued)
    try:
        with _own_client(client) as own_client:
            response = own_client.post(
                "/api/v1/auth/password",
                json={"old_password": _PASSWORD, "new_password": _NEW_PASSWORD},
                headers=_csrf_headers(own_client),
            )
    finally:
        event.remove(db_session, "before_commit", fail_once_issued)

    assert issued == [True]
    _assert_problem(response, 500, "internal_error")
    assert _committed_sessions_of(db_session, presented.user_id) == [presented.sid]
    committed = _assert_moved(db_session, presented)
    _assert_renewed_session_cookie(response, presented, committed)
    _assert_renewed_binding(response, presented)


def _fail_reloads_once_armed(db_session: Session, armed: list[bool]) -> Callable[..., None]:
    """Once `armed` holds a value, reloading an attribute the session expired fails. A commit
    expires every object the session holds, the caller's own included, so this is the first read
    of any of them after the route's commit."""

    def fail_column_loads(state: ORMExecuteState) -> None:
        if armed and state.is_column_load:
            raise RuntimeError("the first read after the route's commit fails")

    event.listen(db_session, "do_orm_execute", fail_column_loads)
    return fail_column_loads


def test_a_failed_read_after_an_admins_own_deactivation_committed_sends_no_renewal(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The drop must not depend on reading the caller again after the deactivation's commit."""
    presented = _present(client, db_session, hours_left=_NEAR)
    revoked: list[bool] = []
    armed: list[bool] = []
    real_revoke_sessions = users_api.revoke_sessions

    def revoking(db: Session, user: User) -> None:
        real_revoke_sessions(db, user)
        revoked.append(True)

    def arm_once_revoked(session: Session) -> None:
        if revoked:
            armed.append(True)

    monkeypatch.setattr("gameframework.api.users.revoke_sessions", revoking)
    event.listen(db_session, "after_commit", arm_once_revoked)
    failing = _fail_reloads_once_armed(db_session, armed)
    try:
        with _own_client(client) as own_client:
            response = own_client.post(
                f"/api/v1/users/{presented.user_id}/deactivate",
                headers=_csrf_headers(own_client),
            )
    finally:
        event.remove(db_session, "do_orm_execute", failing)
        event.remove(db_session, "after_commit", arm_once_revoked)

    assert armed, "the deactivation's commit was not reached"
    _assert_no_session_cookies(response)
    assert _committed_sessions_of(db_session, presented.user_id) == []


def test_a_failed_read_after_an_admins_own_erasure_committed_sends_no_renewal(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The drop must not depend on reading the caller again after `tombstone_user`'s commit."""
    presented = _present(client, db_session, hours_left=_NEAR)
    armed: list[bool] = []
    real_tombstone_user = users_api.tombstone_user

    def tombstoning(db: Session, user: User) -> None:
        real_tombstone_user(db, user)
        armed.append(True)

    monkeypatch.setattr("gameframework.api.users.tombstone_user", tombstoning)
    failing = _fail_reloads_once_armed(db_session, armed)
    try:
        with _own_client(client) as own_client:
            response = own_client.delete(
                f"/api/v1/users/{presented.user_id}", headers=_csrf_headers(own_client)
            )
    finally:
        event.remove(db_session, "do_orm_execute", failing)

    assert armed == [True]
    _assert_problem(response, 500, "internal_error")
    assert _committed_deleted_at(db_session, presented.user_id) is not None
    _assert_no_session_cookies(response)
