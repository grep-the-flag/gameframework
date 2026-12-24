"""The code vocabulary and the Problem body's contract (api-surface.md §1, "Errors"; M4 Task 6,
Q8, PLAN-030).

Four things are bound here, none of them by the suite that happens to raise a code:

- the vocabulary is the ruled inventory of 64 codes, and it is what `src/` raises, read statically,
  so a route raising a code that is not listed fails here and a listed code nothing raises does too;
- a body is held to the vocabulary and to the eight reserved members where it is built, in the one
  function every Problem passes, and the refusal is an explicit `AssertionError` that survives
  `python -O` (an `assert` statement would not);
- an answer of every status the code raises, built by a real route or by the framework's own
  handlers, validates against the schema's `Problem`;
- the paused-run `503` is held in `tests/solve/test_flag.py`, where the fixtures that build it live.
"""

import ast
import asyncio
import json
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy.orm import Session
from starlette.requests import Request
from starlette.responses import JSONResponse

import gameframework
from gameframework.api.errors import (
    PROBLEM_CODES,
    ProblemCode,
    ProblemError,
    problem_error_handler,
)
from gameframework.db.models.identity import Role
from gameframework.main import app
from gameframework.services.passwords import hash_password

from ..conftest import (
    make_blocked_address,
    make_event_definition,
    make_event_run,
    make_user,
    sign_in_directly,
)
from .problem_schema import assert_is_a_problem

# The ruled inventory (M4-Plan-Findings.md, "After Step 2"; api-surface.md §1 and the sections the
# codes are named in). A code is added here in the same change that adds it to the vocabulary and
# to the document, and nowhere else.
RULED_INVENTORY = frozenset(
    {
        "account_deactivated", "activation_required", "archive_entry_unsafe", "archive_too_large",
        "callback_token_invalid", "captain_not_a_member", "challenge_not_active",
        "challenge_not_offered", "content_type_unexpected", "csrf_token_invalid",
        "csv_file_required", "definition_archived", "definition_invalid",
        "definition_not_published", "download_too_large", "duplicate_participation",
        "event_yaml_invalid", "event_yaml_not_found", "event_yaml_required", "field_not_writable",
        "flag_incorrect", "forward_auth_denied", "idempotency_key_invalid", "internal_error",
        "invalid_credentials", "invalid_status_transition", "job_key_live", "job_not_dead",
        "method_not_allowed", "object_not_found", "otp_invalid", "otp_not_applicable",
        "participation_held",
        "participation_not_found", "placeholder_unresolved", "preflight_not_current",
        "previous_run_not_removed", "provision_not_failed", "rate_limited",
        "redirect_host_changed", "redirect_limit_exceeded", "request_invalid", "revision_mismatch",
        "role_denied", "roster_frozen", "route_not_found", "run_active", "run_destroyed",
        "run_not_running", "run_not_started", "run_paused", "run_references_definition",
        "self_role_change_denied", "session_cookie_ambiguous", "session_invalid",
        "session_required", "session_restricted", "solve_mode_mismatch", "source_blocked",
        "source_not_https", "source_unreachable", "staff_account", "structural_change_rejected",
        "team_occupied",
    }
)  # fmt: skip

ADMIN_PASSWORD = "Admin-Passw0rd!"

_SRC = Path(gameframework.__file__).parent
_PROBLEM_HELPERS = {
    "ProblemError",
    "forbidden",
    "not_found",
    "too_many_requests",
    "RateLimitError",
    "_problem_response",
}
_FIXED_STATUS = {
    "forbidden": 403,
    "not_found": 404,
    "too_many_requests": 429,
    "RateLimitError": 429,
}


def _constant(node: ast.expr | None, module: dict[str, object]) -> object | None:
    """A literal, or a module-level name bound to one; anything else is not a literal."""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return module.get(node.id)
    return None


