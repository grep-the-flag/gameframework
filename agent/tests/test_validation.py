import json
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
    make_settings,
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
    # A body of exactly `size` bytes that is a valid request: the repository is the padding.
    head, tail = b'{"image_ref": "', b"@sha256:" + b"a" * 64 + b'"}'
    return head + b"r" * (size - len(head) - len(tail)) + tail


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


def _problem(response: Any) -> tuple[int, str, str]:
    body = response.json()
    return response.status_code, body["code"], body["detail"]


TAG = "ghcr.io/grep-the-flag/minigame-demo:latest"
NO_TAG = "ghcr.io/grep-the-flag/minigame-demo"
OTHER_ALGORITHM = "ghcr.io/grep-the-flag/minigame-demo@sha512:" + "a" * 128


@pytest.mark.parametrize(
    ("command", "body", "field"),
    [
        ("deploy_instance", body_with(DEPLOY_ONE, "main.image", TAG), "main.image"),
        ("deploy_instance", body_with(DEPLOY_ONE, "main.image", NO_TAG), "main.image"),
        ("deploy_instance", body_with(DEPLOY_ONE, "main.image", OTHER_ALGORITHM), "main.image"),
        (
            "deploy_instance",
            body_with(DEPLOY_TWO, "companion.image", TAG),
            "companion.image",
        ),
        ("preload_image", {"image_ref": TAG}, "image_ref"),
        ("preload_image", {"image_ref": ""}, "image_ref"),
        (
            "query_observed_state",
            {"instance_ids": None, "image_refs": [MAIN_REF, TAG]},
            "image_refs.1",
        ),
    ],
)
def test_a_tag_reference_is_400_reference_not_pinned(
    client: TestClient,
    driver: RecordingDriver,
    audit: ListAuditSink,
    command: str,
    body: dict[str, Any],
    field: str,
) -> None:
    response = client.post(f"/v1/commands/{command}", headers=AUTH, json=body)
    status, code, detail = _problem(response)
    assert (status, code) == (400, "reference_not_pinned")
    assert detail.startswith(f"{field}: ")
    assert response.headers["content-type"] == "application/problem+json"
    assert driver.calls == []
    # the refusal is audited under the same code
    [record] = audit.records
    assert (record.phase, record.outcome, record.status, record.code) == (
        "refused",
        "refused",
        400,
        "reference_not_pinned",
    )


@pytest.mark.parametrize(
    "image",
    [
        "ghcr.io/x/y@sha256:abc",
        "ghcr.io/x/y@sha256:" + "A" * 64,
        "ghcr.io/x/y@sha256:" + "a" * 63,
        "ghcr.io/x/y@sha256:" + "a" * 65,
        "@sha256:" + "a" * 64,
        "ghcr.io/x y@sha256:" + "a" * 64,
    ],
    ids=["short", "uppercase", "63", "65", "no-repository", "whitespace"],
)
def test_a_pinned_looking_reference_that_is_malformed_is_invalid_request(
    client: TestClient, image: str
) -> None:
    # The contract's `reference_not_pinned` is "a reference without @sha256:"; one that has
    # it and is malformed is an ordinary invalid field.
    response = client.post("/v1/commands/preload_image", headers=AUTH, json={"image_ref": image})
    status, code, detail = _problem(response)
    assert (status, code) == (400, "invalid_request")
    assert detail.startswith("image_ref: ")


def test_a_pinned_reference_is_accepted_and_a_registry_port_is_not_a_tag(
    client: TestClient, driver: RecordingDriver
) -> None:
    ref = "registry.example.com:5000/grep/minigame@sha256:" + "c" * 64
    assert (
        client.post("/v1/commands/preload_image", headers=AUTH, json={"image_ref": ref}).status_code
        == 200
    )
    assert len(driver.calls) == 1


def _resources(**values: Any) -> dict[str, Any]:
    body = body_with(DEPLOY_ONE, "main.resources", {**DEPLOY_ONE["main"]["resources"], **values})
    return body


@pytest.mark.parametrize(
    ("field", "values"),
    [
        ("cpu", {"cpu": "0"}),
        ("cpu", {"cpu": "0.0"}),
        ("cpu", {"cpu": "-1"}),
        ("cpu", {"cpu": "abc"}),
        ("cpu", {"cpu": "1e2"}),
        ("cpu", {"cpu": ""}),
        ("cpu", {"cpu": " 0.5"}),
        ("cpu", {"cpu": ".5"}),
        ("memory", {"memory": "0"}),
        ("memory", {"memory": "0M"}),
        ("memory", {"memory": ""}),
        ("memory", {"memory": "M"}),
        ("memory", {"memory": "1.5G"}),
        ("memory", {"memory": "256MB"}),
        ("memory", {"memory": "-1"}),
        ("memory", {"memory": "256m"}),
        ("pids", {"pids": 0}),
        ("pids", {"pids": -1}),
    ],
)
def test_a_limit_the_profile_cannot_apply_is_400_invalid_resources(
    client: TestClient,
    driver: RecordingDriver,
    audit: ListAuditSink,
    field: str,
    values: dict[str, Any],
) -> None:
    response = client.post("/v1/commands/deploy_instance", headers=AUTH, json=_resources(**values))
    status, code, detail = _problem(response)
    assert (status, code) == (400, "invalid_resources")
    assert detail.startswith(f"main.resources.{field}: ")
    assert driver.calls == []
    assert [(r.phase, r.code) for r in audit.records] == [("refused", "invalid_resources")]


