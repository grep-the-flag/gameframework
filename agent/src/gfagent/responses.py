"""The response of each command (contract §5) and the observed-state model (§6).

Every model forbids extra fields and is strict, so an answer that is not the contract's is
refused when it is built, never served. The one exception to strictness is the timestamp, which a
JSON document carries as a string.
"""

from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from gfagent.types import UuidStr

ContainerState = Literal["created", "running", "paused", "restarting", "exited", "dead", "missing"]
Health = Literal["healthy", "unhealthy", "starting", "none"]
Role = Literal["main", "companion"]
NetworkKind = Literal["mgmt", "callback", "proxy-main", "proxy-companion", "game"]
# The digest a container runs or an image has: `sha256:<64 hex digits>`.
Digest = Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")]
Port = Annotated[int, Field(ge=1, le=65535)]
Timestamp = Annotated[AwareDatetime, Field(strict=False)]


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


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
    """Contract §6 (M3 Task 20, item (h)): the size every game container may write, and whether
    the agent's probe at its start saw a quota enforced, which is where the agent applies it."""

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
    # The proxy alone carries its entrypoints; the callback ingress has no such field at all.
    configured_entrypoints: list[Port]


class Services(_Wire):
    proxy: ProxyService
    callback_ingress: Service


class ObservedState(_Wire):
    contract_version: Literal[1]
    observed_at: Timestamp
    runtime: Runtime
    instances: list[ObservedInstance]
    images: list[ObservedImage]
    services: Services
