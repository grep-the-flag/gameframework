import logging
from typing import Any

import pytest
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from starlette.requests import Request
from starlette.responses import JSONResponse

from .conftest import (
    AUTH,
    BODIES,
    DEPLOY_ONE,
    DEPLOY_TWO,
    MAIN_REF,
    MANAGEMENT_TOKEN,
    PEER_TOKEN,
    ListAuditSink,
    MakeClient,
    RecordingDriver,
    body_with,
)

GONE: Any = ...


def _case(command: str, base: dict[str, Any], path: str, value: Any, field: str | None = None):
    return pytest.param(
        command, body_with(base, path, value), field or path, id=f"{command}:{path}={value!r}"[:90]
    )


INVALID = [
    # deploy_instance — structure and types
    _case("deploy_instance", DEPLOY_ONE, "instance_id", GONE),
    _case("deploy_instance", DEPLOY_ONE, "callback", GONE),
    _case("deploy_instance", DEPLOY_ONE, "companion", GONE),
    _case("deploy_instance", DEPLOY_ONE, "extra", 1),
    _case("deploy_instance", DEPLOY_ONE, "instance_id", "3F1A7C52-0B6E-4D8A-9E41-2C5D7B8A9F10"),
    _case("deploy_instance", DEPLOY_ONE, "instance_id", "not-a-uuid"),
    _case("deploy_instance", DEPLOY_ONE, "run_id", "9b0c2d4e6f814a3b8c5d7e9f1a2b3c4d"),
    _case("deploy_instance", DEPLOY_ONE, "minigame_id", 7),
    _case("deploy_instance", DEPLOY_ONE, "callback.host", "not a dns name"),
    _case("deploy_instance", DEPLOY_ONE, "callback.host", GONE),
    _case("deploy_instance", DEPLOY_ONE, "main.publishes", "yes"),
    _case("deploy_instance", DEPLOY_ONE, "main.resources.pids", "256"),
    _case("deploy_instance", DEPLOY_ONE, "main.resources.cpu", 0.5),
    _case("deploy_instance", DEPLOY_ONE, "main.resources.memory", GONE),
    _case("deploy_instance", DEPLOY_ONE, "main.image", GONE),
    _case("deploy_instance", DEPLOY_ONE, "credentials.management_token", "short"),
    _case("deploy_instance", DEPLOY_ONE, "credentials.management_token", "x" * 129),
    _case("deploy_instance", DEPLOY_ONE, "credentials.management_token", "bad token " + "x" * 30),
    _case("deploy_instance", DEPLOY_ONE, "credentials.management_token", GONE),
    _case("deploy_instance", DEPLOY_ONE, "credentials.peer_token", GONE),
    _case("deploy_instance", DEPLOY_TWO, "credentials.peer_token", "short"),
    _case("deploy_instance", DEPLOY_TWO, "main.alias", "Bad_Alias"),
    _case("deploy_instance", DEPLOY_TWO, "companion.alias", "1starts-with-digit"),
    # deploy_instance — the profile is the agent's: no field for any of it (contract §0)
    *[
        _case("deploy_instance", DEPLOY_ONE, f"main.{name}", value)
        for name, value in [
            ("privileged", True),
            ("mounts", ["/:/host"]),
            ("volumes", ["/var/run/docker.sock"]),
            ("cap_add", ["SYS_ADMIN"]),
            ("network_mode", "host"),
            ("entrypoint", ["sh"]),
            ("command", ["id"]),
            ("environment", {"A": "b"}),
        ]
    ],
    _case("deploy_instance", DEPLOY_ONE, "privileged", True),
    _case("deploy_instance", DEPLOY_ONE, "environment", {"A": "b"}),
    _case("deploy_instance", DEPLOY_TWO, "companion.privileged", True),
    # deploy_instance — the conditional rules, each refused where it is violated
    _case("deploy_instance", DEPLOY_TWO, "credentials.peer_token", None),
    _case("deploy_instance", DEPLOY_ONE, "credentials.peer_token", PEER_TOKEN),
    _case("deploy_instance", DEPLOY_TWO, "main.alias", None),
    _case("deploy_instance", DEPLOY_TWO, "companion.alias", None),
    _case("deploy_instance", DEPLOY_ONE, "main.alias", "main"),
    _case("deploy_instance", DEPLOY_TWO, "companion.alias", "main"),
    _case("deploy_instance", DEPLOY_TWO, "credentials.peer_token", MANAGEMENT_TOKEN),
    # the instance commands
    *[
        _case(command, BODIES[command], path, value)
        for command in ("remove_instance", "stop_instance", "start_instance")
        for path, value in [
            ("instance_id", GONE),
            ("instance_id", "3F1A7C52-0B6E-4D8A-9E41-2C5D7B8A9F10"),
            ("instance_id", 12),
            ("extra", "x"),
        ]
    ],
    # query_observed_state
    _case("query_observed_state", BODIES["query_observed_state"], "instance_ids", GONE),
    _case("query_observed_state", BODIES["query_observed_state"], "image_refs", GONE),
    _case(
        "query_observed_state",
        BODIES["query_observed_state"],
        "instance_ids",
        ["nope"],
        "instance_ids.0",
    ),
    _case("query_observed_state", BODIES["query_observed_state"], "image_refs", [MAIN_REF] * 257),
    _case(
        "query_observed_state", BODIES["query_observed_state"], "image_refs", [5], "image_refs.0"
    ),
    # apply_proxy_entrypoints
    _case("apply_proxy_entrypoints", BODIES["apply_proxy_entrypoints"], "ports", GONE),
    _case("apply_proxy_entrypoints", BODIES["apply_proxy_entrypoints"], "run_id", GONE),
    _case("apply_proxy_entrypoints", BODIES["apply_proxy_entrypoints"], "ports", [0], "ports.0"),
    _case(
        "apply_proxy_entrypoints", BODIES["apply_proxy_entrypoints"], "ports", [65536], "ports.0"
    ),
    _case(
        "apply_proxy_entrypoints", BODIES["apply_proxy_entrypoints"], "ports", ["20001"], "ports.0"
    ),
    _case("apply_proxy_entrypoints", BODIES["apply_proxy_entrypoints"], "ports", [True], "ports.0"),
    _case("apply_proxy_entrypoints", BODIES["apply_proxy_entrypoints"], "ports", [20001, 20001]),
    # preload_image
    _case("preload_image", BODIES["preload_image"], "image_ref", GONE),
    _case("preload_image", BODIES["preload_image"], "image_ref", 5),
    _case("preload_image", BODIES["preload_image"], "image_refs", [MAIN_REF]),
]


