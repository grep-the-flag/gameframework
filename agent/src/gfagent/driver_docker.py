"""The Compose driver: plain containers on one Docker daemon (contract §10).

What is built here is `deploy_instance`: the repeat rules, the images, the networks and the
containers under the runtime profile, the peers joined, the files written, the start, the settle
check, and the rollback of a deploy that fails. Every other command answers as the dry driver
does until its own step builds it.
"""

import asyncio
import hashlib
import io
import logging
import tarfile
import threading
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from docker import DockerClient
from docker.errors import APIError, DockerException, NotFound
from docker.models.containers import Container
from docker.models.networks import Network
from pydantic import BaseModel
from requests.exceptions import ConnectionError as RuntimeConnectionError

from gfagent.api.errors import ProblemError
from gfagent.commands import CommandRequest, DeployInstanceRequest
from gfagent.commands import Container as ContainerRequest
from gfagent.responses import DeployedContainer, DeployInstanceResponse, NetworkRef

_logger = logging.getLogger(__name__)

# Contract §3.4, ADR-0009 and ADR-0018 rule 1: every capability dropped, these three added back
# because `sshd` and `useradd` need them. Never SYS_ADMIN, SYS_PTRACE, NET_ADMIN or
# DAC_READ_SEARCH, and this list is the whole of what is added.
CAPABILITIES_ADDED = ["CHOWN", "SETUID", "SETGID"]

# The resolver bolt (ADR-0021). The embedded resolver answers the names of the networks a
# container is on and forwards every other name to its upstream; the upstream is pointed at
# the container's own loopback, where nothing listens, so a name that is not a peer's fails at
# once and nothing leaves the container's namespace. The contract fixes the outcome and leaves
# the mechanism to the driver (§3.3). An unroutable address instead of loopback was measured:
# it makes a lookup wait out a timeout and, on a network that is not internal, sends the query.
RESOLVER_BOLT = "127.0.0.1"

Filters = dict[str, str | list[str] | bool]
CREDENTIAL_DIRECTORY = "run/gameframework"
SECRET_FILE_MODE = 0o400
RANGE_FILE_MODE = 0o444

# What a container that was never started reports as the time it started.
NEVER_STARTED = "0001-01-01T00:00:00Z"

# The configured peer that joins each kind of network (contract §3.3).
PEER_OF_KIND = {
    "mgmt": "worker",
    "callback": "ingress",
    "proxy-main": "proxy",
    "proxy-companion": "proxy",
}

# Contract §1: what a caller refused for a busy instance is told about when to come back.
BUSY_RETRY_AFTER = "1"


@dataclass(frozen=True)
class Peers:
    """The names of the three long-lived containers the agent joins to per-instance networks
    and addresses by no name a request carries (contract §3.3, §11)."""

    worker: str
    ingress: str
    proxy: str


def _hex(instance_id: str) -> str:
    return instance_id.replace("-", "")


def _handle(instance_id: str, role: str) -> str:
    """Contract §3.2: a container's name, and its DNS alias on every network but the game's."""
    return f"gf-{_hex(instance_id)}-{role}"


def _network_name(instance_id: str, kind: str) -> str:
    return f"gf-{kind}-{_hex(instance_id)}"


def _nano_cpus(cpu: str) -> int:
    return int(Decimal(cpu) * 10**9)


def _memory_bytes(memory: str) -> int:
    # Binary multiples, as Docker reads them (contract §5.1).
    units = {"K": 1024, "M": 1024**2, "G": 1024**3}
    return int(memory[:-1]) * units[memory[-1]] if memory[-1] in units else int(memory)


def _spec_hash(request: DeployInstanceRequest) -> str:
    """Contract §3.1, `gf.spec`: a SHA-256 over the request with its credentials removed, which
    is what makes a repeated deploy recognizable. The credentials stay out of it because a repeat
    sends the stored values and a container that has started keeps the files it started with."""
    return hashlib.sha256(request.model_dump_json(exclude={"credentials"}).encode()).hexdigest()


def _label(container: Container, key: str) -> str | None:
    labels: dict[str, str] = container.attrs["Config"]["Labels"]
    return labels.get(key)


def _has_started(container: Container) -> bool:
    return container.attrs["State"]["StartedAt"] != NEVER_STARTED


