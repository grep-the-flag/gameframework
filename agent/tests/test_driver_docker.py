"""The Docker driver against a real Docker daemon (M3 Task 4, Step 2).

Every test here is `integration`: the driver's whole subject is what a daemon does with what it
asks, and a stand-in for the daemon would not exercise the daemon's controls. A daemon that is
absent therefore fails these tests. Nothing here skips, because a skipped test in the job that
guards the container boundary reads as a pass.

The fixture images are public and pinned by digest, and the fixtures pull them by digest: the
driver deploys only an image the daemon holds under a pulled digest (contract §3.5). They run for
as long as they are left alone, which matters because a request has no field for a command (§0).
Each deployment below is made once per module and read by many tests; each test asserts one
claim about it.
"""

import asyncio
import hashlib
import ipaddress
import json
import logging
import secrets
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import docker
import pytest
from docker import DockerClient
from docker.errors import APIError, NotFound
from docker.models.containers import Container
from docker.models.networks import Network, NetworkCollection
from fastapi.testclient import TestClient
from requests.exceptions import ChunkedEncodingError, JSONDecodeError

from gfagent.api.errors import ProblemError
from gfagent.commands import COMMANDS, DeployInstanceRequest
from gfagent.config import DEFAULT_INSTANCE_NETWORK_POOL
from gfagent.driver_docker import DockerDriver, Peers, ProxySettings
from gfagent.main import create_app
from gfagent.responses import DeployInstanceResponse

from .conftest import AUTH, SECRET, ListAuditSink, make_settings
from .harness import (
    FIXTURES,
    PYTHON_IMAGE,
    FixtureImages,
    build_fixtures,
    build_pushed_and_pulled,
    ensure_present,
    remove_fixtures,
    start_registry,
)

pytestmark = pytest.mark.integration

# The proxy's probe settings: these tests run no command that reaches the proxy.
PROXY = ProxySettings(network="gf-proxy-probe", ping_port=8080)

Filters = dict[str, str | list[str] | bool]

# Both run indefinitely by default and carry the busybox applets the assertions use (stat, env,
# nslookup, cat, find, grep). Two images, so that a two-container instance is two digests.
MAIN_REPOSITORY = "nginxinc/nginx-unprivileged"
MAIN_DIGEST = "sha256:b5047b9b76845eac124358373c6852377c52e4b05834a47647e955dd91cb8f1e"
# Its `alpine-slim` variant: like every image a game may be, it declares no volume (contract §3.4;
# M3 Task 20, S6 and PLAN-048).
COMPANION_REPOSITORY = "nginxinc/nginx-unprivileged"
COMPANION_DIGEST = "sha256:021f32b23e2bfc8610ccdec499b709625dcee1369884d7a51bd8a23a3accb301"
MAIN_IMAGE = f"{MAIN_REPOSITORY}@{MAIN_DIGEST}"
COMPANION_IMAGE = f"{COMPANION_REPOSITORY}@{COMPANION_DIGEST}"
IMAGE_DIGESTS = {MAIN_IMAGE: MAIN_DIGEST, COMPANION_IMAGE: COMPANION_DIGEST}

CALLBACK_HOST = "callback.event.example.com"
CREDENTIAL_DIR = "/run/gameframework"


def _container(
    image: str, *, alias: str | None, publishes: bool, cpu: str, memory: str, pids: int
) -> dict[str, Any]:
    return {
        "image": image,
        "alias": alias,
        "publishes": publishes,
        "resources": {"cpu": cpu, "memory": memory, "pids": pids},
    }


def _body(
    *, callback: str | None, main: dict[str, Any], companion: dict[str, Any] | None = None
) -> dict[str, Any]:
    return {
        "instance_id": str(uuid.uuid4()),
        "run_id": str(uuid.uuid4()),
        "minigame_id": "fixture-game",
        "callback": {"host": callback} if callback else None,
        "main": main,
        "companion": companion,
        "credentials": {
            "management_token": secrets.token_urlsafe(32),
            "peer_token": secrets.token_urlsafe(32) if companion else None,
        },
    }


# Every container of every deployment has different resources, so that a limit read from the
# request is told apart from one that is the same everywhere.
BODIES: dict[str, dict[str, Any]] = {
    # A callback game that publishes nothing: management and callback, no proxy attachment.
    "callback": _body(
        callback=CALLBACK_HOST,
        main=_container(
            MAIN_IMAGE, alias=None, publishes=False, cpu="0.5", memory="256M", pids=256
        ),
    ),
    # A flag game that publishes: management and proxy, and no callback attachment (§3.3).
    "flag": _body(
        callback=None,
        main=_container(MAIN_IMAGE, alias=None, publishes=True, cpu="0.25", memory="128M", pids=64),
    ),
    # Both containers publish: each has a proxy network of its own and never a shared one.
    "pair_both": _body(
        callback=None,
        main=_container(
            MAIN_IMAGE, alias="main", publishes=True, cpu="0.5", memory="256M", pids=256
        ),
        companion=_container(
            COMPANION_IMAGE, alias="companion", publishes=True, cpu="0.75", memory="96M", pids=48
        ),
    ),
    # Only the companion publishes, and the main container has a callback to make.
    "pair_companion_only": _body(
        callback=CALLBACK_HOST,
        main=_container(
            MAIN_IMAGE, alias="primary", publishes=False, cpu="1", memory="512M", pids=128
        ),
        companion=_container(
            COMPANION_IMAGE, alias="web", publishes=True, cpu="0.25", memory="64M", pids=32
        ),
    ),
}

# The networks an instance holds and who is on each (contract §3.3). The absent kinds are the
# negative cases: a rule that only ever said "yes" would pass without its condition.
NETWORKS: dict[str, dict[str, set[str]]] = {
    "callback": {"mgmt": {"main"}, "callback": {"main"}},
    "flag": {"mgmt": {"main"}, "proxy-main": {"main"}},
    "pair_both": {
        "mgmt": {"main"},
        "proxy-main": {"main"},
        "proxy-companion": {"companion"},
        "game": {"main", "companion"},
    },
    "pair_companion_only": {
        "mgmt": {"main"},
        "callback": {"main"},
        "proxy-companion": {"companion"},
        "game": {"main", "companion"},
    },
}
# The configured peer each kind of network is joined by (contract §3.3).
PEER_OF = {
    "mgmt": "worker",
    "callback": "ingress",
    "proxy-main": "proxy",
    "proxy-companion": "proxy",
}
KINDS = ["mgmt", "callback", "proxy-main", "proxy-companion", "game"]

NAMES = list(BODIES)
PAIRS = [name for name in NAMES if BODIES[name]["companion"] is not None]
ROLES = {name: ["main"] + (["companion"] if BODIES[name]["companion"] else []) for name in NAMES}
CONTAINERS = [(name, role) for name in NAMES for role in ROLES[name]]
NETWORK_CASES = [(name, kind) for name in NAMES for kind in NETWORKS[name]]
ABSENT_KINDS = [(name, kind) for name in NAMES for kind in KINDS if kind not in NETWORKS[name]]


def _digest(body: dict[str, Any], role: str) -> str:
    return IMAGE_DIGESTS[body[role]["image"]]


def _handle(body: dict[str, Any], role: str) -> str:
    return f"gf-{body['instance_id'].replace('-', '')}-{role}"


def _token(body: dict[str, Any], which: str) -> str | None:
    return body["credentials"][which]


def _all_tokens(body: dict[str, Any]) -> list[str]:
    return [token for token in body["credentials"].values() if token is not None]


@dataclass(frozen=True)
class Deployed:
    body: dict[str, Any]
    response: DeployInstanceResponse

    @property
    def instance_id(self) -> str:
        return self.body["instance_id"]

    def handle(self, role: str) -> str:
        return _handle(self.body, role)


def _deploy(driver: DockerDriver, body: dict[str, Any]) -> Deployed:
    request = DeployInstanceRequest.model_validate(body, context={"reserved_ports": frozenset()})
    response = asyncio.run(driver.execute("deploy_instance", request))
    assert isinstance(response, DeployInstanceResponse)
    return Deployed(body, response)


def _remove_everything_of(client: DockerClient, instance_id: str) -> None:
    """The tests' own cleanup, straight against the Docker API: the driver's `remove_instance`
    is a later step and is not what these tests may lean on."""
    label: Filters = {"label": f"gf.instance={instance_id}"}
    for container in client.containers.list(all=True, filters=label):
        container.remove(force=True, v=True)
    for network in client.networks.list(filters=label):
        network.reload()
        for member in network.attrs.get("Containers") or {}:
            try:
                network.disconnect(member, force=True)
            except APIError:
                pass
        network.remove()


@pytest.fixture(scope="module")
def docker_client() -> DockerClient:
    # No guard and no skip: with no daemon this raises, and the test fails with it.
    client = docker.from_env()
    client.ping()
    return client


@dataclass(frozen=True)
class StandIns:
    """The three long-lived peers the driver joins to a network (contract §3.3): real running
    containers that stand where the worker, the callback ingress and the edge proxy will stand,
    named in the driver's configuration as those are."""

    peers: Peers
    containers: dict[str, Container]

    def name(self, peer: str) -> str:
        return str(getattr(self.peers, peer))


@pytest.fixture(scope="module")
def stand_ins(docker_client: DockerClient) -> Iterator[StandIns]:
    ensure_present(docker_client, PYTHON_IMAGE)
    suffix = uuid.uuid4().hex[:8]
    containers = {
        peer: docker_client.containers.run(
            PYTHON_IMAGE, ["sleep", "3600"], name=f"gf-test-{peer}-{suffix}", detach=True
        )
        for peer in ("worker", "ingress", "proxy")
    }
    try:
        yield StandIns(
            Peers(
                worker=f"gf-test-worker-{suffix}",
                ingress=f"gf-test-ingress-{suffix}",
                proxy=f"gf-test-proxy-{suffix}",
            ),
            containers,
        )
    finally:
        for container in containers.values():
            container.remove(force=True, v=True)


def _driver(
    client: DockerClient,
    stand_ins: StandIns,
    settle_seconds: float = 0.5,
    stop_grace_seconds: float = 1.0,
) -> DockerDriver:
    return DockerDriver(
        lambda: client,
        peers=stand_ins.peers,
        proxy=PROXY,
        settle_seconds=settle_seconds,
        stop_grace_seconds=stop_grace_seconds,
    )


@pytest.fixture(scope="module")
def deployed(docker_client: DockerClient, stand_ins: StandIns) -> Iterator[dict[str, Deployed]]:
    for image in IMAGE_DIGESTS:
        try:
            docker_client.images.get(image)
        except NotFound:
            docker_client.images.pull(image)
    driver = _driver(docker_client, stand_ins, 0.5)
    made: dict[str, Deployed] = {}
    try:
        for name, body in BODIES.items():
            made[name] = _deploy(driver, body)
        yield made
    finally:
        for body in BODIES.values():
            _remove_everything_of(docker_client, body["instance_id"])


def _get_container(client: DockerClient, handle: str) -> Container:
    try:
        return client.containers.get(handle)
    except NotFound:
        pytest.fail(f"the daemon holds no container named {handle}")


def _instance_networks(client: DockerClient, instance_id: str) -> dict[str, Network]:
    label: Filters = {"label": f"gf.instance={instance_id}"}
    found = client.networks.list(filters=label)
    # Listed networks carry no members; a fresh inspect of each does.
    inspected = [client.networks.get(str(network.id)) for network in found]
    kinds = [network.attrs["Labels"].get("gf.kind") for network in inspected]
    assert len(set(kinds)) == len(kinds), f"a kind is held twice: {kinds}"
    return dict(zip(kinds, inspected, strict=True))


def _held(networks: dict[str, Network], kind: str) -> Network:
    if kind not in networks:
        pytest.fail(f"the instance holds no {kind} network, only {sorted(networks)}")
    return networks[kind]


def _members(network: Network) -> set[str]:
    return {entry["Name"] for entry in (network.attrs.get("Containers") or {}).values()}


def _exec(container: Container, *argv: str, user: str = "") -> tuple[int, str]:
    result = container.exec_run(list(argv), user=user)
    assert result.exit_code is not None
    assert isinstance(result.output, bytes)
    return result.exit_code, result.output.decode(errors="replace")


def _host_config(client: DockerClient, deployment: Deployed, role: str) -> dict[str, Any]:
    return _get_container(client, deployment.handle(role)).attrs["HostConfig"]


def _expected_bytes(memory: str) -> int:
    units = {"K": 1024, "M": 1024**2, "G": 1024**3}
    return int(memory[:-1]) * units[memory[-1]] if memory[-1] in units else int(memory)


# --- what was created, and that it is what the response says -------------------------------


@pytest.mark.parametrize("name", NAMES)
def test_the_response_describes_what_the_daemon_holds(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str
) -> None:
    deployment = deployed[name]
    body = deployment.body
    response = deployment.response
    assert response.instance_id == deployment.instance_id
    assert response.already_deployed is False
    assert [(c.role, c.handle, c.image_digest, c.state) for c in response.containers] == [
        (role, _handle(body, role), _digest(body, role), "running") for role in ROLES[name]
    ]
    held = _instance_networks(docker_client, deployment.instance_id)
    # The kinds are the matrix's, so that a response claiming nothing about a daemon that holds
    # nothing does not pass; the names are the daemon's.
    assert {n.kind for n in response.networks} == set(NETWORKS[name])
    assert {(n.kind, n.name) for n in response.networks} == {
        (kind, network.name) for kind, network in held.items()
    }


