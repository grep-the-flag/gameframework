"""The agent bounds every runtime operation (contract §1): an expired deadline is
`504 deadline_exceeded`, transient, and is audited like any other failure."""

import asyncio

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from gfagent.commands import COMMANDS, CommandRequest
from gfagent.main import create_app

from .conftest import (
    AUTH,
    BODIES,
    CONTRACT_COMMANDS,
    RESPONSES,
    ListAuditSink,
    make_settings,
)


class SlowDriver:
    """Answers the contract's example response, after a delay, or raises what it is given."""

    def __init__(self, delay: float, raises: Exception | None = None) -> None:
        self.delay = delay
        self.raises = raises

    async def execute(self, command: str, request: CommandRequest) -> BaseModel:
        await asyncio.sleep(self.delay)
        if self.raises is not None:
            raise self.raises
        return COMMANDS[command].response_model.model_validate(RESPONSES[command])


def _client(audit: ListAuditSink, driver: SlowDriver, **settings: float) -> TestClient:
    app = create_app(make_settings(**settings), driver=driver, audit=audit)
    return TestClient(app, raise_server_exceptions=False, client=("127.0.0.1", 50000))


@pytest.mark.parametrize("command", CONTRACT_COMMANDS)
def test_a_command_that_outlasts_its_own_deadline_is_504_and_audited(
    audit: ListAuditSink, command: str
) -> None:
    client = _client(audit, SlowDriver(0.4), **{f"{command}_deadline_seconds": 0.05})
    response = client.post(f"/v1/commands/{command}", headers=AUTH, json=BODIES[command])
    assert response.status_code == 504
    assert response.json()["code"] == "deadline_exceeded"
    assert command in response.json()["detail"]
    assert [(r.phase, r.outcome, r.status, r.code) for r in audit.records][-1] == (
        "finished",
        "error",
        504,
        "deadline_exceeded",
    )


@pytest.mark.parametrize("command", CONTRACT_COMMANDS)
def test_a_deadline_binds_its_own_command_and_no_other(audit: ListAuditSink, command: str) -> None:
    # The same slow driver, the deadline of one command made tiny: every other command's own
    # (default) deadline lets it finish.
    client = _client(audit, SlowDriver(0.3), **{f"{command}_deadline_seconds": 0.05})
    statuses = {
        other: client.post(f"/v1/commands/{other}", headers=AUTH, json=BODIES[other]).status_code
        for other in CONTRACT_COMMANDS
    }
    assert {other: status for other, status in statuses.items() if status == 504} == {command: 504}


def test_a_timeout_the_driver_raises_itself_is_not_a_deadline(audit: ListAuditSink) -> None:
    # Only the agent's own deadline is `deadline_exceeded`: a TimeoutError out of the driver is an
    # unclassified failure, `internal_error`.
    client = _client(audit, SlowDriver(0, raises=TimeoutError("socket")))
    response = client.post(
        "/v1/commands/deploy_instance", headers=AUTH, json=BODIES["deploy_instance"]
    )
    assert (response.status_code, response.json()["code"]) == (500, "internal_error")
