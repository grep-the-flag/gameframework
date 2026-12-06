"""X-Request-ID (contract §1): echoed on the response and recorded in the audit record when the
caller sent one, and used for nothing else. The agent mints none."""

import re

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

REQUEST_ID_HEADER = "X-Request-ID"
_STATE_KEY = "request_id"
# Printable ASCII, at most 64 characters. An id outside that is treated as not sent.
_REQUEST_ID_RE = re.compile(r"[\x20-\x7e]{1,64}")


def request_id_from_scope(scope: Scope) -> str | None:
    return scope.get("state", {}).get(_STATE_KEY)


class RequestIdMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = Headers(scope=scope).get(REQUEST_ID_HEADER)
        if request_id is None or not _REQUEST_ID_RE.fullmatch(request_id):
            await self.app(scope, receive, send)
            return
        scope.setdefault("state", {})[_STATE_KEY] = request_id

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        await self.app(scope, receive, send_wrapper)
