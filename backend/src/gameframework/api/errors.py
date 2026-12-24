"""RFC 9457 Problem Details and the small set of §1 conventions built on top
of it (api-surface.md §1): the denial split (`forbidden`/`not_found`), the
single 429 + Retry-After shape (`too_many_requests`), and the
`Idempotency-Key` dependency — validated, format and length only, and never
echoed by a route: replay safety comes from each route's own natural business
key rather than a replay store.

The code vocabulary (`ProblemCode`), the `Problem` model the schema publishes
and the one place a body is built (`_problem_response`) are here too: a body
whose code is not in the vocabulary, or whose extension names a reserved
member, is refused there (M4 Task 6, Q8).
"""

import logging
import re
from collections.abc import Mapping, Sequence
from enum import StrEnum
from http import HTTPStatus
from typing import Annotated, Any, NoReturn, TypedDict

from fastapi import Header
from fastapi.exception_handlers import http_exception_handler as default_http_exception_handler
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict, Field
from pydantic.json_schema import SkipJsonSchema
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from gameframework.api.middleware import (
    CACHE_CONTROL_HEADER,
    NO_STORE,
    REQUEST_ID_HEADER,
    get_request_id,
    is_api_path,
    recorded_renewal_cookies,
    request_id_from_scope,
)

PROBLEM_CONTENT_TYPE = "application/problem+json"

_logger = logging.getLogger(__name__)

_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9._~-]{1,255}$")

# RFC 9457 fixes the meaning of the first five, and api-surface.md §1 fixes the other three beside
# them. An extension carrying one of their names would silently replace it when merged into the
# body — `status: "paused"` where a client expects the integer `409` is worse than no extension at
# all. Guarded once, here, rather than left to the discipline of each route that adds a member.
_RESERVED_PROBLEM_MEMBERS = frozenset(
    {"type", "title", "status", "detail", "instance", "code", "request_id", "fields"}
)


# The vocabulary: every `code` an answer can carry (api-surface.md §1, "Errors", and the sections
# that name each). The schema enumerates it, the client's types are generated from that
# enumeration, and a body whose code is not a member is refused where the body is built. A route
# passes its code as a string; a member is added here, in the document and in
# `tests/api/test_problem_vocabulary.py`'s ruled inventory in one change, never renamed without a
# ruling (M4 Q8). The docstrings below are what the published schema says of each model, so they
# say what a client needs and no more.
class ProblemCode(StrEnum):
    """Every `code` an answer can carry."""

    account_deactivated = "account_deactivated"
    activation_required = "activation_required"
    archive_entry_unsafe = "archive_entry_unsafe"
    archive_too_large = "archive_too_large"
    callback_token_invalid = "callback_token_invalid"
    captain_not_a_member = "captain_not_a_member"
    challenge_not_active = "challenge_not_active"
    challenge_not_offered = "challenge_not_offered"
    content_type_unexpected = "content_type_unexpected"
    csrf_token_invalid = "csrf_token_invalid"
    csv_file_required = "csv_file_required"
    definition_archived = "definition_archived"
    definition_invalid = "definition_invalid"
    definition_not_published = "definition_not_published"
    download_too_large = "download_too_large"
    duplicate_participation = "duplicate_participation"
    event_yaml_invalid = "event_yaml_invalid"
    event_yaml_not_found = "event_yaml_not_found"
    event_yaml_required = "event_yaml_required"
    field_not_writable = "field_not_writable"
    flag_incorrect = "flag_incorrect"
    forward_auth_denied = "forward_auth_denied"
    idempotency_key_invalid = "idempotency_key_invalid"
    internal_error = "internal_error"
    invalid_credentials = "invalid_credentials"
    invalid_status_transition = "invalid_status_transition"
    job_key_live = "job_key_live"
    job_not_dead = "job_not_dead"
    method_not_allowed = "method_not_allowed"
    object_not_found = "object_not_found"
    otp_invalid = "otp_invalid"
    otp_not_applicable = "otp_not_applicable"
    participation_held = "participation_held"
    participation_not_found = "participation_not_found"
    placeholder_unresolved = "placeholder_unresolved"
    preflight_not_current = "preflight_not_current"
    previous_run_not_removed = "previous_run_not_removed"
    provision_not_failed = "provision_not_failed"
    rate_limited = "rate_limited"
    redirect_host_changed = "redirect_host_changed"
    redirect_limit_exceeded = "redirect_limit_exceeded"
    request_invalid = "request_invalid"
    revision_mismatch = "revision_mismatch"
    role_denied = "role_denied"
    roster_frozen = "roster_frozen"
    route_not_found = "route_not_found"
    run_active = "run_active"
    run_destroyed = "run_destroyed"
    run_not_running = "run_not_running"
    run_not_started = "run_not_started"
    run_paused = "run_paused"
    run_references_definition = "run_references_definition"
    self_role_change_denied = "self_role_change_denied"
    session_cookie_ambiguous = "session_cookie_ambiguous"
    session_invalid = "session_invalid"
    session_required = "session_required"
    session_restricted = "session_restricted"
    solve_mode_mismatch = "solve_mode_mismatch"
    source_blocked = "source_blocked"
    source_not_https = "source_not_https"
    source_unreachable = "source_unreachable"
    staff_account = "staff_account"
    structural_change_rejected = "structural_change_rejected"
    team_occupied = "team_occupied"


