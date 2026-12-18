"""The Compose driver: plain containers on one Docker daemon (contract §10).

Every command of the contract's allowlist: deploy with its repeat rules, the peers and the
rollback; remove, stop and start; the observed state; the image pull; and the recreation of the
edge proxy with a run's TCP entrypoints.
"""

import asyncio
import hashlib
import io
import ipaddress
import json
import logging
import math
import re
import secrets
import tarfile
import threading
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from docker import DockerClient
from docker.errors import APIError, DockerException, NotFound
from docker.models.containers import Container
from docker.models.networks import Network
from docker.types import IPAMConfig, IPAMPool, LogConfig
from pydantic import BaseModel
from requests.exceptions import ChunkedEncodingError, ReadTimeout
from requests.exceptions import ConnectionError as RuntimeConnectionError

from gfagent.api.errors import ProblemError
from gfagent.commands import (
    ApplyProxyEntrypointsRequest,
    CommandRequest,
    DeployInstanceRequest,
    InstanceRequest,
    PreloadImageRequest,
    QueryObservedStateRequest,
)
from gfagent.commands import Container as ContainerRequest
from gfagent.config import DEFAULT_INSTANCE_NETWORK_POOL, INSTANCE_NETWORK_PREFIX
from gfagent.probe import Prober, SocketProber
from gfagent.responses import (
    ApplyProxyEntrypointsResponse,
    DeployedContainer,
    DeployInstanceResponse,
    InstanceContainer,
    InstanceContainersResponse,
    NetworkRef,
    ObservedState,
    PreloadImageResponse,
    RemoveInstanceResponse,
)

_logger = logging.getLogger(__name__)

# Contract §3.4, ADR-0009 and ADR-0018 rule 1: every capability dropped, these four added back
# because `sshd` and `useradd` need them — SYS_CHROOT for `sshd`'s privilege separation, without
# which no session gets past `chroot("/var/empty")`. Never SYS_ADMIN, SYS_PTRACE, NET_ADMIN or
# DAC_READ_SEARCH, and this list is the whole of what is added.
CAPABILITIES_ADDED = ["CHOWN", "SETUID", "SETGID", "SYS_CHROOT"]

# The resolver bolt (ADR-0021). The embedded resolver answers the names of the networks a
# container is on and forwards every other name to its upstream; the upstream is pointed at
# the container's own loopback, where nothing listens, so a name that is not a peer's fails at
# once and nothing leaves the container's namespace. The contract fixes the outcome and leaves
# the mechanism to the driver (§3.3). An unroutable address instead of loopback was measured:
# it makes a lookup wait out a timeout and, on a network that is not internal, sends the query.
RESOLVER_BOLT = "127.0.0.1"

# Part of the bolt. A container inherits the search domain of the host its daemon runs on; the
# embedded resolver then answers SERVFAIL for `<alias>.<search domain>` and musl stops there rather
# than asking for the bare alias, so no peer's name resolved on a runner with one. `.` is the
# domain Docker documents as none.
NO_SEARCH_DOMAIN = "."

# The host's end of a per-instance network (contract §3.3). `internal` removes the route out of a
# network, not the address the host holds on its bridge, where whatever the host binds to every
# interface answers a game. Isolated, no address is assigned to the bridge; Docker allows it only
# on an internal network, which every one of these is.
GATEWAY_ISOLATED = {
    "com.docker.network.bridge.gateway_mode_ipv4": "isolated",
    "com.docker.network.bridge.gateway_mode_ipv6": "isolated",
}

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

# Contract §5.6 step 2: how often the proxy's ping is asked while the agent waits for it.
PING_INTERVAL_SECONDS = 0.5

# What a recreated proxy keeps of each network attachment: what its creator asked for. The
# addresses and identifiers the runtime assigned are the old container's, and are assigned anew.
_ENDPOINT_SETTINGS = ("IPAMConfig", "Links", "Aliases", "DriverOpts", "GwPriority")

# Contract §3.4 (M3 Task 20, item (h), PLAN-042): what a game container prints goes to the `local`
# driver, three files of at most 10 MB each, whatever the daemon's own default is.
GAME_LOG = LogConfig(type="local", config={"max-size": "10m", "max-file": "3"})

