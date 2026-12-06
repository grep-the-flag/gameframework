from collections.abc import Mapping

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from gfagent.api.commands import router as commands_router
from gfagent.api.errors import (
    ProblemError,
    http_error_handler,
    internal_error_handler,
    problem_error_handler,
    request_validation_handler,
)
from gfagent.api.health import router as health_router
from gfagent.api.middleware import RequestIdMiddleware
from gfagent.audit import Auditor, AuditSink, StdoutAuditSink
from gfagent.auth import AuthMiddleware
from gfagent.commands import COMMANDS, CommandSpec
from gfagent.config import Settings
from gfagent.driver import Driver, DryDriver


def create_app(
    settings: Settings,
    *,
    driver: Driver | None = None,
    audit: AuditSink | None = None,
    commands: Mapping[str, CommandSpec] | None = None,
) -> FastAPI:
    auditor = Auditor(audit if audit is not None else StdoutAuditSink())
    # No schema route, which also takes /docs and /redoc with it: the agent's surface
    # is the command set and the one health route of the contract, and nothing the
    # framework adds on its own.
    app = FastAPI(openapi_url=None)
    app.state.auditor = auditor
    app.state.driver = driver if driver is not None else DryDriver()
    # The allowlist. Injectable so that a test can narrow it; the default is the contract's.
    app.state.commands = COMMANDS if commands is None else commands
    # Contract §11: the proxy's own ports, which `apply_proxy_entrypoints` may not name.
    app.state.reserved_ports = frozenset(settings.proxy_static_ports)
    # Contract §1: each command's own deadline, from the setting named for it.
    app.state.deadlines = {
        command: getattr(settings, f"{command}_deadline_seconds") for command in COMMANDS
    }
    # The last one added is the outermost: the request id is set before authentication runs,
    # so that a refusal carries it.
    app.add_middleware(AuthMiddleware, secret=settings.secret, auditor=auditor)
    app.add_middleware(RequestIdMiddleware)
    app.add_exception_handler(ProblemError, problem_error_handler)
    app.add_exception_handler(RequestValidationError, request_validation_handler)
    app.add_exception_handler(StarletteHTTPException, http_error_handler)
    app.add_exception_handler(Exception, internal_error_handler)
    app.include_router(health_router, prefix="/v1")
    app.include_router(commands_router, prefix="/v1")
    return app
