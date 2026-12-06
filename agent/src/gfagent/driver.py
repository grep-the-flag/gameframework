from typing import Protocol

from pydantic import BaseModel

from gfagent.api.errors import ProblemError
from gfagent.commands import CommandRequest


class Driver(Protocol):
    """What runs an allowlisted command. The allowlist, the authentication and the audit are
    the agent's; what a command does to a runtime is the driver's (contract §10)."""

    async def execute(self, command: str, request: CommandRequest) -> BaseModel: ...


class DryDriver:
    """Records the intent and changes nothing (contract §10). It answers every command `503
    runtime_unavailable` rather than a success: a dry driver cannot have deployed anything, and
    a caller must not be able to read its answer as though it had. It is conformant for the
    allowlist, the authentication and the request schemas, and for nothing else."""

    def __init__(self) -> None:
        self.intents: list[tuple[str, CommandRequest]] = []

    async def execute(self, command: str, request: CommandRequest) -> BaseModel:
        self.intents.append((command, request))
        raise ProblemError(
            503, "runtime_unavailable", "no runtime is attached: the dry driver changes nothing"
        )