def _network_kinds(request: DeployInstanceRequest) -> list[str]:
    """The networks an instance holds (contract §3.3), the management network first."""
    kinds = ["mgmt"]
    if request.callback is not None:
        kinds.append("callback")
    if request.main.publishes:
        kinds.append("proxy-main")
    if request.companion is not None:
        if request.companion.publishes:
            kinds.append("proxy-companion")
        kinds.append("game")
    return kinds


def _joins(role: str, kind: str) -> bool:
    """Whether a container is on a network of this kind: the management and callback networks
    take the main container alone, a proxy network the container it is named for, and the game
    network both (ADR-0021, ADR-0022)."""
    if kind in ("mgmt", "callback"):
        return role == "main"
    if kind == "game":
        return True
    return kind == f"proxy-{role}"


def _files(
    request: DeployInstanceRequest, role: str, networks: Mapping[str, Network]
) -> list[tuple[str, str, int]]:
    """What the agent writes into a container (contract §4): the management token in the main
    container alone, the peer token in both containers of a two-container instance and in none
    otherwise, and the range of the container's own proxy attachment, one CIDR per line and each
    line newline-terminated, where it has one."""
    files: list[tuple[str, str, int]] = []
    if role == "main":
        token = request.credentials.management_token.get_secret_value()
        files.append(("management-token", token, SECRET_FILE_MODE))
    peer = request.credentials.peer_token
    if peer is not None:
        files.append(("peer-token", peer.get_secret_value(), SECRET_FILE_MODE))
    proxy = networks.get(f"proxy-{role}")
    if proxy is not None:
        proxy.reload()
        config: list[dict[str, str]] = proxy.attrs["IPAM"]["Config"] or []
        ranges = [entry["Subnet"] for entry in config]
        files.append(("proxy-subnets", "".join(f"{cidr}\n" for cidr in ranges), RANGE_FILE_MODE))
    return files


def _owned_by_root(entry: tarfile.TarInfo) -> tarfile.TarInfo:
    entry.uid = entry.gid = 0
    entry.uname = entry.gname = "root"
    return entry


def _archive(files: list[tuple[str, str, int]]) -> bytes:
    """The files as a tar archive to extract at `/`: root-owned, each with its own mode, holding
    their content and nothing else. The parent directories are created by the extraction when
    the image has none, and left alone when it has."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        directory = tarfile.TarInfo(CREDENTIAL_DIRECTORY)
        directory.type = tarfile.DIRTYPE
        directory.mode = 0o755
        archive.addfile(_owned_by_root(directory))
        for name, content, mode in files:
            data = content.encode("ascii")
            entry = tarfile.TarInfo(f"{CREDENTIAL_DIRECTORY}/{name}")
            entry.size = len(data)
            entry.mode = mode
            archive.addfile(_owned_by_root(entry), io.BytesIO(data))
    return buffer.getvalue()


def _disconnect_peers(network: Network, peers: set[str]) -> None:
    """Take the configured peers, and only them, off a network. Anyone else on it is not the
    agent's to touch: they stay, and the network with them, and the rollback reports it."""
    network.reload()
    members: dict[str, dict[str, str]] = network.attrs.get("Containers") or {}
    for member, entry in members.items():
        if entry["Name"] in peers:
            _try(
                lambda member=member: network.disconnect(  # pyright: ignore[reportUnknownMemberType]
                    member, force=True
                )
            )


def _try(removal: Callable[[], object]) -> None:
    """One removal that may be refused; the listing after it is what says whether it was."""
    try:
        removal()
    except APIError:
        pass


