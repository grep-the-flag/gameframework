"""X-Request-Id (api-surface.md §1): accepts an inbound id or mints a UUID,
sets it on the response and on a ContextVar so `errors.py`'s exception
handler can echo it into the Problem Details body. And `Cache-Control:
no-store` (§1, "Caching"): on every `/api/v1` response, set once here and not
per route.

Pure ASGI rather than `BaseHTTPMiddleware`: this runs in the same task as
the rest of the request, so the ContextVar set here is visible everywhere
downstream, including inside the exception handler, with no task-boundary
surprises to reason about.
"""

import uuid
from contextvars import ContextVar

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

REQUEST_ID_HEADER = "X-Request-Id"
CACHE_CONTROL_HEADER = "Cache-Control"
NO_STORE = "no-store"
API_PREFIX = "/api/v1"
_STATE_KEY = "request_id"

_request_id: ContextVar[str | None] = ContextVar("request_id", default=None)


def get_request_id() -> str | None:
    return _request_id.get()


def request_id_from_scope(scope: Scope) -> str:
    """The id for a request, read from the ASGI scope rather than the
    ContextVar. The `500` handler runs in Starlette's outermost
    `ServerErrorMiddleware`, after this middleware has reset the ContextVar,
    so only the scope — the one dict every layer of the request shares —
    still carries the id by then.
    """
    return scope.get("state", {}).get(_STATE_KEY, "")


class RequestIdMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = MutableHeaders(scope=scope)
        request_id = headers.get(REQUEST_ID_HEADER.lower()) or str(uuid.uuid4())
        token = _request_id.set(request_id)
        scope.setdefault("state", {})[_STATE_KEY] = request_id

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                response_headers = MutableHeaders(scope=message)
                response_headers[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            _request_id.reset(token)


def is_api_path(path: str) -> bool:
    return path == API_PREFIX or path.startswith(f"{API_PREFIX}/")


class NoStoreMiddleware:
    """Every `/api/v1` response carries `Cache-Control: no-store` (api-surface.md §1, "Caching"):
    the API is authenticated and some answers carry credentials, so the header is the surface's and
    not any route's — a route that forgot it would be the one that leaked. Set unconditionally, so
    a route cannot loosen it. A response outside the surface is left as it is.

    An unhandled exception is answered by Starlette's outermost `ServerErrorMiddleware`, outside
    this one; `errors.internal_error_handler` sets the same header for the same reason it sets
    `X-Request-Id`.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not is_api_path(scope["path"]):
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)[CACHE_CONTROL_HEADER] = NO_STORE
            await send(message)

        await self.app(scope, receive, send_wrapper)