def _call_name(call: ast.Call) -> str | None:
    function = call.func
    if isinstance(function, ast.Name):
        return function.id
    if isinstance(function, ast.Attribute):
        return function.attr
    return None


def _argument(call: ast.Call, position: int, keyword: str) -> ast.expr | None:
    for given in call.keywords:
        if given.arg == keyword:
            return given.value
    return call.args[position] if len(call.args) > position else None


def _read_src() -> tuple[set[str], set[int]]:
    """Every code and every status `src/` can put in a Problem, read from the syntax tree: the
    literal at each call that builds one, the codes the fetch service carries (`FetchError`), the
    routing table of the framework handler, and the default code of the rate-limit helpers."""
    codes: set[str] = set()
    statuses: set[int] = set()
    for path in sorted(_SRC.rglob("*.py")):
        tree = ast.parse(path.read_text())
        module: dict[str, object] = {}
        for node in tree.body:
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        module[target.id] = node.value.value
            if (
                isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Dict)
                and any(isinstance(t, ast.Name) and t.id == "_ROUTING_CODES" for t in node.targets)
            ):
                for key, value in zip(node.value.keys, node.value.values, strict=True):
                    assert isinstance(key, ast.Constant) and isinstance(value, ast.Constant)
                    assert isinstance(key.value, int)
                    statuses.add(key.value)
                    codes.add(str(value.value))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                arguments = node.args
                names = [a.arg for a in arguments.args][
                    len(arguments.args) - len(arguments.defaults) :
                ]
                for name, default in zip(names, arguments.defaults, strict=True):
                    if name == "code" and isinstance(default, ast.Constant):
                        codes.add(str(default.value))
            if not isinstance(node, ast.Call):
                continue
            name = _call_name(node)
            if name == "FetchError":
                code = _constant(_argument(node, 0, "code"), module)
                assert isinstance(code, str), ast.unparse(node)
                codes.add(code)
            if name not in _PROBLEM_HELPERS:
                continue
            if name == "ProblemError":
                code_node, status_node = _argument(node, 1, "code"), _argument(node, 0, "status")
            elif name == "_problem_response":
                code_node, status_node = _argument(node, 99, "code"), _argument(node, 99, "status")
            elif name in ("forbidden", "not_found"):
                code_node, status_node = _argument(node, 0, "code"), None
            else:
                code_node, status_node = _argument(node, 1, "code"), None
            code = _constant(code_node, module)
            if isinstance(code, str):
                codes.add(code)
            status = _FIXED_STATUS.get(name) or _constant(status_node, module)
            if isinstance(status, int):
                statuses.add(status)
    return codes, statuses


# --------------------------------------------------------------------------
# The vocabulary is the ruled inventory, and what src/ raises
# --------------------------------------------------------------------------


def test_the_vocabulary_is_the_ruled_inventory() -> None:
    assert len(RULED_INVENTORY) == 64
    assert {code.value for code in ProblemCode} == RULED_INVENTORY
    assert PROBLEM_CODES == RULED_INVENTORY


def test_the_vocabulary_is_what_src_raises() -> None:
    """A route that raises a code the vocabulary does not hold fails here, and so does a member no
    code path raises. Read statically, so it does not depend on a test having driven the route."""
    raised, _ = _read_src()

    assert raised - PROBLEM_CODES == set(), "raised in src/, not in the vocabulary"
    assert PROBLEM_CODES - raised == set(), "in the vocabulary, raised nowhere in src/"


def test_the_static_read_finds_the_codes_it_is_meant_to() -> None:
    """The control of the two tests above: a read that found nothing would pass both vacuously.
    One code of each way in — a route literal, the fetch service, the routing table, the default of
    the rate-limit helper, and the constant the forward-auth route raises."""
    raised, statuses = _read_src()

    assert {
        "roster_frozen",
        "source_unreachable",
        "route_not_found",
        "rate_limited",
        "forward_auth_denied",
        "request_invalid",
        "internal_error",
    } <= raised
    assert statuses == {400, 401, 403, 404, 405, 409, 412, 422, 429, 500, 503}