class DockerDriver:
    def __init__(
        self,
        client_factory: Callable[[], DockerClient],
        *,
        peers: Peers,
        settle_seconds: float = 3.0,
        stop_grace_seconds: float = 10.0,  # RED SCAFFOLDING: accepted, not yet used
    ) -> None:
        self.stop_grace_seconds = stop_grace_seconds
        # A factory, not a client: `docker.from_env()` asks the daemon at construction, and an
        # agent that is up before its daemon answers `runtime_unavailable` (contract §7) rather
        # than failing to start.
        self._client_factory = client_factory
        self._client: DockerClient | None = None
        self.peers = peers
        # Contract §5.1 step 8: how long a started container is watched for before the deploy
        # counts it as started. Agent configuration; the contract's default is 3 s.
        self.settle_seconds = settle_seconds
        # Contract §1: one command at a time per instance.
        self._busy: set[str] = set()
        self._guard = threading.Lock()

    async def execute(self, command: str, request: CommandRequest) -> BaseModel:
        if command != "deploy_instance":
            # Not built yet, and answered as the dry driver answers: never as a success.
            raise ProblemError(
                503, "runtime_unavailable", f"{command} is not built in the Docker driver yet"
            )
        assert isinstance(request, DeployInstanceRequest)
        return await asyncio.to_thread(self._deploy, request)

    def _docker(self) -> DockerClient:
        if self._client is None:
            try:
                self._client = self._client_factory()
            except DockerException:
                raise ProblemError(
                    503, "runtime_unavailable", "the Docker daemon cannot be reached"
                ) from None
        return self._client

    @contextmanager
    def _exclusive(self, instance_id: str) -> Generator[None]:
        """Contract §1: a command that finds its instance occupied by another is refused, at
        once and before it touches anything, and never queued behind it. What makes a retry that
        overlaps a slow predecessor safe."""
        with self._guard:
            if instance_id in self._busy:
                raise ProblemError(
                    503,
                    "instance_busy",
                    f"another command holds {instance_id}",
                    headers={"Retry-After": BUSY_RETRY_AFTER},
                )
            self._busy.add(instance_id)
        try:
            yield
        finally:
            with self._guard:
                self._busy.discard(instance_id)

    def _deploy(self, request: DeployInstanceRequest) -> DeployInstanceResponse:
        client = self._docker()
        with self._exclusive(request.instance_id):
            try:
                return self._deploy_on(client, request)
            except RuntimeConnectionError:
                raise ProblemError(
                    503, "runtime_unavailable", "the Docker daemon cannot be reached"
                ) from None

    def _deploy_on(
        self, client: DockerClient, request: DeployInstanceRequest
    ) -> DeployInstanceResponse:
        # §5.1 step 1: what the daemon already holds of this instance decides what a deploy is.
        label: Filters = {"label": f"gf.instance={request.instance_id}"}
        held_containers = client.containers.list(all=True, filters=label)
        held_networks: list[Network] = client.networks.list(  # pyright: ignore[reportUnknownMemberType]
            filters=label
        )
        if held_containers or held_networks:
            if any(_has_started(container) for container in held_containers):
                return self._repeat(client, request, held_containers, held_networks)
            # Leftovers, and no container among them ever started: an unfinished deploy with
            # nothing of value in it. Removed, and the deploy goes on as if they were never there.
            self._roll_back(client, request.instance_id)
        specs: dict[str, ContainerRequest] = {"main": request.main}
        if request.companion is not None:
            specs["companion"] = request.companion
        # §5.1 step 2, before anything exists: an image the daemon does not hold is refused, and
        # never pulled (`containers.create` would pull it).
        for spec in specs.values():
            self._require_image(client, spec.image)
        # Step 3 onward: from the first object on, a failure takes back everything the deploy made
        # (§5.1). Whatever the failure was: a refused start, an exit, or anything unclassified.
        try:
            return self._create(client, request, specs)
        except Exception:
            self._roll_back(client, request.instance_id)
            raise

    def _create(
        self,
        client: DockerClient,
        request: DeployInstanceRequest,
        specs: Mapping[str, ContainerRequest],
    ) -> DeployInstanceResponse:
        networks = {
            kind: self._create_network(client, request, kind) for kind in _network_kinds(request)
        }
        containers = {
            role: self._create_container(client, request, role, spec, networks)
            for role, spec in specs.items()
        }
        # Step 5: the peers come onto the networks they serve.
        self._join_peers(client, request, networks, only_missing=False)
        # Step 6 before step 7: a file exists before the first instruction the container runs.
        for role, container in containers.items():
            container.put_archive(  # pyright: ignore[reportUnknownMemberType]
                "/", _archive(_files(request, role, networks))
            )
        self._start(request, containers)
        return self._response(request, specs, containers, networks, already_deployed=False)

    def _repeat(
        self,
        client: DockerClient,
        request: DeployInstanceRequest,
        held_containers: list[Container],
        held_networks: list[Network],
    ) -> DeployInstanceResponse:
        """A deploy of an instance that has run (§5.1). If it is the instance this request
        describes, it is complete: nothing is created, the one container that was never started
        is started, a peer that lost its attachment is joined again, and no running or exited
        container and no credential file is touched. Anything else is a conflict. There is no
        rollback here: whatever has run is not this call's to take back."""
        specs: dict[str, ContainerRequest] = {"main": request.main}
        if request.companion is not None:
            specs["companion"] = request.companion
        containers = {str(_label(container, "gf.role")): container for container in held_containers}
        networks = {network.attrs["Labels"]["gf.kind"]: network for network in held_networks}
        spec = _spec_hash(request)
        complete = (
            set(containers) == set(specs)
            and sorted(networks) == sorted(_network_kinds(request))
            and all(_label(container, "gf.spec") == spec for container in containers.values())
            and _has_started(containers["main"])
        )
        if not complete:
            raise ProblemError(
                409,
                "instance_conflict",
                f"{request.instance_id} exists in a state this command will not overwrite",
            )
        ordered = {kind: networks[kind] for kind in _network_kinds(request)}
        self._join_peers(client, request, ordered, only_missing=True)
        unstarted = {
            role: container for role, container in containers.items() if not _has_started(container)
        }
        if unstarted:
            self._start(request, unstarted)
        return self._response(request, specs, containers, ordered, already_deployed=True)

    def _join_peers(
        self,
        client: DockerClient,
        request: DeployInstanceRequest,
        networks: Mapping[str, Network],
        *,
        only_missing: bool,
    ) -> None:
        """Join each configured peer to the network it serves (§3.3): the worker to management,
        the ingress to the callback network under the callback host, the edge proxy to each
        proxy network. Only the peers this instance has a network for are needed, and a peer that
        is not running is `peer_unavailable`."""
        for kind, network in networks.items():
            if kind not in PEER_OF_KIND:
                continue  # the game network belongs to the two containers of one game alone
            name = str(getattr(self.peers, PEER_OF_KIND[kind]))
            peer = self._running_peer(client, name)
            if only_missing:
                network.reload()
                if peer.id in (network.attrs.get("Containers") or {}):
                    continue
            alias = request.callback.host if kind == "callback" and request.callback else None
            network.connect(  # pyright: ignore[reportUnknownMemberType]
                peer, aliases=[alias] if alias else None
            )

    @staticmethod
    def _running_peer(client: DockerClient, name: str) -> Container:
        try:
            peer = client.containers.get(name)
        except NotFound:
            raise ProblemError(503, "peer_unavailable", f"{name} does not exist") from None
        if peer.status != "running":
            raise ProblemError(503, "peer_unavailable", f"{name} is {peer.status}")
        return peer

    def _start(self, request: DeployInstanceRequest, containers: Mapping[str, Container]) -> None:
        for role, container in containers.items():
            try:
                container.start()
            except APIError as error:
                handle = _handle(request.instance_id, role)
                # The runtime's own words can name paths and arguments: they go to the agent's
                # log, and the answer and the audit record carry the container's name alone.
                _logger.error("the runtime could not start %s: %s", handle, error.explanation)
                raise ProblemError(
                    422, "container_start_failed", f"the runtime could not start {handle}"
                ) from None
        # Step 8: a container that exits at start is a failed deploy, not a started one. The
        # agent does not wait for the game to be healthy: that wait is the job's (§5.1).
        time.sleep(self.settle_seconds)
        for role, container in containers.items():
            container.reload()
            if container.status != "running":
                code = container.attrs["State"]["ExitCode"]
                raise ProblemError(
                    422,
                    "container_exited_at_start",
                    f"{_handle(request.instance_id, role)} was {container.status} after "
                    f"{self.settle_seconds:g} s (exit code {code})",
                )

    @staticmethod
    def _response(
        request: DeployInstanceRequest,
        specs: Mapping[str, ContainerRequest],
        containers: Mapping[str, Container],
        networks: Mapping[str, Network],
        *,
        already_deployed: bool,
    ) -> DeployInstanceResponse:
        for container in containers.values():
            container.reload()
        return DeployInstanceResponse(
            instance_id=request.instance_id,
            already_deployed=already_deployed,
            containers=[
                DeployedContainer.model_validate(
                    {
                        "role": role,
                        "handle": _handle(request.instance_id, role),
                        "image_digest": specs[role].image.partition("@")[2],
                        "state": containers[role].status,
                    }
                )
                for role in specs
            ],
            networks=[
                NetworkRef.model_validate({"kind": kind, "name": network.name})
                for kind, network in networks.items()
            ],
        )

    def _roll_back(self, client: DockerClient, instance_id: str) -> None:
        """Take back everything carrying the instance's label: the containers and their anonymous
        volumes, the configured peers' attachments, and then the networks. The daemon is asked
        what is left (§5.1). A removal that fails is not the answer: the listing is, so a failure
        is swallowed here and the object it concerned shows up in it."""
        label: Filters = {"label": f"gf.instance={instance_id}"}
        for container in client.containers.list(all=True, filters=label):
            _try(lambda container=container: container.remove(force=True, v=True))
        peers = {self.peers.worker, self.peers.ingress, self.peers.proxy}
        networks: list[Network] = client.networks.list(  # pyright: ignore[reportUnknownMemberType]
            filters=label
        )
        for network in networks:
            _disconnect_peers(network, peers)
            _try(network.remove)
        left = [str(c.name) for c in client.containers.list(all=True, filters=label)]
        left += [str(n.name) for n in client.networks.list(filters=label)]  # pyright: ignore[reportUnknownMemberType]
        if left:
            raise ProblemError(
                503,
                "cleanup_incomplete",
                "a rollback could not finish",
                extensions={"leftovers": sorted(left)},
            )

    @staticmethod
    def _require_image(client: DockerClient, reference: str) -> None:
        try:
            client.images.get(reference)
        except NotFound:
            raise ProblemError(
                422, "image_not_present", f"the daemon holds no image {reference}"
            ) from None

    @staticmethod
    def _labels(request: DeployInstanceRequest) -> dict[str, str]:
        """Contract §3.1: what every object the agent creates carries, and all the agent acts
        on. Identifiers only."""
        return {
            "gf.managed": "1",
            "gf.contract": "1",
            "gf.instance": request.instance_id,
            "gf.run": request.run_id,
            "gf.minigame": request.minigame_id,
        }

    def _create_network(
        self, client: DockerClient, request: DeployInstanceRequest, kind: str
    ) -> Network:
        # `internal` on every one (ADR-0021): Docker installs no route from it to the world.
        return client.networks.create(
            _network_name(request.instance_id, kind),
            driver="bridge",
            internal=True,
            labels={**self._labels(request), "gf.kind": kind},
        )

    def _create_container(
        self,
        client: DockerClient,
        request: DeployInstanceRequest,
        role: str,
        spec: ContainerRequest,
        networks: Mapping[str, Network],
    ) -> Container:
        joined = {kind: network for kind, network in networks.items() if _joins(role, kind)}
        # The SDK's low-level API is only partly typed: its calls are checked by the daemon.
        api: Any = client.api
        # The first network is the container's network mode, so that Docker attaches it to no
        # default network (§3.4); every network answers to the handle, the game network to the
        # manifest alias (§3.2).
        endpoints = {
            network.name: api.create_endpoint_config(
                aliases=[
                    spec.alias
                    if kind == "game" and spec.alias
                    else _handle(request.instance_id, role)
                ]
            )
            for kind, network in joined.items()
        }
        roles = "main,companion" if request.companion is not None else "main"
        created = api.create_container(
            image=spec.image,
            name=_handle(request.instance_id, role),
            labels={
                **self._labels(request),
                "gf.role": role,
                "gf.roles": roles,
                "gf.spec": _spec_hash(request),
            },
            host_config=api.create_host_config(
                # The runtime profile (contract §3.4, ADR-0009). Nothing in a request reaches
                # any of it except the size of the three limits.
                privileged=False,
                security_opt=["no-new-privileges"],
                cap_drop=["ALL"],
                cap_add=CAPABILITIES_ADDED,
                network_mode=next(iter(endpoints)),
                dns=[RESOLVER_BOLT],
                nano_cpus=_nano_cpus(spec.resources.cpu),
                mem_limit=_memory_bytes(spec.resources.memory),
                pids_limit=spec.resources.pids,
                restart_policy={"Name": "no"},
            ),
            networking_config=api.create_networking_config(endpoints),
        )
        return client.containers.get(str(created["Id"]))
