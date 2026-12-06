"""RFC 9457 Problem Details (contract §7), built in one place, and the handlers that render
the agent's own refusals and the framework's: the same four the backend installs, with the
agent's codes."""

import logging
from collections.abc import Mapping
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

    def __init__(self, status: int, code: str, detail: str | None = None) -> None:
        super().__init__(detail or code)
        self.status = status
        self.code = code
        self.detail = detail


def problem_response(
    *,
    status: int,
    code: str,
    detail: str | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    body: dict[str, object] = {
        "type": "about:blank",
        "title": HTTPStatus(status).phrase,
        "status": status,
        "code": code,
    }
    if detail is not None:
        body["detail"] = detail
    return JSONResponse(
        status_code=status,
        content=body,
        media_type=PROBLEM_CONTENT_TYPE,
        headers=dict(headers) if headers else None,
    )


async def problem_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, ProblemError)
    return problem_response(status=exc.status, code=exc.code, detail=exc.detail)


def _field(location: tuple[Any, ...]) -> str:
    return ".".join(str(part) for part in location) or "body"


async def request_validation_handler(request: Request, exc: Exception) -> JSONResponse:
    """A request that is not what the contract says (§1): `400 invalid_request`, never
    FastAPI's default `422`. Only the location and the message are served: a rejected value
    can be a credential, and pydantic's `input` would echo it."""
    assert isinstance(exc, RequestValidationError)
    detail = "; ".join(f"{_field(tuple(e['loc']))}: {e['msg']}" for e in exc.errors())
    return problem_response(status=400, code="invalid_request", detail=detail)


ROUTING_CODES = {404: "route_not_found", 405: "method_not_allowed"}


async def routing_error_handler(request: Request, exc: Exception) -> Response:
    """`404`/`405` come from routing, and are the only `HTTPException`s the agent has: no route
    raises one. Only an authenticated request reaches routing (the authentication gate is
    outside it), and contract §8 audits every request but health, so the refusal is audited
    here."""
    assert isinstance(exc, StarletteHTTPException)
    code = ROUTING_CODES[exc.status_code]
    auditor: Auditor = request.app.state.auditor
    auditor.write(
        request.scope,
        phase="refused",
        outcome="refused",
        authenticated=True,
        status=exc.status_code,
        code=code,
    )
    return problem_response(status=exc.status_code, code=code, headers=exc.headers)


async def internal_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """An unhandled exception: `internal_error`, its text logged with the request id and
    never served. It runs in Starlette's outermost middleware, outside the request-id
    middleware, so the echo is set here."""
    request_id = request_id_from_scope(request.scope)
    _logger.error("unhandled exception (request_id=%s)", request_id, exc_info=exc)
    headers = {REQUEST_ID_HEADER: request_id} if request_id else None
    return problem_response(status=500, code="internal_error", headers=headers)
