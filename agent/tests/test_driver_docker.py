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
import json
import logging
import secrets
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import docker
import pytest
from docker import DockerClient
from docker.errors import APIError, NotFound
from docker.models.containers import Container
from docker.models.networks import Network
from fastapi.testclient import TestClient

from gfagent.api.errors import ProblemError
from gfagent.commands import DeployInstanceRequest
from gfagent.driver_docker import DockerDriver, Peers
from gfagent.main import create_app
from gfagent.responses import DeployInstanceResponse

from .conftest import AUTH, ListAuditSink, make_settings
from .harness import PYTHON_IMAGE, FixtureImages, build_fixtures, ensure_present, start_registry

pytestmark = pytest.mark.integration

Filters = dict[str, str | list[str] | bool]

# Both run indefinitely by default and carry the busybox applets the assertions use (stat, env,
# nslookup, cat, find, grep). Two images, so that a two-container instance is two digests.
MAIN_REPOSITORY = "nginxinc/nginx-unprivileged"
MAIN_DIGEST = "sha256:b5047b9b76845eac124358373c6852377c52e4b05834a47647e955dd91cb8f1e"
COMPANION_REPOSITORY = "registry"
COMPANION_DIGEST = "sha256:a3d8aaa63ed8681a604f1dea0aa03f100d5895b6a58ace528858a7b332415373"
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


def _driver(client: DockerClient, stand_ins: StandIns, settle_seconds: float = 0.5) -> DockerDriver:
    return DockerDriver(lambda: client, peers=stand_ins.peers, settle_seconds=settle_seconds)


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
def test_a_container_adds_back_exactly_chown_setuid_setgid(
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, role: str
) -> None:
    added = _host_config(docker_client, deployed[name], role)["CapAdd"] or []
    # The daemon reports `CAP_CHOWN`; older ones `CHOWN`. Exactly this set (ADR-0018 rule 1), so
    # that SYS_ADMIN, SYS_PTRACE, NET_ADMIN or DAC_READ_SEARCH fails it and so does any other.
    assert sorted(capability.removeprefix("CAP_") for capability in added) == [
        "CHOWN",
        "SETGID",
        "SETUID",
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
    # An anonymous volume the image itself declares is a volume, never a host path.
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


@pytest.fixture(scope="session")
def fixture_images() -> Iterator[FixtureImages]:
    client = docker.from_env()
    registry, endpoint = start_registry(client)
    try:
        yield build_fixtures(client, endpoint)
    finally:
        registry.remove(force=True, v=True)


@pytest.fixture
def made(docker_client: DockerClient) -> Iterator[list[str]]:
    """Instance ids a test deployed, removed at its end however it went."""
    ids: list[str] = []
    yield ids
    for instance_id in ids:
        _remove_everything_of(docker_client, instance_id)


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
        200,
        '{"team_id": "red"}',
    )
    marker = _http(docker_client, _held(held, "game"), "GET", "http://companion:8080/marker/red")
    assert marker == (200, "marked:red")
    # Each credential opens only its own door.
    peer = _token(body, "peer_token") or ""
    assert _http(docker_client, management, "POST", provision, peer, team) == (401, "{}")
    assert _http(docker_client, management, "POST", provision, "", team) == (401, "{}")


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


def _volume_lifecycle(client: DockerClient, since: float) -> dict[str, list[str]]:
    """What the event log says happened to each volume since a moment: anonymous volumes carry
    no label, so they are found by when they appeared."""
    seen: dict[str, list[str]] = {}
    events = client.events(
        since=since, until=int(time.time()) + 1, decode=True, filters={"type": ["volume"]}
    )
    for event in events:
        seen.setdefault(event["Actor"]["ID"], []).append(event["Action"])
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
    # The failing fixture declares an anonymous volume. It was made with its container, and it
    # went with it.
    volumes = _volume_lifecycle(docker_client, started)
    assert volumes, "no volume was created, so none could be left behind"
    for volume, actions in volumes.items():
        assert "destroy" in actions, f"volume {volume} was left behind: {actions}"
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
    driver = DockerDriver(lambda: docker_client, peers=nobody, settle_seconds=0.5)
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
