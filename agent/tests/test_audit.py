import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from gfagent.api.errors import ProblemError
from gfagent.audit import AuditRecord, StdoutAuditSink
from gfagent.config import Settings
from gfagent.main import create_app

from .conftest import (
    AUTH,
    BODIES,
    COMPANION_REF,
    CONTRACT_COMMANDS,
    DEPLOY_TWO,
    INSTANCE_ID,
    MAIN_REF,
    RUN_ID,
    SECRET,
    ListAuditSink,
    MakeClient,
    RecordingDriver,
)

# Contract §8, the field table.
RECORD_FIELDS = {
    "audit_id",
    "at",
    "request_id",
    "phase",
    "command",
    "remote_addr",
    "authenticated",
    "outcome",
    "status",
    "code",
    "instance_id",
    "run_id",
    "image_refs",
    "ports",
    "duration_ms",
}


def test_the_record_has_the_fields_of_the_contract() -> None:
    assert set(AuditRecord.model_fields) == RECORD_FIELDS


def test_an_unauthenticated_request_is_refused_and_audited_without_echoing_what_it_asked(
    client: TestClient, audit: ListAuditSink
) -> None:
    client.post("/v1/commands/deploy_instance", json=BODIES["deploy_instance"])
    [record] = audit.records
    assert record.phase == "refused"
    assert record.outcome == "refused"
    assert (record.status, record.code) == (401, "unauthenticated")
    assert record.command is None
    assert record.authenticated is False
    assert (record.instance_id, record.run_id, record.image_refs, record.ports) == (
        None,
        None,
        [],
        [],
    )


def test_the_command_name_in_a_refusal_is_length_bounded(
    client: TestClient, audit: ListAuditSink
) -> None:
    client.post("/v1/commands/" + "x" * 500, headers=AUTH, json={})
    [record] = audit.records
    assert record.command == "x" * 64


def test_the_audited_peer_is_the_socket_peer(make_client: MakeClient, audit: ListAuditSink) -> None:
    make_client(peer=("10.1.2.3", 4000)).get("/v1/nothing")
    make_client(peer=("10.9.8.7", 4000)).get("/v1/nothing")
    assert [r.remote_addr for r in audit.records] == ["10.1.2.3", "10.9.8.7"]


@pytest.mark.parametrize("command", [c for c in CONTRACT_COMMANDS if c != "query_observed_state"])
def test_a_command_that_changes_something_writes_two_records(
    client: TestClient, audit: ListAuditSink, driver: RecordingDriver, command: str
) -> None:
    seen_by_the_driver: list[list[str]] = []
    driver.on_call = lambda: seen_by_the_driver.append([r.phase for r in audit.records])
    response = client.post(
        f"/v1/commands/{command}",
        headers={**AUTH, "X-Request-ID": "req-1"},
        json=BODIES[command],
    )
    assert response.status_code == 200
    # `accepted` is written before any runtime call, `finished` after it.
    assert seen_by_the_driver == [["accepted"]]
    accepted, finished = audit.records
    assert (accepted.phase, accepted.outcome, accepted.status, accepted.duration_ms) == (
        "accepted",
        "ok",
        None,
        None,
    )
    assert (finished.phase, finished.outcome, finished.status, finished.code) == (
        "finished",
        "ok",
        200,
        None,
    )
    assert finished.duration_ms is not None and finished.duration_ms >= 0
    assert accepted.audit_id != finished.audit_id
    for record in (accepted, finished):
        assert record.command == command
        assert record.authenticated is True
        assert record.request_id == "req-1"
    assert accepted.instance_id == finished.instance_id
    assert accepted.run_id == finished.run_id
    assert accepted.image_refs == finished.image_refs
    assert accepted.ports == finished.ports


def test_a_read_writes_one_record(client: TestClient, audit: ListAuditSink) -> None:
    client.post(
        "/v1/commands/query_observed_state", headers=AUTH, json=BODIES["query_observed_state"]
    )
    [record] = audit.records
    assert (record.phase, record.outcome, record.status) == ("finished", "ok", 200)
    assert record.duration_ms is not None


@pytest.mark.parametrize(
    ("command", "body", "expected"),
    [
        ("deploy_instance", BODIES["deploy_instance"], (INSTANCE_ID, RUN_ID, [MAIN_REF], [])),
        ("deploy_instance", DEPLOY_TWO, (INSTANCE_ID, RUN_ID, [MAIN_REF, COMPANION_REF], [])),
        ("remove_instance", BODIES["remove_instance"], (INSTANCE_ID, None, [], [])),
        ("stop_instance", BODIES["stop_instance"], (INSTANCE_ID, None, [], [])),
        ("start_instance", BODIES["start_instance"], (INSTANCE_ID, None, [], [])),
        ("query_observed_state", BODIES["query_observed_state"], (None, None, [MAIN_REF], [])),
        (
            "apply_proxy_entrypoints",
            BODIES["apply_proxy_entrypoints"],
            (None, RUN_ID, [], [20001, 20002]),
        ),
        ("preload_image", BODIES["preload_image"], (None, None, [MAIN_REF], [])),
    ],
)
def test_the_record_names_what_the_request_names(
    client: TestClient,
    audit: ListAuditSink,
    command: str,
    body: dict[str, object],
    expected: tuple[str | None, str | None, list[str], list[int]],
) -> None:
    client.post(f"/v1/commands/{command}", headers=AUTH, json=body)
    # The records must exist before what they name can be compared: a read writes one, a
    # command that changes something two.
    assert len(audit.records) == (1 if command == "query_observed_state" else 2)
    for record in audit.records:
        assert (record.instance_id, record.run_id, record.image_refs, record.ports) == expected