# --------------------------------------------------------------------------
# A body is held to the vocabulary and the reserved members where it is built
# --------------------------------------------------------------------------

_RESERVED = ["type", "title", "status", "detail", "instance", "code", "request_id", "fields"]


@pytest.fixture()
def problem_routes() -> Iterator[None]:
    """Temporary routes on the shared `app`, removed with the schema cached while they were
    mounted, as `test_conventions.py` does."""
    router = APIRouter(prefix="/api/v1/_test")

    @router.get("/unlisted-code")
    def unlisted_code() -> None:
        raise ProblemError(409, "not_a_listed_code")

    @router.get("/extension/{member}")
    def extension(member: str) -> None:
        raise ProblemError(409, "roster_frozen", extensions={member: "x"})

    routes_before = list(app.router.routes)
    app.include_router(router)
    try:
        yield
    finally:
        app.router.routes = routes_before
        app.openapi_schema = None


def test_a_code_outside_the_vocabulary_is_refused_where_the_body_is_built(
    client: TestClient, problem_routes: None
) -> None:
    with pytest.raises(AssertionError, match="not in the Problem code vocabulary"):
        client.get("/api/v1/_test/unlisted-code")


@pytest.mark.parametrize("member", _RESERVED)
def test_an_extension_named_after_a_reserved_member_is_refused(
    client: TestClient, problem_routes: None, member: str
) -> None:
    """The code is a listed one, so the only thing the body can be refused for is the collision —
    and the test matches the collision's own message, so a refusal for the wrong reason fails."""
    with pytest.raises(AssertionError, match=f"reserved Problem Details member.*'{member}'"):
        client.get(f"/api/v1/_test/extension/{member}")


def test_an_ordinary_extension_member_passes(client: TestClient, problem_routes: None) -> None:
    response = client.get("/api/v1/_test/extension/run_status")

    body = assert_is_a_problem(response, status=409, code="roster_frozen")
    assert body["run_status"] == "x"


def test_the_refusals_hold_under_python_dash_o() -> None:
    """`-O` strips `assert` statements. The refusals are explicit raises, so both still happen: the
    one place api-surface.md §1 tells every route it need not check for itself."""
    script = (
        "from fastapi import FastAPI\n"
        "from fastapi.testclient import TestClient\n"
        "from gameframework.api.errors import ProblemError, problem_error_handler\n"
        "app = FastAPI()\n"
        "app.add_exception_handler(ProblemError, problem_error_handler)\n"
        "@app.get('/unlisted')\n"
        "def unlisted(): raise ProblemError(409, 'not_a_listed_code')\n"
        "@app.get('/shadow')\n"
        "def shadow(): raise ProblemError(409, 'roster_frozen', extensions={'code': 'x'})\n"
        "assert not __debug__\n"
        "for path in ('/unlisted', '/shadow'):\n"
        "    try:\n"
        "        TestClient(app).get(path)\n"
        "    except AssertionError as refusal:\n"
        "        print('refused', path, refusal)\n"
    )

    done = subprocess.run(
        [sys.executable, "-O", "-c", script], capture_output=True, text=True, check=False
    )

    assert done.returncode == 0, done.stderr
    refused = {
        line.split()[1]: line for line in done.stdout.splitlines() if line.startswith("refused ")
    }
    # Each by its own message: any other `AssertionError` on the path is not the refusal.
    assert "not in the Problem code vocabulary" in refused.get("/unlisted", ""), done.stdout
    assert "reserved Problem Details member" in refused.get("/shadow", ""), done.stdout


def _render(exc: ProblemError) -> JSONResponse:
    """The handler every raised `ProblemError` goes through, called directly: the checks are held
    at the one place the body is built, and a test that sets a value on an error already built
    reaches that place and not the constructor (CODE-003)."""
    return asyncio.run(problem_error_handler(Request({"type": "http", "headers": []}), exc))


