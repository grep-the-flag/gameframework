"""`POST /runs/{id}/users/import`, `POST /runs/{id}/users`
(api-surface.md §2.4, §2.17; data-model.md §3.10; M2-Task-Plan.md Task 7).
Runs are read as plain rows here — the run lifecycle routes arrive in
Task 12, so this module only ever reads `EventRun.status`, never writes it.
"""

import csv
import io
import json
import uuid
from typing import NoReturn

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, TypeAdapter
from sqlalchemy.orm import Session as DbSession
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from gameframework.api.deps import current_session
from gameframework.api.errors import FieldError, ProblemError, not_found
from gameframework.db.models.identity import Role
from gameframework.db.models.runs import EventRun
from gameframework.db.session import get_session
from gameframework.services.participants import (
    DuplicateParticipationError,
    ImportedParticipant,
    ParticipantRow,
    RosterFrozenError,
    StaffAccountError,
    create_participant,
    import_participants,
)
from gameframework.services.sessions import AuthContext

router = APIRouter(tags=["participants"])

_STAFF_ROLES = (Role.admin, Role.gameadmin)


class ParticipantOut(BaseModel):
    user_id: str
    username: str
    handle: str
    reused: bool


class ImportParticipantsResponse(BaseModel):
    participants: list[ParticipantOut]


def _participant_out(participant: ImportedParticipant) -> ParticipantOut:
    return ParticipantOut(
        user_id=str(participant.user_id),
        username=participant.username,
        handle=participant.handle,
        reused=participant.reused,
    )


def _get_run(db: DbSession, run_id: uuid.UUID) -> EventRun:
    run = db.get(EventRun, run_id)
    if run is None:
        not_found("object_not_found")
    return run


def _raise_for(
    exc: RosterFrozenError | DuplicateParticipationError | StaffAccountError,
) -> NoReturn:
    if isinstance(exc, DuplicateParticipationError):
        raise ProblemError(
            409, "duplicate_participation", extensions={"username": exc.username}
        ) from exc
    if isinstance(exc, StaffAccountError):
        raise ProblemError(409, "staff_account", extensions={"username": exc.username}) from exc
    raise ProblemError(409, "roster_frozen") from exc


class _JsonParticipantRow(BaseModel):
    username: str
    name: str
    email: str | None = None


_ROWS_ADAPTER = TypeAdapter(list[_JsonParticipantRow])


def _parse_csv_rows(raw: str) -> list[ParticipantRow]:
    reader = csv.DictReader(io.StringIO(raw))
    validated = _ROWS_ADAPTER.validate_python(list(reader))
    return [
        ParticipantRow(username=row.username, name=row.name, email=(row.email or None))
        for row in validated
    ]


def _parse_json_rows(payload: object) -> list[ParticipantRow]:
    validated = _ROWS_ADAPTER.validate_python(payload)
    return [
        ParticipantRow(username=row.username, name=row.name, email=row.email) for row in validated
    ]


@router.post("/runs/{run_id}/users/import")
async def import_users(
    run_id: uuid.UUID,
    request: Request,
    auth: AuthContext = Depends(current_session(*_STAFF_ROLES)),
    db: DbSession = Depends(get_session),
) -> ImportParticipantsResponse:
    """Bulk import — CSV via `multipart/form-data` (python-multipart) or a
    bare JSON list, distinguished by `Content-Type` rather than by two
    routes, since api-surface.md §2.4 names one path for both."""
    run = _get_run(db, run_id)

    content_type = request.headers.get("content-type", "")
    if content_type.startswith("multipart/form-data"):
        form = await request.form()
        # `form["file"]` raised `KeyError`, a `500`, for a body with no such part (M4 Task 6).
        upload = form.get("file")
        if not isinstance(upload, UploadFile):
            raise ProblemError(422, "csv_file_required")
        raw = (await upload.read()).decode("utf-8")
        rows = _parse_csv_rows(raw)
    else:
        try:
            payload = await request.json()
        except UnicodeDecodeError as exc:
            # A body that cannot be decoded is `400 request_invalid` with the location `body`
            # alone, as for a typed route (api-surface.md §1; CODE-001). Nothing of the body is
            # in the answer: the decoder's message names the bytes it met.
            raise ProblemError(
                400,
                "request_invalid",
                fields=[FieldError(field="body", message="the body is not valid UTF-8")],
            ) from exc
        except json.JSONDecodeError as exc:
            # The framework refuses an unparseable JSON body for a typed route as `422
            # request_invalid` at the position the parser stopped (api-surface.md §1); this route
            # reads its body itself, so it says the same (M4 Task 6, PLAN-019).
            raise ProblemError(
                422,
                "request_invalid",
                fields=[FieldError(field=f"body.{exc.pos}", message=exc.msg)],
            ) from exc
        rows = _parse_json_rows(payload)

    try:
        # Off the event loop: the import waits for the run's row, and whoever holds that may need
        # the loop to let go of it.
        report = await run_in_threadpool(
            import_participants, db, run, rows, actor_user_id=auth.user.id
        )
    except (RosterFrozenError, DuplicateParticipationError, StaffAccountError) as exc:
        _raise_for(exc)

    return ImportParticipantsResponse(
        participants=[_participant_out(p) for p in report.participants]
    )


class CreateParticipantRequest(BaseModel):
    username: str
    name: str
    email: str | None = None


@router.post("/runs/{run_id}/users")
def create_user_in_run(
    run_id: uuid.UUID,
    body: CreateParticipantRequest,
    auth: AuthContext = Depends(current_session(*_STAFF_ROLES)),
    db: DbSession = Depends(get_session),
) -> ParticipantOut:
    """The single-account form (api-surface.md §2.4): same rules, one row."""
    run = _get_run(db, run_id)
    row = ParticipantRow(username=body.username, name=body.name, email=body.email)

    try:
        participant = create_participant(db, run, row, actor_user_id=auth.user.id)
    except (RosterFrozenError, DuplicateParticipationError, StaffAccountError) as exc:
        _raise_for(exc)

    return _participant_out(participant)
