import pytest
from fastapi.testclient import TestClient

from gfagent.commands import COMMANDS

from .conftest import (
    AUTH,
    BODIES,
    CONTRACT_COMMANDS,
    INSTANCE_ID,
    MAIN_REF,
    RESPONSES,
    RUN_ID,
    ListAuditSink,
    MakeClient,
    RecordingDriver,
    narrowed,
)

# One field per command that the driver must receive exactly as the caller sent it.
PROBES = {
    "deploy_instance": ("instance_id", INSTANCE_ID),
    "remove_instance": ("instance_id", INSTANCE_ID),
    "stop_instance": ("instance_id", INSTANCE_ID),
    "start_instance": ("instance_id", INSTANCE_ID),
    "query_observed_state": ("image_refs", [MAIN_REF]),
    "apply_proxy_entrypoints": ("run_id", RUN_ID),
    "preload_image": ("image_ref", MAIN_REF),
}

REFUSED = {
    "type": "about:blank",
    "title": "Forbidden",
    "status": 403,
    "code": "command_not_allowed",
}


def test_the_allowlist_is_exactly_the_seven_commands_of_the_contract() -> None:
    assert sorted(COMMANDS) == sorted(CONTRACT_COMMANDS)


@pytest.mark.parametrize("command", CONTRACT_COMMANDS)
def test_an_allowlisted_command_with_the_secret_is_dispatched_to_the_driver(
    client: TestClient, driver: RecordingDriver, command: str
) -> None:
    response = client.post(f"/v1/commands/{command}", headers=AUTH, json=BODIES[command])
    assert response.status_code == 200
    assert response.json() == RESPONSES[command]
    [(called, request)] = driver.calls
    assert called == command
    field, value = PROBES[command]
    assert request.model_dump(mode="json")[field] == value


@pytest.mark.parametrize("command", CONTRACT_COMMANDS)
def test_narrowing_the_allowlist_refuses_exactly_the_command_left_out(
    make_client: MakeClient,
    driver: RecordingDriver,
    audit: ListAuditSink,
    command: str,
) -> None:
    # A positive case is bound by narrowing the list, not by removing the check: the same
    # command that is dispatched above is refused once it is the one entry missing.
    client = make_client(commands=narrowed(command))
    response = client.post(f"/v1/commands/{command}", headers=AUTH, json=BODIES[command])
    assert response.status_code == 403
    assert response.json() == REFUSED
    assert driver.calls == []
    assert [(r.phase, r.code, r.command) for r in audit.records] == [
        ("refused", "command_not_allowed", command)
    ]
    for other in CONTRACT_COMMANDS:
        if other != command:
            assert (
                client.post(f"/v1/commands/{other}", headers=AUTH, json=BODIES[other]).status_code
                == 200
            )


@pytest.mark.parametrize(
    "name",
    ["drop_database", "exec", "health", "DEPLOY_INSTANCE", "deploy_instance2", "deploy-instance"],
)
def test_a_command_off_the_allowlist_is_refused_and_audited(
    client: TestClient, driver: RecordingDriver, audit: ListAuditSink, name: str
) -> None:
    response = client.post(f"/v1/commands/{name}", headers=AUTH, json={"instance_id": INSTANCE_ID})
    assert response.status_code == 403
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json() == REFUSED
    assert driver.calls == []
    [record] = audit.records
    assert (record.phase, record.outcome, record.status, record.code) == (
        "refused",
        "refused",
        403,
        "command_not_allowed",
    )
    assert record.command == name
    assert record.authenticated is True


def test_a_refused_command_is_refused_before_its_body_is_validated(client: TestClient) -> None:
    response = client.post("/v1/commands/not_a_command", headers=AUTH, content=b"{not json")
    assert response.status_code == 403


def test_authentication_comes_before_the_allowlist(
    client: TestClient, audit: ListAuditSink
) -> None:
    # An unauthenticated caller learns nothing about the allowlist.
    response = client.post("/v1/commands/not_a_command")
    assert response.status_code == 401
    [record] = audit.records
    assert (record.code, record.command) == ("unauthenticated", None)
