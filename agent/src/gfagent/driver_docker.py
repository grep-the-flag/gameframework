"""The Compose driver: plain containers on one Docker daemon (contract §10).

What is built here is `deploy_instance` up to the point the contract's later steps of Task 4
take over: the images are checked, the networks and containers are created under the runtime
profile, the credentials are written, and the containers are started. Every other command
answers as the dry driver does until its own step builds it.
"""

import asyncio
import io
import tarfile
import time
from collections.abc import Callable, Mapping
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


def _credential_files(request: DeployInstanceRequest, role: str) -> list[tuple[str, str]]:
    """Contract §4: the management token in the main container alone, the peer token in both
    containers of a two-container instance and in none otherwise."""
    files: list[tuple[str, str]] = []
    if role == "main":
        files.append(("management-token", request.credentials.management_token.get_secret_value()))
    peer = request.credentials.peer_token
    if peer is not None:
        files.append(("peer-token", peer.get_secret_value()))
    return files


def _owned_by_root(entry: tarfile.TarInfo) -> tarfile.TarInfo:
    entry.uid = entry.gid = 0
    entry.uname = entry.gname = "root"
    return entry


def _archive(files: list[tuple[str, str]]) -> bytes:
    """The files as a tar archive to extract at `/`: root-owned, `0400`, the token's bytes and
    nothing else. The parent directories are created by the extraction when the image has
    none, and left alone when it has."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        directory = tarfile.TarInfo(CREDENTIAL_DIRECTORY)
        directory.type = tarfile.DIRTYPE
        directory.mode = 0o755
        archive.addfile(_owned_by_root(directory))
        for name, token in files:
            content = token.encode("ascii")
            entry = tarfile.TarInfo(f"{CREDENTIAL_DIRECTORY}/{name}")
            entry.size = len(content)
            entry.mode = SECRET_FILE_MODE
            archive.addfile(_owned_by_root(entry), io.BytesIO(content))
    return buffer.getvalue()


def _try(removal: Callable[[], object]) -> None:
    """One removal that may be refused; the listing after it is what says whether it was."""
    try:
        removal()
    except APIError:
        pass


@dataclass(frozen=True)
class Peers:
    """RED SCAFFOLDING: the identities of the three long-lived peers, not yet used."""

    worker: str
    ingress: str
    proxy: str


class DockerDriver:
    def __init__(
        self,
        client_factory: Callable[[], DockerClient],
        *,
        peers: Peers,
        settle_seconds: float = 3.0,
    ) -> None:
        self.peers = peers
        self.settle_seconds = settle_seconds
        # Contract §5.1 step 8: how long a started container is watched for before the deploy
        # counts it as started. Agent configuration; the contract's default is 3 s.
        self._settle_seconds = settle_seconds
        # A factory, not a client: `docker.from_env()` asks the daemon at construction, and an
        # agent that is up before its daemon answers `runtime_unavailable` (contract §7) rather
        # than failing to start.
        self._client_factory = client_factory
        self._client: DockerClient | None = None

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

    def _deploy(self, request: DeployInstanceRequest) -> DeployInstanceResponse:
        client = self._docker()
        try:
            return self._deploy_on(client, request)
        except RuntimeConnectionError:
            raise ProblemError(
                503, "runtime_unavailable", "the Docker daemon cannot be reached"
            ) from None

    def _deploy_on(
        self, client: DockerClient, request: DeployInstanceRequest
    ) -> DeployInstanceResponse:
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
        # Step 6 before step 7: a file exists before the first instruction the container runs.
        for role, container in containers.items():
            container.put_archive(  # pyright: ignore[reportUnknownMemberType]
                "/", _archive(_credential_files(request, role))
            )
        for role, container in containers.items():
            try:
                container.start()
            except APIError:
                raise ProblemError(
                    422,
                    "container_start_failed",
                    f"the runtime could not start {_handle(request.instance_id, role)}",
                ) from None
        # Step 8: a container that exits at start is a failed deploy, not a started one. The
        # agent does not wait for the game to be healthy: that wait is the job's (§5.1).
        time.sleep(self._settle_seconds)
        for role, container in containers.items():
            container.reload()
            if container.status != "running":
                code = container.attrs["State"]["ExitCode"]
                raise ProblemError(
                    422,
                    "container_exited_at_start",
                    f"{_handle(request.instance_id, role)} was {container.status} after "
                    f"{self._settle_seconds:g} s (exit code {code})",
                )
        return DeployInstanceResponse(
            instance_id=request.instance_id,
            already_deployed=False,
            containers=[
                DeployedContainer.model_validate(
                    {
                        "role": role,
                        "handle": _handle(request.instance_id, role),
                        "image_digest": specs[role].image.partition("@")[2],
                        "state": container.status,
                    }
                )
                for role, container in containers.items()
            ],
            networks=[
                NetworkRef.model_validate({"kind": k, "name": n.name}) for k, n in networks.items()
            ],
        )

    @staticmethod
    def _roll_back(client: DockerClient, instance_id: str) -> None:
        """Remove every object carrying the instance's label, containers and their anonymous
        volumes first and then the networks, and ask the daemon what is left (§5.1). A removal
        that fails is not the answer: the listing is, so a failure is swallowed here and the
        object it concerned shows up in it."""
        label: Filters = {"label": f"gf.instance={instance_id}"}
        for container in client.containers.list(all=True, filters=label):
            _try(lambda container=container: container.remove(force=True, v=True))
        for network in client.networks.list(filters=label):  # pyright: ignore[reportUnknownMemberType]
            _try(network.remove)
        left = [str(c.name) for c in client.containers.list(all=True, filters=label)]
        left += [str(n.name) for n in client.networks.list(filters=label)]  # pyright: ignore[reportUnknownMemberType]
        if left:
            raise ProblemError(503, "cleanup_incomplete", "left behind: " + ", ".join(sorted(left)))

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
            labels={**self._labels(request), "gf.role": role, "gf.roles": roles},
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
