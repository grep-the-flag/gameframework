"""The wire models of the orchestrator agent contract (orchestrator-agent-contract.md §5, §6).

The agent is its own package and image and shares no code with the backend, so these are a second
copy of its models. The copy is bound, not trusted: `tests/orchestrator/test_wire_drift.py`
compares every model's JSON schema with the agent's, so a field added on either side fails there.

What is copied is the structure and every constraint a schema can express. What is not is the
semantics the agent alone decides, because there it is the authority and a second copy would be a
second place to be wrong: a reference that is not digest-pinned (`reference_not_pinned`), a limit
the profile cannot apply (`invalid_resources`), a reserved port (`port_reserved`), the credentials'
pattern, and the rules that tie a second container to its alias and its peer credential. The
agent refuses those with a permanent `400`, which the client reports as it does any other.
"""

from typing import Annotated, Any, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    SerializationInfo,
    StringConstraints,
    field_serializer,
)

# The context key under which the client asks for credentials to be written out. Without it a
# credential serializes masked, as `SecretStr` always does.
REVEAL_SECRETS = "reveal_secrets"

UuidStr = Annotated[
    str,
    StringConstraints(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"),
]
Alias = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,62}$")]
DnsName = Annotated[
    str,
    StringConstraints(
        max_length=253,
        pattern=r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$",
    ),
]
Port = Annotated[int, Field(ge=1, le=65535)]
Digest = Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")]
Timestamp = Annotated[AwareDatetime, Field(strict=False)]

ContainerState = Literal["created", "running", "paused", "restarting", "exited", "dead", "missing"]
Health = Literal["healthy", "unhealthy", "starting", "none"]
Role = Literal["main", "companion"]
NetworkKind = Literal["mgmt", "callback", "proxy-main", "proxy-companion", "game"]


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


# ---------------------------------------------------------------- requests (§5)


class Callback(_Wire):
    host: DnsName


class Resources(_Wire):
    cpu: str
    memory: str
    pids: int


class Container(_Wire):
    image: str
    alias: Alias | None
    publishes: bool
    resources: Resources


class Credentials(_Wire):
    management_token: SecretStr
    peer_token: SecretStr | None

    @field_serializer("management_token", "peer_token", when_used="json")
    def _reveal(self, value: SecretStr | None, info: SerializationInfo) -> Any:
        if value is None:
            return None
        if info.context and info.context.get(REVEAL_SECRETS):
            return value.get_secret_value()
        return str(value)


class DeployInstanceRequest(_Wire):
    instance_id: UuidStr
    run_id: UuidStr
    minigame_id: str
    callback: Callback | None
    main: Container
    companion: Container | None
    credentials: Credentials


class InstanceRequest(_Wire):
    """`remove_instance`, `stop_instance` and `start_instance` take the same body."""

    instance_id: UuidStr


class QueryObservedStateRequest(_Wire):
    instance_ids: list[UuidStr] | None
    image_refs: Annotated[list[str], Field(max_length=256)]


class ApplyProxyEntrypointsRequest(_Wire):
    run_id: UuidStr
    ports: list[Port]


class PreloadImageRequest(_Wire):
    image_ref: str


# --------------------------------------------------------------- responses (§5, §6)


class DeployedContainer(_Wire):
    role: Role
    handle: str
    image_digest: Digest
    state: ContainerState


class NetworkRef(_Wire):
    kind: NetworkKind
    name: str


class DeployInstanceResponse(_Wire):
    instance_id: UuidStr
    already_deployed: bool
    containers: list[DeployedContainer]
    networks: list[NetworkRef]


class Removed(_Wire):
    containers: list[str]
    networks: list[str]


class RemoveInstanceResponse(_Wire):
    instance_id: UuidStr
    already_absent: bool
    removed: Removed


class InstanceContainer(_Wire):
    role: Role
    handle: str
    state: ContainerState


class InstanceContainersResponse(_Wire):
    """`stop_instance` and `start_instance` answer alike."""

    instance_id: UuidStr
    containers: list[InstanceContainer]


class ProxyReport(_Wire):
    handle: str
    state: ContainerState
    healthy: bool


class ApplyProxyEntrypointsResponse(_Wire):
    run_id: UuidStr
    recreated: bool
    proxy: ProxyReport
    configured: list[Port]
    bound: list[Port]
    missing: list[Port]


class PreloadImageResponse(_Wire):
    image_ref: str
    digest: Digest
    pulled: bool
    size_bytes: Annotated[int, Field(ge=0)]


class ContainerDiskLimit(_Wire):
    """§6 (M3 Task 20, item (h)): the size every game container may write, and whether the agent's
    probe at its start saw a quota enforced, which is where the agent applies it."""

    bytes: Annotated[int, Field(ge=1)]
    enforced: bool


class Runtime(_Wire):
    driver: Literal["compose", "swarm"]
    security_options: list[str]
    # Null when the installation switched the bound off.
    container_disk_limit: ContainerDiskLimit | None


class ObservedContainer(_Wire):
    role: Role
    handle: str
    state: ContainerState
    health: Health
    image_digest: Digest | None
    started_at: Timestamp | None
    finished_at: Timestamp | None
    exit_code: int | None
    oom_killed: bool
    restart_count: Annotated[int, Field(ge=0)]


class ObservedNetwork(_Wire):
    kind: NetworkKind
    name: str
    members: list[str]


class ObservedInstance(_Wire):
    instance_id: UuidStr
    run_id: UuidStr
    minigame_id: str
    containers: list[ObservedContainer]
    networks: list[ObservedNetwork]


class ObservedImage(_Wire):
    image_ref: str
    present: bool
    digest: Digest | None


class Service(_Wire):
    handle: str
    state: ContainerState
    health: Health


class ProxyService(Service):
    configured_entrypoints: list[Port]


class Services(_Wire):
    proxy: ProxyService
    callback_ingress: Service


class ObservedState(_Wire):
    """What exists, as the runtime states it. Deriving "healthy" or "complete" from it is the
    caller's reading (§6), never a field."""

    contract_version: Literal[1]
    observed_at: Timestamp
    runtime: Runtime
    instances: list[ObservedInstance]
    images: list[ObservedImage]
    services: Services