@pytest.mark.parametrize(("command", "body", "field"), INVALID)
def test_an_invalid_request_is_400_invalid_request_naming_the_field(
    client: TestClient,
    driver: RecordingDriver,
    command: str,
    body: dict[str, Any],
    field: str,
) -> None:
    response = client.post(f"/v1/commands/{command}", headers=AUTH, json=body)
    assert response.status_code == 400  # never FastAPI's default 422
    assert response.headers["content-type"] == "application/problem+json"
    problem = response.json()
    assert (problem["type"], problem["title"], problem["status"], problem["code"]) == (
        "about:blank",
        "Bad Request",
        400,
        "invalid_request",
    )
    assert problem["detail"].startswith(f"{field}: ")
    assert driver.calls == []


VALID = [
    pytest.param("deploy_instance", DEPLOY_ONE, id="deploy-one-container"),
    pytest.param("deploy_instance", DEPLOY_TWO, id="deploy-two-containers"),
    pytest.param("query_observed_state", {"instance_ids": [], "image_refs": []}, id="query-empty"),
    pytest.param(
        "query_observed_state",
        {"instance_ids": [DEPLOY_ONE["instance_id"]], "image_refs": [MAIN_REF] * 256},
        id="query-256-refs",
    ),
    pytest.param(
        "apply_proxy_entrypoints", {"run_id": DEPLOY_ONE["run_id"], "ports": []}, id="no-ports"
    ),
    pytest.param(
        "apply_proxy_entrypoints",
        {"run_id": DEPLOY_ONE["run_id"], "ports": [1, 65535]},
        id="port-bounds",
    ),
]


@pytest.mark.parametrize(("command", "body"), VALID)
def test_the_boundary_and_two_container_requests_the_rules_must_accept_are_accepted(
    client: TestClient, driver: RecordingDriver, command: str, body: dict[str, Any]
) -> None:
    # The negative case of every conditional rule above: where it must not fire, it does not.
    response = client.post(f"/v1/commands/{command}", headers=AUTH, json=body)
    assert response.status_code == 200
    assert len(driver.calls) == 1


