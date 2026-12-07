"""The client, `FakeAgent` and the real agent app, against one another.

The agent's app is the real one (its allowlist, authentication, validation and response check);
its driver hands each command to `FakeAgent`, and the client talks to it in-process. What this
binds is the wire truth a mock cannot: that what the client sends, the agent accepts; that what
`FakeAgent` answers, the agent's response models accept; and that what the agent refuses, the
client classifies the way the job runner branches.
"""

from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from gfagent.api.errors import ProblemError  # type: ignore[import-not-found]
from gfagent.commands import COMMANDS, CommandRequest  # type: ignore[import-not-found]
from gfagent.config import Settings as AgentSettings  # type: ignore[import-not-found]
from gfagent.main import create_app  # type: ignore[import-not-found]
from pydantic import BaseModel, SecretStr

from gameframework.services.orchestrator import AgentError, HttpOrchestrator
from gameframework.services.orchestrator_models import (
    ApplyProxyEntrypointsRequest,
    Callback,
    Container,
    Credentials,
    DeployInstanceRequest,
    InstanceRequest,
    PreloadImageRequest,
    QueryObservedStateRequest,
    Resources,
)

from ..fake_agent import FakeAgent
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

REQUESTS: dict[str, type[BaseModel]] = {
    "deploy_instance": DeployInstanceRequest,
    "remove_instance": InstanceRequest,
    "stop_instance": InstanceRequest,
    "start_instance": InstanceRequest,
    "query_observed_state": QueryObservedStateRequest,
    "apply_proxy_entrypoints": ApplyProxyEntrypointsRequest,
    "preload_image": PreloadImageRequest,
}


class FakeAgentDriver:
    """The agent's driver, answering from `FakeAgent`: the agent-side request goes through the
    backend's own model of it, and the answer through the agent's own."""

    def __init__(self, fake: FakeAgent) -> None:
        self.fake = fake

    async def execute(self, command: str, request: CommandRequest) -> BaseModel:
        backend_request = REQUESTS[command].model_validate(request.model_dump(mode="json"))
        try:
            response = getattr(self.fake, command)(backend_request)
        except AgentError as error:
            assert error.status is not None and error.code is not None
            raise ProblemError(error.status, error.code, error.detail) from None
        return COMMANDS[command].response_model.model_validate_json(response.model_dump_json())


@pytest.fixture
def fake() -> FakeAgent:
    agent = FakeAgent()
    agent.set_image(MAIN_REF)
    agent.set_image(COMPANION_REF)
    return agent


# The three peers the agent's settings require and these tests never use: the real agent is built
# here with a fake driver, and a Settings without them does not construct.
AGENT_PEERS = {
    "peer_worker": "gf-worker",
    "peer_ingress": "gf-callback-ingress",
    "peer_proxy": "gf-proxy",
}
# Contract §5.6 and §11: where the agent reaches the proxy. No command here reaches it.
AGENT_PROXY: dict[str, Any] = {"proxy_probe_network": "gf-proxy-probe", "proxy_ping_port": 8080}


@pytest.fixture
def orchestrator(fake: FakeAgent) -> Iterator[HttpOrchestrator]:
    settings = AgentSettings(
        secret=SECRET,  # type: ignore[arg-type]
        proxy_static_ports=[80, 443],
        **AGENT_PEERS,
        **AGENT_PROXY,
    )
    app = create_app(settings, driver=FakeAgentDriver(fake))
    http = TestClient(app, base_url="http://agent.test", raise_server_exceptions=False)
    yield HttpOrchestrator(http, SecretStr(SECRET))


def deploy_two(resources: Resources | None = None) -> DeployInstanceRequest:
    resources = resources or Resources(cpu="0.5", memory="256M", pids=256)
    return DeployInstanceRequest(
        instance_id=INSTANCE_ID,
        run_id=RUN_ID,
        minigame_id="command-injection",
        callback=Callback(host="callback.event.example.com"),
        main=Container(image=MAIN_REF, alias="main", publishes=False, resources=resources),
        companion=Container(
            image=COMPANION_REF, alias="companion", publishes=True, resources=resources
        ),
        credentials=Credentials(
            management_token=SecretStr(MANAGEMENT_TOKEN), peer_token=SecretStr(PEER_TOKEN)
        ),
    )