def test_a_limit_on_the_companion_is_checked_too(client: TestClient) -> None:
    body = body_with(DEPLOY_TWO, "companion.resources.pids", 0)
    status, code, detail = _problem(
        client.post("/v1/commands/deploy_instance", headers=AUTH, json=body)
    )
    assert (status, code) == (400, "invalid_resources")
    assert detail.startswith("companion.resources.pids: ")


@pytest.mark.parametrize(
    "values",
    [
        {"cpu": "0.5", "memory": "256M", "pids": 256},
        {"cpu": "1", "memory": "268435456", "pids": 1},
        {"cpu": "2.25", "memory": "1G", "pids": 4096},
        {"cpu": "0.001", "memory": "512K", "pids": 64},
        {"cpu": "10", "memory": "1", "pids": 2},
    ],
)
def test_limits_the_profile_can_apply_are_accepted(
    client: TestClient, driver: RecordingDriver, values: dict[str, Any]
) -> None:
    assert (
        client.post(
            "/v1/commands/deploy_instance", headers=AUTH, json=_resources(**values)
        ).status_code
        == 200
    )
    assert len(driver.calls) == 1


def test_a_wrong_type_for_a_limit_stays_invalid_request(client: TestClient) -> None:
    # `invalid_resources` is a value the profile cannot apply; a value of the wrong type is
    # not a value at all.
    for path, value in (("main.resources.cpu", 0.5), ("main.resources.pids", "256")):
        body = body_with(DEPLOY_ONE, path, value)
        status, code, _ = _problem(
            client.post("/v1/commands/deploy_instance", headers=AUTH, json=body)
        )
        assert (status, code) == (400, "invalid_request")


@pytest.mark.parametrize("port", [80, 443, 8080])
def test_a_proxy_static_port_is_400_port_reserved(
    client: TestClient, driver: RecordingDriver, audit: ListAuditSink, port: int
) -> None:
    body = {"run_id": DEPLOY_ONE["run_id"], "ports": [20001, port]}
    response = client.post("/v1/commands/apply_proxy_entrypoints", headers=AUTH, json=body)
    status, code, detail = _problem(response)
    assert (status, code) == (400, "port_reserved")
    assert detail.startswith("ports.1: ")
    assert driver.calls == []
    assert [(r.phase, r.code) for r in audit.records] == [("refused", "port_reserved")]


def test_the_reserved_ports_are_the_configured_ones(make_client: MakeClient) -> None:
    # A second source value: 80 is reserved under one configuration and free under another.
    body = {"run_id": DEPLOY_ONE["run_id"], "ports": [80]}
    default = make_client()
    other = make_client(settings=make_settings(proxy_static_ports=[9000]))
    assert (
        default.post("/v1/commands/apply_proxy_entrypoints", headers=AUTH, json=body).json()["code"]
        == "port_reserved"
    )
    assert (
        other.post("/v1/commands/apply_proxy_entrypoints", headers=AUTH, json=body).status_code
        == 200
    )
    reserved = {"run_id": DEPLOY_ONE["run_id"], "ports": [9000]}
    assert (
        other.post("/v1/commands/apply_proxy_entrypoints", headers=AUTH, json=reserved).json()[
            "code"
        ]
        == "port_reserved"
    )


def test_the_first_error_decides_the_code(client: TestClient) -> None:
    # A request with several faults answers with the code of the first, in field order.
    body = body_with(body_with(DEPLOY_ONE, "instance_id", "nope"), "main.image", TAG)
    assert (
        _problem(client.post("/v1/commands/deploy_instance", headers=AUTH, json=body))[1]
        == "invalid_request"
    )
    body = body_with(body_with(DEPLOY_ONE, "run_id", "nope"), "main.resources.pids", 0)
    assert (
        _problem(client.post("/v1/commands/deploy_instance", headers=AUTH, json=body))[1]
        == "invalid_request"
    )
    body = body_with(body_with(DEPLOY_ONE, "main.image", TAG), "main.resources.pids", 0)
    assert (
        _problem(client.post("/v1/commands/deploy_instance", headers=AUTH, json=body))[1]
        == "reference_not_pinned"
    )


def test_validating_ports_without_the_reserved_set_fails_loudly_and_never_as_an_empty_one() -> None:
    # No context would otherwise read as "nothing is reserved": a configuration gap that
    # accepts every port. It is a programming error, not a validation error.
    from gfagent.commands import ApplyProxyEntrypointsRequest

    with pytest.raises(RuntimeError):
        ApplyProxyEntrypointsRequest.model_validate_json(
            json.dumps({"run_id": DEPLOY_ONE["run_id"], "ports": [80]})
        )