@pytest.mark.parametrize(
    "content",
    [b"", b"{not json", b"[1, 2]", b"null", b'"text"', b"\xff\xfe"],
    ids=["empty", "malformed", "array", "null", "string", "not-utf8"],
)
def test_a_body_that_is_not_a_json_object_is_invalid_request(
    client: TestClient, driver: RecordingDriver, content: bytes
) -> None:
    response = client.post("/v1/commands/remove_instance", headers=AUTH, content=content)
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_request"
    assert response.json()["detail"].startswith("body: ")
    assert driver.calls == []


def _preload_body_of(size: int) -> bytes:
    head, tail = b'{"image_ref": "', b'"}'
    return head + b"x" * (size - len(head) - len(tail)) + tail


def test_the_body_limit_is_64_kib_and_exactly_64_kib_is_accepted(
    client: TestClient, driver: RecordingDriver
) -> None:
    at_limit = client.post(
        "/v1/commands/preload_image", headers=AUTH, content=_preload_body_of(65536)
    )
    assert at_limit.status_code == 200
    over = client.post("/v1/commands/preload_image", headers=AUTH, content=_preload_body_of(65537))
    assert over.status_code == 400
    assert over.json()["code"] == "invalid_request"
    assert over.json()["detail"].startswith("body: ")
    assert len(driver.calls) == 1


def test_the_body_limit_holds_for_a_body_streamed_without_a_length(
    client: TestClient, driver: RecordingDriver
) -> None:
    body = _preload_body_of(65537)
    chunks = (body[i : i + 4096] for i in range(0, len(body), 4096))
    response = client.post("/v1/commands/preload_image", headers=AUTH, content=chunks)
    assert response.status_code == 400
    assert driver.calls == []


def test_a_rejected_value_is_never_echoed_into_the_answer_the_audit_or_the_logs(
    client: TestClient, audit: ListAuditSink, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    leaked = "LEAK-MARKER-credential"
    wrong_type = body_with(DEPLOY_ONE, "main.resources.pids", leaked)
    bad_token = body_with(DEPLOY_ONE, "credentials.management_token", leaked)
    extra = body_with(DEPLOY_ONE, "environment", leaked)
    bad_peer = body_with(DEPLOY_TWO, "credentials.peer_token", leaked)
    outputs = []
    for body in (wrong_type, bad_token, extra, bad_peer):
        response = client.post("/v1/commands/deploy_instance", headers=AUTH, json=body)
        assert response.status_code == 400
        outputs.append(response.text)
    # a malformed body that happens to contain the marker is not echoed either
    outputs.append(
        client.post("/v1/commands/deploy_instance", headers=AUTH, content=leaked.encode()).text
    )
    assert leaked not in "".join(outputs) + audit.dumped() + caplog.text


def test_valid_credentials_are_not_rendered_by_the_audit_or_the_logs(
    client: TestClient, audit: ListAuditSink, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    response = client.post("/v1/commands/deploy_instance", headers=AUTH, json=DEPLOY_TWO)
    assert response.status_code == 200
    everything = response.text + audit.dumped() + caplog.text
    assert MANAGEMENT_TOKEN not in everything
    assert PEER_TOKEN not in everything


def test_the_credentials_reach_the_driver_but_do_not_render(
    client: TestClient, driver: RecordingDriver
) -> None:
    client.post("/v1/commands/deploy_instance", headers=AUTH, json=DEPLOY_TWO)
    [(_, request)] = driver.calls
    credentials = request.model_dump()["credentials"]
    assert credentials["management_token"].get_secret_value() == MANAGEMENT_TOKEN
    assert credentials["peer_token"].get_secret_value() == PEER_TOKEN
    assert MANAGEMENT_TOKEN not in repr(request)
    assert MANAGEMENT_TOKEN not in request.model_dump_json()
    assert PEER_TOKEN not in repr(request)


def test_the_errors_that_leave_the_route_carry_no_input(
    make_client: MakeClient,
) -> None:
    # What the exception holds is what any log of it would print: a rejected credential must
    # not be in it. The handler is replaced by one that keeps the exception for inspection.
    leaked = "LEAK-MARKER-credential"
    client = make_client()
    caught: list[RequestValidationError] = []

    async def keep(request: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, RequestValidationError)
        caught.append(exc)
        return JSONResponse({}, status_code=400)

    client.app.add_exception_handler(RequestValidationError, keep)  # type: ignore[attr-defined]
    body = body_with(DEPLOY_ONE, "credentials.management_token", leaked)
    assert client.post("/v1/commands/deploy_instance", headers=AUTH, json=body).status_code == 400
    [exc] = caught
    assert exc.errors()
    assert leaked not in repr(exc) + str(exc.errors())
