import asyncio

import pytest
from fastapi.testclient import TestClient

from gfagent.api.errors import ProblemError
from gfagent.commands import COMMANDS
from gfagent.driver import DryDriver
from gfagent.main import create_app

from .conftest import (
    AUTH,
    BODIES,
    CONTRACT_COMMANDS,
    PROXY_STATIC_PORTS,
    ListAuditSink,
    make_settings,
)


@pytest.mark.parametrize("command", CONTRACT_COMMANDS)
def test_the_dry_driver_records_the_intent_and_changes_nothing_by_failing_closed(
    command: str,
) -> None:
    driver = DryDriver()
    request = COMMANDS[command].request_model.model_validate(
        BODIES[command], context={"reserved_ports": frozenset(PROXY_STATIC_PORTS)}
    )
    with pytest.raises(ProblemError) as excinfo:
        asyncio.run(driver.execute(command, request))
    # A dry driver cannot deploy, so it never answers as if it had: 503, transient.
    assert (excinfo.value.status, excinfo.value.code) == (503, "runtime_unavailable")
    assert driver.intents == [(command, request)]


def test_the_default_app_runs_the_dry_driver_and_its_answer_is_audited(
    audit: ListAuditSink,
) -> None:
    app = create_app(make_settings(), audit=audit)
    client = TestClient(app, raise_server_exceptions=False)
    response = client.post(
        "/v1/commands/deploy_instance", headers=AUTH, json=BODIES["deploy_instance"]
    )
    assert response.status_code == 503
    assert response.json()["code"] == "runtime_unavailable"
    assert [(r.phase, r.outcome, r.status, r.code) for r in audit.records] == [
        ("accepted", "ok", None, None),
        ("finished", "error", 503, "runtime_unavailable"),
    ]
