"""The backend's client of the orchestrator agent (orchestrator-agent-contract.md).

One method per allowlisted command, each taking the command's request and returning its response,
both typed. A failure is an `AgentError` carrying the class the job runner branches on, in the
granularity the contract fixes (§1, SDK contract §4.6): every `4xx` is permanent, and every `5xx`,
a timeout and a refused connection is transient. The class is the status code's; nothing else
restates it.

The client is synchronous, like the runner and its handlers. It holds the shared secret and never
renders it: not in an error, not in a repr, not in a log.
"""

import uuid
from typing import Protocol

import httpx
from pydantic import BaseModel, SecretStr, ValidationError

from gameframework.config import Settings
from gameframework.services.orchestrator_models import (
    REVEAL_SECRETS,
    ApplyProxyEntrypointsRequest,
    ApplyProxyEntrypointsResponse,
    DeployInstanceRequest,
    DeployInstanceResponse,
    InstanceContainersResponse,
    InstanceRequest,
    ObservedState,
    PreloadImageRequest,
    PreloadImageResponse,
    QueryObservedStateRequest,
    RemoveInstanceResponse,
)

# Contract §1: "a caller's own timeout exceeds the agent's". The agent's deadlines are 10 s for
# `query_observed_state`, 120 for `deploy_instance`, 60 for `remove_instance`, `stop_instance`
# and `start_instance`, 90 for `apply_proxy_entrypoints` and 600 for `preload_image`; each timeout
# here is that plus a margin of 10 s, so a command the agent gives up on answers `504` before this
# side stops waiting.
_AGENT_DEADLINE_MARGIN_SECONDS = 10
_AGENT_DEADLINES_SECONDS = {
    "query_observed_state": 10,
    "deploy_instance": 120,
    "remove_instance": 60,
    "stop_instance": 60,
    "start_instance": 60,
    "apply_proxy_entrypoints": 90,
    "preload_image": 600,
}
CONNECT_TIMEOUT_SECONDS = 5


def _read_timeout_seconds(command: str) -> int:
    return _AGENT_DEADLINES_SECONDS[command] + _AGENT_DEADLINE_MARGIN_SECONDS


def command_bound_seconds(command: str) -> int:
    """The longest one call to `command` can block: the connect timeout, then the read timeout.
    What a job holding a lease renews it for before making the call."""
    return CONNECT_TIMEOUT_SECONDS + _read_timeout_seconds(command)


def management_base_url(instance_id: uuid.UUID, http_port: int) -> str:
    """Where the worker reaches an instance's main container on the management network
    (orchestrator-agent-contract.md §3.2: the container's handle, at the manifest's `http.port`).
    The four lifecycle endpoints of SDK contract §4 hang under `/internal/` on it."""
    return f"http://gf-{instance_id.hex}-main:{http_port}"


class AgentError(Exception):
    """A command the agent did not carry out, or an answer that is not the contract's.

    `status` and `code` are the agent's (Problem Details, §7) where it answered, `None` where it
    did not; `detail` names a field or an object and carries no secret. `transient` is the class:
    `True` when a retry may succeed. `code` is `invalid_response` for an answer that does not
    parse against the contract, which is this client's own and never on the wire."""

    def __init__(
        self,
        status: int | None,
        code: str | None,
        detail: str | None,
        *,
        transient: bool,
    ) -> None:
        super().__init__(f"agent error: status={status} code={code}")
        self.status = status
        self.code = code
        self.detail = detail
        self.transient = transient


class Orchestrator(Protocol):
    """The seven commands of the contract. `HttpOrchestrator` is the real one, `FakeAgent` the
    double every downstream unit test uses."""

    def deploy_instance(
        self, request: DeployInstanceRequest, *, request_id: str | None = None
    ) -> DeployInstanceResponse: ...

    def remove_instance(
        self, request: InstanceRequest, *, request_id: str | None = None
    ) -> RemoveInstanceResponse: ...

    def stop_instance(
        self, request: InstanceRequest, *, request_id: str | None = None
    ) -> InstanceContainersResponse: ...

    def start_instance(
        self, request: InstanceRequest, *, request_id: str | None = None
    ) -> InstanceContainersResponse: ...

    def query_observed_state(
        self, request: QueryObservedStateRequest, *, request_id: str | None = None
    ) -> ObservedState: ...

    def apply_proxy_entrypoints(
        self, request: ApplyProxyEntrypointsRequest, *, request_id: str | None = None
    ) -> ApplyProxyEntrypointsResponse: ...

    def preload_image(
        self, request: PreloadImageRequest, *, request_id: str | None = None
    ) -> PreloadImageResponse: ...


