import json
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from gameframework.config import Settings
from gameframework.services.orchestrator import (
    AgentError,
    HttpOrchestrator,
    command_bound_seconds,
    orchestrator_from_settings,
)
from gameframework.services.orchestrator_models import (
    ApplyProxyEntrypointsRequest,
    Container,
    Credentials,
    DeployInstanceRequest,
    InstanceRequest,
    PreloadImageRequest,
    QueryObservedStateRequest,
    Resources,
)

from .conftest import (
    COMPANION_REF,
    INSTANCE_ID,
    MAIN_REF,
    MANAGEMENT_TOKEN,
    OTHER_SECRET,
    PEER_TOKEN,
    RUN_ID,
    SECRET,
)

PRELOAD_OK = {
    "image_ref": MAIN_REF,
    "digest": "sha256:" + "a" * 64,
    "pulled": True,
    "size_bytes": 5,
}


def client_for(handler: Any) -> HttpOrchestrator:
    http = httpx.Client(base_url="http://agent.test", transport=httpx.MockTransport(handler))
    return HttpOrchestrator(http, SecretStr(SECRET))


def raw(status: int, content: bytes) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, content=content)

    return handler


def answering(status: int, body: Any = None, **kwargs: Any) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=body, **kwargs)

    return handler


def deploy_request(two: bool = False) -> DeployInstanceRequest:
    resources = Resources(cpu="0.5", memory="256M", pids=256)
    return DeployInstanceRequest(
        instance_id=INSTANCE_ID,
        run_id=RUN_ID,
        minigame_id="command-injection" if two else "slide-puzzle",
        callback=None,
        main=Container(
            image=MAIN_REF, alias="main" if two else None, publishes=True, resources=resources
        ),
        companion=Container(
            image=COMPANION_REF, alias="companion", publishes=False, resources=resources
        )
        if two
        else None,
        credentials=Credentials(
            management_token=SecretStr(MANAGEMENT_TOKEN),
            peer_token=SecretStr(PEER_TOKEN) if two else None,
        ),
    )


def test_a_command_is_a_post_to_its_path_with_the_secret_and_the_request_as_the_body() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=PRELOAD_OK)

    response = client_for(handler).preload_image(PreloadImageRequest(image_ref=MAIN_REF))
    [request] = seen
    assert (request.method, request.url.path) == ("POST", "/v1/commands/preload_image")
    assert request.headers["authorization"] == f"Bearer {SECRET}"
    assert request.headers["content-type"] == "application/json"
    assert json.loads(request.content) == {"image_ref": MAIN_REF}
    assert (response.pulled, response.size_bytes) == (True, 5)


def test_the_secret_sent_is_the_one_the_client_was_given() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"])
        return httpx.Response(200, json=PRELOAD_OK)

    http = httpx.Client(base_url="http://agent.test", transport=httpx.MockTransport(handler))
    HttpOrchestrator(http, SecretStr(OTHER_SECRET)).preload_image(
        PreloadImageRequest(image_ref=MAIN_REF)
    )
    assert seen == [f"Bearer {OTHER_SECRET}"]


@pytest.mark.parametrize("two", [False, True])
def test_a_deploy_carries_the_credentials_on_the_wire_and_nowhere_else(two: bool) -> None:
    seen: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.content)
        return httpx.Response(409, json={"status": 409, "code": "instance_conflict"})

    request = deploy_request(two)
    with pytest.raises(AgentError):
        client_for(handler).deploy_instance(request)
    credentials = json.loads(seen[0])["credentials"]
    assert credentials == {
        "management_token": MANAGEMENT_TOKEN,
        "peer_token": PEER_TOKEN if two else None,
    }
    # the model itself never renders a credential
    for rendered in (
        repr(request),
        str(request),
        request.model_dump_json(),
        str(request.model_dump()),
    ):
        assert MANAGEMENT_TOKEN not in rendered
        assert PEER_TOKEN not in rendered


