"""`POST /event-definitions/{id}/runs`, `POST /runs/{id}/transition`,
`PATCH /runs/{id}` (api-surface.md §2.6, §2.17; data-model.md §3.9;
M2-Task-Plan.md Task 12, 13, 14).
"""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StringConstraints, WithJsonSchema
from sqlalchemy.orm import Session as DbSession

from gameframework.api.deps import current_session, get_orchestrator, require_role
from gameframework.api.errors import FieldError, ProblemError, not_found
from gameframework.config import Settings, get_settings
from gameframework.db.models.authoring import EventDefinition
from gameframework.db.models.identity import Role
from gameframework.db.models.runs import EventRun
from gameframework.db.session import get_session
from gameframework.services import jobs
from gameframework.services.orchestrator import Orchestrator
from gameframework.services.preflight import RunNotCreatedError, run_preflight
from gameframework.services.runs import (
    ActiveRunExistsError,
    DefinitionNotPublishedError,
    InvalidTransitionError,
    PreflightNotCurrentError,
    PreviousRunNotRemovedError,
    check_start_preconditions,
    create_run,
    finish_run,
    patch_run,
    pause_run,
    resume_run,
)
from gameframework.services.sessions import AuthContext

router = APIRouter(tags=["runs"])


def _get_definition(db: DbSession, definition_id: uuid.UUID) -> EventDefinition:
    definition = db.get(EventDefinition, definition_id)
    if definition is None:
        not_found("object_not_found")
    return definition


def _get_run(db: DbSession, run_id: uuid.UUID) -> EventRun:
    run = db.get(EventRun, run_id)
    if run is None:
        not_found("object_not_found")
    return run


class RunOut(BaseModel):
    id: str
    event_definition_id: str
    definition_revision: int
    status: str
    unlock_mode: str
    scoring_mode: str
    participation_mode: str
    theme_ref: str | None
    gamemaster_enabled: bool
    gamemaster_provider: str | None
    gamemaster_endpoint: str | None
    language_default: str
    grace_period_days: int
    otp_lifetime_minutes: int
    scheduled_end: str | None


class StartedRunOut(RunOut):
    """The run as it stands when `start` was accepted — still `created` — and the durable job that
    will start it (api-surface.md §2.6)."""

    job_id: str


class PreflightResponse(BaseModel):
    passed: bool
    errors: list[str]
    warnings: list[str]


def _run_out(run: EventRun) -> RunOut:
    return RunOut(
        id=str(run.id),
        event_definition_id=str(run.event_definition_id),
        definition_revision=run.definition_revision,
        status=run.status.value,
        unlock_mode=run.unlock_mode.value,
        scoring_mode=run.scoring_mode.value,
        participation_mode=run.participation_mode.value,
        theme_ref=run.theme_ref,
        gamemaster_enabled=run.gamemaster_enabled,
        gamemaster_provider=run.gamemaster_provider,
        gamemaster_endpoint=run.gamemaster_endpoint,
        language_default=run.language_default,
        grace_period_days=run.grace_period_days,
        otp_lifetime_minutes=run.otp_lifetime_minutes,
        scheduled_end=run.scheduled_end.isoformat() if run.scheduled_end else None,
    )


@router.post("/event-definitions/{definition_id}/runs", status_code=201)
def create_run_route(
    definition_id: uuid.UUID,
    auth: AuthContext = Depends(current_session(Role.admin)),
    db: DbSession = Depends(get_session),
) -> RunOut:
    """api-surface.md §2.6: "Create a run of a published definition
    (snapshots run config); 409 while another run is running/paused"."""
    definition = _get_definition(db, definition_id)
    try:
        run = create_run(db, definition)
    except DefinitionNotPublishedError as exc:
        raise ProblemError(409, "definition_not_published") from exc
    except ActiveRunExistsError as exc:
        raise ProblemError(409, "run_active") from exc
    return _run_out(run)


@router.post("/runs/{run_id}/preflight")
def preflight_route(
    run_id: uuid.UUID,
    auth: AuthContext = Depends(current_session(Role.admin)),
    db: DbSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
    orchestrator: Orchestrator = Depends(get_orchestrator),
) -> PreflightResponse:
    """api-surface.md §2.6: the run-scoped half of Phase 0 — `created`-
    only, repeatable, and the last one counts: a failure clears an earlier
    pass. Reports `{"passed", "errors", "warnings"}` at `200` regardless of
    outcome, mirroring `POST /event-definitions/{id}/dry-run`'s own
    report-don't-refuse shape for a static-check result; a warning fails
    nothing. Only a run-status mismatch (not `created`) is a `409`, before
    any check runs."""
    run = _get_run(db, run_id)
    try:
        result = run_preflight(db, run, settings, orchestrator)
    except RunNotCreatedError as exc:
        raise ProblemError(409, "invalid_status_transition") from exc
    return PreflightResponse(passed=result.passed, errors=result.errors, warnings=result.warnings)


class TransitionRequest(BaseModel):
    action: Literal["start", "pause", "resume", "finish"]


_PAUSE_RESUME_FINISH = {
    "pause": pause_run,
    "resume": resume_run,
    "finish": finish_run,
}