def test_a_failure_the_driver_classified_is_finished_as_an_error_with_its_status_and_code(
    client: TestClient, audit: ListAuditSink, driver: RecordingDriver
) -> None:
    driver.raises = ProblemError(409, "instance_conflict", "instance exists")
    response = client.post(
        "/v1/commands/start_instance", headers=AUTH, json=BODIES["start_instance"]
    )
    assert response.status_code == 409
    assert response.json()["code"] == "instance_conflict"
    assert [(r.phase, r.outcome, r.status, r.code) for r in audit.records] == [
        ("accepted", "ok", None, None),
        ("finished", "error", 409, "instance_conflict"),
    ]


def test_a_failure_nobody_classified_is_finished_as_internal_error(
    client: TestClient, audit: ListAuditSink, driver: RecordingDriver
) -> None:
    driver.raises = RuntimeError("boom")
    response = client.post("/v1/commands/stop_instance", headers=AUTH, json=BODIES["stop_instance"])
    assert response.status_code == 500
    assert [(r.phase, r.outcome, r.status, r.code) for r in audit.records] == [
        ("accepted", "ok", None, None),
        ("finished", "error", 500, "internal_error"),
    ]


def test_a_validation_failure_is_a_refusal_with_one_record(
    client: TestClient, audit: ListAuditSink, driver: RecordingDriver
) -> None:
    response = client.post(
        "/v1/commands/remove_instance", headers=AUTH, json={"instance_id": "nope"}
    )
    assert response.status_code == 400
    assert driver.calls == []
    [record] = audit.records
    assert (record.phase, record.outcome, record.status, record.code) == (
        "refused",
        "refused",
        400,
        "invalid_request",
    )
    assert record.command == "remove_instance"
    assert record.instance_id is None


def test_a_request_id_is_echoed_and_recorded_and_never_minted(
    client: TestClient, audit: ListAuditSink
) -> None:
    sent = client.get("/v1/nothing", headers={**AUTH, "X-Request-ID": "abc-123"})
    assert sent.headers["X-Request-ID"] == "abc-123"
    unsent = client.get("/v1/nothing", headers=AUTH)
    assert "x-request-id" not in unsent.headers
    assert [r.request_id for r in audit.records] == ["abc-123", None]


@pytest.mark.parametrize("bad", ["x" * 65, b"caf\xe9"], ids=["too-long", "not-ascii"])
def test_a_request_id_outside_the_contract_is_treated_as_absent(
    client: TestClient, audit: ListAuditSink, bad: str | bytes
) -> None:
    response = client.get("/v1/nothing", headers={**AUTH, "X-Request-ID": bad})
    assert "x-request-id" not in response.headers
    assert [r.request_id for r in audit.records] == [None]


def test_the_request_id_is_echoed_on_an_unauthenticated_answer_too(client: TestClient) -> None:
    response = client.get("/v1/nothing", headers={"X-Request-ID": "abc-123"})
    assert (response.status_code, response.headers["X-Request-ID"]) == (401, "abc-123")


def test_the_stdout_sink_writes_one_json_object_per_line(
    capsys: pytest.CaptureFixture[str],
) -> None:
    record = AuditRecord(
        audit_id=uuid4(),
        at=datetime.now(UTC),
        request_id=None,
        phase="refused",
        command=None,
        remote_addr="10.0.0.1",
        authenticated=False,
        outcome="refused",
        status=401,
        code="unauthenticated",
        instance_id=None,
        run_id=None,
        image_refs=[],
        ports=[],
        duration_ms=None,
    )
    sink = StdoutAuditSink()
    sink.emit(record)
    sink.emit(record)
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2
    assert [set(json.loads(line)) for line in lines] == [RECORD_FIELDS, RECORD_FIELDS]


def test_the_default_audit_log_is_standard_output(capsys: pytest.CaptureFixture[str]) -> None:
    # Contract §8: the agent's structured output, one JSON object per line.
    app = create_app(Settings(secret=SECRET))  # type: ignore[call-arg]
    client = TestClient(app, raise_server_exceptions=False)
    client.post("/v1/commands/not_a_command", headers=AUTH)
    client.get("/v1/nothing")
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [record["code"] for record in records] == ["command_not_allowed", "unauthenticated"]
