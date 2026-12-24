from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.cors import CORSMiddleware

from gameframework.api.auth import router as auth_router
from gameframework.api.callback import router as callback_router
from gameframework.api.catalog import router as catalog_router
from gameframework.api.challenges import router as challenges_router
from gameframework.api.dashboard import router as dashboard_router
from gameframework.api.definitions import router as definitions_router
from gameframework.api.errors import (
    PROBLEM_RESPONSES,
    ProblemError,
    http_exception_handler,
    internal_error_handler,
    problem_error_handler,
    problem_schemas,
    request_validation_handler,
)
from gameframework.api.event import router as event_router
from gameframework.api.forward_auth import router as forward_auth_router
from gameframework.api.health import router as health_router
from gameframework.api.info import router as info_router
from gameframework.api.jobs import router as jobs_router
from gameframework.api.middleware import (
    NoStoreMiddleware,
    RequestIdMiddleware,
    SessionRenewalMiddleware,
)
from gameframework.api.minigames import router as minigames_router
from gameframework.api.participants import router as participants_router
from gameframework.api.proxy import router as proxy_router
from gameframework.api.rewards import router as rewards_router
from gameframework.api.runs import router as runs_router
from gameframework.api.security import router as security_router
from gameframework.api.teams import router as teams_router
from gameframework.api.users import router as users_router
from gameframework.config import get_settings
from gameframework.db.session import get_session
from gameframework.services.artifacts import refresh_dropin
from gameframework.services.blocking import log_trusted_proxies_model
from gameframework.services.bootstrap import ensure_initial_admin
from gameframework.services.secrets import ensure_signing_key


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    settings = get_settings()
    ensure_signing_key(settings)
    # `app.dependency_overrides` is a FastAPI request-handling mechanism, not
    # something a plain lifespan function consults on its own. Resolving it
    # by hand here is what lets the test client's `db_session` override
    # reach this call too, so a test's own transaction (rolled back at
    # teardown) is where the mint lands, rather than the real configured
    # database — the same session Depends(get_session) would hand a route.
    session_factory = app.dependency_overrides.get(get_session, get_session)
    with contextmanager(session_factory)() as db:
        ensure_initial_admin(db, settings)
        refresh_dropin(db, settings)
    # The API process runs no job loop and starts no background task: jobs run
    # in the worker (`python -m gameframework.worker`), ADR-0021.
    yield


def _publish_problem_schemas(app: FastAPI) -> None:
    """Puts the components `PROBLEM_RESPONSES` refers to into the schema `app.openapi()` builds.
    FastAPI carries the models the routes name; the `Problem` is named by none, since it is no
    route's body but every route's failure."""
    build = app.openapi

    def openapi() -> dict[str, Any]:
        schema = build()
        schema["components"]["schemas"].update(problem_schemas())
        return schema

    app.openapi = openapi  # type: ignore[method-assign]


def create_app() -> FastAPI:
    settings = get_settings()
    log_trusted_proxies_model(settings)
    # M3 Task 20, O-a-1: no interactive documentation and no schema route, in any composition. The
    # schema is read from the application object (`app.openapi()`, the contract test), never over
    # HTTP.
    app = FastAPI(
        title="Gameframework",
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        # M4 Task 6: every operation declares its failure answer, the one `Problem`, as `default`.
        # Declaring any error answer also keeps FastAPI from adding its own `422` of
        # `HTTPValidationError`, which no answer of this application matches.
        responses=PROBLEM_RESPONSES,
    )
    _publish_problem_schemas(app)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[settings.frontend_origin],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(RequestIdMiddleware)
    app.add_middleware(NoStoreMiddleware)
    app.add_middleware(SessionRenewalMiddleware)
    app.add_exception_handler(ProblemError, problem_error_handler)
    app.add_exception_handler(RequestValidationError, request_validation_handler)
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)
    app.add_exception_handler(Exception, internal_error_handler)
    app.include_router(health_router, prefix="/api/v1")
    app.include_router(info_router, prefix="/api/v1")
    app.include_router(auth_router, prefix="/api/v1")
    app.include_router(security_router, prefix="/api/v1")
    app.include_router(users_router, prefix="/api/v1")
    app.include_router(participants_router, prefix="/api/v1")
    app.include_router(teams_router, prefix="/api/v1")
    app.include_router(catalog_router, prefix="/api/v1")
    app.include_router(definitions_router, prefix="/api/v1")
    app.include_router(runs_router, prefix="/api/v1")
    app.include_router(event_router, prefix="/api/v1")
    app.include_router(challenges_router, prefix="/api/v1")
    app.include_router(dashboard_router, prefix="/api/v1")
    app.include_router(rewards_router, prefix="/api/v1")
    app.include_router(jobs_router, prefix="/api/v1")
    app.include_router(callback_router, prefix="/api/v1")
    app.include_router(minigames_router, prefix="/api/v1")
    # Outside /api/v1 (api-surface.md §2.3): Traefik's alone, under the /internal/ prefix.
    app.include_router(proxy_router)
    app.include_router(forward_auth_router)
    return app


app = create_app()