PROBLEM_CODES: frozenset[str] = frozenset(code.value for code in ProblemCode)


class FieldError(TypedDict):
    field: str
    message: str


class ProblemField(BaseModel):
    """One entry of a Problem's `fields`: a location and what is wrong with it."""

    field: str
    message: str


def _absent_not_null(schema: dict[str, Any]) -> None:
    """An optional member is absent when the answer has none; the schema must not say its default is
    `null`, which its type does not admit."""
    schema.pop("default", None)


# A model for the schema alone: bodies are built by `_problem_response`, which this does not
# replace, and an answer is held against this model by `tests/api/test_openapi_contract.py` and
# `tests/api/test_problem_vocabulary.py`. `detail` and `fields` are absent when the answer has
# none, never `null`, hence `SkipJsonSchema` on their `None`. An extension member is allowed
# (`extra="allow"`), named for what it carries and never one of the eight reserved members.
class Problem(BaseModel):
    """An error answer: RFC 9457 Problem Details with a stable, machine-readable `code`."""

    model_config = ConfigDict(extra="allow")

    type: str
    title: str
    status: int
    code: ProblemCode
    request_id: str
    detail: str | SkipJsonSchema[None] = Field(default=None, json_schema_extra=_absent_not_null)
    fields: list[ProblemField] | SkipJsonSchema[None] = Field(
        default=None, json_schema_extra=_absent_not_null
    )