def test_the_whole_deploy_request_is_the_contracts_body() -> None:
    seen: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.content)
        return httpx.Response(409, json={})

    with pytest.raises(AgentError):
        client_for(handler).deploy_instance(deploy_request(two=True))
    assert json.loads(seen[0]) == {
        "instance_id": INSTANCE_ID,
        "run_id": RUN_ID,
        "minigame_id": "command-injection",
        "callback": None,
        "main": {
            "image": MAIN_REF,
            "alias": "main",
            "publishes": True,
            "resources": {"cpu": "0.5", "memory": "256M", "pids": 256},
        },
        "companion": {
            "image": COMPANION_REF,
            "alias": "companion",
            "publishes": False,
            "resources": {"cpu": "0.5", "memory": "256M", "pids": 256},
        },
        "credentials": {"management_token": MANAGEMENT_TOKEN, "peer_token": PEER_TOKEN},
    }


def test_a_request_id_is_sent_when_given_and_not_otherwise() -> None:
    seen: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers)
        return httpx.Response(200, json=PRELOAD_OK)

    client = client_for(handler)
    client.preload_image(PreloadImageRequest(image_ref=MAIN_REF), request_id="job-7")
    client.preload_image(PreloadImageRequest(image_ref=MAIN_REF))
    assert seen[0]["x-request-id"] == "job-7"
    assert "x-request-id" not in seen[1]


# Contract §1: a caller's own timeout exceeds the agent's deadline for the command.
DEADLINES = {
    "query_observed_state": 10,
    "deploy_instance": 120,
    "remove_instance": 60,
    "stop_instance": 60,
    "start_instance": 60,
    "apply_proxy_entrypoints": 90,
    "preload_image": 600,
}


def _call(client: HttpOrchestrator, command: str) -> None:
    requests: dict[str, Any] = {
        "query_observed_state": QueryObservedStateRequest(instance_ids=None, image_refs=[]),
        "deploy_instance": deploy_request(),
        "remove_instance": InstanceRequest(instance_id=INSTANCE_ID),
        "stop_instance": InstanceRequest(instance_id=INSTANCE_ID),
        "start_instance": InstanceRequest(instance_id=INSTANCE_ID),
        "apply_proxy_entrypoints": ApplyProxyEntrypointsRequest(run_id=RUN_ID, ports=[20001]),
        "preload_image": PreloadImageRequest(image_ref=MAIN_REF),
    }
    getattr(client, command)(requests[command])


@pytest.mark.parametrize(("command", "deadline"), DEADLINES.items())
def test_the_callers_timeout_exceeds_the_agents_deadline(command: str, deadline: int) -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        return httpx.Response(500)

    with pytest.raises(AgentError):
        _call(client_for(handler), command)
    assert seen[0]["read"] > deadline
    assert seen[0]["connect"] is not None


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422])
def test_a_4xx_is_a_permanent_error_with_the_agents_code_and_detail(status: int) -> None:
    body = {
        "type": "about:blank",
        "title": "x",
        "status": status,
        "code": "instance_conflict",
        "detail": "d",
    }
    with pytest.raises(AgentError) as excinfo:
        client_for(answering(status, body)).preload_image(PreloadImageRequest(image_ref=MAIN_REF))
    error = excinfo.value
    assert (error.status, error.code, error.detail, error.transient) == (
        status,
        "instance_conflict",
        "d",
        False,
    )


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_a_5xx_is_a_transient_error_with_the_agents_code(status: int) -> None:
    body = {"type": "about:blank", "title": "x", "status": status, "code": "runtime_unavailable"}
    with pytest.raises(AgentError) as excinfo:
        client_for(answering(status, body)).preload_image(PreloadImageRequest(image_ref=MAIN_REF))
    error = excinfo.value
    assert (error.status, error.code, error.detail, error.transient) == (
        status,
        "runtime_unavailable",
        None,
        True,
    )


