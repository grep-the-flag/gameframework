"""Authentication of the backend to the agent (contract §2.1): a shared secret in
`Authorization: Bearer <secret>` on every request except `GET /v1/health`."""

import hmac

from pydantic import SecretStr
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from gfagent.api.errors import problem_response
from gfagent.audit import Auditor

_HEALTH = ("GET", "/v1/health")


class AuthMiddleware:
    """Outside routing, so that it covers every path the router could answer, whether or not a
    route serves it: an unauthenticated caller learns nothing about the surface. A missing or
    wrong secret is `401 unauthenticated` with no detail, refused and audited with no command
    name, because an unauthenticated request never has what it asked echoed."""

    def __init__(self, app: ASGIApp, *, secret: SecretStr, auditor: Auditor) -> None:
        self.app = app
        # One encoding on both sides: Starlette decodes a header value as latin-1, so the presented
        # token is encoded back with it, and the secret (printable ASCII, by `Settings`) with the
        # same.
        self._secret = secret.get_secret_value().encode("latin-1")
        self._auditor = auditor

    def _authenticated(self, scope: Scope) -> bool:
        header = Headers(scope=scope).get("authorization")
        if header is None:
            return False
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer":
            return False
        # Constant time, on bytes: Starlette decodes header values as latin-1.
        return hmac.compare_digest(token.encode("latin-1"), self._secret)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or (scope["method"], scope["path"]) == _HEALTH:
            await self.app(scope, receive, send)
            return
        if not self._authenticated(scope):
            self._auditor.write(
                scope,
                phase="refused",
                outcome="refused",
                authenticated=False,
                status=401,
                code="unauthenticated",
            )
            # RFC 9110: a 401 carries the challenge. Bare: no realm, no parameter says why.
            response = problem_response(
                status=401, code="unauthenticated", headers={"WWW-Authenticate": "Bearer"}
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)