def test_the_renderer_refuses_a_code_set_after_the_error_was_built() -> None:
    exc = ProblemError(409, "roster_frozen")
    exc.code = "not_a_listed_code"

    with pytest.raises(AssertionError, match="not in the Problem code vocabulary"):
        _render(exc)


@pytest.mark.parametrize("member", _RESERVED)
def test_the_renderer_refuses_a_reserved_extension_set_after_the_error_was_built(
    member: str,
) -> None:
    exc = ProblemError(409, "roster_frozen")
    extensions: dict[str, object] = {member: "x"}
    exc.extensions = extensions

    with pytest.raises(AssertionError, match=f"reserved Problem Details member.*'{member}'"):
        _render(exc)


def test_the_renderer_passes_a_listed_code_and_an_ordinary_extension() -> None:
    """The control of the three above: the same error, built the same way, renders."""
    exc = ProblemError(409, "roster_frozen")
    extensions: dict[str, object] = {"run_status": "paused"}
    exc.extensions = extensions

    body = json.loads(bytes(_render(exc).body))

    assert body["code"] == "roster_frozen"
    assert body["run_status"] == "paused"


# --------------------------------------------------------------------------
# One real answer of every status, held against the schema's Problem
# --------------------------------------------------------------------------


def _login_as_admin(client: TestClient, db_session: Session) -> None:
    admin = make_user(
        db_session,
        role=Role.admin,
        must_change_password=False,
        password_hash=hash_password(ADMIN_PASSWORD),
    )
    response = client.post(
        "/api/v1/auth/login", json={"username": admin.username, "password": ADMIN_PASSWORD}
    )
    assert response.status_code == 200, response.text


Case = Callable[[TestClient, Session, pytest.MonkeyPatch], Response]


def _unparseable_multipart(client: TestClient, db: Session, _: pytest.MonkeyPatch) -> Response:
    _login_as_admin(client, db)
    return client.post(
        "/api/v1/event-definitions/import",
        content=b"not a multipart body",
        headers={"Content-Type": "multipart/form-data"},
    )


def _no_session(client: TestClient, db: Session, _: pytest.MonkeyPatch) -> Response:
    return client.get("/api/v1/auth/session")


def _player_on_an_admin_route(client: TestClient, db: Session, _: pytest.MonkeyPatch) -> Response:
    sign_in_directly(client, db, make_user(db, role=Role.player))
    return client.get("/api/v1/users")


def _no_such_route(client: TestClient, db: Session, _: pytest.MonkeyPatch) -> Response:
    return client.get("/api/v1/no-such-route")


def _wrong_method(client: TestClient, db: Session, _: pytest.MonkeyPatch) -> Response:
    return client.post("/api/v1/info")


def _unpublish_a_draft(client: TestClient, db: Session, _: pytest.MonkeyPatch) -> Response:
    _login_as_admin(client, db)
    definition = make_event_definition(db)
    return client.post(f"/api/v1/event-definitions/{definition.id}/unpublish")


def _patch_without_if_match(client: TestClient, db: Session, _: pytest.MonkeyPatch) -> Response:
    _login_as_admin(client, db)
    definition = make_event_definition(db)
    return client.patch(
        f"/api/v1/event-definitions/{definition.id}", json={"name": {"en": "Renamed"}}
    )


def _invalid_body(client: TestClient, db: Session, _: pytest.MonkeyPatch) -> Response:
    _login_as_admin(client, db)
    return client.post("/api/v1/users", json={"username": "new-gameadmin", "role": "gameadmin"})


def _two_fields_outside_the_whitelist(
    client: TestClient, db: Session, _: pytest.MonkeyPatch
) -> Response:
    _login_as_admin(client, db)
    run = make_event_run(db)
    return client.patch(f"/api/v1/runs/{run.id}", json={"status": "paused", "theme": "default"})