def _problem(response: httpx.Response) -> tuple[str | None, str | None]:
    """The `code` and `detail` of a Problem Details body, where the body is one."""
    try:
        body = response.json()
    except ValueError:
        return None, None
    if not isinstance(body, dict):
        return None, None
    code = body.get("code")  # type: ignore[reportUnknownMemberType]
    detail = body.get("detail")  # type: ignore[reportUnknownMemberType]
    return (
        code if isinstance(code, str) else None,
        detail if isinstance(detail, str) else None,
    )


class HttpOrchestrator:
    def __init__(self, client: httpx.Client, secret: SecretStr) -> None:
        self._client = client
        self._authorization = SecretStr(f"Bearer {secret.get_secret_value()}")

    def _call[R: BaseModel](
        self,
        command: str,
        request: BaseModel,
        response_model: type[R],
        request_id: str | None,
    ) -> R:
        headers = {
            "Authorization": self._authorization.get_secret_value(),
            "Content-Type": "application/json",
        }
        if request_id is not None:
            headers["X-Request-ID"] = request_id
        try:
            response = self._client.post(
                f"/v1/commands/{command}",
                content=request.model_dump_json(context={REVEAL_SECRETS: True}),
                headers=headers,
                timeout=httpx.Timeout(
                    _read_timeout_seconds(command), connect=CONNECT_TIMEOUT_SECONDS
                ),
            )
        except httpx.TransportError as exc:
            # A timeout, a refused connection, a dropped one: the call may succeed later.
            raise AgentError(None, None, type(exc).__name__, transient=True) from None
        if response.status_code == 200:
            try:
                return response_model.model_validate_json(response.content)
            except ValidationError:
                # What did not parse will not parse on a retry. The body is not echoed.
                raise AgentError(200, "invalid_response", None, transient=False) from None
        code, detail = _problem(response)
        raise AgentError(response.status_code, code, detail, transient=response.status_code >= 500)

    def deploy_instance(
        self, request: DeployInstanceRequest, *, request_id: str | None = None
    ) -> DeployInstanceResponse:
        return self._call("deploy_instance", request, DeployInstanceResponse, request_id)

    def remove_instance(
        self, request: InstanceRequest, *, request_id: str | None = None
    ) -> RemoveInstanceResponse:
        return self._call("remove_instance", request, RemoveInstanceResponse, request_id)

    def stop_instance(
        self, request: InstanceRequest, *, request_id: str | None = None
    ) -> InstanceContainersResponse:
        return self._call("stop_instance", request, InstanceContainersResponse, request_id)

    def start_instance(
        self, request: InstanceRequest, *, request_id: str | None = None
    ) -> InstanceContainersResponse:
        return self._call("start_instance", request, InstanceContainersResponse, request_id)

    def query_observed_state(
        self, request: QueryObservedStateRequest, *, request_id: str | None = None
    ) -> ObservedState:
        return self._call("query_observed_state", request, ObservedState, request_id)

    def apply_proxy_entrypoints(
        self, request: ApplyProxyEntrypointsRequest, *, request_id: str | None = None
    ) -> ApplyProxyEntrypointsResponse:
        return self._call(
            "apply_proxy_entrypoints", request, ApplyProxyEntrypointsResponse, request_id
        )

    def preload_image(
        self, request: PreloadImageRequest, *, request_id: str | None = None
    ) -> PreloadImageResponse:
        return self._call("preload_image", request, PreloadImageResponse, request_id)


def orchestrator_from_settings(
    settings: Settings, *, transport: httpx.BaseTransport | None = None
) -> HttpOrchestrator:
    # Redirects are not followed (httpx's default): the agent has no redirect, and following one
    # would carry the secret to wherever it points.
    client = httpx.Client(base_url=settings.agent_url, transport=transport)
    return HttpOrchestrator(client, settings.agent_secret)
