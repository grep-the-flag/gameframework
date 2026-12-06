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
import json
import secrets
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import docker
import pytest
from docker import DockerClient
from docker.errors import NotFound
from docker.models.containers import Container
from docker.models.networks import Network

from gfagent.api.errors import ProblemError
from gfagent.commands import DeployInstanceRequest
from gfagent.driver_docker import DockerDriver
from gfagent.responses import DeployInstanceResponse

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
        network.remove()


@pytest.fixture(scope="module")
def docker_client() -> DockerClient:
    # No guard and no skip: with no daemon this raises, and the test fails with it.
    client = docker.from_env()
    client.ping()
    return client


@pytest.fixture(scope="module")
def deployed(docker_client: DockerClient) -> Iterator[dict[str, Deployed]]:
    for image in IMAGE_DIGESTS:
        try:
            docker_client.images.get(image)
        except NotFound:
            docker_client.images.pull(image)
    driver = DockerDriver(lambda: docker_client)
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
    docker_client: DockerClient, deployed: dict[str, Deployed], name: str, kind: str
) -> None:
    # Exactly: a member beyond the instance's own containers is the agent, or anyone else.
    network = _held(_instance_networks(docker_client, deployed[name].instance_id), kind)
    assert _members(network) == {_handle(BODIES[name], role) for role in NETWORKS[name][kind]}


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
    docker_client: DockerClient, deployed: dict[str, Deployed]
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
        asyncio.run(DockerDriver(lambda: docker_client).execute("deploy_instance", request))
    assert (refused.value.status, refused.value.code) == (422, "image_not_present")
    # Nothing was created, and nothing was pulled in its place.
    label: Filters = {"label": f"gf.instance={body['instance_id']}"}
    assert docker_client.containers.list(all=True, filters=label) == []
    assert docker_client.networks.list(filters=label) == []