@pytest.mark.parametrize(
    ("status", "transient"), [(400, False), (404, False), (500, True), (502, True), (503, True)]
)
@pytest.mark.parametrize("content", [b"<html>bad gateway</html>", b"", b"[1, 2]", b'{"code": 5}'])
def test_an_error_without_a_problem_body_keeps_its_status_class(
    status: int, transient: bool, content: bytes
) -> None:
    with pytest.raises(AgentError) as excinfo:
        client_for(raw(status, content)).preload_image(PreloadImageRequest(image_ref=MAIN_REF))
    error = excinfo.value
    assert (error.status, error.code, error.detail, error.transient) == (
        status,
        None,
        None,
        transient,
    )


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("refused"),
        httpx.ConnectTimeout("slow"),
        httpx.ReadTimeout("slow"),
        httpx.RemoteProtocolError("closed"),
    ],
)
def test_a_timeout_or_a_refused_connection_is_a_transient_error_without_a_status(
    failure: httpx.TransportError,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise failure

    with pytest.raises(AgentError) as excinfo:
        client_for(handler).preload_image(PreloadImageRequest(image_ref=MAIN_REF))
    error = excinfo.value
    assert (error.status, error.code, error.transient) == (None, None, True)
    assert SECRET not in str(error) + repr(error)


@pytest.mark.parametrize(
    "content",
    [b"not json", b"[]", b'{"image_ref": "x"}', json.dumps({**PRELOAD_OK, "extra": 1}).encode()],
    ids=["not-json", "array", "missing-fields", "extra-field"],
)
def test_an_answer_that_is_not_the_contracts_is_a_permanent_invalid_response(
    content: bytes,
) -> None:
    # A 200 that does not parse will not parse on a retry either.
    with pytest.raises(AgentError) as excinfo:
        client_for(raw(200, content)).preload_image(PreloadImageRequest(image_ref=MAIN_REF))
    error = excinfo.value
    assert (error.status, error.code, error.transient) == (200, "invalid_response", False)


def test_a_redirect_is_a_permanent_error_and_is_not_followed() -> None:
    hits: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hits.append(request.url.path)
        return httpx.Response(307, headers={"location": "http://elsewhere.test/"})

    with pytest.raises(AgentError) as excinfo:
        client_for(handler).preload_image(PreloadImageRequest(image_ref=MAIN_REF))
    assert (excinfo.value.status, excinfo.value.transient) == (307, False)
    assert hits == ["/v1/commands/preload_image"]


def test_the_secret_is_in_no_rendering_of_the_client_or_of_its_errors() -> None:
    client = client_for(answering(401, {"code": "unauthenticated"}))
    with pytest.raises(AgentError) as excinfo:
        client.preload_image(PreloadImageRequest(image_ref=MAIN_REF))
    assert SECRET not in repr(client) + str(client) + str(excinfo.value) + repr(excinfo.value)


def test_a_client_is_built_from_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=PRELOAD_OK)

    for secret, url in ((SECRET, "http://gf-agent:8000"), (OTHER_SECRET, "http://10.0.0.9:9000")):
        monkeypatch.setenv("GF_AGENT_SECRET", secret)
        monkeypatch.setenv("GF_AGENT_URL", url)
        settings = Settings()  # type: ignore[call-arg]
        client = orchestrator_from_settings(settings, transport=httpx.MockTransport(handler))
        client.preload_image(PreloadImageRequest(image_ref=MAIN_REF))
    assert [(r.url.host, r.url.port, r.headers["authorization"]) for r in seen] == [
        ("gf-agent", 8000, f"Bearer {SECRET}"),
        ("10.0.0.9", 9000, f"Bearer {OTHER_SECRET}"),
    ]


def test_a_client_built_from_the_settings_does_not_follow_a_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Following one would carry the secret to wherever it points.
    hits: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hits.append(str(request.url))
        return httpx.Response(307, headers={"location": "http://elsewhere.test/v1/commands/x"})

    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv("GF_AGENT_URL", "http://gf-agent:8000")
    client = orchestrator_from_settings(Settings(), transport=httpx.MockTransport(handler))  # type: ignore[call-arg]
    with pytest.raises(AgentError) as excinfo:
        client.preload_image(PreloadImageRequest(image_ref=MAIN_REF))
    assert (excinfo.value.status, excinfo.value.transient) == (307, False)
    assert hits == ["http://gf-agent:8000/v1/commands/preload_image"]


@pytest.mark.parametrize("command", DEADLINES)
def test_the_bound_a_caller_may_rely_on_is_what_the_client_actually_waits(command: str) -> None:
    """A job renews its lease for one call's bound: the connect timeout, then the read timeout —
    the two phases the client sets, summed."""
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        return httpx.Response(500)

    with pytest.raises(AgentError):
        _call(client_for(handler), command)

    assert command_bound_seconds(command) == seen[0]["connect"] + seen[0]["read"]