def _blocked_source(client: TestClient, db: Session, _: pytest.MonkeyPatch) -> Response:
    now = datetime.now(UTC)
    make_blocked_address(
        db, address="127.0.0.1/32", blocked_at=now, expires_at=now + timedelta(hours=1)
    )
    return client.post("/api/v1/auth/login", json={"username": "nobody", "password": "x"})


def _unhandled_exception(
    client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch
) -> Response:
    """`GET /users` made to raise from inside `paginate`, answered through a client that does not
    re-raise, carrying the admin's cookies over (as `test_error_contract.py` does)."""
    _login_as_admin(client, db)

    def raising(*args: object, **kwargs: object) -> None:
        raise RuntimeError("sentinel")

    monkeypatch.setattr("gameframework.api.users.paginate", raising)
    with TestClient(
        app,
        base_url="https://app.event.example.com",
        client=("127.0.0.1", 50000),
        raise_server_exceptions=False,
    ) as own_client:
        for cookie in client.cookies.jar:
            own_client.cookies.jar.set_cookie(cookie)
        return own_client.get("/api/v1/users")


_ANSWERS: list[tuple[str, Case, int, str]] = [
    ("unparseable-multipart", _unparseable_multipart, 400, "request_invalid"),
    ("no-session", _no_session, 401, "session_required"),
    ("role-denied", _player_on_an_admin_route, 403, "role_denied"),
    ("no-such-route", _no_such_route, 404, "route_not_found"),
    ("wrong-method", _wrong_method, 405, "method_not_allowed"),
    ("unpublish-a-draft", _unpublish_a_draft, 409, "invalid_status_transition"),
    ("patch-without-if-match", _patch_without_if_match, 412, "revision_mismatch"),
    ("invalid-body", _invalid_body, 422, "request_invalid"),
    ("fields-outside-whitelist", _two_fields_outside_the_whitelist, 422, "field_not_writable"),
    ("blocked-source", _blocked_source, 429, "source_blocked"),
    ("unhandled-exception", _unhandled_exception, 500, "internal_error"),
]

# The paused-run 503 is built by `tests/solve/test_flag.py`, which holds the fixtures that make a
# run with a team and a challenge to submit a flag to.
_ANSWERED_ELSEWHERE = {503}


@pytest.mark.parametrize(
    ("case", "status", "code"),
    [pytest.param(case, status, code, id=name) for name, case, status, code in _ANSWERS],
)
def test_real_answers_validate_against_the_declared_model(
    client: TestClient,
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    case: Case,
    status: int,
    code: str,
) -> None:
    response = case(client, db_session, monkeypatch)

    body: dict[str, Any] = assert_is_a_problem(response, status=status, code=code)
    assert body["request_id"] == response.headers["X-Request-Id"]
    assert uuid.UUID(body["request_id"])


def test_a_refusal_naming_two_fields_carries_one_entry_each(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`field_not_writable` uses the Problem's own `fields`, one `{field, message}` per refused
    name, and no extension member of that name (Q8, point 2): the exact set, in length too, so an
    entry dropped or repeated is a failure."""
    response = _two_fields_outside_the_whitelist(client, db_session, monkeypatch)

    body = assert_is_a_problem(response, status=422, code="field_not_writable")
    entries = body["fields"]
    assert [entry["field"] for entry in entries] == ["status", "theme"]
    assert all(isinstance(entry["message"], str) and entry["message"] for entry in entries)
    assert all(set(entry) == {"field", "message"} for entry in entries)


def test_the_answers_held_here_and_elsewhere_cover_every_status_src_can_raise() -> None:
    _, statuses = _read_src()

    held = {status for _, _, status, _ in _ANSWERS} | _ANSWERED_ELSEWHERE

    assert held == statuses