def test_the_seven_commands_go_through_the_real_agent(
    orchestrator: HttpOrchestrator, fake: FakeAgent
) -> None:
    deployed = orchestrator.deploy_instance(deploy_two())
    assert [c.role for c in deployed.containers] == ["main", "companion"]
    state = orchestrator.query_observed_state(
        QueryObservedStateRequest(instance_ids=[INSTANCE_ID], image_refs=[MAIN_REF])
    )
    assert state.instances[0].instance_id == INSTANCE_ID
    assert state.images[0].present is True
    assert [
        c.state
        for c in orchestrator.stop_instance(InstanceRequest(instance_id=INSTANCE_ID)).containers
    ] == [
        "exited",
        "exited",
    ]
    assert [
        c.state
        for c in orchestrator.start_instance(InstanceRequest(instance_id=INSTANCE_ID)).containers
    ] == [
        "running",
        "running",
    ]
    assert (
        orchestrator.remove_instance(InstanceRequest(instance_id=INSTANCE_ID)).already_absent
        is False
    )
    proxy = orchestrator.apply_proxy_entrypoints(
        ApplyProxyEntrypointsRequest(run_id=RUN_ID, ports=[20001])
    )
    assert (proxy.recreated, proxy.bound) == (True, [20001])
    pulled = orchestrator.preload_image(
        PreloadImageRequest(image_ref="ghcr.io/grep-the-flag/other@sha256:" + "e" * 64)
    )
    assert pulled.pulled is True
    assert [name for name, _ in fake.calls] == [
        "deploy_instance",
        "query_observed_state",
        "stop_instance",
        "start_instance",
        "remove_instance",
        "apply_proxy_entrypoints",
        "preload_image",
    ]


def test_a_wrong_secret_is_a_permanent_401_from_the_agent(fake: FakeAgent) -> None:
    app = create_app(
        AgentSettings(
            secret=SECRET,  # type: ignore[arg-type]
            proxy_static_ports=[80],
            **AGENT_PEERS,
            **AGENT_PROXY,
        ),
        driver=FakeAgentDriver(fake),
    )
    http = TestClient(app, base_url="http://agent.test", raise_server_exceptions=False)
    wrong = HttpOrchestrator(http, SecretStr(OTHER_SECRET))
    with pytest.raises(AgentError) as excinfo:
        wrong.preload_image(PreloadImageRequest(image_ref=MAIN_REF))
    error = excinfo.value
    assert (error.status, error.code, error.detail, error.transient) == (
        401,
        "unauthenticated",
        None,
        False,
    )
    assert fake.calls == []


def _tag(o: HttpOrchestrator) -> object:
    return o.preload_image(PreloadImageRequest(image_ref="ghcr.io/x/y:latest"))


def _reserved_port(o: HttpOrchestrator) -> object:
    return o.apply_proxy_entrypoints(ApplyProxyEntrypointsRequest(run_id=RUN_ID, ports=[443]))


def _zero_cpu(o: HttpOrchestrator) -> object:
    return o.deploy_instance(deploy_two(Resources(cpu="0", memory="256M", pids=256)))


def _bad_uuid(o: HttpOrchestrator) -> object:
    return o.remove_instance(InstanceRequest.model_construct(instance_id="NOT-A-UUID"))


@pytest.mark.parametrize(
    ("make", "code"),
    [
        (_tag, "reference_not_pinned"),
        (_reserved_port, "port_reserved"),
        (_zero_cpu, "invalid_resources"),
        (_bad_uuid, "invalid_request"),
    ],
    ids=["tag", "reserved-port", "zero-cpu", "bad-uuid"],
)
def test_what_the_agent_refuses_on_validation_is_a_permanent_error_and_never_reaches_the_driver(
    orchestrator: HttpOrchestrator,
    fake: FakeAgent,
    make: Callable[[HttpOrchestrator], object],
    code: str,
) -> None:
    with pytest.raises(AgentError) as excinfo:
        make(orchestrator)
    error = excinfo.value
    assert (error.status, error.code, error.transient) == (400, code, False)
    assert fake.calls == []


def test_what_the_driver_refuses_keeps_its_class_through_the_agent_and_the_client(
    orchestrator: HttpOrchestrator, fake: FakeAgent
) -> None:
    orchestrator.deploy_instance(deploy_two())
    with pytest.raises(AgentError) as conflict:
        orchestrator.deploy_instance(deploy_two().model_copy(update={"minigame_id": "other"}))
    assert (conflict.value.status, conflict.value.code, conflict.value.transient) == (
        409,
        "instance_conflict",
        False,
    )
    fake.fail_next("remove_instance", AgentError(503, "instance_busy", "busy", transient=True))
    with pytest.raises(AgentError) as busy:
        orchestrator.remove_instance(InstanceRequest(instance_id=INSTANCE_ID))
    assert (busy.value.status, busy.value.code, busy.value.detail, busy.value.transient) == (
        503,
        "instance_busy",
        "busy",
        True,
    )


def test_a_client_can_be_pointed_at_a_dead_agent() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    http = httpx.Client(base_url="http://agent.test", transport=httpx.MockTransport(refuse))
    with pytest.raises(AgentError) as excinfo:
        HttpOrchestrator(http, SecretStr(SECRET)).query_observed_state(
            QueryObservedStateRequest(instance_ids=None, image_refs=[])
        )
    assert excinfo.value.transient is True
