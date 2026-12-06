import asyncio
import time
from collections.abc import Mapping, Sequence
from typing import Any

from fastapi import APIRouter
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse

from gfagent.api.errors import ProblemError, problem_code
from gfagent.audit import Auditor, Outcome, Phase
from gfagent.commands import CommandRequest, CommandSpec
from gfagent.driver import Driver

router = APIRouter()

# Contract §1: a request body above 64 KiB is refused.
MAX_BODY_BYTES = 64 * 1024


class _Invalid(Exception):
    """A request that is not what the contract says, with the errors that say why."""

    def __init__(self, errors: Sequence[Any]) -> None:
        super().__init__()
        self.errors = errors


async def _read_body(request: Request) -> bytes:
    # Counted as it streams, so a body sent without a length is bounded as well.
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BODY_BYTES:
            raise _Invalid(
                [{"type": "body_too_large", "loc": ("body",), "msg": "request body exceeds 64 KiB"}]
            )
    return bytes(body)


async def _parse(
    request: Request, spec: CommandSpec, reserved_ports: frozenset[int]
) -> CommandRequest:
    try:
        return spec.request_model.model_validate_json(
            await _read_body(request), context={"reserved_ports": reserved_ports}
        )
    except ValidationError as exc:
        raise _Invalid(
            exc.errors(include_input=False, include_url=False, include_context=False)
        ) from None


@router.post("/commands/{command}")
async def run_command(command: str, request: Request) -> JSONResponse:
    auditor: Auditor = request.app.state.auditor
    commands: Mapping[str, CommandSpec] = request.app.state.commands
    driver: Driver = request.app.state.driver
    scope = request.scope

    spec = commands.get(command)
    if spec is None:
        auditor.write(
            scope,
            phase="refused",
            outcome="refused",
            authenticated=True,
            status=403,
            code="command_not_allowed",
            command=command,
        )
        raise ProblemError(403, "command_not_allowed")

    try:
        parsed = await _parse(request, spec, request.app.state.reserved_ports)
    except _Invalid as invalid:
        auditor.write(
            scope,
            phase="refused",
            outcome="refused",
            authenticated=True,
            status=400,
            code=problem_code(invalid.errors),
            command=command,
        )
        raise RequestValidationError(invalid.errors) from None

    subject = parsed.subject()
    started = time.monotonic()

    def write(
        phase: Phase, outcome: Outcome, status: int | None = None, code: str | None = None
    ) -> None:
        finished = phase == "finished"
        auditor.write(
            scope,
            phase=phase,
            outcome=outcome,
            authenticated=True,
            status=status,
            code=code,
            command=command,
            subject=subject,
            duration_ms=int((time.monotonic() - started) * 1000) if finished else None,
        )

    if spec.mutating:
        write("accepted", "ok")
    deadline: float = request.app.state.deadlines[command]
    timeout = asyncio.timeout(deadline)
    try:
        try:
            async with timeout:
                result = await driver.execute(command, parsed)
        except TimeoutError:
            # Only the agent's own deadline is `deadline_exceeded`: a TimeoutError the driver
            # raised itself is an unclassified failure. The work the driver started is not
            # cancelled, since a thread cannot be; it keeps the instance busy until it ends.
            if not timeout.expired():
                raise
            raise ProblemError(
                504, "deadline_exceeded", f"{command} exceeded its {deadline:g} s deadline"
            ) from None
        if not isinstance(result, spec.response_model):
            # A driver's answer is the contract's or it is the agent's bug, never served.
            raise TypeError(f"{command}: the driver answered with {type(result).__name__}")
    except ProblemError as exc:
        write("finished", "error", exc.status, exc.code)
        raise
    except Exception:
        write("finished", "error", 500, "internal_error")
        raise
    write("finished", "ok", 200)
    return JSONResponse(result.model_dump(mode="json"))