# Contract §3.4 and §11 (M3 Task 20, item (h); ruled Q7, and in PR 5): whether the daemon enforces a
# storage quota is proven by effect at the agent's start, never read from whether it took the
# option — Docker Desktop's containerd store takes it and writes past it. A probe container with a
# quota of its own writes twice as much, so the configured figure is not written at every start.
PROBE_QUOTA_BYTES = 16 * 1024**2
PROBE_WRITE_BYTES = 32 * 1024**2
# Long enough to write the probe's 32 MiB on a slow disk; a probe that has not ended by then proved
# nothing.
PROBE_SECONDS = 60
# Run by the image's own Python, so nothing of it has to be in the image, into the temporary
# directory, which the image's own user can write. One line of JSON: the bytes written, the name of
# the error that stopped the write, if one did, and the size the file system under the file reports
# with the fragment size it counts in. The name, not the number: the agent may run where the
# numbers differ from the probe's Linux. The size is what tells a quota from a disk that happened
# to be nearly full: a storage quota is the size of the file system its container sees.
_DISK_PROBE = f"""
import errno, json, os, tempfile
chunk, written, error = bytes(1024 * 1024), 0, None
fd = os.open(os.path.join(tempfile.gettempdir(), "gf-disk-probe"), os.O_WRONLY | os.O_CREAT, 0o600)
stat = os.fstatvfs(fd)
try:
    while written < {PROBE_WRITE_BYTES}:
        written += os.write(fd, chunk)
    os.fsync(fd)
except OSError as exc:
    error = errno.errorcode.get(exc.errno, str(exc.errno))
size = stat.f_blocks * stat.f_frsize
print(json.dumps({{"written": written, "errno": error, "size": size, "unit": stat.f_frsize}}))
"""


@dataclass(frozen=True)
class DiskProbe:
    """What the disk bound's start probe found: whether a quota is enforced, and in words why; and
    the probe's container, if the daemon would not take it away."""

    enforced: bool
    reason: str
    left_behind: str | None = None


def disk_probe_verdict(exit_code: int, output: str) -> DiskProbe:
    """Read the probe's one line (contract §3.4; M3 Task 20, item (h)). A quota is enforced where
    the write was refused for want of space after more than half of the quota was written and not
    past it, and the file system under it is the size of the quota, to the fragment it counts in:
    refused short of that, a full disk speaks and not a quota, and a disk that happened to have
    room for just that much has a size of its own."""
    lines = output.strip().splitlines()
    try:
        said: dict[str, Any] = json.loads(lines[-1])
        written, error, size, unit = said["written"], said["errno"], said["size"], said["unit"]
    except (IndexError, ValueError, KeyError, TypeError):
        return DiskProbe(False, f"the probe ended with exit code {exit_code} and no reading")
    counts = (written, size, unit)
    if exit_code != 0 or not all(isinstance(n, int) for n in counts) or unit < 1:
        return DiskProbe(False, f"the probe ended with exit code {exit_code}")
    if (
        error in ("ENOSPC", "EDQUOT")
        and PROBE_QUOTA_BYTES // 2 < written <= PROBE_QUOTA_BYTES
        and abs(size - PROBE_QUOTA_BYTES) <= unit
    ):
        return DiskProbe(
            True,
            f"a write past a quota of {PROBE_QUOTA_BYTES} bytes was refused with {error} after "
            f"{written} bytes, on a file system of {size} bytes",
        )
    if error is None:
        return DiskProbe(
            False,
            f"the daemon took a quota of {PROBE_QUOTA_BYTES} bytes and the probe wrote {written} "
            "bytes under it",
        )
    return DiskProbe(
        False,
        f"under a quota of {PROBE_QUOTA_BYTES} bytes the probe's write stopped with {error} after "
        f"{written} bytes, on a file system of {size} bytes",
    )


@dataclass(frozen=True)
class Peers:
    """The names of the three long-lived containers the agent joins to per-instance networks
    and addresses by no name a request carries (contract §3.3, §11)."""

    worker: str
    ingress: str
    proxy: str


@dataclass(frozen=True)
class ProxySettings:
    """How the agent reaches the edge proxy it recreates, and where it publishes a run's ports
    (contract §5.6, §11)."""

    network: str
    ping_port: int
    bind_address: str = ""


# What Docker calls a container that is being removed is, for a caller, one that is gone.
_STATES = {"removing": "dead"}
_GF_TCP_ENTRYPOINT = re.compile(r"gf-tcp-(\d+)\.address")
# Every flag of a run's entrypoint — the agent's to replace, whatever it configures.
_GF_TCP_FLAG = re.compile(r"--entrypoints\.gf-tcp-\d+\.", re.IGNORECASE)
_TIME = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)")


def _state(container: Container) -> str:
    return _STATES.get(container.status, container.status)


def _timestamp(value: str) -> datetime | None:
    """A time as the daemon gives it, nanoseconds and all; None for the time of a container that
    never started or has not finished, which the daemon spells as the year 1."""
    if value.startswith("0001-01-01"):
        return None
    parts = _TIME.fullmatch(value)
    assert parts is not None, f"an unreadable time from the daemon: {value}"
    seconds, fraction, zone = parts.groups()
    return datetime.fromisoformat(
        seconds + (fraction or "")[:7] + ("+00:00" if zone == "Z" else zone)
    )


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


def _member_names(network: Network) -> list[str]:
    network.reload()  # a listed network carries no members; an inspected one does
    members: dict[str, dict[str, str]] = network.attrs.get("Containers") or {}
    return sorted(entry["Name"] for entry in members.values())