@pytest.mark.parametrize(("name", "role"), CONTAINERS)
def test_every_container_of_an_instance_is_running_from_its_own_image(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    deployment = deployed[name]
    container = _get_container(docker_client, deployment.handle(role))
    assert container.attrs["State"]["Running"] is True
    # Each container runs the image of its own request: the main container's and the
    # companion's are different digests.
    image = deployment.body[role]["image"]
    assert image in docker_client.images.get(container.attrs["Image"]).attrs["RepoDigests"]


# --- the runtime profile (ADR-0009, contract §3.4) -----------------------------------------


@pytest.mark.parametrize(("name", "role"), CONTAINERS)
def test_a_container_is_not_privileged(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    assert _host_config(docker_client, deployed[name], role)["Privileged"] is False


@pytest.mark.parametrize(("name", "role"), CONTAINERS)
def test_a_container_runs_with_no_new_privileges(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    options = _host_config(docker_client, deployed[name], role)["SecurityOpt"] or []
    assert "no-new-privileges" in [option.split(":")[0].split("=")[0] for option in options]


@pytest.mark.parametrize(("name", "role"), CONTAINERS)
def test_a_container_drops_every_capability(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    assert _host_config(docker_client, deployed[name], role)["CapDrop"] == ["ALL"]


@pytest.mark.parametrize(("name", "role"), CONTAINERS)
def test_a_container_adds_back_exactly_chown_setuid_setgid_sys_chroot(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    added = _host_config(docker_client, deployed[name], role)["CapAdd"] or []
    # The daemon reports `CAP_CHOWN`; older ones `CHOWN`. Exactly this set (ADR-0018 rule 1), so
    # that SYS_ADMIN, SYS_PTRACE, NET_ADMIN or DAC_READ_SEARCH fails it and so does any other.
    # SYS_CHROOT is sshd's privilege separation: without it no session gets past chroot.
    assert sorted(capability.removeprefix("CAP_") for capability in added) == [
        "CHOWN",
        "SETGID",
        "SETUID",
        "SYS_CHROOT",
    ]


@pytest.mark.parametrize(("name", "role"), CONTAINERS)
def test_a_container_keeps_the_runtimes_default_seccomp_and_apparmor(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    options = _host_config(docker_client, deployed[name], role)["SecurityOpt"] or []
    assert [option for option in options if "unconfined" in option] == []
    assert [option for option in options if option.startswith(("seccomp", "apparmor"))] == []


@pytest.mark.parametrize(
    "namespace", ["NetworkMode", "PidMode", "IpcMode", "UTSMode", "UsernsMode"]
)
@pytest.mark.parametrize(("name", "role"), CONTAINERS)
def test_a_container_shares_no_namespace_with_the_host(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str, namespace: str
) -> None:
    assert _host_config(docker_client, deployed[name], role)[namespace] != "host"


@pytest.mark.parametrize(("name", "role"), CONTAINERS)
def test_a_container_has_no_host_path_mount(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    container = _get_container(docker_client, deployed[name].handle(role))
    assert not container.attrs["HostConfig"]["Binds"]
    # Nor any mount the daemon made of its own: an image that declares a volume is refused
    # (contract §3.4; M3 Task 20, S6), and no mount a container has is a host path.
    assert [m for m in container.attrs["Mounts"] if m["Type"] == "bind"] == []


@pytest.mark.parametrize(("name", "role"), CONTAINERS)
def test_a_container_holds_no_docker_socket(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    container = _get_container(docker_client, deployed[name].handle(role))
    code, output = _exec(
        container, "sh", "-c", "test ! -e /var/run/docker.sock && test ! -e /run/docker.sock"
    )
    assert code == 0, output


@pytest.mark.parametrize(("name", "role"), CONTAINERS)
def test_a_container_publishes_no_host_port(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    host_config = _host_config(docker_client, deployed[name], role)
    assert not host_config["PortBindings"]
    assert host_config["PublishAllPorts"] is False


@pytest.mark.parametrize(("name", "role"), CONTAINERS)
def test_a_container_has_no_restart_policy(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    assert _host_config(docker_client, deployed[name], role)["RestartPolicy"]["Name"] in ("no", "")


@pytest.mark.parametrize(("name", "role"), CONTAINERS)
def test_a_containers_cpu_limit_is_the_requests(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    expected = int(Decimal(BODIES[name][role]["resources"]["cpu"]) * 10**9)
    assert _host_config(docker_client, deployed[name], role)["NanoCpus"] == expected


@pytest.mark.parametrize(("name", "role"), CONTAINERS)
def test_a_containers_memory_limit_is_the_requests(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    expected = _expected_bytes(BODIES[name][role]["resources"]["memory"])
    assert _host_config(docker_client, deployed[name], role)["Memory"] == expected


@pytest.mark.parametrize(("name", "role"), CONTAINERS)
def test_a_containers_pid_limit_is_the_requests(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    expected = BODIES[name][role]["resources"]["pids"]
    assert _host_config(docker_client, deployed[name], role)["PidsLimit"] == expected


@pytest.mark.parametrize(("name", "role"), CONTAINERS)
def test_every_game_container_has_a_bounded_log(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    # Contract §3.4 (M3 Task 20, item (h), PLAN-042): what a container prints is a second way onto
    # the host's disk. The `local` driver, three files of at most 10 MB each, whatever the daemon's
    # own default.
    assert _host_config(docker_client, deployed[name], role)["LogConfig"] == {
        "Type": "local",
        "Config": {"max-size": "10m", "max-file": "3"},
    }


@pytest.mark.parametrize(("name", "role"), CONTAINERS)
def test_no_game_container_may_swap(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    # Contract §3.4 (M3 Task 20, R-a-1): the swap limit is the memory limit, so the kernel gives the
    # container no swap (`memory.swap.max` 0). Left unset, a container may swap as much again as
    # its memory limit (Docker's documentation, "Runtime options with Memory, CPUs, and GPUs"),
    # which the check R-a found in every container.
    host = _host_config(docker_client, deployed[name], role)
    assert host["Memory"] == _expected_bytes(BODIES[name][role]["resources"]["memory"])
    assert host["MemorySwap"] == host["Memory"]
    container = _get_container(docker_client, deployed[name].handle(role))
    code, found = _exec(container, "cat", "/sys/fs/cgroup/memory.swap.max")
    assert (code, found.strip()) == (0, "0")


# --- names and labels (contract §3.1, §3.2) ------------------------------------------------


@pytest.mark.parametrize("name", NAMES)
def test_every_object_carries_the_labels_the_agent_acts_on(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str
) -> None:
    deployment = deployed[name]
    body = deployment.body
    common = {
        "gf.managed": "1",
        "gf.contract": "1",
        "gf.instance": deployment.instance_id,
        "gf.run": body["run_id"],
        "gf.minigame": body["minigame_id"],
    }
    for role in ROLES[name]:
        labels = _get_container(docker_client, deployment.handle(role)).attrs["Config"]["Labels"]
        roles = ",".join(ROLES[name])
        assert {key: labels.get(key) for key in (*common, "gf.role", "gf.roles")} == {
            **common,
            "gf.role": role,
            "gf.roles": roles,
        }
    for kind, network in _instance_networks(docker_client, deployment.instance_id).items():
        labels = network.attrs["Labels"]
        assert {key: labels.get(key) for key in (*common, "gf.kind")} == {**common, "gf.kind": kind}
        assert network.name == f"gf-{kind}-{deployment.instance_id.replace('-', '')}"


# --- the networks (contract §3.3, ADR-0021, ADR-0022) --------------------------------------


@pytest.mark.parametrize(("name", "kind"), NETWORK_CASES)
def test_an_instance_holds_the_networks_it_needs(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, kind: str
) -> None:
    held = _instance_networks(docker_client, deployed[name].instance_id)
    assert kind in held


@pytest.mark.parametrize(("name", "kind"), ABSENT_KINDS)
def test_an_instance_holds_no_network_it_does_not_need(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, kind: str
) -> None:
    held = _instance_networks(docker_client, deployed[name].instance_id)
    # The instance exists (it always has a management network), so that "absent" is not the
    # absence of everything.
    assert "mgmt" in held
    assert kind not in held


@pytest.mark.parametrize(("name", "kind"), NETWORK_CASES)
def test_every_network_is_internal(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, kind: str
) -> None:
    network = _held(_instance_networks(docker_client, deployed[name].instance_id), kind)
    assert network.attrs["Internal"] is True


# Contract §3.3: the host holds no address on a per-instance network. `internal` removes the route
# out, not the host's own listeners on the bridge's gateway address, which a game could otherwise
# reach (found by H4's management-network scan, M3 Task 5 Step 4).
GATEWAY_ISOLATED = {
    "com.docker.network.bridge.gateway_mode_ipv4": "isolated",
    "com.docker.network.bridge.gateway_mode_ipv6": "isolated",
}


@pytest.mark.parametrize(("name", "kind"), NETWORK_CASES)
def test_every_network_is_created_with_its_gateway_isolated(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, kind: str
) -> None:
    network = _held(_instance_networks(docker_client, deployed[name].instance_id), kind)
    options = network.attrs["Options"] or {}
    assert {key: options.get(key) for key in GATEWAY_ISOLATED} == GATEWAY_ISOLATED


@pytest.mark.parametrize(("name", "kind"), NETWORK_CASES)
def test_the_host_holds_no_address_on_any_network(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, kind: str
) -> None:
    # The daemon records the bridge's address as the IPAM gateway; isolated, there is none.
    network = _held(_instance_networks(docker_client, deployed[name].instance_id), kind)
    config = network.attrs["IPAM"]["Config"] or []
    assert config, "the network has no address range at all"
    assert [entry.get("Gateway") for entry in config] == [None] * len(config)


# M3 Task 20, item (n), ruled (Q13, N3): every per-instance network is a /28 of the configured pool,
# so that a player network outside the pool holds no game's address and rule 7's allowlist admits
# none (ADR-0008). The module's driver runs on the pool's default.


@pytest.mark.parametrize(("name", "kind"), NETWORK_CASES)
def test_every_instance_network_is_inside_the_configured_pool(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, kind: str
) -> None:
    network = _held(_instance_networks(docker_client, deployed[name].instance_id), kind)
    subnets = [ipaddress.ip_network(entry["Subnet"]) for entry in network.attrs["IPAM"]["Config"]]
    assert [
        (str(subnet), subnet.prefixlen, subnet.subnet_of(DEFAULT_INSTANCE_NETWORK_POOL))
        for subnet in subnets
        if isinstance(subnet, ipaddress.IPv4Network)
    ] == [(str(subnets[0]), 28, True)]
    assert len(subnets) == 1


def test_a_pool_with_no_28_left_is_address_pool_exhausted_and_the_deploy_leaves_nothing(
    docker_client: DockerClient,
    stand_ins: StandIns,
    deployed: dict[str, Deployed],
    made: list[str],
) -> None:
    # Contract §7: `address_pool_exhausted`, 409, permanent. A pool of one /28 that a network of
    # the module already holds has none left; the deploy rolls back like any other failed one.
    # The module's own image, not the session's built fixtures: building them here would fill the
    # daemon's event buffer, which the credential test below reads back to the module's start.
    held = _held(_instance_networks(docker_client, deployed["flag"].instance_id), "mgmt")
    taken = ipaddress.IPv4Network(held.attrs["IPAM"]["Config"][0]["Subnet"])
    body = _body(
        callback=None,
        main=_container(MAIN_IMAGE, alias=None, publishes=True, cpu="0.25", memory="128M", pids=64),
    )
    made.append(body["instance_id"])
    driver = DockerDriver(
        lambda: docker_client,
        peers=stand_ins.peers,
        proxy=PROXY,
        settle_seconds=0.5,
        instance_network_pool=taken,
    )
    with pytest.raises(ProblemError) as refused:
        asyncio.run(driver.execute("deploy_instance", _request(body)))
    assert (refused.value.status, refused.value.code) == (409, "address_pool_exhausted")
    assert str(taken) in (refused.value.detail or "")
    assert _held_by(docker_client, body["instance_id"]) == ([], [])


def _start_the_agent(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The agent's own start (`gfagent.server.main`) on this daemon, its server replaced by a
    recorder: what it would have served, or nothing."""
    served: list[Any] = []

    def serve(app: Any, **_: Any) -> None:
        served.append(app)

    monkeypatch.setattr("uvicorn.run", serve)
    for name, value in {
        "GF_AGENT_SECRET": SECRET,
        "GF_AGENT_PROXY_STATIC_PORTS": "80,443",
        "GF_AGENT_PEER_WORKER": "gf-worker",
        "GF_AGENT_PEER_INGRESS": "gf-callback-ingress",
        "GF_AGENT_PEER_PROXY": "gf-proxy",
        "GF_AGENT_PROXY_PROBE_NETWORK": "gf-proxy-probe",
        "GF_AGENT_PROXY_PING_PORT": "8080",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("GF_AGENT_INSTANCE_NETWORK_POOL", raising=False)
    from gfagent.server import main

    main()
    return served


def test_the_agent_refuses_to_start_while_a_network_it_manages_lies_outside_the_pool(
    docker_client: DockerClient,
    deployed: dict[str, Deployed],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Ruled (S5): the backend compares the player network with the configured pool, so a network
    # of an earlier pool would lie outside that check; the agent refuses to start while one
    # exists, and names it. The control first: the module's own networks lie inside the pool.
    assert len(_start_the_agent(monkeypatch)) == 1, capsys.readouterr().err
    suffix = secrets.token_hex(4)
    # The daemon's own pools: outside the instance networks' pool, as an earlier pool's would be.
    outside = docker_client.networks.create(
        f"gf-test-outside-{suffix}",
        internal=True,
        labels={"gf.managed": "1", "gf.test": suffix},
    )
    try:
        with pytest.raises(SystemExit) as refused:
            _start_the_agent(monkeypatch)
        assert refused.value.code == 1
        said = capsys.readouterr().err
        assert f"gf-test-outside-{suffix}" in said, said
        assert str(DEFAULT_INSTANCE_NETWORK_POOL) in said, said
        for deployment in deployed.values():
            assert deployment.instance_id.replace("-", "") not in said, said
    finally:
        outside.remove()


def _probes_since(client: DockerClient, since: float) -> list[tuple[str, str]]:
    """What the daemon's event log says of the disk probe's containers: each action, and the image
    it named."""
    events = client.events(
        since=since,
        until=int(time.time()) + 1,
        decode=True,
        filters={"type": ["container"], "label": ["gf.probe=disk"]},
    )
    return [(event["Action"], event["Actor"]["Attributes"].get("image", "")) for event in events]


@dataclass
class ProbeCreations:
    """What the daemon's API was asked when the probe's container was to be made: the image of each
    ask, and whether the daemon made the container."""

    images: list[str]
    made: list[bool]


def _watch_the_probe_creations(monkeypatch: pytest.MonkeyPatch, *, refuse: bool) -> ProbeCreations:
    """Record each creation of a probe container at the API the driver asks. With `refuse` the
    daemon refuses each, as one that takes no storage option does; without it the daemon is left
    to say what it will."""
    seen = ProbeCreations(images=[], made=[])
    create = docker.APIClient.create_container

    def create_container(self: docker.APIClient, *args: Any, **kwargs: Any) -> Any:
        if (kwargs.get("labels") or {}).get("gf.probe") != "disk":
            return create(self, *args, **kwargs)
        seen.images.append(str(kwargs["image"]))
        if refuse:
            seen.made.append(False)
            raise APIError("storage-opt is supported only for overlay over xfs with pquota")
        try:
            made = create(self, *args, **kwargs)
        except APIError:
            seen.made.append(False)
            raise
        seen.made.append(True)
        return made

    monkeypatch.setattr(docker.APIClient, "create_container", create_container)
    return seen


def test_at_its_start_the_agent_probes_the_bound_with_its_own_image(
    docker_client: DockerClient,
    stand_ins: StandIns,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Ruled in PR 5: before it listens, the agent runs the probe from the image of its own
    # container, found by its hostname; what the probe found is said, and kept for every deploy.
    # A stand-in's container stands where the agent's own would. The probe is asked for with the
    # image whatever the daemon makes of it (a daemon that refuses the option makes no container,
    # CODE-036): the events of a container are asserted where one was made.
    own = stand_ins.containers["worker"]
    monkeypatch.setattr("socket.gethostname", lambda: str(own.name))
    monkeypatch.setenv("GF_AGENT_CONTAINER_DISK_LIMIT", "64m")
    creations = _watch_the_probe_creations(monkeypatch, refuse=False)
    since = time.time() - 1
    before = _probes_since(docker_client, since)
    [app] = _start_the_agent(monkeypatch)
    said = capsys.readouterr().err
    assert app.state.driver.container_disk_limit == BOUND
    # This daemon enforces no quota: the premise of the negative case.
    assert app.state.driver.disk_limit_enforced is False
    assert f"disk bound of {BOUND} bytes (GF_AGENT_CONTAINER_DISK_LIMIT) is not enforced" in said
    assert creations.images == [own.attrs["Image"]], creations
    probes = _probes_since(docker_client, since)[len(before) :]
    if creations.made == [True]:
        assert ("create", own.attrs["Image"]) in probes, probes
        assert "destroy" in {action for action, _ in probes}, probes
    else:
        assert probes == [], probes


def test_where_the_daemon_refuses_the_probe_its_container_the_agent_starts_and_says_so(
    docker_client: DockerClient,
    stand_ins: StandIns,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # CODE-036: the other non-enforcing daemon, one that refuses the option outright. The probe is
    # asked for with the agent's own image, nothing is made, the agent starts and says why.
    own = stand_ins.containers["worker"]
    monkeypatch.setattr("socket.gethostname", lambda: str(own.name))
    monkeypatch.setenv("GF_AGENT_CONTAINER_DISK_LIMIT", "64m")
    creations = _watch_the_probe_creations(monkeypatch, refuse=True)
    since = time.time() - 1
    before = _probes_since(docker_client, since)
    [app] = _start_the_agent(monkeypatch)
    said = capsys.readouterr().err
    assert app.state.driver.disk_limit_enforced is False
    assert f"disk bound of {BOUND} bytes (GF_AGENT_CONTAINER_DISK_LIMIT) is not enforced" in said
    assert "the daemon refused a container with a quota" in said, said
    assert creations == ProbeCreations(images=[own.attrs["Image"]], made=[False])
    assert _probes_since(docker_client, since)[len(before) :] == []


# What a daemon's answer can be while the probe waits for its container or reads what it said, and
# is not what the SDK takes for an answer (CODE-035): a body that is not JSON, a connection that
# ends in the middle of a chunk, a body that is JSON and has no `StatusCode` or none that is a
# number.
MALFORMED_ANSWERS: dict[str, tuple[str, Callable[..., Any]]] = {
    "wait-not-json": ("wait", lambda *_, **__: _raise(JSONDecodeError("Expecting value", "", 0))),
    "wait-cut-short": (
        "wait",
        lambda *_, **__: _raise(ChunkedEncodingError("Connection broken: IncompleteRead(0 bytes)")),
    ),
    "wait-no-status-code": ("wait", lambda *_, **__: {"Error": None}),
    "wait-status-code-null": ("wait", lambda *_, **__: {"StatusCode": None}),
    "logs-cut-short": (
        "logs",
        lambda *_, **__: _raise(ChunkedEncodingError("Connection broken: IncompleteRead(0 bytes)")),
    ),
}


def _raise(error: Exception) -> Any:
    raise error


@pytest.mark.parametrize(("call", "answer"), MALFORMED_ANSWERS.values(), ids=MALFORMED_ANSWERS)
def test_a_malformed_answer_of_the_daemon_during_the_probe_is_a_quota_not_enforced(
    docker_client: DockerClient,
    stand_ins: StandIns,
    monkeypatch: pytest.MonkeyPatch,
    call: str,
    answer: Callable[..., Any],
) -> None:
    # CODE-035: whatever keeps the probe from an answer leaves the bound not enforced, and the
    # container it made is taken away.
    monkeypatch.setattr(docker.APIClient, call, answer)
    driver = _bounded_driver(docker_client, stand_ins)
    probe = driver.probe_disk_bound(PYTHON_IMAGE)
    assert probe.enforced is False and driver.disk_limit_enforced is False
    assert "did not run to its end" in probe.reason, probe.reason
    assert docker_client.containers.list(all=True, filters={"label": "gf.probe=disk"}) == []


def test_the_agent_starts_and_says_why_where_the_daemon_answers_the_probe_malformed(
    stand_ins: StandIns,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # CODE-035: the agent does not fail to start for a daemon that answered the probe badly.
    own = stand_ins.containers["worker"]
    monkeypatch.setattr("socket.gethostname", lambda: str(own.name))
    monkeypatch.setenv("GF_AGENT_CONTAINER_DISK_LIMIT", "64m")
    call, answer = MALFORMED_ANSWERS["wait-cut-short"]
    monkeypatch.setattr(docker.APIClient, call, answer)
    [app] = _start_the_agent(monkeypatch)
    said = capsys.readouterr().err
    assert app.state.driver.disk_limit_enforced is False
    assert f"disk bound of {BOUND} bytes (GF_AGENT_CONTAINER_DISK_LIMIT) is not enforced" in said
    assert "did not run to its end" in said and "Connection broken" in said, said


def _refusing_removals(
    monkeypatch: pytest.MonkeyPatch, error: APIError, refused: list[str]
) -> None:
    """The daemon refuses to remove any container, and the id of each it refused is kept for the
    test to take away itself."""

    def remove_container(self: docker.APIClient, container: str, *args: Any, **kwargs: Any) -> Any:
        refused.append(str(container))
        raise error

    monkeypatch.setattr(docker.APIClient, "remove_container", remove_container)


def _take_away(client: DockerClient, ids: list[str]) -> None:
    for container_id in ids:
        client.api.remove_container(container_id, force=True, v=True)


def test_a_probe_container_the_daemon_will_not_remove_is_named(
    docker_client: DockerClient, stand_ins: StandIns, monkeypatch: pytest.MonkeyPatch
) -> None:
    # CODE-037: the removal that is refused is not swallowed: the id of what is left, and what the
    # daemon said of it, are in what the probe found.
    refused: list[str] = []
    try:
        with monkeypatch.context() as patched:
            _refusing_removals(
                patched, APIError("remove failed", explanation="device busy"), refused
            )
            probe = _bounded_driver(docker_client, stand_ins).probe_disk_bound(PYTHON_IMAGE)
        assert len(refused) == 1
        assert probe.left_behind is not None
        assert refused[0] in probe.left_behind and "device busy" in probe.left_behind
    finally:
        _take_away(docker_client, refused)


def test_a_probe_container_that_is_already_gone_is_not_named(
    docker_client: DockerClient, stand_ins: StandIns, monkeypatch: pytest.MonkeyPatch
) -> None:
    # CODE-037: a removal that finds nothing to remove left nothing behind.
    refused: list[str] = []
    try:
        with monkeypatch.context() as patched:
            _refusing_removals(patched, NotFound("no such container"), refused)
            probe = _bounded_driver(docker_client, stand_ins).probe_disk_bound(PYTHON_IMAGE)
        assert len(refused) == 1
        assert probe.left_behind is None
    finally:
        _take_away(docker_client, refused)


def test_the_agent_names_the_probe_container_it_could_not_remove_at_its_start(
    docker_client: DockerClient,
    stand_ins: StandIns,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # CODE-037: said at the start, where an operator reads it, with the id to remove by hand.
    own = stand_ins.containers["worker"]
    refused: list[str] = []
    try:
        with monkeypatch.context() as patched:
            patched.setattr("socket.gethostname", lambda: str(own.name))
            patched.setenv("GF_AGENT_CONTAINER_DISK_LIMIT", "64m")
            _refusing_removals(
                patched, APIError("remove failed", explanation="device busy"), refused
            )
            [app] = _start_the_agent(patched)
        said = capsys.readouterr().err
        assert len(refused) == 1 and app is not None
        assert f"probe container {refused[0]} could not be removed" in said, said
        assert "device busy" in said, said
    finally:
        _take_away(docker_client, refused)


def test_without_a_container_of_its_own_the_agent_says_the_bound_is_not_enforced(
    docker_client: DockerClient,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Ruled in PR 5: with no image of its own to probe with, the agent probes nothing, counts the
    # bound as not enforced and says so.
    monkeypatch.setattr("socket.gethostname", lambda: f"gf-test-nobody-{secrets.token_hex(4)}")
    monkeypatch.delenv("GF_AGENT_CONTAINER_DISK_LIMIT", raising=False)
    since = time.time() - 1
    before = _probes_since(docker_client, since)
    [app] = _start_the_agent(monkeypatch)
    said = capsys.readouterr().err
    assert (app.state.driver.container_disk_limit, app.state.driver.disk_limit_enforced) == (
        1024**3,
        False,
    )
    assert "finds no container of its own" in said, said
    assert _probes_since(docker_client, since) == before


@pytest.mark.parametrize(("name", "kind"), NETWORK_CASES)
def test_a_network_holds_exactly_its_members_and_the_agent_is_on_none(
    docker_client: DockerClient,
    stand_ins: StandIns,
    deployed: dict[str, Deployed],
    name: str,
    kind: str,
) -> None:
    # Exactly: the instance's own containers and the one configured peer the kind of network
    # names (contract §3.3). A member beyond those is the agent, or anyone else.
    network = _held(_instance_networks(docker_client, deployed[name].instance_id), kind)
    expected = {_handle(BODIES[name], role) for role in NETWORKS[name][kind]}
    # The game network has no peer: it is the two containers of one game and nothing else.
    peers = {stand_ins.name(PEER_OF[kind])} if kind in PEER_OF else set()
    assert _members(network) == expected | peers


@pytest.mark.parametrize(("name", "role"), CONTAINERS)
def test_a_container_is_on_its_networks_and_on_no_default_network(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    held = _instance_networks(docker_client, deployed[name].instance_id)
    expected = {_held(held, kind).name for kind, roles in NETWORKS[name].items() if role in roles}
    container = _get_container(docker_client, deployed[name].handle(role))
    assert set(container.attrs["NetworkSettings"]["Networks"]) == expected


@pytest.mark.parametrize(("name", "role"), CONTAINERS)
def test_a_container_answers_to_its_handle_and_its_manifest_alias(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    deployment = deployed[name]
    held = _instance_networks(docker_client, deployment.instance_id)
    attachments = _get_container(docker_client, deployment.handle(role)).attrs["NetworkSettings"][
        "Networks"
    ]
    for kind, roles in NETWORKS[name].items():
        if role not in roles or kind == "callback":
            continue
        aliases = attachments[_held(held, kind).name]["Aliases"] or []
        if kind == "game":
            # On the game network a container answers to its manifest alias (§3.2).
            assert BODIES[name][role]["alias"] in aliases
        else:
            assert deployment.handle(role) in aliases


# --- the resolver bolt, and the peer's name that it must leave alone (ADR-0022) ------------


@pytest.mark.parametrize(("name", "role"), CONTAINERS)
def test_every_container_carries_the_resolver_bolt(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    # The embedded resolver's upstream is pointed at nothing that answers. The live negative,
    # a lookup of an outside name failing, is Task 18's: this daemon already refuses outside
    # names on an `internal` network, so that lookup would pass without the bolt as well.
    assert _host_config(docker_client, deployed[name], role)["Dns"] == ["127.0.0.1"]


@pytest.mark.parametrize(
    ("name", "from_role", "to_role"),
    [(name, a, b) for name in PAIRS for a, b in (("main", "companion"), ("companion", "main"))],
)
def test_each_container_resolves_the_others_alias_through_the_bolt(
    docker_client: DockerClient,
    deployed: dict[str, Deployed],
    name: str,
    from_role: str,
    to_role: str,
) -> None:
    deployment = deployed[name]
    game = _held(_instance_networks(docker_client, deployment.instance_id), "game")
    peer = _get_container(docker_client, deployment.handle(to_role))
    peer_address = game.attrs["Containers"][peer.id]["IPv4Address"].split("/")[0]
    code, output = _exec(
        _get_container(docker_client, deployment.handle(from_role)),
        "nslookup",
        BODIES[name][to_role]["alias"],
    )
    assert code == 0, output
    assert peer_address in output


@pytest.mark.parametrize("name", PAIRS)
def test_a_name_that_is_nobodys_alias_does_not_resolve(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str
) -> None:
    # The bolt is not a wildcard that answers everything: the same lookup, for a name the game
    # network does not hold, fails.
    code, _ = _exec(
        _get_container(docker_client, deployed[name].handle("main")), "nslookup", "nobody-is-here"
    )
    assert code != 0


# --- the credential files (contract §4, ADR-0018 rule 2, ADR-0022) -------------------------


def _credential_field(filename: str) -> str:
    return "management_token" if filename == "management-token" else "peer_token"


def _holds(name: str, role: str, filename: str) -> bool:
    """Whether the container holds the file: the management token in the main container only,
    the peer token in both containers of a two-container instance and in no other (§4)."""
    if filename == "management-token":
        return role == "main"
    return name in PAIRS


# (deployment, role, file name, the token it must hold, or None when it must not exist there).
CREDENTIAL_CASES: list[tuple[str, str, str, str | None]] = [
    (
        name,
        role,
        filename,
        _token(BODIES[name], _credential_field(filename)) if _holds(name, role, filename) else None,
    )
    for name in NAMES
    for role in ROLES[name]
    for filename in ("management-token", "peer-token")
]
WITH_PROXY = [
    (name, role) for name, role in CONTAINERS if role in NETWORKS[name].get(f"proxy-{role}", set())
]
WITHOUT_PROXY = [case for case in CONTAINERS if case not in WITH_PROXY]
PRESENT_CREDENTIALS = [case for case in CREDENTIAL_CASES if case[3] is not None]
ABSENT_CREDENTIALS = [case for case in CREDENTIAL_CASES if case[3] is None]


@pytest.mark.parametrize(("name", "role", "filename", "token"), PRESENT_CREDENTIALS)
def test_a_credential_file_holds_the_token_and_nothing_else(
    docker_client: DockerClient,
    deployed: dict[str, Deployed],
    name: str,
    role: str,
    filename: str,
    token: str,
) -> None:
    container = _get_container(docker_client, deployed[name].handle(role))
    code, output = _exec(container, "cat", f"{CREDENTIAL_DIR}/{filename}", user="root")
    assert code == 0, output
    # No trailing newline: the file is the token's bytes.
    assert output == token


@pytest.mark.parametrize(("name", "role", "filename", "token"), PRESENT_CREDENTIALS)
def test_a_credential_file_is_root_owned_and_mode_0400(
    docker_client: DockerClient,
    deployed: dict[str, Deployed],
    name: str,
    role: str,
    filename: str,
    token: str,
) -> None:
    container = _get_container(docker_client, deployed[name].handle(role))
    code, output = _exec(container, "stat", "-c", "%u:%g %a", f"{CREDENTIAL_DIR}/{filename}")
    assert code == 0, output
    assert output.strip() == "0:0 400"


@pytest.mark.parametrize(("name", "role", "filename", "token"), PRESENT_CREDENTIALS)
def test_a_player_cannot_read_a_credential_file(
    docker_client: DockerClient,
    deployed: dict[str, Deployed],
    name: str,
    role: str,
    filename: str,
    token: str,
) -> None:
    container = _get_container(docker_client, deployed[name].handle(role))
    code, output = _exec(container, "cat", f"{CREDENTIAL_DIR}/{filename}", user="65534:65534")
    assert code != 0
    # Refused for the mode, not for a file that is not there: a missing file fails `cat` too.
    assert "Permission denied" in output
    assert token not in output


@pytest.mark.parametrize(("name", "role"), CONTAINERS)
def test_the_credential_files_are_in_a_container_before_it_starts(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    # Nothing in the container's state says when a file arrived, but the daemon's own event log
    # does: the copy into the created container is an `extract-to-dir` event, and it has to
    # precede the `start` of the same container (contract §4: no window in which a started
    # container lacks its files). The fixture images cannot observe their own start-up.
    container = _get_container(docker_client, deployed[name].handle(role))
    events = docker_client.events(
        since=0, until=int(time.time()) + 1, decode=True, filters={"container": str(container.id)}
    )
    at = {event["Action"]: event["timeNano"] for event in events}
    assert "extract-to-dir" in at
    assert "start" in at
    assert at["extract-to-dir"] < at["start"]


@pytest.mark.parametrize(("name", "role", "filename", "token"), ABSENT_CREDENTIALS)
def test_a_credential_that_is_not_for_a_container_is_not_in_it(
    docker_client: DockerClient,
    deployed: dict[str, Deployed],
    name: str,
    role: str,
    filename: str,
    token: None,
) -> None:
    # The companion has no management-token, and a single container has no peer-token. The
    # path is checked, and then the other half of the claim: the value is on no file at all.
    container = _get_container(docker_client, deployed[name].handle(role))
    code, output = _exec(container, "test", "!", "-e", f"{CREDENTIAL_DIR}/{filename}")
    assert code == 0, f"{filename} exists in the {role} container of {name}: {output}"
    value = _token(BODIES[name], _credential_field(filename))
    if value is not None:
        # `-xdev` keeps the search off /proc, where this command's own line holds the value.
        _, output = _exec(
            container,
            "sh",
            "-c",
            f"find / -xdev -type f -exec grep -lF -- {value} {{}} + 2>/dev/null; true",
            user="root",
        )
        assert output == "", f"the {filename} value is on a file in the {role} container: {output}"


@pytest.mark.parametrize(("name", "role"), CONTAINERS)
def test_the_credential_directory_holds_only_the_files_of_the_contract(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    expected = {filename for (n, r, filename, _) in PRESENT_CREDENTIALS if (n, r) == (name, role)}
    if (name, role) in WITH_PROXY:
        expected.add("proxy-subnets")
    code, output = _exec(
        _get_container(docker_client, deployed[name].handle(role)), "ls", "-A", CREDENTIAL_DIR
    )
    assert code == 0, output
    assert set(output.split()) == expected


# The leak trap: the credential is in no environment variable. Each of these reads something
# a driver could have put it in, and each first proves that the read returns something at all,
# because an empty read would pass on the absence it is looking for.


@pytest.mark.parametrize(("name", "role"), CONTAINERS)
def test_no_credential_is_in_the_containers_configured_environment(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    environment = _get_container(docker_client, deployed[name].handle(role)).attrs["Config"]["Env"]
    assert any(entry.startswith("PATH=") for entry in environment)
    for token in _all_tokens(BODIES[name]):
        assert [entry for entry in environment if token in entry] == []


@pytest.mark.parametrize(("name", "role"), CONTAINERS)
def test_no_credential_is_in_the_environment_of_the_running_process(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    # Every process environment the exec's user can read, and not the first process alone: the
    # nginx image's master rewrites its own environment block as its process title, so PID 1 of
    # that container reads as `nginx -g daemon off;`. The reading shell's own environment is
    # always among them, which is what proves the read returned environments at all.
    code, output = _exec(
        _get_container(docker_client, deployed[name].handle(role)),
        "sh",
        "-c",
        "cat /proc/[0-9]*/environ 2>/dev/null; true",
    )
    assert code == 0, output
    assert "PATH=" in output
    for token in _all_tokens(BODIES[name]):
        assert token not in output


@pytest.mark.parametrize(("name", "role"), CONTAINERS)
def test_no_credential_is_on_the_containers_command_line_or_labels(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    attrs = _get_container(docker_client, deployed[name].handle(role)).attrs
    document = json.dumps(attrs)
    assert deployed[name].handle(role) in document
    for token in _all_tokens(BODIES[name]):
        assert token not in document


# --- the image (contract §3.5) -------------------------------------------------------------


def test_an_image_the_daemon_does_not_hold_by_digest_is_refused_before_anything_is_created(
    docker_client: DockerClient, stand_ins: StandIns, deployed: dict[str, Deployed]
) -> None:
    body = _body(
        callback=None,
        main=_container(
            f"{MAIN_REPOSITORY}@sha256:{'c' * 64}",
            alias=None,
            publishes=True,
            cpu="0.5",
            memory="64M",
            pids=64,
        ),
    )
    request = DeployInstanceRequest.model_validate(body, context={"reserved_ports": frozenset()})
    with pytest.raises(ProblemError) as refused:
        asyncio.run(_driver(docker_client, stand_ins).execute("deploy_instance", request))
    assert (refused.value.status, refused.value.code) == (422, "image_not_present")
    # Nothing was created, and nothing was pulled in its place.
    label: Filters = {"label": f"gf.instance={body['instance_id']}"}
    assert docker_client.containers.list(all=True, filters=label) == []
    assert docker_client.networks.list(filters=label) == []


# --- Step 3 and 3a: fixtures built by the harness, a game with no network, all or nothing -------


def test_a_network_the_engine_left_a_gateway_on_is_refused_and_the_deploy_leaves_nothing(
    docker_client: DockerClient,
    stand_ins: StandIns,
    fixture_images: FixtureImages,
    made: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An engine that does not know the gateway mode and silently creates a plain internal network:
    # the option never reaches it. Contract §3.3 and §7: `network_not_isolated`, permanent, and the
    # deploy rolls back like any other failed one.
    create = NetworkCollection.create

    def ignoring_the_gateway_mode(self: NetworkCollection, name: str, **kwargs: Any) -> Network:
        kwargs.pop("options", None)
        return create(self, name, **kwargs)

    monkeypatch.setattr(NetworkCollection, "create", ignoring_the_gateway_mode)
    body = _pair_body(fixture_images)
    instance_id = body["instance_id"]
    made.append(instance_id)
    hex_id = instance_id.replace("-", "")
    first = f"gf-mgmt-{hex_id}"
    started = time.time() - 1
    with pytest.raises(ProblemError) as refused:
        asyncio.run(_driver(docker_client, stand_ins).execute("deploy_instance", _request(body)))
    assert (refused.value.status, refused.value.code) == (422, "network_not_isolated")
    assert first in (refused.value.detail or "")
    # The network was made, and taken back: the absence is a rollback.
    assert set(_lifecycle(docker_client, started, {first})[first]) >= {"create", "destroy"}
    assert _held_by(docker_client, instance_id) == ([], [])


@pytest.fixture(scope="session")
def fixture_images() -> Iterator[FixtureImages]:
    client = docker.from_env()
    registry, endpoint = start_registry(client)
    images: FixtureImages | None = None
    try:
        images = build_fixtures(client, endpoint)
        yield images
    finally:
        registry.remove(force=True, v=True)
        if images is not None:
            remove_fixtures(client, images)


@pytest.fixture
def made(docker_client: DockerClient) -> Iterator[list[str]]:
    """Instance ids a test deployed, removed at its end however it went."""
    ids: list[str] = []
    yield ids
    for instance_id in ids:
        _remove_everything_of(docker_client, instance_id)


# --- what a game container may write: the disk bound and a declared volume -------------------
# (contract §3.4, §5.1, §6; M3 Task 20, item (h), ruled Q7 and Q16, S6)

# The tests of the bound set it themselves (ruled Q7): small, to be written past in a moment, and
# far above what an image's first start writes. The write past it is half as much again.
BOUND = 64 * 1024**2
PAST_THE_BOUND_MIB = 96
VOLUME_DIRECTORY = "/data"


def _bounded_driver(client: DockerClient, stand_ins: StandIns) -> DockerDriver:
    return DockerDriver(
        lambda: client,
        peers=stand_ins.peers,
        proxy=PROXY,
        settle_seconds=0.5,
        stop_grace_seconds=1.0,
        container_disk_limit=BOUND,
    )


def _enforcing_driver(client: DockerClient, stand_ins: StandIns) -> DockerDriver:
    """A bounded driver whose probe saw this daemon enforce a quota; where it did not, the test
    fails here and says so, as a runner `disk-bound` could not prepare would."""
    driver = _bounded_driver(client, stand_ins)
    probe = driver.probe_disk_bound(PYTHON_IMAGE)
    assert probe.enforced, f"this daemon enforces no quota, so there is no bound: {probe.reason}"
    return driver


def _single_body(image: str) -> dict[str, Any]:
    # Memory enough for what is written past the bound to sit in the page cache: a write is to stop
    # at the disk, never at the memory limit.
    return _body(
        callback=None,
        main=_container(image, alias=None, publishes=False, cpu="0.5", memory="512M", pids=64),
    )


def _write_past_the_bound(container: Container, directory: str) -> dict[str, Any]:
    """Write past the bound into a directory of the container, as the container's own user: how
    the write ended, what it said, and how much of it was on disk. The file goes afterwards, so
    that one write never takes room from the next."""
    target = f"{directory}/gf-past-the-bound"
    _, said = _exec(
        container,
        "sh",
        "-c",
        f"dd if=/dev/zero of={target} bs=1M count={PAST_THE_BOUND_MIB} 2>&1; "
        f'echo "exit=$?"; echo "bytes=$(wc -c < {target})"; rm -f {target}',
    )
    lines = said.strip().splitlines()
    found = {key: value for key, _, value in (line.partition("=") for line in lines)}
    return {
        "exit": found.get("exit"),
        "bytes": found.get("bytes"),
        "said": " ".join(line for line in lines if not line.startswith(("exit=", "bytes="))),
    }


def _refused_for_want_of_space(wrote: dict[str, Any]) -> bool:
    """The write stopped at the bound: it failed, the way a full quota fails it, and no more than
    the bound was on disk."""
    full = "No space left on device" in wrote["said"] or "Disk quota exceeded" in wrote["said"]
    ended, size = wrote["exit"], wrote["bytes"]
    return ended not in (None, "0") and full and str(size).isdigit() and int(str(size)) <= BOUND


def _nothing_was_created(client: DockerClient, since: float, body: dict[str, Any]) -> None:
    """By the daemon's own record (PLAN-046), and by what it holds now: no container and no
    network of the instance was ever made."""
    hex_id = body["instance_id"].replace("-", "")
    names = {f"gf-{hex_id}-{role}" for role in ("main", "companion")}
    names |= {f"gf-{kind}-{hex_id}" for kind in KINDS}
    history = _lifecycle(client, since, names)
    assert {name: actions for name, actions in history.items() if actions} == {}
    assert _held_by(client, body["instance_id"]) == ([], [])


@pytest.fixture(scope="module")
def volume_image(
    docker_client: DockerClient,
    fixture_images: FixtureImages,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[str]:
    """An image the test builds that declares an anonymous volume and otherwise sleeps, held under
    a pulled digest as a catalog image is (contract §3.5)."""
    context = tmp_path_factory.mktemp("declares-volume")
    (context / "Dockerfile").write_text(
        f'FROM {PYTHON_IMAGE}\nVOLUME ["{VOLUME_DIRECTORY}"]\nCMD ["sleep", "3600"]\n'
    )
    reference = build_pushed_and_pulled(
        docker_client, fixture_images.endpoint, "declares-volume", context
    )
    try:
        yield reference
    finally:
        docker_client.images.remove(reference, force=True)


@pytest.mark.disk_bound
def test_a_game_cannot_write_past_the_disk_bound(
    docker_client: DockerClient, stand_ins: StandIns, made: list[str]
) -> None:
    """`(h)-1`'s evidence (ruled Q16): on a daemon that enforces a quota — the CI job
    `disk-bound`'s, a data root on XFS with project quotas under the classic `overlay2` driver — a
    game container writes up to the configured bound and no further. Never skipped: on a daemon
    whose probe sees no quota enforced this fails, and says so."""
    ensure_present(docker_client, MAIN_IMAGE)
    driver = _enforcing_driver(docker_client, stand_ins)
    body = _single_body(MAIN_IMAGE)
    made.append(body["instance_id"])
    deployment = _deploy(driver, body)
    wrote = _write_past_the_bound(_get_container(docker_client, deployment.handle("main")), "/tmp")
    assert _refused_for_want_of_space(wrote), wrote
    assert _host_config(docker_client, deployment, "main")["StorageOpt"] == {"size": str(BOUND)}
    limit = _observed(driver).runtime.container_disk_limit
    assert limit is not None and limit.model_dump() == {"bytes": BOUND, "enforced": True}


@pytest.mark.disk_bound
def test_a_declared_volume_gives_no_place_to_write_past_the_bound(
    docker_client: DockerClient, stand_ins: StandIns, volume_image: str, made: list[str]
) -> None:
    """`(h)-3`'s evidence (S6, PLAN-030, PLAN-046): a volume the image declares is no part of the
    container's writable layer and so not under its quota. On the enforcing daemon of
    `disk-bound`, a deploy of such an image is refused before anything exists. Where it is not, the
    test shows what the volume gives: a write past the bound into it, beside the same write into
    the root filesystem."""
    driver = _enforcing_driver(docker_client, stand_ins)
    body = _single_body(volume_image)
    made.append(body["instance_id"])
    since = time.time() - 1
    try:
        _deploy(driver, body)
    except ProblemError as refused:
        assert (refused.status, refused.code) == (422, "image_declares_volume")
        assert volume_image in (refused.detail or "")
    else:
        container = _get_container(docker_client, _handle(body, "main"))
        wrote = {
            where: _write_past_the_bound(container, where) for where in ("/tmp", VOLUME_DIRECTORY)
        }
        pytest.fail(f"an image that declares a volume was deployed; past {BOUND} bytes: {wrote}")
    _nothing_was_created(docker_client, since, body)


@pytest.mark.parametrize("role", ["main", "companion"])
def test_an_image_that_declares_a_volume_is_refused_before_anything_is_created(
    docker_client: DockerClient,
    stand_ins: StandIns,
    fixture_images: FixtureImages,
    volume_image: str,
    made: list[str],
    role: str,
) -> None:
    # S6 on every daemon, whatever its quota: the refusal is the deploy's own (contract §5.1, before
    # step 3), and the companion's image is read before the main container is made.
    body = _pair_body(fixture_images, **{role: volume_image})
    made.append(body["instance_id"])
    since = time.time() - 1
    with pytest.raises(ProblemError) as refused:
        _deploy(_driver(docker_client, stand_ins), body)
    assert (refused.value.status, refused.value.code) == (422, "image_declares_volume")
    assert volume_image in (refused.value.detail or "")
    _nothing_was_created(docker_client, since, body)


@pytest.mark.parametrize("probed", [False, True], ids=["never-probed", "probe-saw-no-quota"])
def test_a_game_container_is_refused_while_a_bound_is_set_and_the_probe_did_not_see_it_enforced(
    docker_client: DockerClient,
    stand_ins: StandIns,
    monkeypatch: pytest.MonkeyPatch,
    made: list[str],
    probed: bool,
) -> None:
    """CODE-034, which replaces PLAN-041's deploy without the option: an agent restarted between
    a run's preflight and its start, whose probe then saw no quota enforced, must not deploy
    unbounded. The deploy is refused, permanently, and says why; nothing is created, by the
    daemon's own record; the observed state says the bound is not enforced."""
    ensure_present(docker_client, MAIN_IMAGE)
    driver = _bounded_driver(docker_client, stand_ins)
    if probed:
        # A daemon that refuses the option, whichever this one is: the probe's finding is the
        # premise, not the daemon.
        _watch_the_probe_creations(monkeypatch, refuse=True)
        assert not driver.probe_disk_bound(PYTHON_IMAGE).enforced
    limit = _observed(driver).runtime.container_disk_limit
    assert limit is not None and limit.model_dump() == {"bytes": BOUND, "enforced": False}
    body = _single_body(MAIN_IMAGE)
    made.append(body["instance_id"])
    since = time.time() - 1
    with pytest.raises(ProblemError) as refused:
        _deploy(driver, body)
    assert (refused.value.status, refused.value.code) == (422, "disk_bound_not_enforced")
    detail = refused.value.detail or ""
    assert "GF_AGENT_CONTAINER_DISK_LIMIT" in detail and str(BOUND) in detail, detail
    assert "probe" in detail and "not" in detail, detail
    _nothing_was_created(docker_client, since, body)
    limit = _observed(driver).runtime.container_disk_limit
    assert limit is not None and limit.model_dump() == {"bytes": BOUND, "enforced": False}
    # The probe took its own container with it.
    assert docker_client.containers.list(all=True, filters={"label": "gf.probe"}) == []


def test_an_instance_that_is_complete_is_not_refused_for_a_bound_not_enforced(
    docker_client: DockerClient, stand_ins: StandIns, made: list[str]
) -> None:
    # CODE-034 refuses to create a game container; a repeat of a complete deploy creates none
    # (contract §5.1), so a start job resumed after the agent's restart still finds its instance.
    ensure_present(docker_client, MAIN_IMAGE)
    body = _single_body(MAIN_IMAGE)
    made.append(body["instance_id"])
    first = _deploy(_driver(docker_client, stand_ins), body)
    assert first.response.already_deployed is False
    again = _deploy(_bounded_driver(docker_client, stand_ins), body)
    assert again.response.already_deployed is True


PROBE = """
import sys, urllib.error, urllib.request
method, url, token, body = sys.argv[1:5]
request = urllib.request.Request(url, data=body.encode() or None, method=method)
if token:
    request.add_header("Authorization", "Bearer " + token)
try:
    response = urllib.request.urlopen(request, timeout=3)
    print(response.status, response.read().decode())
except urllib.error.HTTPError as error:
    print(error.code, error.read().decode())
except Exception as error:
    print("unreachable", type(error).__name__)
    sys.exit(1)
"""


def _http(
    client: DockerClient, network: Network, method: str, url: str, token: str = "", body: str = ""
) -> tuple[int, str] | None:
    """One request, made from a throwaway container on the given network: the position the job
    worker holds on the management network, and an outsider's on the game network. None when
    nothing answered."""
    ensure_present(client, PYTHON_IMAGE)
    # Detached and removed by hand: `remove=True` discards the output the answer is read from.
    probe = client.containers.run(
        PYTHON_IMAGE,
        ["python", "-c", PROBE, method, url, token, body],
        network=network.name,
        detach=True,
    )
    try:
        exit_code = probe.wait()["StatusCode"]
        output = probe.logs().decode()
    finally:
        probe.remove(force=True, v=True)
    if exit_code != 0:
        return None
    status, _, text = output.partition(" ")
    return int(status), text.strip()


def _healthy_within(client: DockerClient, deployment: Deployed, seconds: float) -> bool:
    """Whether the main container's `/internal/health` answers over the management network, which
    is how the job's health wait asks it (the wait and its timeout are Task 10's)."""
    management = _held(_instance_networks(client, deployment.instance_id), "mgmt")
    url = f"http://{deployment.handle('main')}:8080/internal/health"
    deadline = time.monotonic() + seconds
    while True:
        answer = _http(client, management, "GET", url)
        if answer is not None and answer[0] == 200:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)


def _pair_body(images: FixtureImages, *, main: str | None = None, companion: str | None = None):
    return _body(
        callback=CALLBACK_HOST,
        main=_container(
            main or images.pair_main,
            alias="main",
            publishes=False,
            cpu="0.5",
            memory="128M",
            pids=128,
        ),
        companion=_container(
            companion or images.pair_companion,
            alias="companion",
            publishes=True,
            cpu="0.5",
            memory="128M",
            pids=128,
        ),
    )


def test_the_pair_web_fixture_provisions_a_marker_in_its_companion_over_the_game_network(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages, made: list[str]
) -> None:
    # The positive control of everything below, and the first live use of both credentials: the
    # main container opens a call with the management token and sets the marker in its companion
    # with the peer token, under an alias only the game network answers.
    body = _pair_body(fixture_images)
    made.append(body["instance_id"])
    driver = _driver(docker_client, stand_ins, 0.5)
    deployment = _deploy(driver, body)
    assert _healthy_within(docker_client, deployment, 20)
    held = _instance_networks(docker_client, deployment.instance_id)
    provision = f"http://{deployment.handle('main')}:8080/internal/provision"
    team = '{"team_id": "red"}'
    management = _held(held, "mgmt")
    token = _token(body, "management_token") or ""
    assert _http(docker_client, management, "POST", provision, token, team) == (
        202,
        '{"state": "provisioning"}',
    )
    marker = _http(docker_client, _held(held, "game"), "GET", "http://companion:8080/marker/red")
    assert marker == (200, "marked:red")
    # Each credential opens only its own door.
    peer = _token(body, "peer_token") or ""
    assert _http(docker_client, management, "POST", provision, peer, team) == (401, "")
    assert _http(docker_client, management, "POST", provision, "", team) == (401, "")


def test_a_game_that_reaches_for_the_network_at_start_up_stays_running_and_never_becomes_healthy(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages, made: list[str]
) -> None:
    # SDK contract §4.1: such a game does not exit, it hangs. So the deploy succeeds, the
    # container is running, and the health the job waits for never comes.
    body = _body(
        callback=None,
        main=_container(
            fixture_images.startup_fetcher,
            alias=None,
            publishes=False,
            cpu="0.5",
            memory="128M",
            pids=128,
        ),
    )
    made.append(body["instance_id"])
    deployment = _deploy(_driver(docker_client, stand_ins, 0.5), body)
    assert [(c.role, c.state) for c in deployment.response.containers] == [("main", "running")]
    assert not _healthy_within(docker_client, deployment, 8)
    container = _get_container(docker_client, deployment.handle("main"))
    container.reload()
    assert container.attrs["State"]["Running"] is True
    # The fixture did reach for the network, by name and by address, and what it met was the
    # absence of one: the unhealthiness is the missing network and nothing else.
    code, log = _exec(container, "cat", "/tmp/fetch.log")
    assert code == 0, log
    lines = log.splitlines()
    assert any(line.startswith("http://example.com/") for line in lines)
    assert any(line.startswith("http://1.1.1.1/") for line in lines)
    assert all("URLError" in line for line in lines)


def test_the_same_game_is_healthy_when_it_does_have_a_network(
    docker_client: DockerClient, fixture_images: FixtureImages
) -> None:
    # The control for the test above: the fixture serves its health as soon as a fetch succeeds,
    # so that the unhealthiness there is the driver's no-network and not a broken fixture.
    container = docker_client.containers.run(fixture_images.startup_fetcher, detach=True)
    try:
        deadline = time.monotonic() + 30
        probe = (
            "import urllib.request as u; "
            "print(u.urlopen('http://127.0.0.1:8080/internal/health').status)"
        )
        while True:
            code, output = _exec(container, "python", "-c", probe)
            if code == 0 and output.strip() == "200":
                break
            assert time.monotonic() < deadline, f"never healthy with a network: {output}"
            time.sleep(0.5)
    finally:
        container.remove(force=True, v=True)


# All or nothing (contract §5.1): any failure once the first object exists removes what the
# deploy created, and the daemon is asked, not the command's own account of it.

FAILURES = [
    ("exits_at_start", "container_exited_at_start"),
    ("wont_start", "container_start_failed"),
]


def _lifecycle(client: DockerClient, since: float, names: set[str]) -> dict[str, list[str]]:
    """What the daemon's event log says happened to each named container or network."""
    seen: dict[str, list[str]] = {name: [] for name in names}
    events = client.events(
        since=since,
        until=int(time.time()) + 1,
        decode=True,
        filters={"type": ["container", "network"]},
    )
    for event in events:
        name = event["Actor"]["Attributes"].get("name")
        if name in seen:
            seen[name].append(event["Action"])
    return seen


@pytest.mark.parametrize("failing", ["companion", "main"])
@pytest.mark.parametrize(("fixture", "code"), FAILURES)
def test_a_two_container_deploy_where_one_container_cannot_start_leaves_nothing(
    docker_client: DockerClient,
    stand_ins: StandIns,
    fixture_images: FixtureImages,
    made: list[str],
    fixture: str,
    code: str,
    failing: str,
) -> None:
    bad = getattr(fixture_images, fixture)
    body = _pair_body(
        fixture_images,
        main=bad if failing == "main" else None,
        companion=bad if failing == "companion" else None,
    )
    instance_id = body["instance_id"]
    made.append(instance_id)
    hex_id = instance_id.replace("-", "")
    handles = {f"gf-{hex_id}-main", f"gf-{hex_id}-companion"}
    networks = {f"gf-{kind}-{hex_id}" for kind in ("mgmt", "callback", "proxy-companion", "game")}
    started = time.time() - 1
    driver = _driver(docker_client, stand_ins, 1.0)
    with pytest.raises(ProblemError) as refused:
        asyncio.run(
            driver.execute(
                "deploy_instance",
                DeployInstanceRequest.model_validate(body, context={"reserved_ports": frozenset()}),
            )
        )
    # The class the contract names for what happened, and the container that failed.
    assert (refused.value.status, refused.value.code) == (422, code)
    assert f"gf-{hex_id}-{failing}" in (refused.value.detail or "")
    # Everything was created, and then everything was destroyed: the absence below is a removal
    # and not a deploy that never got going.
    history = _lifecycle(docker_client, started, handles | networks)
    for name, actions in history.items():
        assert "create" in actions, f"{name} was never created: {actions}"
        assert "destroy" in actions, f"{name} was never destroyed: {actions}"
    label: Filters = {"label": f"gf.instance={instance_id}"}
    assert docker_client.containers.list(all=True, filters=label) == []
    assert docker_client.networks.list(filters=label) == []


def _exits_late_body(images: FixtureImages) -> dict[str, Any]:
    return _body(
        callback=None,
        main=_container(
            images.exits_late, alias=None, publishes=False, cpu="0.5", memory="64M", pids=64
        ),
    )


def test_a_container_that_exits_after_the_settle_period_is_a_started_deploy(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages, made: list[str]
) -> None:
    # The condition's negative case: the settle check does not fire on a container that is
    # still running when the period ends, whatever becomes of it afterwards.
    body = _exits_late_body(fixture_images)
    made.append(body["instance_id"])
    deployment = _deploy(_driver(docker_client, stand_ins, 0.5), body)
    assert [(c.role, c.state) for c in deployment.response.containers] == [("main", "running")]


def test_a_container_that_exits_within_a_longer_settle_period_is_a_failed_deploy(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages, made: list[str]
) -> None:
    # The same container, a settle period that outlasts it: the period is the configured one.
    body = _exits_late_body(fixture_images)
    made.append(body["instance_id"])
    request = DeployInstanceRequest.model_validate(body, context={"reserved_ports": frozenset()})
    with pytest.raises(ProblemError) as refused:
        asyncio.run(_driver(docker_client, stand_ins, 4.0).execute("deploy_instance", request))
    assert (refused.value.status, refused.value.code) == (422, "container_exited_at_start")
    assert "exit code 3" in (refused.value.detail or "")


def test_a_rollback_that_cannot_finish_says_so_and_names_what_is_left(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages, made: list[str]
) -> None:
    body = _pair_body(fixture_images, companion=fixture_images.exits_at_start)
    instance_id = body["instance_id"]
    made.append(instance_id)
    ensure_present(docker_client, PYTHON_IMAGE)
    # A container that is not the agent's joins the management network while the deploy runs, as
    # a worker would: the daemon then refuses to remove that network, and the rollback cannot
    # finish. It is the one thing the deploy cannot take back.
    stranger = docker_client.containers.run(PYTHON_IMAGE, ["sleep", "120"], detach=True)
    label: Filters = {"label": f"gf.instance={instance_id}"}

    def join_management() -> None:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            for network in docker_client.networks.list(filters=label):
                if network.attrs["Labels"].get("gf.kind") == "mgmt":
                    network.connect(stranger)
                    return
            time.sleep(0.05)

    joiner = threading.Thread(target=join_management)
    joiner.start()
    try:
        driver = _driver(docker_client, stand_ins, 1.0)
        with pytest.raises(ProblemError) as refused:
            asyncio.run(
                driver.execute(
                    "deploy_instance",
                    DeployInstanceRequest.model_validate(
                        body, context={"reserved_ports": frozenset()}
                    ),
                )
            )
    finally:
        joiner.join()
        stranger.remove(force=True, v=True)
    # Transient, and what remains is in the answer: the one network, and nothing else. The
    # configured peers were taken off the instance's networks first, so they are not in the way.
    assert (refused.value.status, refused.value.code) == (503, "cleanup_incomplete")
    hex_id = instance_id.replace("-", "")
    assert refused.value.extensions == {"leftovers": [f"gf-mgmt-{hex_id}"]}
    assert docker_client.containers.list(all=True, filters=label) == []


# --- Step 3b: the peers, the repeat rules, serialization, the proxy range ---------------------

ZERO_TIME = "0001-01-01T00:00:00Z"


class AgentDied(BaseException):
    """Not an `Exception`: what a killed process is to the code that was running."""


def _agent_dies_at_start(patched: pytest.MonkeyPatch, *, only: str | None) -> None:
    """Make the process die at the start of a container (of the one whose name ends so, or the
    first): every call before it is the real daemon's, and the deploy stops where a crash would."""
    original = Container.start

    def start(self: Container, **kwargs: Any) -> None:
        if only is None or str(self.name).endswith(only):
            raise AgentDied
        original(self, **kwargs)

    patched.setattr(Container, "start", start)


def _attachment_history(
    client: DockerClient, since: float, container: Container, network_name: str
) -> list[str]:
    """What the event log says happened to one container's attachment to one network."""
    events = client.events(
        since=since, until=int(time.time()) + 1, decode=True, filters={"type": ["network"]}
    )
    return [
        event["Action"]
        for event in events
        if event["Actor"]["Attributes"].get("name") == network_name
        and event["Actor"]["Attributes"].get("container") == container.id
    ]


def _request(body: dict[str, Any]) -> DeployInstanceRequest:
    return DeployInstanceRequest.model_validate(body, context={"reserved_ports": frozenset()})


def _snapshot(client: DockerClient, body: dict[str, Any]) -> dict[str, Any]:
    """Everything a repeat must leave alone: which containers, when each started and what it is
    doing, which networks and who is on them."""
    containers: dict[str, tuple[str | None, str, str]] = {}
    for role in ("main", "companion"):
        if body[role] is None:
            continue
        container = _get_container(client, _handle(body, role))
        container.reload()
        state = container.attrs["State"]
        containers[role] = (container.id, state["StartedAt"], state["Status"])
    networks = {
        kind: (network.id, sorted(_members(network)))
        for kind, network in _instance_networks(client, body["instance_id"]).items()
    }
    return {"containers": containers, "networks": networks}


def _spec_hash(body: dict[str, Any]) -> str:
    return hashlib.sha256(
        _request(body).model_dump_json(exclude={"credentials"}).encode()
    ).hexdigest()


# -- the peers


@pytest.mark.parametrize("name", [n for n in NAMES if BODIES[n]["callback"]])
def test_the_ingress_is_on_the_callback_network_under_the_callback_host(
    docker_client: DockerClient, stand_ins: StandIns, deployed: dict[str, Deployed], name: str
) -> None:
    deployment = deployed[name]
    callback = _held(_instance_networks(docker_client, deployment.instance_id), "callback")
    ingress = stand_ins.containers["ingress"]
    ingress.reload()
    attachment = ingress.attrs["NetworkSettings"]["Networks"][callback.name]
    assert CALLBACK_HOST in attachment["Aliases"]
    # And the game's own network answers that name even under the bolt, which is what makes
    # the callback host one the game can resolve (§3.3).
    address = callback.attrs["Containers"][str(ingress.id)]["IPv4Address"].split("/")[0]
    code, output = _exec(
        _get_container(docker_client, deployment.handle("main")), "nslookup", CALLBACK_HOST
    )
    assert code == 0, output
    assert address in output


@pytest.mark.parametrize("peer", ["worker", "ingress", "proxy"])
def test_a_peer_that_is_not_running_is_peer_unavailable_and_leaves_nothing(
    docker_client: DockerClient,
    stand_ins: StandIns,
    fixture_images: FixtureImages,
    made: list[str],
    peer: str,
) -> None:
    # A pair that needs all three: management, a callback, and a proxy attachment.
    body = _pair_body(fixture_images)
    instance_id = body["instance_id"]
    made.append(instance_id)
    hex_id = instance_id.replace("-", "")
    names = {f"gf-{hex_id}-main", f"gf-{hex_id}-companion"} | {
        f"gf-{kind}-{hex_id}" for kind in ("mgmt", "callback", "proxy-companion", "game")
    }
    down = stand_ins.containers[peer]
    down.stop(timeout=1)
    started = time.time() - 1
    try:
        with pytest.raises(ProblemError) as refused:
            asyncio.run(
                _driver(docker_client, stand_ins).execute("deploy_instance", _request(body))
            )
    finally:
        down.start()
    assert (refused.value.status, refused.value.code) == (503, "peer_unavailable")
    assert stand_ins.name(peer) in (refused.value.detail or "")
    # The deploy got as far as the joins, and took all of it back.
    for name, actions in _lifecycle(docker_client, started, names).items():
        assert "create" in actions, name
        assert "destroy" in actions, name
    label: Filters = {"label": f"gf.instance={instance_id}"}
    assert docker_client.containers.list(all=True, filters=label) == []
    assert docker_client.networks.list(filters=label) == []


def test_a_peer_that_does_not_exist_is_peer_unavailable_and_leaves_nothing(
    docker_client: DockerClient,
    stand_ins: StandIns,
    fixture_images: FixtureImages,
    made: list[str],
) -> None:
    # A name in the configuration that no container bears: the same refusal as a peer that is
    # down, and the same rollback.
    body = _pair_body(fixture_images)
    made.append(body["instance_id"])
    nobody = Peers(
        worker=f"gf-test-nobody-{uuid.uuid4().hex[:8]}",
        ingress=stand_ins.peers.ingress,
        proxy=stand_ins.peers.proxy,
    )
    driver = DockerDriver(lambda: docker_client, peers=nobody, proxy=PROXY, settle_seconds=0.5)
    with pytest.raises(ProblemError) as refused:
        asyncio.run(driver.execute("deploy_instance", _request(body)))
    assert (refused.value.status, refused.value.code) == (503, "peer_unavailable")
    assert nobody.worker in (refused.value.detail or "")
    label: Filters = {"label": f"gf.instance={body['instance_id']}"}
    assert docker_client.containers.list(all=True, filters=label) == []
    assert docker_client.networks.list(filters=label) == []


@pytest.mark.parametrize(
    ("peer", "body_kwargs"),
    [("ingress", {"callback": None}), ("proxy", {"callback": None})],
    ids=["ingress-without-a-callback", "proxy-without-a-proxy-attachment"],
)
def test_a_peer_an_instance_does_not_join_may_be_down(
    docker_client: DockerClient,
    stand_ins: StandIns,
    fixture_images: FixtureImages,
    made: list[str],
    peer: str,
    body_kwargs: dict[str, Any],
) -> None:
    # The negative case of the one above: no callback means no ingress is needed, and no
    # publishing container means no proxy is.
    body = _body(
        callback=None,
        main=_container(
            fixture_images.pair_main, alias=None, publishes=False, cpu="0.5", memory="64M", pids=64
        ),
    )
    made.append(body["instance_id"])
    down = stand_ins.containers[peer]
    down.stop(timeout=1)
    try:
        deployment = _deploy(_driver(docker_client, stand_ins), body)
    finally:
        down.start()
    assert [c.state for c in deployment.response.containers] == ["running"]
    # Peers are joined at all (the worker always is), so that "not needed" is not "never joined".
    management = _held(_instance_networks(docker_client, deployment.instance_id), "mgmt")
    assert stand_ins.name("worker") in _members(management)


@pytest.mark.parametrize("failing", ["companion", "main"])
def test_a_rollback_takes_the_peers_off_the_networks_and_leaves_them_running(
    docker_client: DockerClient,
    stand_ins: StandIns,
    fixture_images: FixtureImages,
    made: list[str],
    failing: str,
) -> None:
    bad = fixture_images.exits_at_start
    body = _pair_body(
        fixture_images,
        main=bad if failing == "main" else None,
        companion=bad if failing == "companion" else None,
    )
    made.append(body["instance_id"])
    started = time.time() - 1
    with pytest.raises(ProblemError) as refused:
        asyncio.run(_driver(docker_client, stand_ins).execute("deploy_instance", _request(body)))
    assert refused.value.code == "container_exited_at_start"
    hex_id = body["instance_id"].replace("-", "")
    # The worker was on the management network during the deploy, and was taken off it: the
    # absence below is a disconnect and not a join that never happened.
    history = _attachment_history(
        docker_client, started, stand_ins.containers["worker"], f"gf-mgmt-{hex_id}"
    )
    assert "connect" in history
    assert "disconnect" in history
    for container in stand_ins.containers.values():
        container.reload()
        assert container.status == "running"
        assert [n for n in container.attrs["NetworkSettings"]["Networks"] if hex_id in n] == []


# -- the repeat rules (contract §5.1)


def _driver_and_body(
    client: DockerClient, stand_ins: StandIns, images: FixtureImages, made: list[str]
) -> tuple[DockerDriver, dict[str, Any]]:
    body = _pair_body(images)
    made.append(body["instance_id"])
    return _driver(client, stand_ins), body


def test_the_containers_carry_one_spec_hash_of_the_request_without_its_credentials(
    docker_client: DockerClient, deployed: dict[str, Deployed]
) -> None:
    for name, deployment in deployed.items():
        for role in ROLES[name]:
            labels = _get_container(docker_client, deployment.handle(role)).attrs["Config"][
                "Labels"
            ]
            assert labels["gf.spec"] == _spec_hash(BODIES[name])


def test_a_repeated_deploy_of_a_complete_instance_changes_nothing(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages, made: list[str]
) -> None:
    driver, body = _driver_and_body(docker_client, stand_ins, fixture_images, made)
    first = _deploy(driver, body)
    before = _snapshot(docker_client, body)
    again = _deploy(driver, body)
    assert first.response.already_deployed is False
    assert again.response.already_deployed is True
    assert again.response.model_dump(exclude={"already_deployed"}) == first.response.model_dump(
        exclude={"already_deployed"}
    )
    assert _snapshot(docker_client, body) == before


def test_a_repeat_with_other_credentials_never_rewrites_a_credential_file(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages, made: list[str]
) -> None:
    # The credentials are not part of what a repeat is compared on, and a container that has
    # started keeps the files it started with: a fresh value would be one no container holds.
    driver, body = _driver_and_body(docker_client, stand_ins, fixture_images, made)
    _deploy(driver, body)
    other = {
        **body,
        "credentials": {
            "management_token": secrets.token_urlsafe(32),
            "peer_token": secrets.token_urlsafe(32),
        },
    }
    assert _deploy(driver, other).response.already_deployed is True
    for role, filename, key in [
        ("main", "management-token", "management_token"),
        ("main", "peer-token", "peer_token"),
        ("companion", "peer-token", "peer_token"),
    ]:
        container = _get_container(docker_client, _handle(body, role))
        code, output = _exec(container, "cat", f"{CREDENTIAL_DIR}/{filename}", user="root")
        assert code == 0, output
        assert output == body["credentials"][key]


@pytest.mark.parametrize(
    ("peer", "kind"), [("worker", "mgmt"), ("ingress", "callback"), ("proxy", "proxy-companion")]
)
def test_a_repeat_joins_a_peer_that_lost_its_attachment_and_touches_nothing_else(
    docker_client: DockerClient,
    stand_ins: StandIns,
    fixture_images: FixtureImages,
    made: list[str],
    peer: str,
    kind: str,
) -> None:
    driver, body = _driver_and_body(docker_client, stand_ins, fixture_images, made)
    _deploy(driver, body)
    before = _snapshot(docker_client, body)
    network = _held(_instance_networks(docker_client, body["instance_id"]), kind)
    network.disconnect(stand_ins.containers[peer])
    assert stand_ins.name(peer) not in _members(
        _held(_instance_networks(docker_client, body["instance_id"]), kind)
    )
    assert _deploy(driver, body).response.already_deployed is True
    assert _snapshot(docker_client, body) == before
    if kind == "callback":
        ingress = stand_ins.containers["ingress"]
        ingress.reload()
        assert (
            CALLBACK_HOST in ingress.attrs["NetworkSettings"]["Networks"][network.name]["Aliases"]
        )


def test_a_deploy_interrupted_between_the_two_starts_is_finished_by_the_repeat(
    docker_client: DockerClient,
    stand_ins: StandIns,
    fixture_images: FixtureImages,
    made: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver, body = _driver_and_body(docker_client, stand_ins, fixture_images, made)
    with monkeypatch.context() as patched:
        _agent_dies_at_start(patched, only="-companion")
        with pytest.raises(AgentDied):
            _deploy(driver, body)
    interrupted = _snapshot(docker_client, body)
    # The state a crash leaves: the main container has run, the companion was never started.
    assert interrupted["containers"]["main"][1] != ZERO_TIME
    assert interrupted["containers"]["companion"][1:] == (ZERO_TIME, "created")
    again = _deploy(driver, body)
    assert again.response.already_deployed is True
    assert [(c.role, c.state) for c in again.response.containers] == [
        ("main", "running"),
        ("companion", "running"),
    ]
    after = _snapshot(docker_client, body)
    # The running main container was not touched: same container, same start.
    assert after["containers"]["main"] == interrupted["containers"]["main"]
    assert after["containers"]["companion"][0] == interrupted["containers"]["companion"][0]


@pytest.mark.parametrize("changed", [False, True], ids=["same-request", "different-request"])
def test_the_leftovers_of_a_deploy_that_never_started_are_removed_and_redone(
    docker_client: DockerClient,
    stand_ins: StandIns,
    fixture_images: FixtureImages,
    made: list[str],
    monkeypatch: pytest.MonkeyPatch,
    changed: bool,
) -> None:
    driver, body = _driver_and_body(docker_client, stand_ins, fixture_images, made)
    with monkeypatch.context() as patched:
        _agent_dies_at_start(patched, only=None)
        with pytest.raises(AgentDied):
            _deploy(driver, body)
    interrupted = _snapshot(docker_client, body)
    assert [state[1] for state in interrupted["containers"].values()] == [ZERO_TIME, ZERO_TIME]
    redone_body = (
        {
            **body,
            "main": {**body["main"], "resources": {**body["main"]["resources"], "cpu": "0.75"}},
        }
        if changed
        else body
    )
    again = _deploy(driver, redone_body)
    assert again.response.already_deployed is False
    after = _snapshot(docker_client, body)
    # All of it is new: nothing of the leftovers survived, containers or networks.
    for role, (container_id, _, _) in interrupted["containers"].items():
        assert after["containers"][role][0] != container_id
        assert after["containers"][role][2] == "running"
    for kind, (network_id, _) in interrupted["networks"].items():
        assert after["networks"][kind][0] != network_id
    expected = int(Decimal(redone_body["main"]["resources"]["cpu"]) * 10**9)
    main = _get_container(docker_client, _handle(body, "main"))
    assert main.attrs["HostConfig"]["NanoCpus"] == expected
    assert main.attrs["Config"]["Labels"]["gf.spec"] == _spec_hash(redone_body)


def test_a_different_request_for_an_instance_that_has_run_is_a_conflict(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages, made: list[str]
) -> None:
    driver, body = _driver_and_body(docker_client, stand_ins, fixture_images, made)
    _deploy(driver, body)
    before = _snapshot(docker_client, body)
    different = {
        **body,
        "companion": {
            **body["companion"],
            "resources": {**body["companion"]["resources"], "pids": 99},
        },
    }
    with pytest.raises(ProblemError) as refused:
        asyncio.run(driver.execute("deploy_instance", _request(different)))
    assert (refused.value.status, refused.value.code) == (409, "instance_conflict")
    assert body["instance_id"] in (refused.value.detail or "")
    assert _snapshot(docker_client, body) == before


def test_an_instance_that_has_run_and_lost_a_container_is_a_conflict(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages, made: list[str]
) -> None:
    # The same request, but the set is no longer the request's: the agent recreates nothing.
    driver, body = _driver_and_body(docker_client, stand_ins, fixture_images, made)
    _deploy(driver, body)
    _get_container(docker_client, _handle(body, "companion")).remove(force=True, v=True)
    before = _snapshot(docker_client, {**body, "companion": None})
    with pytest.raises(ProblemError) as refused:
        asyncio.run(driver.execute("deploy_instance", _request(body)))
    assert (refused.value.status, refused.value.code) == (409, "instance_conflict")
    assert (
        _snapshot(docker_client, {**body, "companion": None})["containers"] == before["containers"]
    )
    with pytest.raises(NotFound):
        docker_client.containers.get(_handle(body, "companion"))


def test_a_repeat_never_restarts_a_container_that_has_exited(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages, made: list[str]
) -> None:
    driver, body = _driver_and_body(docker_client, stand_ins, fixture_images, made)
    _deploy(driver, body)
    _get_container(docker_client, _handle(body, "main")).stop(timeout=1)
    before = _snapshot(docker_client, body)
    assert before["containers"]["main"][2] == "exited"
    again = _deploy(driver, body)
    assert again.response.already_deployed is True
    assert [(c.role, c.state) for c in again.response.containers] == [
        ("main", "exited"),
        ("companion", "running"),
    ]
    assert _snapshot(docker_client, body) == before


# -- serialization (contract §1)


def test_a_second_command_for_an_instance_that_is_being_deployed_is_busy(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages, made: list[str]
) -> None:
    body = _pair_body(fixture_images)
    made.append(body["instance_id"])
    driver = _driver(docker_client, stand_ins, 3.0)
    label: Filters = {"label": f"gf.instance={body['instance_id']}"}
    outcome: dict[str, Deployed] = {}
    first = threading.Thread(target=lambda: outcome.update(first=_deploy(driver, body)))
    first.start()
    try:
        deadline = time.monotonic() + 30
        while len(docker_client.containers.list(all=True, filters=label)) < 2:
            assert time.monotonic() < deadline, "the first deploy never created its containers"
            time.sleep(0.05)
        # The instance is mid-deploy: refused at once, with when to come back, and untouched.
        with pytest.raises(ProblemError) as busy:
            asyncio.run(driver.execute("deploy_instance", _request(body)))
        assert (busy.value.status, busy.value.code) == (503, "instance_busy")
        assert busy.value.headers == {"Retry-After": "1"}
        # Another instance is not held up by it.
        other = _pair_body(fixture_images)
        made.append(other["instance_id"])
        assert _deploy(driver, other).response.already_deployed is False
    finally:
        first.join()
    assert outcome["first"].response.already_deployed is False
    # Released when the first finished: the next call is a repeat, not a refusal.
    assert _deploy(driver, body).response.already_deployed is True


def test_an_instance_is_not_busy_after_a_deploy_that_failed(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages, made: list[str]
) -> None:
    body = _pair_body(fixture_images, companion=fixture_images.exits_at_start)
    made.append(body["instance_id"])
    driver = _driver(docker_client, stand_ins)
    for _ in range(2):
        with pytest.raises(ProblemError) as refused:
            asyncio.run(driver.execute("deploy_instance", _request(body)))
        assert refused.value.code == "container_exited_at_start"


# -- the proxy range (contract §4)


@pytest.mark.parametrize(("name", "role"), WITH_PROXY)
def test_a_container_with_a_proxy_attachment_is_told_that_attachments_range(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    deployment = deployed[name]
    network = _held(_instance_networks(docker_client, deployment.instance_id), f"proxy-{role}")
    ranges = [entry["Subnet"] for entry in network.attrs["IPAM"]["Config"]]
    assert ranges
    container = _get_container(docker_client, deployment.handle(role))
    code, output = _exec(container, "cat", f"{CREDENTIAL_DIR}/proxy-subnets")
    assert code == 0, output
    # One CIDR per line, each newline-terminated; and this attachment's own range, not another's.
    assert output == "".join(f"{cidr}\n" for cidr in ranges)


@pytest.mark.parametrize(("name", "role"), WITH_PROXY)
def test_the_proxy_range_is_root_owned_and_world_readable_but_not_writable(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    container = _get_container(docker_client, deployed[name].handle(role))
    code, output = _exec(container, "stat", "-c", "%u:%g %a", f"{CREDENTIAL_DIR}/proxy-subnets")
    assert code == 0, output
    assert output.strip() == "0:0 444"


@pytest.mark.parametrize(("name", "role"), WITHOUT_PROXY)
def test_a_container_without_a_proxy_attachment_is_told_no_range(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    container = _get_container(docker_client, deployed[name].handle(role))
    code, output = _exec(container, "test", "!", "-e", f"{CREDENTIAL_DIR}/proxy-subnets")
    assert code == 0, output


def test_the_two_proxy_attachments_of_a_pair_are_told_different_ranges(
    docker_client: DockerClient, deployed: dict[str, Deployed]
) -> None:
    deployment = deployed["pair_both"]
    told = {}
    for role in ("main", "companion"):
        code, output = _exec(
            _get_container(docker_client, deployment.handle(role)),
            "cat",
            f"{CREDENTIAL_DIR}/proxy-subnets",
        )
        # Read, and not refused: an error message is no range, and differs from one just the same.
        assert code == 0, output
        told[role] = output
    assert told["main"] and told["companion"]
    assert told["main"] != told["companion"]


# -- what the answer and the log carry


def test_a_refused_start_names_the_container_and_the_daemons_explanation_goes_to_the_log_only(
    docker_client: DockerClient,
    stand_ins: StandIns,
    fixture_images: FixtureImages,
    made: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    body = _pair_body(fixture_images, companion=fixture_images.wont_start)
    made.append(body["instance_id"])
    audit = ListAuditSink()
    app = create_app(make_settings(), driver=_driver(docker_client, stand_ins), audit=audit)
    client = TestClient(app, raise_server_exceptions=False, client=("127.0.0.1", 50000))
    with caplog.at_level(logging.ERROR, logger="gfagent.driver_docker"):
        response = client.post("/v1/commands/deploy_instance", headers=AUTH, json=body)
    assert (response.status_code, response.json()["code"]) == (422, "container_start_failed")
    assert _handle(body, "companion") in response.json()["detail"]
    # The runtime's own words name a path inside the image. They are for whoever reads the
    # agent's log, and neither the answer nor the audit record carries them.
    assert "does-not-exist" not in response.text
    assert "does-not-exist" in caplog.text
    assert "does-not-exist" not in audit.dumped()


# --- Step 4: preload, remove, stop, start and the observed state (contract §5.2-§5.7, §6) ------


def _command(driver: DockerDriver, command: str, body: dict[str, Any]) -> Any:
    request = COMMANDS[command].request_model.model_validate(
        body, context={"reserved_ports": frozenset()}
    )
    return asyncio.run(driver.execute(command, request))


def _refused(driver: DockerDriver, command: str, body: dict[str, Any]) -> ProblemError:
    with pytest.raises(ProblemError) as refused:
        _command(driver, command, body)
    return refused.value


def _on(instance_id: str) -> dict[str, Any]:
    return {"instance_id": instance_id}


def _held_by(client: DockerClient, instance_id: str) -> tuple[list[str], list[str]]:
    """What the daemon lists as carrying the instance's label: container names, network names."""
    label: Filters = {"label": f"gf.instance={instance_id}"}
    containers = sorted(str(c.name) for c in client.containers.list(all=True, filters=label))
    networks = sorted(str(n.name) for n in client.networks.list(filters=label))
    return containers, networks


def _volumes_of(container: Container) -> list[str]:
    return [m["Name"] for m in container.attrs["Mounts"] if m["Type"] == "volume"]


def _first_events(client: DockerClient, since: float, names: set[str]) -> dict[str, dict[str, int]]:
    """For each named container, the time of the first event of each action."""
    seen: dict[str, dict[str, int]] = {name: {} for name in names}
    events = client.events(
        since=since, until=int(time.time()) + 1, decode=True, filters={"type": ["container"]}
    )
    for event in events:
        name = event["Actor"]["Attributes"].get("name")
        if name in seen:
            seen[name].setdefault(event["Action"], event["timeNano"])
    return seen


def _digest_of(reference: str) -> str:
    return reference.partition("@")[2]


# -- preload_image (§5.7)


def test_preload_of_an_image_the_daemon_holds_pulls_nothing(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages
) -> None:
    reference = fixture_images.pair_main
    answer = _command(_driver(docker_client, stand_ins), "preload_image", {"image_ref": reference})
    assert (answer.image_ref, answer.digest, answer.pulled) == (
        reference,
        _digest_of(reference),
        False,
    )
    assert answer.size_bytes == docker_client.images.get(reference).attrs["Size"]


def test_preload_pulls_an_image_the_daemon_does_not_hold_and_a_repeat_pulls_nothing(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages
) -> None:
    reference = build_pushed_and_pulled(
        docker_client, fixture_images.endpoint, "preload-probe", FIXTURES / "exits-late"
    )
    docker_client.images.remove(reference, force=True)
    with pytest.raises(NotFound):
        docker_client.images.get(reference)
    driver = _driver(docker_client, stand_ins)
    try:
        first = _command(driver, "preload_image", {"image_ref": reference})
        assert (first.digest, first.pulled) == (_digest_of(reference), True)
        # Held now under that repository and that digest, which is what a deploy requires.
        assert reference in docker_client.images.get(reference).attrs["RepoDigests"]
        assert _command(driver, "preload_image", {"image_ref": reference}).pulled is False
    finally:
        docker_client.images.remove(reference, force=True)


@pytest.mark.parametrize(
    ("where", "status", "code"),
    [
        ("missing-manifest", 404, "image_not_found"),
        ("closed-port", 502, "registry_unreachable"),
        ("unknown-host", 502, "registry_unreachable"),
        ("refused", 403, "registry_refused"),
    ],
)
def test_a_pull_that_fails_answers_the_class_the_contract_names(
    docker_client: DockerClient,
    stand_ins: StandIns,
    fixture_images: FixtureImages,
    where: str,
    status: int,
    code: str,
) -> None:
    references = {
        "missing-manifest": f"{fixture_images.endpoint}/pair-web-main@sha256:{'0' * 64}",
        "closed-port": f"localhost:1/nothing@sha256:{'1' * 64}",
        "unknown-host": f"no-such-registry.invalid/x@sha256:{'2' * 64}",
        "refused": f"docker.io/gfnone/nonexistent@sha256:{'3' * 64}",
    }
    problem = _refused(
        _driver(docker_client, stand_ins), "preload_image", {"image_ref": references[where]}
    )
    assert (problem.status, problem.code) == (status, code)
    assert references[where] in (problem.detail or "")


# -- remove_instance (§5.2)


def test_remove_takes_everything_of_an_instance_and_nothing_of_another(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages, made: list[str]
) -> None:
    driver, body = _driver_and_body(docker_client, stand_ins, fixture_images, made)
    other = _pair_body(fixture_images)
    made.append(other["instance_id"])
    _deploy(driver, body)
    _deploy(driver, other)
    untouched = _snapshot(docker_client, other)
    handles = [_handle(body, role) for role in ("main", "companion")]
    held = _instance_networks(docker_client, body["instance_id"])
    networks = [str(n.name) for n in held.values()]
    # The instance has what the removal has to take: the peers on the networks beside its own
    # containers.
    assert stand_ins.name("worker") in _members(_held(held, "mgmt"))
    answer = _command(driver, "remove_instance", _on(body["instance_id"]))
    assert answer.already_absent is False
    assert sorted(answer.removed.containers) == sorted(handles)
    assert sorted(answer.removed.networks) == sorted(networks)
    # The daemon, asked: no container and no network of it is left.
    assert _held_by(docker_client, body["instance_id"]) == ([], [])
    hex_id = body["instance_id"].replace("-", "")
    for peer in stand_ins.containers.values():
        peer.reload()
        assert peer.status == "running"
        assert [n for n in peer.attrs["NetworkSettings"]["Networks"] if hex_id in n] == []
    assert _snapshot(docker_client, other) == untouched


def test_remove_takes_a_containers_anonymous_volume_with_it(
    docker_client: DockerClient, stand_ins: StandIns, made: list[str]
) -> None:
    # S6: no image the agent deploys declares a volume, and the removal still takes a container's
    # anonymous volumes with it (contract §3.4, §5.2). The container is the test's own, made with
    # the daemon's client and labelled as an instance's, as no deploy can make one any more.
    ensure_present(docker_client, MAIN_IMAGE)
    instance_id = str(uuid.uuid4())
    made.append(instance_id)
    handle = f"gf-{instance_id.replace('-', '')}-main"
    api: Any = docker_client.api
    api.create_container(
        image=MAIN_IMAGE,
        name=handle,
        volumes=[VOLUME_DIRECTORY],
        labels={
            "gf.managed": "1",
            "gf.contract": "1",
            "gf.instance": instance_id,
            "gf.run": str(uuid.uuid4()),
            "gf.minigame": "fixture-game",
            "gf.role": "main",
            "gf.roles": "main",
        },
    )
    [volume] = _volumes_of(_get_container(docker_client, handle))
    try:
        answer = _command(_driver(docker_client, stand_ins), "remove_instance", _on(instance_id))
        assert answer.removed.containers == [handle]
        assert _held_by(docker_client, instance_id) == ([], [])
        with pytest.raises(NotFound):
            docker_client.volumes.get(volume)
    finally:
        # A removal that left the volume behind leaves nothing behind it here.
        _try_removing_volume(docker_client, volume)


def _try_removing_volume(client: DockerClient, name: str) -> None:
    try:
        client.volumes.get(name).remove(force=True)
    except NotFound:
        pass


def test_remove_of_an_instance_with_nothing_left_is_a_success(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages, made: list[str]
) -> None:
    driver, body = _driver_and_body(docker_client, stand_ins, fixture_images, made)
    never = _command(driver, "remove_instance", _on(str(uuid.uuid4())))
    assert (never.already_absent, never.removed.containers, never.removed.networks) == (
        True,
        [],
        [],
    )
    _deploy(driver, body)
    assert _command(driver, "remove_instance", _on(body["instance_id"])).already_absent is False
    again = _command(driver, "remove_instance", _on(body["instance_id"]))
    assert (again.already_absent, again.removed.containers, again.removed.networks) == (
        True,
        [],
        [],
    )


@pytest.mark.parametrize("grace", [2.0, 4.0])
def test_remove_waits_the_configured_grace_before_it_kills(
    docker_client: DockerClient,
    stand_ins: StandIns,
    fixture_images: FixtureImages,
    made: list[str],
    grace: float,
) -> None:
    # As for a stop: a container whose PID 1 does not act on SIGTERM is waited on for the grace and
    # then killed, so the removal takes the grace, and one that kills at once would not.
    body = _body(
        callback=None,
        main=_container(
            fixture_images.pair_main, alias=None, publishes=False, cpu="0.5", memory="64M", pids=64
        ),
    )
    made.append(body["instance_id"])
    driver = _driver(docker_client, stand_ins, stop_grace_seconds=grace)
    _deploy(driver, body)
    started = time.monotonic()
    _command(driver, "remove_instance", _on(body["instance_id"]))
    elapsed = time.monotonic() - started
    assert grace - 0.5 <= elapsed <= grace + 3
    assert _held_by(docker_client, body["instance_id"]) == ([], [])


def test_remove_stops_the_companion_before_the_main_container(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages, made: list[str]
) -> None:
    driver, body = _driver_and_body(docker_client, stand_ins, fixture_images, made)
    _deploy(driver, body)
    names = {_handle(body, "main"), _handle(body, "companion")}
    since = time.time() - 1
    _command(driver, "remove_instance", _on(body["instance_id"]))
    stopped = _first_events(docker_client, since, names)
    assert stopped[_handle(body, "companion")]["die"] < stopped[_handle(body, "main")]["die"]


def test_remove_continues_from_what_a_deploy_that_never_started_left(
    docker_client: DockerClient,
    stand_ins: StandIns,
    fixture_images: FixtureImages,
    made: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver, body = _driver_and_body(docker_client, stand_ins, fixture_images, made)
    with monkeypatch.context() as patched:
        _agent_dies_at_start(patched, only=None)
        with pytest.raises(AgentDied):
            _deploy(driver, body)
    containers, networks = _held_by(docker_client, body["instance_id"])
    assert len(containers) == 2
    assert networks
    answer = _command(driver, "remove_instance", _on(body["instance_id"]))
    assert answer.already_absent is False
    assert (sorted(answer.removed.containers), sorted(answer.removed.networks)) == (
        containers,
        networks,
    )
    assert _held_by(docker_client, body["instance_id"]) == ([], [])


def test_a_removal_that_cannot_finish_names_what_is_left_and_the_next_continues(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages, made: list[str]
) -> None:
    driver, body = _driver_and_body(docker_client, stand_ins, fixture_images, made)
    _deploy(driver, body)
    ensure_present(docker_client, PYTHON_IMAGE)
    stranger = docker_client.containers.run(PYTHON_IMAGE, ["sleep", "120"], detach=True)
    management = _held(_instance_networks(docker_client, body["instance_id"]), "mgmt")
    management.connect(stranger)
    try:
        problem = _refused(driver, "remove_instance", _on(body["instance_id"]))
        assert (problem.status, problem.code) == (503, "cleanup_incomplete")
        assert problem.extensions == {"leftovers": [management.name]}
        assert _held_by(docker_client, body["instance_id"]) == ([], [management.name])
    finally:
        stranger.remove(force=True, v=True)
    # Retried, and it goes on from what remains.
    answer = _command(driver, "remove_instance", _on(body["instance_id"]))
    assert (answer.already_absent, answer.removed.containers, answer.removed.networks) == (
        False,
        [],
        [management.name],
    )
    assert _held_by(docker_client, body["instance_id"]) == ([], [])


# -- stop_instance (§5.3)


def test_stop_stops_the_companion_before_the_main_container_and_removes_nothing(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages, made: list[str]
) -> None:
    driver, body = _driver_and_body(docker_client, stand_ins, fixture_images, made)
    _deploy(driver, body)
    before = _snapshot(docker_client, body)
    names = {_handle(body, "main"), _handle(body, "companion")}
    since = time.time() - 1
    answer = _command(driver, "stop_instance", _on(body["instance_id"]))
    assert [(c.role, c.handle, c.state) for c in answer.containers] == [
        ("main", _handle(body, "main"), "exited"),
        ("companion", _handle(body, "companion"), "exited"),
    ]
    stopped = _first_events(docker_client, since, names)
    assert stopped[_handle(body, "companion")]["die"] < stopped[_handle(body, "main")]["die"]
    after = _snapshot(docker_client, body)
    # The same containers on the same networks with the same members: stopped, not removed.
    # The networks are the same networks. Their members are not compared: the daemon lists only
    # running containers as members, so a stopped one drops out of the list and stays attached.
    assert {k: v[0] for k, v in after["networks"].items()} == {
        k: v[0] for k, v in before["networks"].items()
    }
    assert {r: c[:2] for r, c in after["containers"].items()} == {
        r: c[:2] for r, c in before["containers"].items()
    }
    assert [c[2] for c in after["containers"].values()] == ["exited", "exited"]


def test_stop_of_an_instance_with_no_objects_is_an_empty_success_and_a_repeat_changes_nothing(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages, made: list[str]
) -> None:
    driver, body = _driver_and_body(docker_client, stand_ins, fixture_images, made)
    assert _command(driver, "stop_instance", _on(str(uuid.uuid4()))).containers == []
    _deploy(driver, body)
    _command(driver, "stop_instance", _on(body["instance_id"]))
    stopped = _snapshot(docker_client, body)
    again = _command(driver, "stop_instance", _on(body["instance_id"]))
    assert [c.state for c in again.containers] == ["exited", "exited"]
    assert _snapshot(docker_client, body) == stopped


@pytest.mark.parametrize("grace", [2.0, 4.0])
def test_stop_waits_the_configured_grace_before_it_kills(
    docker_client: DockerClient,
    stand_ins: StandIns,
    fixture_images: FixtureImages,
    made: list[str],
    grace: float,
) -> None:
    # The fixture's PID 1 is a Python server that does not act on SIGTERM, so the runtime waits
    # out the grace and then kills it: the time taken is the grace, and the daemon's own default
    # of ten seconds would be seen as longer.
    body = _body(
        callback=None,
        main=_container(
            fixture_images.pair_main, alias=None, publishes=False, cpu="0.5", memory="64M", pids=64
        ),
    )
    made.append(body["instance_id"])
    driver = _driver(docker_client, stand_ins, stop_grace_seconds=grace)
    _deploy(driver, body)
    started = time.monotonic()
    _command(driver, "stop_instance", _on(body["instance_id"]))
    elapsed = time.monotonic() - started
    assert grace - 0.5 <= elapsed <= grace + 3


# -- start_instance (§5.4)


def test_start_resumes_the_main_container_before_the_companion_and_creates_nothing(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages, made: list[str]
) -> None:
    driver, body = _driver_and_body(docker_client, stand_ins, fixture_images, made)
    _deploy(driver, body)
    _command(driver, "stop_instance", _on(body["instance_id"]))
    stopped = _snapshot(docker_client, body)
    names = {_handle(body, "main"), _handle(body, "companion")}
    since = time.time() - 1
    answer = _command(driver, "start_instance", _on(body["instance_id"]))
    assert [(c.role, c.state) for c in answer.containers] == [
        ("main", "running"),
        ("companion", "running"),
    ]
    started = _first_events(docker_client, since, names)
    assert started[_handle(body, "main")]["start"] < started[_handle(body, "companion")]["start"]
    after = _snapshot(docker_client, body)
    assert {r: c[0] for r, c in after["containers"].items()} == {
        r: c[0] for r, c in stopped["containers"].items()
    }
    assert {k: v[0] for k, v in after["networks"].items()} == {
        k: v[0] for k, v in stopped["networks"].items()
    }
    # With the files written at deploy, which a start does not rewrite.
    code, output = _exec(
        _get_container(docker_client, _handle(body, "main")),
        "cat",
        f"{CREDENTIAL_DIR}/management-token",
        user="root",
    )
    assert (code, output) == (0, body["credentials"]["management_token"])


def test_start_of_a_running_instance_leaves_it_alone(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages, made: list[str]
) -> None:
    driver, body = _driver_and_body(docker_client, stand_ins, fixture_images, made)
    _deploy(driver, body)
    before = _snapshot(docker_client, body)
    answer = _command(driver, "start_instance", _on(body["instance_id"]))
    assert [c.state for c in answer.containers] == ["running", "running"]
    assert _snapshot(docker_client, body) == before


def test_start_of_an_instance_with_no_objects_is_not_found(
    docker_client: DockerClient, stand_ins: StandIns
) -> None:
    problem = _refused(_driver(docker_client, stand_ins), "start_instance", _on(str(uuid.uuid4())))
    assert (problem.status, problem.code) == (404, "instance_not_found")


@pytest.mark.parametrize("lost", [["companion"], ["main", "companion"]], ids=["one", "all"])
def test_start_of_an_instance_that_lost_a_container_is_a_conflict_and_starts_nothing(
    docker_client: DockerClient,
    stand_ins: StandIns,
    fixture_images: FixtureImages,
    made: list[str],
    lost: list[str],
) -> None:
    # A missing container is a conflict whether the other is still there (it would be started
    # beside a hole) or the instance is networks alone: nothing is recreated, nothing started.
    driver, body = _driver_and_body(docker_client, stand_ins, fixture_images, made)
    _deploy(driver, body)
    _command(driver, "stop_instance", _on(body["instance_id"]))
    for role in lost:
        _get_container(docker_client, _handle(body, role)).remove(force=True, v=True)
    problem = _refused(driver, "start_instance", _on(body["instance_id"]))
    assert (problem.status, problem.code) == (409, "instance_conflict")
    assert body["instance_id"] in (problem.detail or "")
    containers, _ = _held_by(docker_client, body["instance_id"])
    assert containers == sorted(_handle(body, r) for r in ("main", "companion") if r not in lost)
    for name in containers:
        assert _get_container(docker_client, name).status == "exited"


def test_start_of_a_container_that_exits_within_the_settle_period_says_so(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages, made: list[str]
) -> None:
    body = _exits_late_body(fixture_images)
    made.append(body["instance_id"])
    _deploy(_driver(docker_client, stand_ins, 0.5), body)
    _command(_driver(docker_client, stand_ins), "stop_instance", _on(body["instance_id"]))
    problem = _refused(
        _driver(docker_client, stand_ins, 4.0), "start_instance", _on(body["instance_id"])
    )
    assert (problem.status, problem.code) == (422, "container_exited_at_start")
    assert _handle(body, "main") in (problem.detail or "")


@pytest.mark.parametrize("command", ["remove_instance", "stop_instance", "start_instance"])
def test_a_command_for_an_instance_that_is_being_deployed_is_busy(
    docker_client: DockerClient,
    stand_ins: StandIns,
    fixture_images: FixtureImages,
    made: list[str],
    command: str,
) -> None:
    body = _pair_body(fixture_images)
    made.append(body["instance_id"])
    driver = _driver(docker_client, stand_ins, 3.0)
    label: Filters = {"label": f"gf.instance={body['instance_id']}"}
    first = threading.Thread(target=lambda: _deploy(driver, body))
    first.start()
    try:
        deadline = time.monotonic() + 30
        while len(docker_client.containers.list(all=True, filters=label)) < 2:
            assert time.monotonic() < deadline, "the deploy never created its containers"
            time.sleep(0.05)
        problem = _refused(driver, command, _on(body["instance_id"]))
        assert (problem.status, problem.code) == (503, "instance_busy")
        assert problem.headers == {"Retry-After": "1"}
    finally:
        first.join()
    # Nothing was taken or stopped by the refused command.
    assert [c.status for c in docker_client.containers.list(all=True, filters=label)] == [
        "running",
        "running",
    ]


# -- query_observed_state (§5.5, §6)


def _observed(driver: DockerDriver, **body: Any) -> Any:
    return _command(
        driver, "query_observed_state", {"instance_ids": None, "image_refs": [], **body}
    )


def _iso(started: str) -> datetime:
    return datetime.fromisoformat(started[:26] + "+00:00")


def test_the_observed_state_of_a_deployed_instance_is_what_the_daemon_holds(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages, made: list[str]
) -> None:
    driver, body = _driver_and_body(docker_client, stand_ins, fixture_images, made)
    _deploy(driver, body)
    state = _observed(driver, instance_ids=[body["instance_id"]])
    assert state.contract_version == 1
    assert abs((datetime.now(UTC) - state.observed_at).total_seconds()) < 60
    [instance] = state.instances
    assert (instance.instance_id, instance.run_id, instance.minigame_id) == (
        body["instance_id"],
        body["run_id"],
        body["minigame_id"],
    )
    assert [c.role for c in instance.containers] == ["main", "companion"]
    for observed in instance.containers:
        held = _get_container(docker_client, _handle(body, observed.role))
        assert observed.handle == held.name
        assert observed.state == "running"
        assert observed.health == "none"
        assert observed.image_digest == _digest_of(body[observed.role]["image"])
        assert observed.started_at == _iso(held.attrs["State"]["StartedAt"])
        assert (observed.finished_at, observed.exit_code) == (None, None)
        assert (observed.oom_killed, observed.restart_count) == (False, 0)
    held_networks = _instance_networks(docker_client, body["instance_id"])
    assert {n.kind: (n.name, sorted(n.members)) for n in instance.networks} == {
        kind: (network.name, sorted(_members(network))) for kind, network in held_networks.items()
    }
    # Members include the configured peers beside the instance's own containers.
    mgmt = next(n for n in instance.networks if n.kind == "mgmt")
    assert stand_ins.name("worker") in mgmt.members


def test_a_container_that_exited_is_observed_with_its_exit_code_and_time(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages, made: list[str]
) -> None:
    body = _exits_late_body(fixture_images)
    made.append(body["instance_id"])
    driver = _driver(docker_client, stand_ins)
    _deploy(driver, body)
    held = _get_container(docker_client, _handle(body, "main"))
    deadline = time.monotonic() + 15
    while held.status != "exited":
        assert time.monotonic() < deadline, "the fixture never exited"
        time.sleep(0.3)
        held.reload()
    [instance] = _observed(driver, instance_ids=[body["instance_id"]]).instances
    [observed] = instance.containers
    assert (observed.state, observed.exit_code) == ("exited", 3)
    assert observed.finished_at == _iso(held.attrs["State"]["FinishedAt"])


def test_a_missing_container_is_observed_as_missing_and_a_left_behind_network_is_reported(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages, made: list[str]
) -> None:
    driver, body = _driver_and_body(docker_client, stand_ins, fixture_images, made)
    _deploy(driver, body)
    _get_container(docker_client, _handle(body, "companion")).remove(force=True, v=True)
    [instance] = _observed(driver, instance_ids=[body["instance_id"]]).instances
    main, companion = instance.containers
    assert (main.role, main.state) == ("main", "running")
    assert companion.handle == _handle(body, "companion")
    assert (companion.state, companion.health, companion.image_digest) == ("missing", "none", None)
    assert (companion.started_at, companion.finished_at, companion.exit_code) == (None, None, None)
    assert (companion.oom_killed, companion.restart_count) == (False, 0)
    # With every container gone only the networks remain, and they are still reported.
    _get_container(docker_client, _handle(body, "main")).remove(force=True, v=True)
    [left] = _observed(driver, instance_ids=[body["instance_id"]]).instances
    assert left.containers == []
    assert {n.kind for n in left.networks} == {"mgmt", "callback", "proxy-companion", "game"}


def test_the_observed_state_narrows_to_the_instances_asked_for(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages, made: list[str]
) -> None:
    driver, first = _driver_and_body(docker_client, stand_ins, fixture_images, made)
    second = _pair_body(fixture_images)
    made.append(second["instance_id"])
    _deploy(driver, first)
    _deploy(driver, second)

    def ids(**body: Any) -> set[str]:
        return {i.instance_id for i in _observed(driver, **body).instances}

    assert {first["instance_id"], second["instance_id"]} <= ids()
    assert ids(instance_ids=[first["instance_id"]]) == {first["instance_id"]}
    assert ids(instance_ids=[first["instance_id"], str(uuid.uuid4())]) == {first["instance_id"]}
    assert ids(instance_ids=[]) == set()


def test_the_observed_state_reports_image_presence_in_the_order_asked(
    docker_client: DockerClient, stand_ins: StandIns, fixture_images: FixtureImages
) -> None:
    absent = f"{fixture_images.endpoint}/pair-web-main@sha256:{'0' * 64}"
    refs = [absent, fixture_images.pair_main, fixture_images.pair_companion]
    images = _observed(_driver(docker_client, stand_ins), image_refs=refs).images
    assert [(i.image_ref, i.present, i.digest) for i in images] == [
        (absent, False, None),
        (fixture_images.pair_main, True, _digest_of(fixture_images.pair_main)),
        (fixture_images.pair_companion, True, _digest_of(fixture_images.pair_companion)),
    ]


def test_the_observed_state_names_the_runtime_and_what_the_daemon_says_of_itself(
    docker_client: DockerClient, stand_ins: StandIns
) -> None:
    runtime = _observed(_driver(docker_client, stand_ins)).runtime
    assert runtime.driver == "compose"
    assert runtime.security_options == docker_client.info()["SecurityOptions"]
    assert runtime.security_options


def test_the_services_are_observed_by_the_runtimes_healthcheck_and_the_proxys_flags(
    docker_client: DockerClient, stand_ins: StandIns
) -> None:
    ensure_present(docker_client, PYTHON_IMAGE)
    suffix = uuid.uuid4().hex[:8]

    def service(name: str, command: list[str], health: str) -> Container:
        check = {"test": ["CMD", health], "interval": 10**9, "timeout": 10**9, "retries": 1}
        return docker_client.containers.run(
            PYTHON_IMAGE, command, name=name, detach=True, healthcheck=check
        )

    flags = [
        "--entrypoints.web.address=:80",
        "--entrypoints.gf-tcp-20002.address=:20002",
        "--entrypoints.gf-tcp-20001.address=:20001",
    ]
    proxy = service(f"gf-test-svc-proxy-{suffix}", ["sh", "-c", "sleep 3600", *flags], "true")
    ingress = service(f"gf-test-svc-ingress-{suffix}", ["sleep", "3600"], "false")
    try:
        for container, wanted in ((proxy, "healthy"), (ingress, "unhealthy")):
            deadline = time.monotonic() + 30
            while container.attrs.get("State", {}).get("Health", {}).get("Status") != wanted:
                assert time.monotonic() < deadline, f"{container.name} never became {wanted}"
                time.sleep(0.5)
                container.reload()
        peers = Peers(
            worker=stand_ins.peers.worker, ingress=str(ingress.name), proxy=str(proxy.name)
        )
        services = _observed(DockerDriver(lambda: docker_client, peers=peers, proxy=PROXY)).services
        assert (services.proxy.handle, services.proxy.state, services.proxy.health) == (
            proxy.name,
            "running",
            "healthy",
        )
        # The entrypoints it was recreated with: the `gf-tcp-` ones, as numbers, in order.
        assert services.proxy.configured_entrypoints == [20001, 20002]
        assert (services.callback_ingress.handle, services.callback_ingress.state) == (
            ingress.name,
            "running",
        )
        assert services.callback_ingress.health == "unhealthy"
        assert not hasattr(services.callback_ingress, "configured_entrypoints")
    finally:
        proxy.remove(force=True, v=True)
        ingress.remove(force=True, v=True)


def test_a_service_without_a_healthcheck_or_a_container_is_observed_as_such(
    docker_client: DockerClient, stand_ins: StandIns
) -> None:
    nobody = f"gf-test-nobody-{uuid.uuid4().hex[:8]}"
    peers = Peers(worker=stand_ins.peers.worker, ingress=stand_ins.peers.ingress, proxy=nobody)
    services = _observed(DockerDriver(lambda: docker_client, peers=peers, proxy=PROXY)).services
    assert (services.callback_ingress.state, services.callback_ingress.health) == (
        "running",
        "none",
    )
    assert (services.proxy.handle, services.proxy.state, services.proxy.health) == (
        nobody,
        "missing",
        "none",
    )
    assert services.proxy.configured_entrypoints == []


# --- the bolt and a search domain ----------------------------------------------------------------


@pytest.mark.parametrize(("name", "role"), CONTAINERS)
def test_every_container_is_given_no_search_domain(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    # The daemon hands a container the search domain of the host it runs on. Under the bolt the
    # embedded resolver answers SERVFAIL for `<alias>.<search domain>` and the resolver stops there
    # instead of asking for the bare alias: a runner on a cloud network lost every peer's name that
    # way. The one domain Docker documents as "none" is `.`.
    assert _host_config(docker_client, deployed[name], role)["DnsSearch"] == ["."]


def test_a_search_domain_breaks_a_bare_alias_under_the_bolt_and_the_dot_domain_mends_it(
    docker_client: DockerClient,
) -> None:
    # The condition CI had and a Mac does not, made on purpose: the same lookup, the same bolt, a
    # search domain and then none. It is the mechanism, not the driver, and it is what the test
    # above is about.
    ensure_present(docker_client, PYTHON_IMAGE)
    suffix = uuid.uuid4().hex[:8]
    network = docker_client.networks.create(f"gf-test-search-{suffix}", internal=True)
    peer = docker_client.containers.run(
        PYTHON_IMAGE,
        ["sleep", "60"],
        detach=True,
        network=network.name,
        name=f"gf-test-sp-{suffix}",
    )
    network.disconnect(peer)
    network.connect(peer, aliases=["companion"])

    def lookup(search: list[str]) -> tuple[int, str]:
        probe = docker_client.containers.run(
            PYTHON_IMAGE,
            ["nslookup", "-timeout=3", "companion"],
            detach=True,
            network=network.name,
            dns=["127.0.0.1"],
            dns_search=search,
        )
        try:
            code = probe.wait()["StatusCode"]
            return code, probe.logs().decode()
        finally:
            probe.remove(force=True, v=True)

    try:
        code, output = lookup(["xx.internal.cloudapp.net"])
        assert code != 0
        assert "SERVFAIL" in output
        code, output = lookup(["."])
        assert code == 0, output
        assert "Name:\tcompanion" in output
    finally:
        peer.remove(force=True, v=True)
        network.remove()
