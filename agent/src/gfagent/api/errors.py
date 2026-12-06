"""RFC 9457 Problem Details (contract §7), built in one place, and the handlers that render
the agent's own refusals and the framework's: the same four the backend installs, with the
agent's codes."""

import logging
from collections.abc import Mapping, Sequence
from http import HTTPStatus
from typing import Any

from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from gfagent.api.middleware import REQUEST_ID_HEADER, request_id_from_scope
from gfagent.audit import Auditor

PROBLEM_CONTENT_TYPE = "application/problem+json"

_logger = logging.getLogger(__name__)


class ProblemError(Exception):
    """Raised anywhere in a route or a driver, rendered by `problem_error_handler`. The
    status code carries the class (contract §1) and `code` is the identifier of §7; `detail`
    names the field or the object and never carries a secret or a request body."""

    def __init__(
        self,
        status: int,
        code: str,
        detail: str | None = None,
        *,
        extensions: Mapping[str, object] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(detail or code)
        self.status = status
        self.code = code
        self.detail = detail
        self.extensions = extensions
        self.headers = headers


# The members RFC 9457 and this agent's own convention give every body (§7). An extension member
# may not take one of these names: it would replace the member it shares a name with.
RESERVED_MEMBERS = frozenset({"type", "title", "status", "code", "detail"})


def problem_response(
    *,
    status: int,
    code: str,
    detail: str | None = None,
    headers: Mapping[str, str] | None = None,
    extensions: Mapping[str, object] | None = None,
) -> JSONResponse:
    body: dict[str, object] = {
        "type": "about:blank",
        "title": HTTPStatus(status).phrase,
        "status": status,
        "code": code,
    }
    if detail is not None:
        body["detail"] = detail
    if extensions:
        # Defended where the members merge, with a raise and never an `assert`: `python -O`
        # strips an assert, and a key that replaced `status` would serve 409 as "paused".
        collisions = RESERVED_MEMBERS & extensions.keys()
        if collisions:
            raise ValueError(f"extension members may not be named {sorted(collisions)}")
        body.update(extensions)
    return JSONResponse(
        status_code=status,
        content=body,
        media_type=PROBLEM_CONTENT_TYPE,
        headers=dict(headers) if headers else None,
    )


async def problem_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, ProblemError)
    return problem_response(
        status=exc.status,
        code=exc.code,
        detail=exc.detail,
        headers=exc.headers,
        extensions=exc.extensions,
    )


def _field(location: tuple[Any, ...]) -> str:
    return ".".join(str(part) for part in location) or "body"


ROUTING_CODES = {404: "route_not_found", 405: "method_not_allowed"}
_SPECIFIC_CODES = frozenset({"reference_not_pinned", "invalid_resources", "port_reserved"})


def problem_code(errors: Sequence[Any]) -> str:
    """The code of a request refused on validation: the first error's own when it is one of the
    contract's specific codes (§7), `invalid_request` otherwise."""
    first = errors[0]["type"]
    return first if first in _SPECIFIC_CODES else "invalid_request"


async def request_validation_handler(request: Request, exc: Exception) -> JSONResponse:
    """A request that is not what the contract says (§1): `400`, never FastAPI's default
    `422`. Only the location and the message are served: a rejected value can be a credential,
    and pydantic's `input` would echo it."""
    assert isinstance(exc, RequestValidationError)
    errors = exc.errors()
    detail = "; ".join(f"{_field(tuple(e['loc']))}: {e['msg']}" for e in errors)
    return problem_response(status=400, code=problem_code(errors), detail=detail)


async def http_error_handler(request: Request, exc: Exception) -> Response:
    """Every `HTTPException`, so that every status answers Problem Details. `404`/`405` come
    from routing; no route of the agent raises another, but the framework can. Only an
    authenticated request gets here (the authentication gate is outside routing), and contract
    §8 audits every request but health, so the answer is audited. A `4xx` is a refusal, a `5xx`
    an error; the code is `invalid_request` or `internal_error` unless routing names it. The
    exception's own text is never served."""
    assert isinstance(exc, StarletteHTTPException)
    status = exc.status_code
    code = ROUTING_CODES.get(status) or ("invalid_request" if status < 500 else "internal_error")
    auditor: Auditor = request.app.state.auditor
    auditor.write(
        request.scope,
        phase="refused" if status < 500 else "finished",
        outcome="refused" if status < 500 else "error",
        authenticated=True,
        status=status,
        code=code,
    )
    return problem_response(status=status, code=code, headers=exc.headers)


async def internal_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """An unhandled exception: `internal_error`, its text logged with the request id and
    never served. It runs in Starlette's outermost middleware, outside the request-id
    middleware, so the echo is set here."""
    request_id = request_id_from_scope(request.scope)
    _logger.error("unhandled exception (request_id=%s)", request_id, exc_info=exc)
    headers = {REQUEST_ID_HEADER: request_id} if request_id else None
    return problem_response(status=500, code="internal_error", headers=headers)