def _companion_first(containers: list[Container]) -> list[Container]:
    """The order a stop and a removal take them in, the reverse of a start (ADR-0022)."""
    return sorted(containers, key=lambda container: _label(container, "gf.role") == "main")


def _pull_problem(reference: str, error: APIError) -> ProblemError:
    """Class a failed pull as the contract names it (§5.7). What the daemon says is all there is
    to go on: a refusal, a manifest the registry does not have, a registry that cannot be
    reached. Anything else is `internal_error`, the class for what the agent did not classify."""
    text = str(error.explanation or error).lower()
    if "denied" in text or "unauthorized" in text:
        return ProblemError(403, "registry_refused", f"the registry refused {reference}")
    if isinstance(error, NotFound):
        return ProblemError(404, "image_not_found", f"the registry has no {reference}")
    if "failed to do request" in text or "dial tcp" in text or "no such host" in text:
        return ProblemError(
            502, "registry_unreachable", f"the registry of {reference} is unreachable"
        )
    # The daemon's words are for the agent's log: they can name paths, and the answer names the
    # image alone.
    _logger.error("pulling %s failed in a way nobody classified: %s", reference, text)
    return ProblemError(500, "internal_error", f"pulling {reference} failed")


def _entrypoints_of(container: Container) -> list[int]:
    """The TCP entrypoints the proxy was last recreated with, which is what its command line says
    (contract §5.6): one `gf-tcp-<port>` entrypoint per published port."""
    words: list[str] = [*(container.attrs["Config"]["Cmd"] or []), *container.attrs["Args"]]
    return sorted({int(port) for word in words for port in _GF_TCP_ENTRYPOINT.findall(word)})


def _port_of(key: str) -> int:
    """`8080/tcp` -> 8080."""
    return int(key.partition("/")[0])


def _network_subnets(network: Network) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    """The subnets a network holds, as the daemon recorded them."""
    attrs: dict[str, Any] = network.attrs
    ipam: dict[str, Any] = attrs.get("IPAM") or {}
    config: list[dict[str, str]] = ipam.get("Config") or []
    return [ipaddress.ip_network(entry["Subnet"]) for entry in config if entry.get("Subnet")]


def _subnets(networks: list[Network]) -> list[ipaddress.IPv4Network]:
    """The IPv4 subnets these networks hold."""
    return [
        subnet
        for network in networks
        for subnet in _network_subnets(network)
        if isinstance(subnet, ipaddress.IPv4Network)
    ]