# What every operation declares for a failure: `default`, because a failure's status is the
# route's and the framework's to choose, and the body is always the one `Problem`. A model is not
# named here: FastAPI would publish it under the route's own media type as well, and the contract
# is `application/problem+json` alone.
PROBLEM_RESPONSES: dict[int | str, dict[str, Any]] = {
    "default": {
        "description": "An error answer: RFC 9457 Problem Details with a stable `code`.",
        "content": {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
    }
}


def problem_schemas() -> dict[str, dict[str, Any]]:
    """The components `PROBLEM_RESPONSES` refers to — `Problem`, `ProblemCode`, `ProblemField` —
    for the schema to carry beside the models the routes name."""
    schema = Problem.model_json_schema(
        ref_template="#/components/schemas/{model}", mode="serialization"
    )
    definitions: dict[str, dict[str, Any]] = schema.pop("$defs", {})
    return {"Problem": schema, **definitions}


class ProblemError(Exception):
    """Raised anywhere in a route, rendered by `problem_error_handler`. The
    machine-readable `code` is the contract; `detail` is English prose, not
    the contract (ADR-0017, api-surface.md §1).
    """

    def __init__(
        self,
        status: int,
        code: str,
        detail: str | None = None,
        fields: Sequence[FieldError] | None = None,
        extensions: dict[str, object] | None = None,
        headers: Sequence[tuple[str, str]] = (),
    ) -> None:
        super().__init__(detail or code)
        self.status = status
        self.code = code
        self.detail = detail
        self.fields = fields
        self.extensions = extensions
        # Response headers the error carries itself — a name may repeat, as Set-Cookie does. A
        # header set on a route's injected Response before raising never reaches the client: the
        # handler below builds a response of its own (M3 Task 8 Step 3, Finding 1).
        self.headers = headers


class RateLimitError(ProblemError):
    """The single `429` + `Retry-After` shape fixed here rather than
    invented per route (api-surface.md §1)."""

    def __init__(
        self, retry_after: int, code: str = "rate_limited", detail: str | None = None
    ) -> None:
        super().__init__(status=429, code=code, detail=detail)
        self.retry_after = retry_after


def forbidden(code: str, detail: str | None = None) -> NoReturn:
    """A role that may not call this route at all (api-surface.md §1)."""
    raise ProblemError(status=403, code=code, detail=detail)


def not_found(code: str, detail: str | None = None) -> NoReturn:
    """Non-disclosure only: an object outside the session's scope, or a
    staff target for a gameadmin (api-surface.md §1)."""
    raise ProblemError(status=404, code=code, detail=detail)


def too_many_requests(
    retry_after: int, code: str = "rate_limited", detail: str | None = None
) -> NoReturn:
    raise RateLimitError(retry_after=retry_after, code=code, detail=detail)


def _problem_response(
    *,
    status: int,
    code: str,
    request_id: str,
    detail: str | None = None,
    fields: Sequence[FieldError] | None = None,
    extensions: Mapping[str, object] | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    """The one place a problem body is built (api-surface.md §1), whether a
    route raised the error or the framework did — so the one place the contract is held: the code
    is in the vocabulary, and no extension member carries a reserved name. Both refusals are
    explicit raises and not `assert` statements, which `python -O` strips (Working Agreement:
    enforce a contract by an unconditional check); each carries a message of its own, so a test can
    tell which one refused.
    """
    if code not in PROBLEM_CODES:
        raise AssertionError(
            f"Problem code {code!r} is not in the Problem code vocabulary (api-surface.md §1) — "
            f"add it to ProblemCode, to the document and to the ruled inventory, or correct the "
            f"raise site"
        )
    body: dict[str, object] = {
        "type": "about:blank",
        "title": HTTPStatus(status).phrase,
        "status": status,
        "code": code,
        "request_id": request_id,
    }
    if detail is not None:
        body["detail"] = detail
    if fields is not None:
        body["fields"] = list(fields)
    if extensions is not None:
        collisions = _RESERVED_PROBLEM_MEMBERS & extensions.keys()
        if collisions:
            # Unconditional, not `assert`: this enforces a contract rather
            # than documenting an invariant, and `python -O`/`PYTHONOPTIMIZE`
            # strip `assert` statements — which would silently restore the
            # `body.update()` overwrite this guard exists to prevent, in the
            # one place api-surface.md §1 tells every route it need not
            # check for itself (Working Agreement standard).
            raise AssertionError(
                f"ProblemError extensions collide with reserved Problem Details "
                f"member(s) {sorted(collisions)} (api-surface.md §1) — rename "
                f"at the raise site"
            )
        body.update(extensions)
    return JSONResponse(
        status_code=status,
        content=body,
        media_type=PROBLEM_CONTENT_TYPE,
        headers={REQUEST_ID_HEADER: request_id, **(headers or {})},
    )


async def problem_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, ProblemError)
    headers = {"Retry-After": str(exc.retry_after)} if isinstance(exc, RateLimitError) else None
    response = _problem_response(
        status=exc.status,
        code=exc.code,
        request_id=get_request_id() or "",
        detail=exc.detail,
        fields=exc.fields,
        extensions=exc.extensions,
        headers=headers,
    )
    for name, value in exc.headers:
        response.headers.append(name, value)
    return response


async def request_validation_handler(request: Request, exc: Exception) -> JSONResponse:
    """A request the framework's own validation refuses, before any route
    logic runs (api-surface.md §1): `request_invalid`, one `fields` entry
    per offending location. Only the message is serialized — pydantic's
    `input` would echo the submitted value back, and a rejected body can be
    a password.

    A route's own `422` (`idempotency_key_invalid`, `participation_not_found`)
    is a `ProblemError` and never reaches this handler, so `request_invalid`
    does not replace a named code.
    """
    assert isinstance(exc, RequestValidationError)
    fields = [
        FieldError(field=".".join(str(part) for part in error["loc"]), message=error["msg"])
        for error in exc.errors()
    ]
    return _problem_response(
        status=422,
        code="request_invalid",
        request_id=request_id_from_scope(request.scope),
        fields=fields,
    )


_ROUTING_CODES = {404: "route_not_found", 405: "method_not_allowed"}


async def http_exception_handler(request: Request, exc: Exception) -> Response:
    """The `HTTPException`s the framework itself raises (api-surface.md §1).
    One app route raises one too, on purpose: `GET /internal/traefik-config`
    refuses a poll without the proxy secret with the very `404` routing
    raises for a path no route serves, so the two answers are one rendering
    (`api/proxy.py`). Every other one reaching this handler is the
    framework's:

    - `404` / `405` come from routing: no route serves the path
      (`route_not_found`) or the route does not serve the method
      (`method_not_allowed`, with the `Allow` header the router set).
    - `400` comes from a body the framework cannot parse — FastAPI for its
      own body handling, Starlette's `request.form()` for a malformed
      multipart body, as the two upload routes read theirs. That is
      `request_invalid` with the status kept at `400` and a single
      `fields` entry, `body`, carrying the parser's message and none of
      what was submitted.

    Any other status is left to the framework's default.
    """
    assert isinstance(exc, StarletteHTTPException)
    request_id = request_id_from_scope(request.scope)
    if exc.status_code == 400:
        return _problem_response(
            status=400,
            code="request_invalid",
            request_id=request_id,
            fields=[FieldError(field="body", message=str(exc.detail))],
            headers=exc.headers,
        )
    code = _ROUTING_CODES.get(exc.status_code)
    if code is None:
        return await default_http_exception_handler(request, exc)
    return _problem_response(
        status=exc.status_code, code=code, request_id=request_id, headers=exc.headers
    )


async def internal_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """An unhandled exception (api-surface.md §1): `internal_error`, its text
    logged with the request id and never serialized.

    This runs in Starlette's outermost `ServerErrorMiddleware`, outside
    `RequestIdMiddleware` and after that middleware has reset its context
    variable — so the id comes from the scope, and `X-Request-Id` is set
    here because the middleware's own send wrapper is not in this path — and so is
    `Cache-Control: no-store` on the API surface, for the same reason (§1, "Caching").
    """
    request_id = request_id_from_scope(request.scope)
    _logger.error("unhandled exception (request_id=%s)", request_id, exc_info=exc)
    response = _problem_response(
        status=500,
        code="internal_error",
        request_id=request_id,
        headers={CACHE_CONTROL_HEADER: NO_STORE} if is_api_path(request.url.path) else None,
    )
    # The session's sliding renewal, committed before the route raised, for the reason above:
    # `SessionRenewalMiddleware`'s send wrapper is not in this path either (M4 Task 3).
    for value in recorded_renewal_cookies(request.scope):
        response.headers.append("set-cookie", value)
    return response


async def idempotency_key(
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> str | None:
    if idempotency_key is None:
        return None
    if not _IDEMPOTENCY_KEY_RE.fullmatch(idempotency_key):
        raise ProblemError(
            status=422,
            code="idempotency_key_invalid",
            detail="Idempotency-Key must be 1-255 characters from [A-Za-z0-9._~-]",
        )
    return idempotency_key
