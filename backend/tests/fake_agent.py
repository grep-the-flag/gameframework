"""H2 — `FakeAgent`: an in-process double of the orchestrator agent for every downstream unit test
(M3-Task-Plan.md, "How each orchestration task is verified without a live event").

It implements the same `Orchestrator` interface as the real client and answers as the contract
(orchestrator-agent-contract.md §5, §6) says the agent does: it keeps instances, answers the
observed-state query from what it holds, is idempotent where the contract says it is, refuses what
the contract says is refused and with the contract's codes, and records every command it receives.
What it cannot do is run a container, so what a test says about the runtime is scripted: which
images exist, which entrypoints the proxy fails to bind, what state a container is in, what the
callback ingress reports, and which command fails next.

It is checked against the real agent, not only against itself:
`tests/orchestrator/test_round_trip.py` drives it through the agent's own app.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel

from gameframework.services.orchestrator import AgentError
from gameframework.services.orchestrator_models import (
    ApplyProxyEntrypointsRequest,
    ApplyProxyEntrypointsResponse,
    ContainerDiskLimit,
    ContainerState,
    DeployedContainer,
    DeployInstanceRequest,
    DeployInstanceResponse,
    Health,
    InstanceContainer,
    InstanceContainersResponse,
    InstanceRequest,
    NetworkKind,
    NetworkRef,
    ObservedContainer,
    ObservedImage,
    ObservedInstance,
    ObservedNetwork,
    ObservedState,
    PreloadImageRequest,
    PreloadImageResponse,
    ProxyReport,
    ProxyService,
    QueryObservedStateRequest,
    Removed,
    RemoveInstanceResponse,
    Role,
    Runtime,
    Service,
    Services,
)

WORKER = "gf-worker"
CALLBACK_INGRESS = "gf-callback-ingress"
PROXY = "gf-proxy"
# The composition's disk bound, which an enforcing daemon's probe saw enforced (M3 Task 20, (h)).
ENFORCED_DISK_LIMIT = ContainerDiskLimit(bytes=1024**3, enforced=True)


def _hex(instance_id: str) -> str:
    return instance_id.replace("-", "")


def _digest(reference: str) -> str:
    return reference.split("@", 1)[1]


@dataclass
class _Container:
    role: Role
    handle: str
    digest: str
    state: ContainerState = "running"
    exit_code: int | None = None


@dataclass
class _Instance:
    request: DeployInstanceRequest
    containers: list[_Container]
    networks: list[NetworkRef]
    members: dict[str, list[str]] = field(default_factory=dict[str, list[str]])


class FakeAgent:
    def __init__(self, *, all_images_present: bool = False) -> None:
        # Opt-in and off by default: with it on, `query_observed_state` reports every image asked
        # for as present, so a test that is not about the runtime need not stock the store. A test
        # that is about image presence leaves it off and scripts `set_image`.
        self._all_images_present = all_images_present
        # Every command received, in order, with its request. A request's credentials are
        # `SecretStr`s, so what is recorded does not render them.
        self.calls: list[tuple[str, BaseModel]] = []
        self.proxy_static_ports: set[int] = {80, 443}
        self._images: dict[str, str] = {}
        self._instances: dict[str, _Instance] = {}
        self._proxy_ports: list[int] = []
        self._unbound: set[int] = set()
        self._failures: dict[str, list[AgentError]] = {}
        self._late_failures: dict[str, list[AgentError]] = {}
        self._scripted_states: dict[tuple[str, Role], tuple[ContainerState, int | None]] = {}
        self._proxy_report: tuple[bool, list[int] | None] = (True, None)
        self._hook: Callable[[str], None] | None = None
        # As Docker reports an ordinary daemon (contract §6), under an agent with the composition's
        # disk bound whose probe saw it enforced (M3 Task 20, item (h)).
        self._runtime = Runtime(
            driver="compose",
            security_options=["name=seccomp,profile=builtin"],
            container_disk_limit=ENFORCED_DISK_LIMIT,
        )
        self._ingress: tuple[ContainerState, Health] = ("running", "healthy")

    # ------------------------------------------------------------------ scripting

    def set_image(self, reference: str, *, present: bool = True) -> None:
        if present:
            self._images[reference] = _digest(reference)
        else:
            self._images.pop(reference, None)

    def fail_next(self, command: str, error: AgentError, *, after_effect: bool = False) -> None:
        """The next `command` raises `error` once; it is still recorded.

        With `after_effect` the command does what it does and *then* raises: a `504` the contract
        defines as an unknown outcome (§1), which the runtime call outlives. Only `deploy_instance`
        and `remove_instance` take it — the two a caller must read the observed state after."""
        queue = self._late_failures if after_effect else self._failures
        queue.setdefault(command, []).append(error)

    def on_command(self, hook: Callable[[str], None]) -> None:
        """Call `hook` with the command's name on every command, once it is recorded and before it
        does anything or fails: where a test acts at a chosen moment of a job, such as taking its
        lease or changing the database the job is reading."""
        self._hook = hook

    def script_proxy(self, *, healthy: bool = True, configured: list[int] | None = None) -> None:
        """What `apply_proxy_entrypoints` reports of the proxy: whether its ping answered, and, when
        given, the entrypoint set it came up with in place of the requested one."""
        self._proxy_report = (healthy, configured)

    def script_unbound_ports(self, ports: set[int]) -> None:
        self._unbound = set(ports)

    def script_callback_ingress(self, *, state: ContainerState, health: Health) -> None:
        self._ingress = (state, health)

    def script_runtime(
        self,
        *,
        driver: Literal["compose", "swarm"],
        security_options: list[str],
        container_disk_limit: ContainerDiskLimit | None = ENFORCED_DISK_LIMIT,
    ) -> None:
        self._runtime = Runtime(
            driver=driver,
            security_options=security_options,
            container_disk_limit=container_disk_limit,
        )

    def script_container_state(
        self, instance_id: str, role: Role, state: ContainerState, *, exit_code: int | None = None
    ) -> None:
        """Set a container's state. For an instance not deployed yet it takes effect once its
        deploy has answered — a container that came up (§5.1 step 8) and then went down."""
        instance = self._instances.get(instance_id)
        if instance is None:
            self._scripted_states[(instance_id, role)] = (state, exit_code)
            return
        for container in instance.containers:
            if container.role == role:
                container.state = state
                container.exit_code = exit_code

    # ------------------------------------------------------------------ the commands

    def _receive(self, command: str, request: BaseModel) -> None:
        self.calls.append((command, request))
        if self._hook is not None:
            self._hook(command)
        queued = self._failures.get(command)
        if queued:
            raise queued.pop(0)

    def _raise_late(self, command: str) -> None:
        queued = self._late_failures.get(command)
        if queued:
            raise queued.pop(0)

    def deploy_instance(
        self, request: DeployInstanceRequest, *, request_id: str | None = None
    ) -> DeployInstanceResponse:
        self._receive("deploy_instance", request)
        response = self._deploy(request)
        self._raise_late("deploy_instance")
        return response

    def _deploy(self, request: DeployInstanceRequest) -> DeployInstanceResponse:
        existing = self._instances.get(request.instance_id)
        if existing is not None:
            if existing.request != request:
                raise AgentError(409, "instance_conflict", None, transient=False)
            return self._deployed(existing, already=True)
        images = [request.main.image] + ([request.companion.image] if request.companion else [])
        for image in images:
            if image not in self._images:
                # A deploy never pulls (§3.5).
                raise AgentError(422, "image_not_present", None, transient=False)
        handle = f"gf-{_hex(request.instance_id)}"
        containers = [_Container("main", f"{handle}-main", _digest(request.main.image))]
        kinds: list[NetworkKind] = ["mgmt"]
        if request.callback is not None:
            kinds.append("callback")
        if request.main.publishes:
            kinds.append("proxy-main")
        if request.companion is not None:
            containers.append(
                _Container("companion", f"{handle}-companion", _digest(request.companion.image))
            )
            if request.companion.publishes:
                kinds.append("proxy-companion")
            kinds.append("game")
        networks = [
            NetworkRef(kind=kind, name=f"gf-{kind}-{_hex(request.instance_id)}") for kind in kinds
        ]
        instance = _Instance(request, containers, networks)
        for network in networks:
            members = [c.handle for c in containers if self._joins(network.kind, c.role, request)]
            if network.kind == "mgmt":
                members.append(WORKER)
            elif network.kind == "callback":
                members.append(CALLBACK_INGRESS)
            elif network.kind.startswith("proxy"):
                members.append(PROXY)
            instance.members[network.name] = members
        self._instances[request.instance_id] = instance
        response = self._deployed(instance, already=False)
        for container in containers:
            scripted = self._scripted_states.pop((request.instance_id, container.role), None)
            if scripted is not None:
                container.state, container.exit_code = scripted
        return response

    @staticmethod
    def _joins(kind: NetworkKind, role: Role, request: DeployInstanceRequest) -> bool:
        # Contract §3.3: which of the instance's own containers sits on which network.
        if kind in ("mgmt", "callback", "proxy-main"):
            return role == "main"
        if kind == "proxy-companion":
            return role == "companion"
        return True

    @staticmethod
    def _deployed(instance: _Instance, *, already: bool) -> DeployInstanceResponse:
        return DeployInstanceResponse(
            instance_id=instance.request.instance_id,
            already_deployed=already,
            containers=[
                DeployedContainer(
                    role=c.role, handle=c.handle, image_digest=c.digest, state=c.state
                )
                for c in instance.containers
            ],
            networks=instance.networks,
        )

    def remove_instance(
        self, request: InstanceRequest, *, request_id: str | None = None
    ) -> RemoveInstanceResponse:
        self._receive("remove_instance", request)
        response = self._remove(request)
        self._raise_late("remove_instance")
        return response

    def _remove(self, request: InstanceRequest) -> RemoveInstanceResponse:
        instance = self._instances.pop(request.instance_id, None)
        if instance is None:
            return RemoveInstanceResponse(
                instance_id=request.instance_id,
                already_absent=True,
                removed=Removed(containers=[], networks=[]),
            )
        return RemoveInstanceResponse(
            instance_id=request.instance_id,
            already_absent=False,
            removed=Removed(
                containers=[c.handle for c in instance.containers],
                networks=[n.name for n in instance.networks],
            ),
        )

    def stop_instance(
        self, request: InstanceRequest, *, request_id: str | None = None
    ) -> InstanceContainersResponse:
        self._receive("stop_instance", request)
        instance = self._instances.get(request.instance_id)
        if instance is None:
            return InstanceContainersResponse(instance_id=request.instance_id, containers=[])
        # Companion first (§5.3).
        for container in reversed(instance.containers):
            container.state = "exited"
        return self._containers(instance, reverse=True)

    def start_instance(
        self, request: InstanceRequest, *, request_id: str | None = None
    ) -> InstanceContainersResponse:
        self._receive("start_instance", request)
        instance = self._instances.get(request.instance_id)
        if instance is None:
            raise AgentError(404, "instance_not_found", None, transient=False)
        # Main first (§5.4).
        for container in instance.containers:
            container.state = "running"
            container.exit_code = None
        return self._containers(instance, reverse=False)

    @staticmethod
    def _containers(instance: _Instance, *, reverse: bool) -> InstanceContainersResponse:
        ordered = reversed(instance.containers) if reverse else iter(instance.containers)
        return InstanceContainersResponse(
            instance_id=instance.request.instance_id,
            containers=[
                InstanceContainer(role=c.role, handle=c.handle, state=c.state) for c in ordered
            ],
        )

    def _observed_image(self, reference: str) -> ObservedImage:
        if reference in self._images or self._all_images_present:
            return ObservedImage(image_ref=reference, present=True, digest=_digest(reference))
        return ObservedImage(image_ref=reference, present=False, digest=None)

    def query_observed_state(
        self, request: QueryObservedStateRequest, *, request_id: str | None = None
    ) -> ObservedState:
        self._receive("query_observed_state", request)
        wanted = None if request.instance_ids is None else set(request.instance_ids)
        instances = [
            ObservedInstance(
                instance_id=instance_id,
                run_id=instance.request.run_id,
                minigame_id=instance.request.minigame_id,
                containers=[
                    ObservedContainer(
                        role=c.role,
                        handle=c.handle,
                        state=c.state,
                        health="none",
                        image_digest=c.digest,
                        started_at=datetime.now(UTC) if c.state != "created" else None,
                        finished_at=None,
                        exit_code=c.exit_code,
                        oom_killed=False,
                        restart_count=0,
                    )
                    for c in instance.containers
                ],
                networks=[
                    ObservedNetwork(kind=n.kind, name=n.name, members=instance.members[n.name])
                    for n in instance.networks
                ],
            )
            for instance_id, instance in self._instances.items()
            if wanted is None or instance_id in wanted
        ]
        return ObservedState(
            contract_version=1,
            observed_at=datetime.now(UTC),
            runtime=self._runtime,
            instances=instances,
            images=[self._observed_image(ref) for ref in request.image_refs],
            services=Services(
                proxy=ProxyService(
                    handle=PROXY,
                    state="running",
                    health="healthy",
                    configured_entrypoints=list(self._proxy_ports),
                ),
                callback_ingress=Service(
                    handle=CALLBACK_INGRESS, state=self._ingress[0], health=self._ingress[1]
                ),
            ),
        )

    def apply_proxy_entrypoints(
        self, request: ApplyProxyEntrypointsRequest, *, request_id: str | None = None
    ) -> ApplyProxyEntrypointsResponse:
        self._receive("apply_proxy_entrypoints", request)
        if any(port in self.proxy_static_ports for port in request.ports):
            raise AgentError(400, "port_reserved", None, transient=False)
        changed = sorted(request.ports) != sorted(self._proxy_ports)
        if changed and self._instances:
            # The set is final before the first deploy (§5.6).
            raise AgentError(409, "instances_present", None, transient=False)
        self._proxy_ports = list(request.ports)
        healthy, configured = self._proxy_report
        return ApplyProxyEntrypointsResponse(
            run_id=request.run_id,
            recreated=changed,
            proxy=ProxyReport(handle=PROXY, state="running", healthy=healthy),
            configured=list(request.ports) if configured is None else configured,
            bound=[p for p in request.ports if p not in self._unbound],
            missing=[p for p in request.ports if p in self._unbound],
        )

    def preload_image(
        self, request: PreloadImageRequest, *, request_id: str | None = None
    ) -> PreloadImageResponse:
        self._receive("preload_image", request)
        if "@sha256:" not in request.image_ref:
            raise AgentError(400, "reference_not_pinned", None, transient=False)
        pulled = request.image_ref not in self._images
        self._images[request.image_ref] = _digest(request.image_ref)
        return PreloadImageResponse(
            image_ref=request.image_ref,
            digest=_digest(request.image_ref),
            pulled=pulled,
            size_bytes=1024 if pulled else 0,
        )
