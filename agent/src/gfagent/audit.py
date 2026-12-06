"""The audit record of contract §8: one JSON object per line on standard output, collected by
the deployment's log mechanism. The agent holds no database role."""

import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal, Protocol
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict
from starlette.requests import Request
from starlette.types import Scope

from gfagent.api.middleware import request_id_from_scope

# The audited name of a command outside the allowlist is length-bounded: it is caller input.
COMMAND_NAME_BOUND = 64


Phase = Literal["accepted", "finished", "refused"]
Outcome = Literal["ok", "error", "refused"]


class AuditRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    audit_id: UUID
    at: datetime
    request_id: str | None
    phase: Phase
    command: str | None
    remote_addr: str
    authenticated: bool
    outcome: Outcome
    status: int | None
    code: str | None
    instance_id: str | None
    run_id: str | None
    image_refs: list[str]
    ports: list[int]
    duration_ms: int | None


@dataclass(frozen=True)
class AuditSubject:
    """What a request names, for the record: identifiers only, never a secret or a body."""

    instance_id: str | None = None
    run_id: str | None = None
    image_refs: list[str] = field(default_factory=list[str])
    ports: list[int] = field(default_factory=list[int])


class AuditSink(Protocol):
    def emit(self, record: AuditRecord) -> None: ...


class StdoutAuditSink:
    def emit(self, record: AuditRecord) -> None:
        sys.stdout.write(record.model_dump_json() + "\n")
        sys.stdout.flush()


class Auditor:
    def __init__(self, sink: AuditSink) -> None:
        self._sink = sink

    def write(
        self,
        scope: Scope,
        *,
        phase: Phase,
        outcome: Outcome,
        authenticated: bool,
        status: int | None = None,
        code: str | None = None,
        command: str | None = None,
        subject: AuditSubject | None = None,
        duration_ms: int | None = None,
    ) -> None:
        client = Request(scope).client
        subject = subject or AuditSubject()
        self._sink.emit(
            AuditRecord(
                audit_id=uuid4(),
                at=datetime.now(UTC),
                request_id=request_id_from_scope(scope),
                phase=phase,
                command=command[:COMMAND_NAME_BOUND] if command is not None else None,
                remote_addr=client.host if client else "unknown",
                authenticated=authenticated,
                outcome=outcome,
                status=status,
                code=code,
                instance_id=subject.instance_id,
                run_id=subject.run_id,
                image_refs=subject.image_refs,
                ports=subject.ports,
                duration_ms=duration_ms,
            )
        )