@router.post(
    "/runs/{run_id}/transition",
    response_model=RunOut,
    responses={202: {"model": StartedRunOut, "description": "`start`: accepted; the job runs it."}},
)
def transition_route(
    run_id: uuid.UUID,
    body: TransitionRequest,
    auth: AuthContext = Depends(current_session(Role.admin, Role.gameadmin)),
    db: DbSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> RunOut | JSONResponse:
    """api-surface.md §2.6: `start\\|pause\\|resume\\|finish`. `start` is
    admin-only (checked here, at the action level, beside the route's
    broader admin+gameadmin reach that `pause`/`resume`/`finish` use).
    It is *accepted* here and done by a durable job (ADR-0020): the
    preconditions are checked and refused `409` at the route — and again
    by the job — and then the job is enqueued in this transaction and
    the route answers `202` with the run as it stands, still `created`,
    and the job's id. A second `start` while that job is live answers the
    same `job_id` and enqueues nothing. `pause`/`resume`/`finish` share one
    code for "wrong status for this transition",
    `invalid_status_transition` — the same one `start` answers via
    `RunNotCreatedError` — and answer `200`."""
    run = _get_run(db, run_id)
    if body.action == "start":
        require_role(auth, Role.admin)
        try:
            check_start_preconditions(db, run, settings)
        except RunNotCreatedError as exc:
            raise ProblemError(409, "invalid_status_transition") from exc
        except ActiveRunExistsError as exc:
            raise ProblemError(409, "run_active") from exc
        except PreviousRunNotRemovedError as exc:
            raise ProblemError(409, "previous_run_not_removed") from exc
        except PreflightNotCurrentError as exc:
            raise ProblemError(409, "preflight_not_current") from exc
        job = jobs.enqueue(
            db,
            jobs.START_JOB_TYPE,
            str(run.id),
            {"run_id": str(run.id), "actor_user_id": str(auth.user.id)},
        )
        db.commit()
        accepted = StartedRunOut(**_run_out(run).model_dump(), job_id=str(job.id))
        return JSONResponse(status_code=202, content=accepted.model_dump(mode="json"))

    try:
        _PAUSE_RESUME_FINISH[body.action](db, run, auth.user.id)
    except InvalidTransitionError as exc:
        raise ProblemError(409, "invalid_status_transition") from exc
    return _run_out(run)


# The theme reference's grammar (sdk-contract-v1.md §3.1): the SDK's own
# pattern, so a run can be given no theme an import would refuse. Two
# spellings of one language. The route is checked by pydantic's regex engine,
# which has no lookahead: there `\z` ends the text, so a trailing newline is
# not admitted. The generated schema is the contract (ADR-0004) and is read by
# other engines, where `\z` is no escape: it publishes the SDK's own
# `(?![\s\S])`, which every engine reads the same way.
_THEME_REF_PATTERN = r"^[a-z0-9][a-z0-9-]{1,62}\z"
_THEME_REF_SCHEMA_PATTERN = r"^[a-z0-9][a-z0-9-]{1,62}(?![\s\S])"


class PatchRunRequest(BaseModel):
    """api-surface.md §2.6's run-operational whitelist. `extra="allow"`
    lets an unrecognized key reach `model_extra` rather than being
    silently dropped, which is what lets the route refuse it explicitly
    (`field_not_writable`) instead of accepting a request that named a
    field it never touched."""

    model_config = ConfigDict(extra="allow")

    scheduled_end: datetime | None = None
    theme_ref: (
        Annotated[
            str,
            StringConstraints(pattern=_THEME_REF_PATTERN),
            WithJsonSchema({"type": "string", "pattern": _THEME_REF_SCHEMA_PATTERN}),
        ]
        | None
    ) = None
    gamemaster_enabled: bool | None = None
    gamemaster_provider: str | None = None
    gamemaster_endpoint: str | None = None
    otp_lifetime_minutes: int | None = None
    grace_period_days: int | None = None


@router.patch("/runs/{run_id}")
def patch_run_route(
    run_id: uuid.UUID,
    body: PatchRunRequest,
    auth: AuthContext = Depends(current_session(Role.admin, Role.gameadmin)),
    db: DbSession = Depends(get_session),
) -> RunOut:
    """api-surface.md §2.6/§2.17: the run-operational whitelist.
    `grace_period_days` is admin-only — the GDPR clock (ADR-0019), so it
    sits with `keep`/`legal-hold`/`destroy` on the admin side rather than
    with the rest of this whitelist."""
    run = _get_run(db, run_id)
    if body.model_extra:
        # The Problem's own `fields`, one `{field, message}` per refused name (api-surface.md §2.6),
        # and no extension member of that name: `fields` is reserved.
        raise ProblemError(
            422,
            "field_not_writable",
            fields=[
                FieldError(field=name, message="not a field a run's operational PATCH accepts")
                for name in sorted(body.model_extra)
            ],
        )
    fields = {k: v for k, v in body.model_dump(exclude_unset=True).items() if v is not None}
    if "grace_period_days" in fields:
        require_role(auth, Role.admin)
    patch_run(db, run, auth.user.id, fields)
    return _run_out(run)
