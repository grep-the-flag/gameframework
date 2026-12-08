"""`GET /internal/traefik-config` (api-surface.md §2.3, ADR-0008): the proxy's dynamic
configuration, polled by Traefik through `providers.http` and by nothing else.

Outside `/api/v1` and under `/internal/`, the prefix no published router routes to the API and the
owned plugin refuses on every published route (ADR-0008 rule 6). The document lists every minigame
hostname of the installation, so the prefix is not enough: the poll must carry the shared secret
`GF_PROXY_SECRET` in `X-Gameframework-Proxy-Secret`, compared in constant time over the bytes of
both values.

A poll without it — missing or wrong alike — and every method but GET, with the secret or without
it, are answered exactly as a path no route serves:
`404 route_not_found`, raised as the very exception routing raises, so the handler renders the two
from one code path (Daniel's ruling, M3 Task 6 Step 3). A refusal is logged as a fact without any
value, so a Traefik configured with the wrong secret shows up in this log rather than only as a
404 in its own.

Kept out of the published OpenAPI schema with `include_in_schema=False`: the schema is the
browser-facing contract (ADR-0004), and this route is Traefik's alone. Its body is still declared
as a model (Global Constraints).
"""

import hmac
import logging
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session as DbSession
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from gameframework.config import Settings, get_settings
from gameframework.db.session import get_session
from gameframework.services.proxy_config import PROXY_SECRET_HEADER, render_traefik_config

logger = logging.getLogger(__name__)
router = APIRouter()


def require_proxy_secret(request: Request, settings: Settings, refusal: str) -> None:
    """The gate of both /internal/ routes (api-surface.md §2.3): `GF_PROXY_SECRET` in
    `X-Gameframework-Proxy-Secret`, compared in constant time over the bytes of both values. A
    missing or wrong one is the very 404 routing raises for a path no route serves; `refusal` is
    logged as a fact, without any value."""
    presented = request.headers.get(PROXY_SECRET_HEADER, "").encode()
    expected = settings.proxy_secret.get_secret_value().encode()
    if not hmac.compare_digest(presented, expected):
        logger.warning(refusal)
        raise StarletteHTTPException(status_code=404)


class TraefikSection(BaseModel):
    """One provider section of Traefik's dynamic configuration, `http` or `tcp`."""

    routers: dict[str, dict[str, Any]]
    middlewares: dict[str, dict[str, Any]]
    services: dict[str, dict[str, Any]]


class TraefikConfig(BaseModel):
    http: TraefikSection
    # Absent without a TCP router (services/proxy_config.py): Traefik refuses an empty map.
    tcp: TraefikSection | None = None


# exclude_none: an absent tcp section is left out, never served as null.
@router.get("/internal/traefik-config", include_in_schema=False, response_model_exclude_none=True)
def traefik_config(
    request: Request,
    db: DbSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> TraefikConfig:
    require_proxy_secret(request, settings, "traefik-config poll refused")
    return TraefikConfig.model_validate(render_traefik_config(db, settings))


class Unserved:
    """Every method but GET on an /internal/ route, whatever it carries: the 404 routing raises for
    a path no route serves (Daniel's ruling, Task 6 Step 3). An ASGI app rather than a function, so
    its route matches every method — a method list would leave the rest to routing's 405, which
    tells a caller the route exists. Registered after the route's GET, which therefore wins."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        raise StarletteHTTPException(status_code=404)


router.routes.append(
    Route("/internal/traefik-config", endpoint=Unserved(), include_in_schema=False)
)