def networks_outside_the_pool(client: DockerClient, pool: ipaddress.IPv4Network) -> list[str]:
    """Every network the agent manages that holds an address outside `pool`, by name with what it
    holds (contract §3.3; M3 Task 20, S5). The backend compares the player network with the pool
    configured now, so a network of an earlier pool would lie outside that check: the agent does
    not start while one exists."""
    managed: list[Network] = client.networks.list(  # pyright: ignore[reportUnknownMemberType]
        filters={"label": "gf.managed=1"}
    )
    outside: list[str] = []
    for network in managed:
        subnets = _network_subnets(network)
        if any(not (isinstance(s, ipaddress.IPv4Network) and s.subnet_of(pool)) for s in subnets):
            outside.append(f"{network.name} ({', '.join(str(s) for s in subnets)})")
    return sorted(outside)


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
        proxy: ProxySettings,
        settle_seconds: float = 3.0,
        stop_grace_seconds: float = 10.0,
        prober: Prober | None = None,
        proxy_deadline_seconds: float = 90.0,
        probe_margin_seconds: float = 5.0,
        instance_network_pool: ipaddress.IPv4Network = DEFAULT_INSTANCE_NETWORK_POOL,
        container_disk_limit: int | None = None,
    ) -> None:
        # Contract §3.4 and §11 (M3 Task 20, item (h)): the quota every game container gets, in
        # bytes, None with the bound switched off; and whether a probe saw this daemon enforce a
        # quota. Until a probe has, none is: the option is never passed unproven.
        self.container_disk_limit = container_disk_limit
        self.disk_limit_enforced = False
        # Contract §3.3 and §11 (M3 Task 20, item (n)): the pool every per-instance network is a
        # /28 of. One lock over choosing a free one and creating the network, so that two deploys
        # of this agent never choose the same.
        self.instance_network_pool = instance_network_pool
        self._addressing = threading.Lock()
        # Contract §5.6 and §11: where the proxy is reached and where a run's ports are published.
        self.proxy = proxy
        self._prober: Prober = prober if prober is not None else SocketProber()
        # Contract §5.6 step 2: the ping is waited for "until the deadline" — the command's own
        # (§1), less a margin for the connect probes after it, so the report reaches the caller
        # rather than a 504.
        self.proxy_deadline_seconds = proxy_deadline_seconds
        self.probe_margin_seconds = probe_margin_seconds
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
        handlers: dict[str, Callable[[Any], BaseModel]] = {
            "deploy_instance": self._deploy,
            "remove_instance": self._remove,
            "stop_instance": self._stop,
            "start_instance": self._start_instance,
            "query_observed_state": self._observe,
            "apply_proxy_entrypoints": self._apply,
            "preload_image": self._preload,
        }
        return await asyncio.to_thread(self._run, handlers[command], request)

    @staticmethod
    def _run(handler: Callable[[Any], BaseModel], request: CommandRequest) -> BaseModel:
        try:
            return handler(request)
        except RuntimeConnectionError:
            raise ProblemError(
                503, "runtime_unavailable", "the Docker daemon cannot be reached"
            ) from None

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

    def probe_disk_bound(self, image: str) -> DiskProbe:
        """Contract §3.4 (M3 Task 20, item (h)): whether this daemon enforces a storage quota,
        seen by effect. A container from `image` — at the agent's start, the agent's own — with no
        network and a quota of its own writes past the quota, and is removed whatever came of it.
        What it found is kept, and decides whether a game container is given the bound. A daemon
        that cannot be reached raises, as for every command."""
        client = self._docker()
        api: Any = client.api
        try:
            created = api.create_container(
                image=image,
                name=f"gf-disk-probe-{secrets.token_hex(6)}",
                entrypoint=["python", "-c", _DISK_PROBE],
                labels={"gf.probe": "disk"},
                host_config=api.create_host_config(
                    network_mode="none",
                    cap_drop=["ALL"],
                    security_opt=["no-new-privileges"],
                    storage_opt={"size": str(PROBE_QUOTA_BYTES)},
                ),
            )
        except APIError as error:
            probe = DiskProbe(
                False, f"the daemon refused a container with a quota: {error.explanation or error}"
            )
        else:
            try:
                api.start(created["Id"])
                ended = api.wait(created["Id"], timeout=PROBE_SECONDS)
                output = api.logs(created["Id"], stdout=True, stderr=False)
                probe = disk_probe_verdict(
                    int(ended["StatusCode"]), output.decode(errors="replace")
                )
            except (
                APIError,
                ReadTimeout,
                ChunkedEncodingError,
                ValueError,
                KeyError,
                TypeError,
            ) as error:
                # An answer the SDK could not take for one (a body that is not JSON, a connection
                # cut in a chunk, no `StatusCode`) is as little of a finding as a refusal is.
                probe = DiskProbe(
                    False, f"the probe did not run to its end: {type(error).__name__}: {error}"
                )
            finally:
                left_behind = self._remove_probe(api, created["Id"])
            probe = replace(probe, left_behind=left_behind)
        self.disk_limit_enforced = probe.enforced
        return probe

    @staticmethod
    def _remove_probe(api: Any, container_id: str) -> str | None:
        """The probe's container taken away, whatever came of the probe. A daemon that refuses
        leaves it, and what is left is named for whoever reads the agent's start; one that finds
        nothing to remove left nothing."""
        try:
            api.remove_container(container_id, force=True, v=True)
        except NotFound:
            return None
        except APIError as error:
            return (
                f"probe container {container_id} could not be removed: "
                f"{error.explanation or error}; remove it by hand"
            )
        return None

    def _deploy(self, request: DeployInstanceRequest) -> DeployInstanceResponse:
        client = self._docker()
        with self._exclusive(request.instance_id):
            return self._deploy_on(client, request)

    def _deploy_on(
        self, client: DockerClient, request: DeployInstanceRequest
    ) -> DeployInstanceResponse:
        # §5.1 step 1: what the daemon already holds of this instance decides what a deploy is.
        label: Filters = {"label": f"gf.instance={request.instance_id}"}
        held_containers = client.containers.list(all=True, filters=label)
        held_networks: list[Network] = client.networks.list(  # pyright: ignore[reportUnknownMemberType]
            filters=label
        )
        if any(_has_started(container) for container in held_containers):
            return self._repeat(client, request, held_containers, held_networks)
        # From here a deploy creates a container: not where a bound is set and the start probe did
        # not see it enforced (M3 Task 20, CODE-034), however the agent came to be where it is.
        self._require_the_bound_enforced()
        if held_containers or held_networks:
            # Leftovers, and no container among them ever started: an unfinished deploy with
            # nothing of value in it. Removed, and the deploy goes on as if they were never there.
            self._roll_back(client, request.instance_id)
        specs: dict[str, ContainerRequest] = {"main": request.main}
        if request.companion is not None:
            specs["companion"] = request.companion
        # §5.1 step 2, before anything exists: an image the daemon does not hold is refused, and
        # never pulled (`containers.create` would pull it), and so is one that declares a volume.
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
        self._start_containers(request.instance_id, containers)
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
            self._start_containers(request.instance_id, unstarted)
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

    def _start_containers(self, instance_id: str, containers: Mapping[str, Container]) -> None:
        for role, container in containers.items():
            try:
                container.start()
            except APIError as error:
                handle = _handle(instance_id, role)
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
                    f"{_handle(instance_id, role)} was {container.status} after "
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
        """Take back what a deploy made: killed at once, since nothing of it has a game in it."""
        self._take_down(client, instance_id, grace=None)

    def _take_down(
        self, client: DockerClient, instance_id: str, *, grace: float | None
    ) -> tuple[list[str], list[str]]:
        """Take away everything carrying the instance's label: the containers, companion first and
        stopped for the grace when one is given, with their anonymous volumes, then the configured
        peers' attachments, then the networks. The daemon is asked what is left (§5.1, §5.2). A
        removal that fails is not the answer: the listing is, so a failure is swallowed here and
        the object it concerned shows up in it. Returns the names it took away."""
        label: Filters = {"label": f"gf.instance={instance_id}"}
        containers = _companion_first(client.containers.list(all=True, filters=label))
        networks: list[Network] = client.networks.list(  # pyright: ignore[reportUnknownMemberType]
            filters=label
        )
        taken = ([str(c.name) for c in containers], [str(n.name) for n in networks])
        for container in containers:
            if grace is not None:
                _try(lambda container=container: container.stop(timeout=math.ceil(grace)))
            _try(lambda container=container: container.remove(force=True, v=True))
        peers = {self.peers.worker, self.peers.ingress, self.peers.proxy}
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
        return taken

    def _remove(self, request: InstanceRequest) -> RemoveInstanceResponse:
        client = self._docker()
        with self._exclusive(request.instance_id):
            containers, networks = self._take_down(
                client, request.instance_id, grace=self.stop_grace_seconds
            )
        return RemoveInstanceResponse.model_validate(
            {
                "instance_id": request.instance_id,
                "already_absent": not containers and not networks,
                "removed": {"containers": containers, "networks": networks},
            }
        )

    def _held_containers(self, client: DockerClient, instance_id: str) -> dict[str, Container]:
        label: Filters = {"label": f"gf.instance={instance_id}"}
        held = client.containers.list(all=True, filters=label)
        return {str(_label(container, "gf.role")): container for container in held}

    def _answer(self, instance_id: str, containers: Mapping[str, Container]) -> BaseModel:
        for container in containers.values():
            container.reload()
        return InstanceContainersResponse(
            instance_id=instance_id,
            containers=[
                InstanceContainer.model_validate(
                    {"role": role, "handle": _handle(instance_id, role), "state": _state(c)}
                )
                for role, c in sorted(containers.items(), key=lambda item: item[0] != "main")
            ],
        )

    def _stop(self, request: InstanceRequest) -> BaseModel:
        """Contract §5.3: the companion first and then the main container, each given the grace
        and then killed. Nothing is removed, and an instance with nothing running, or nothing at
        all, is already in the end state."""
        client = self._docker()
        with self._exclusive(request.instance_id):
            held = self._held_containers(client, request.instance_id)
            for container in _companion_first(list(held.values())):
                container.stop(timeout=math.ceil(self.stop_grace_seconds))
            return self._answer(request.instance_id, held)

    def _start_instance(self, request: InstanceRequest) -> BaseModel:
        """Contract §5.4: the main container first and then the companion, resumed with their
        filesystems and the files written at deploy. Nothing is created and nothing rewritten, so
        a container that is missing from the instance is a conflict, decided before anything
        starts."""
        client = self._docker()
        with self._exclusive(request.instance_id):
            held = self._held_containers(client, request.instance_id)
            label: Filters = {"label": f"gf.instance={request.instance_id}"}
            if not held and not client.networks.list(filters=label):  # pyright: ignore[reportUnknownMemberType]
                raise ProblemError(
                    404, "instance_not_found", f"{request.instance_id} has no objects"
                )
            # The roles the instance was deployed with are on its containers; with none left
            # there is nothing to say which, and nothing to start.
            wanted = {
                role
                for container in held.values()
                for role in (_label(container, "gf.roles") or "").split(",")
            }
            if not held or wanted != set(held):
                raise ProblemError(
                    409,
                    "instance_conflict",
                    f"{request.instance_id} is missing a container this command will not recreate",
                )
            stopped = {role: c for role, c in held.items() if c.status != "running"}
            if stopped:
                self._start_containers(
                    request.instance_id,
                    dict(sorted(stopped.items(), key=lambda item: item[0] != "main")),
                )
            return self._answer(request.instance_id, held)

    def _preload(self, request: PreloadImageRequest) -> PreloadImageResponse:
        """Contract §5.7: the image by its digest-pinned reference, pulled when the daemon does not
        hold it. A pull by digest is content-addressed, and the image is then fetched by that
        reference again: it is held under that repository and that digest, or this fails."""
        client = self._docker()
        reference = request.image_ref
        with self._exclusive(reference):
            pulled = False
            try:
                image = client.images.get(reference)
            except NotFound:
                try:
                    client.images.pull(reference)
                except APIError as error:
                    raise _pull_problem(reference, error) from None
                image = client.images.get(reference)
                pulled = True
        return PreloadImageResponse(
            image_ref=reference,
            digest=reference.partition("@")[2],
            pulled=pulled,
            size_bytes=image.attrs["Size"],
        )

    def _observe(self, request: QueryObservedStateRequest) -> ObservedState:
        """Contract §6: what the daemon holds, and nothing derived from it. Every object carrying
        `gf.managed` is an instance's, whether or not anything else knows of it."""
        client = self._docker()
        managed: Filters = {"label": "gf.managed=1"}
        by_instance: dict[str, tuple[list[Container], list[Network]]] = {}
        for container in client.containers.list(all=True, filters=managed):
            by_instance.setdefault(str(_label(container, "gf.instance")), ([], []))[0].append(
                container
            )
        networks: list[Network] = client.networks.list(  # pyright: ignore[reportUnknownMemberType]
            filters=managed
        )
        for network in networks:
            labels: dict[str, str] = network.attrs["Labels"]
            by_instance.setdefault(labels["gf.instance"], ([], []))[1].append(network)
        wanted = None if request.instance_ids is None else set(request.instance_ids)
        instances = [
            self._observed_instance(instance_id, containers, held_networks)
            for instance_id, (containers, held_networks) in sorted(by_instance.items())
            if wanted is None or instance_id in wanted
        ]
        images: list[dict[str, Any]] = []
        for reference in request.image_refs:
            try:
                client.images.get(reference)
                images.append(
                    {"image_ref": reference, "present": True, "digest": reference.partition("@")[2]}
                )
            except NotFound:
                images.append({"image_ref": reference, "present": False, "digest": None})
        info: dict[str, Any] = client.info()  # pyright: ignore[reportUnknownMemberType]
        return ObservedState.model_validate(
            {
                "contract_version": 1,
                "observed_at": datetime.now(UTC),
                "runtime": {
                    "driver": "compose",
                    "security_options": info["SecurityOptions"],
                    "container_disk_limit": None
                    if self.container_disk_limit is None
                    else {"bytes": self.container_disk_limit, "enforced": self.disk_limit_enforced},
                },
                "instances": instances,
                "images": images,
                "services": {
                    "proxy": self._service(client, self.peers.proxy)
                    | {"configured_entrypoints": self._entrypoints(client, self.peers.proxy)},
                    "callback_ingress": self._service(client, self.peers.ingress),
                },
            }
        )

    @staticmethod
    def _observed_container(
        instance_id: str, role: str, container: Container | None
    ) -> dict[str, Any]:
        handle = _handle(instance_id, role)
        if container is None:
            return {
                "role": role,
                "handle": handle,
                "state": "missing",
                "health": "none",
                "image_digest": None,
                "started_at": None,
                "finished_at": None,
                "exit_code": None,
                "oom_killed": False,
                "restart_count": 0,
            }
        state = container.attrs["State"]
        digest = container.attrs["Config"]["Image"].partition("@")[2]
        return {
            "role": role,
            "handle": handle,
            "state": _state(container),
            "health": state.get("Health", {}).get("Status", "none"),
            "image_digest": digest or None,
            "started_at": _timestamp(state["StartedAt"]),
            "finished_at": _timestamp(state["FinishedAt"]),
            "exit_code": state["ExitCode"] if _state(container) in ("exited", "dead") else None,
            "oom_killed": state["OOMKilled"],
            "restart_count": container.attrs["RestartCount"],
        }

    def _observed_instance(
        self, instance_id: str, containers: list[Container], networks: list[Network]
    ) -> dict[str, Any]:
        by_role = {str(_label(container, "gf.role")): container for container in containers}
        # The roles an instance was deployed with are on its containers: a role whose container
        # is absent is reported, and with no container left nothing says which there were.
        roles = {
            role
            for container in containers
            for role in (_label(container, "gf.roles") or "").split(",")
        }
        any_object = (
            containers[0].attrs["Config"]["Labels"] if containers else networks[0].attrs["Labels"]
        )
        labels: dict[str, str] = any_object
        in_order = [role for role in ("main", "companion") if role in roles]
        return {
            "instance_id": instance_id,
            "run_id": labels["gf.run"],
            "minigame_id": labels["gf.minigame"],
            "containers": [
                self._observed_container(instance_id, role, by_role.get(role)) for role in in_order
            ],
            "networks": [
                {
                    "kind": network.attrs["Labels"]["gf.kind"],
                    "name": network.name,
                    "members": _member_names(network),
                }
                for network in networks
            ],
        }

    @staticmethod
    def _service(client: DockerClient, name: str) -> dict[str, Any]:
        try:
            container = client.containers.get(name)
        except NotFound:
            return {"handle": name, "state": "missing", "health": "none"}
        return {
            "handle": name,
            "state": _state(container),
            "health": container.attrs["State"].get("Health", {}).get("Status", "none"),
        }

    @staticmethod
    def _entrypoints(client: DockerClient, name: str) -> list[int]:
        try:
            return _entrypoints_of(client.containers.get(name))
        except NotFound:
            return []

    def _apply(self, request: ApplyProxyEntrypointsRequest) -> ApplyProxyEntrypointsResponse:
        """Contract §5.6: the proxy recreated with the run's set when it carries another, and
        verified either way. The target is the configured proxy, never a name a request carries."""
        started = time.monotonic()
        client = self._docker()
        name = self.peers.proxy
        wanted = sorted(request.ports)
        with self._exclusive(f"proxy:{name}"):
            try:
                proxy = client.containers.get(name)
            except NotFound:
                raise ProblemError(503, "peer_unavailable", f"{name} does not exist") from None
            recreated = False
            if _entrypoints_of(proxy) != wanted:
                if self._holds_an_instance(client):
                    # A recreate drops the proxy's attachments to every instance: the set is
                    # final before the first deploy.
                    raise ProblemError(
                        409,
                        "instances_present",
                        "the proxy's entrypoint set cannot change while an instance exists",
                    )
                proxy, recreated = self._recreate(client, proxy, wanted)
            return self._verify(request, proxy, recreated, wanted, started)

    @staticmethod
    def _holds_an_instance(client: DockerClient) -> bool:
        managed: Filters = {"label": "gf.managed=1"}
        return bool(
            client.containers.list(all=True, filters=managed)
            or client.networks.list(filters=managed)  # pyright: ignore[reportUnknownMemberType]
        )

    def _recreate(
        self, client: DockerClient, old: Container, ports: list[int]
    ) -> tuple[Container, bool]:
        """Step 1: a new container from the old one's definition — its image, entrypoint,
        environment, labels, healthcheck, host configuration and network attachments — with only
        the run's entrypoints changed: the old ones' flags and published ports taken out, one flag
        and one published port per requested port put in. The old container keeps the definition
        until the new one exists: it is renamed aside, stopped once the new one is created, and
        removed once the new one has started. A start the runtime refuses puts it back, under its
        name and running, and the report says what that proxy carries. Returns the proxy and
        whether it is a new one."""
        name = str(old.name)
        previous = set(_entrypoints_of(old))
        config: dict[str, Any] = dict(old.attrs["Config"])
        host: dict[str, Any] = dict(old.attrs["HostConfig"])
        held_bindings: dict[str, list[dict[str, str]]] = host.get("PortBindings") or {}
        held_exposed: dict[str, dict[str, Any]] = config.get("ExposedPorts") or {}
        command: list[str] = config.get("Cmd") or []
        bindings = {k: v for k, v in held_bindings.items() if _port_of(k) not in previous}
        exposed = {k: v for k, v in held_exposed.items() if _port_of(k) not in previous}
        for port in ports:
            bindings[f"{port}/tcp"] = [{"HostIp": self.proxy.bind_address, "HostPort": str(port)}]
            exposed[f"{port}/tcp"] = {}
        config["Cmd"] = [word for word in command if not _GF_TCP_FLAG.match(word)] + [
            f"--entrypoints.gf-tcp-{port}.address=:{port}" for port in ports
        ]
        config["ExposedPorts"] = exposed
        config["HostConfig"] = {**host, "PortBindings": bindings}
        attachments: dict[str, dict[str, Any]] = old.attrs["NetworkSettings"]["Networks"]
        config["NetworkingConfig"] = {
            "EndpointsConfig": {
                network: {k: endpoint[k] for k in _ENDPOINT_SETTINGS if endpoint.get(k) is not None}
                for network, endpoint in attachments.items()
            }
        }
        # The runtime's default hostname is the container's own id: the new one takes its own.
        if config.get("Hostname") == str(old.id)[:12]:
            del config["Hostname"]
        api: Any = client.api
        aside = f"{name}-replaced-{str(old.id)[:12]}"
        old.rename(aside)
        try:
            created = api.create_container_from_config(config, name)
        except BaseException:
            old.rename(name)
            raise
        new = client.containers.get(str(created["Id"]))
        # The host ports are the old container's until it stops. Its own stop timeout applies.
        old.stop()
        try:
            new.start()
        except APIError as error:
            _logger.error(
                "the runtime could not start the recreated %s: %s", name, error.explanation
            )
            new.remove(force=True, v=True)
            old.rename(name)
            old.start()
            old.reload()
            return old, False
        _try(lambda: old.remove(force=True, v=True))
        new.reload()
        return new, True

    def _verify(
        self,
        request: ApplyProxyEntrypointsRequest,
        proxy: Container,
        recreated: bool,
        wanted: list[int],
        started: float,
    ) -> ApplyProxyEntrypointsResponse:
        """Steps 2 to 4: wait for the ping, probe one connect per requested port, both over the
        probe network, and report. The agent reports; the caller judges."""
        proxy.reload()
        attachments: dict[str, dict[str, Any]] = proxy.attrs["NetworkSettings"]["Networks"]
        attachment = attachments.get(self.proxy.network) or {}
        address: str | None = str(attachment.get("IPAddress") or "") or None
        healthy = False
        if address is not None:
            until = started + self.proxy_deadline_seconds - self.probe_margin_seconds
            while not (healthy := self._prober.ping(address, self.proxy.ping_port)):
                if time.monotonic() >= until:
                    break
                time.sleep(PING_INTERVAL_SECONDS)
        bound = [port for port in wanted if address and self._prober.connect(address, port)]
        return ApplyProxyEntrypointsResponse.model_validate(
            {
                "run_id": request.run_id,
                "recreated": recreated,
                "proxy": {"handle": self.peers.proxy, "state": _state(proxy), "healthy": healthy},
                "configured": _entrypoints_of(proxy),
                "bound": bound,
                "missing": [port for port in wanted if port not in bound],
            }
        )

    def _require_the_bound_enforced(self) -> None:
        """Contract §5.1 (M3 Task 20, CODE-034): the bound is set by the installation and its
        preflight passed on the probe's earlier finding, and an agent restarted since may have
        found otherwise. Refused, permanently, before anything is created."""
        if self.container_disk_limit is not None and not self.disk_limit_enforced:
            raise ProblemError(
                422,
                "disk_bound_not_enforced",
                f"GF_AGENT_CONTAINER_DISK_LIMIT is set ({self.container_disk_limit} bytes) and "
                "the agent's probe at its start did not see a quota enforced; no game container "
                "is created",
            )

    @staticmethod
    def _require_image(client: DockerClient, reference: str) -> None:
        try:
            image = client.images.get(reference)
        except NotFound:
            raise ProblemError(
                422, "image_not_present", f"the daemon holds no image {reference}"
            ) from None
        # Contract §3.4 (M3 Task 20, S6): the daemon gives a volume the image declares a place of
        # its own, outside the container's writable layer and so outside the disk bound. Such an
        # image is refused, as one that is not present is.
        config: dict[str, Any] = image.attrs.get("Config") or {}
        if config.get("Volumes"):
            raise ProblemError(
                422, "image_declares_volume", f"the image {reference} declares a volume"
            )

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
        # `internal` on every one (ADR-0021): Docker installs no route from it to the world. Its
        # subnet is a /28 of the configured pool, named explicitly, never one of the daemon's own
        # pools (contract §3.3; M3 Task 20, item (n)).
        name = _network_name(request.instance_id, kind)
        with self._addressing:
            subnet = self._free_subnet(client)
            network = client.networks.create(
                name,
                driver="bridge",
                internal=True,
                options=GATEWAY_ISOLATED,
                ipam=IPAMConfig(pool_configs=[IPAMPool(subnet=str(subnet))]),
                labels={**self._labels(request), "gf.kind": kind},
            )
        # The documentation names no engine version for the gateway mode, and an engine that does
        # not know it must not be trusted to refuse it: what the daemon recorded is checked. Its
        # IPAM gateway is the address it gave the bridge. The deploy's rollback takes it back.
        config: list[dict[str, str]] = network.attrs["IPAM"]["Config"] or []
        if any(entry.get("Gateway") for entry in config):
            raise ProblemError(
                422,
                "network_not_isolated",
                f"network {name} holds a gateway address on the host; the gateway mode "
                "'isolated' needs a Docker Engine that supports it",
            )
        return network

    def _free_subnet(self, client: DockerClient) -> ipaddress.IPv4Network:
        """The first /28 of the pool that overlaps no network on the daemon, whoever made it.
        None left is contract §7's `address_pool_exhausted`."""
        held = _subnets(client.networks.list())  # pyright: ignore[reportUnknownMemberType]
        for candidate in self.instance_network_pool.subnets(new_prefix=INSTANCE_NETWORK_PREFIX):
            if not any(candidate.overlaps(other) for other in held):
                return candidate
        raise ProblemError(
            409,
            "address_pool_exhausted",
            f"no /{INSTANCE_NETWORK_PREFIX} is left in the instance network pool "
            f"{self.instance_network_pool}",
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
                dns_search=[NO_SEARCH_DOMAIN],
                nano_cpus=_nano_cpus(spec.resources.cpu),
                mem_limit=_memory_bytes(spec.resources.memory),
                # No swap beyond the memory limit (M3 Task 20, R-a-1): left unset, a container may
                # swap as much again as its memory.
                memswap_limit=_memory_bytes(spec.resources.memory),
                pids_limit=spec.resources.pids,
                restart_policy={"Name": "no"},
                log_config=GAME_LOG,
                # The disk bound (M3 Task 20, item (h)): where one is set, the deploy was let
                # through only because the start probe saw a quota enforced.
                storage_opt=(
                    {"size": str(self.container_disk_limit)}
                    if self.container_disk_limit is not None
                    else None
                ),
            ),
            networking_config=api.create_networking_config(endpoints),
        )
        return client.containers.get(str(created["Id"]))
