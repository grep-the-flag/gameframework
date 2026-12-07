"""The shape of the stack `compose.yaml` declares (M3-Task-Plan.md Task 5 Step 2).

Every assertion reads the configuration `docker compose config` resolves, never the YAML text:
interpolation, the `:?` guards and the YAML anchors are Compose's semantics, and a parser of
our own standing in for them would test itself (the harness-stands-in standard). The
environment is controlled completely — an empty `--env-file` keeps a developer's `.env` out,
and the subprocess inherits none of the `GF_*` values `conftest.py` sets — so a variable is
present only because a test supplied it. `docker compose config` needs the Docker CLI and no
daemon; a missing CLI fails these tests rather than skipping them.

The live half — the stack up, the ledger, the management-network port scan — is Step 4's.
"""

import ipaddress
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

REPO = Path(__file__).resolve().parents[3]
COMPOSE_FILE = REPO / "compose.yaml"
BACKEND_DOCKERFILE = REPO / "backend" / "Dockerfile"
DOCKER_SOCKET = "/var/run/docker.sock"

# Every variable the stack refuses to start without, each with a value of its form.
REQUIRED = {
    "GF_FRONTEND_ORIGIN": "https://app.event.test",
    "GF_COOKIE_DOMAIN": "event.test",
    "GF_PLAYER_TCP_HOST": "tcp.event.test",
    "GF_EVENT_DOMAIN": "event.test",
    "GF_TCP_PORT_RANGE": "20000-20099",
    "GF_AGENT_SECRET": "s" * 40,
    "DOCKER_SOCKET_GID": "991",
}

# ADR-0021, the component ledger: seven always-on services, and nothing else in the file.
LEDGER = {"traefik", "frontend", "backend", "worker", "agent", "db", "callback-ingress"}

# ADR-0021, the trust zones, as networks. The API is on no network but these three and on no
# management network (those are per-instance, and the agent joins the worker alone to them);
# PostgreSQL is on the control plane only; the agent is on no game-facing network.
NETWORKS = {
    "traefik": {"edge"},
    "frontend": {"edge"},
    "backend": {"edge", "control-plane", "callback-upstream"},
    "worker": {"control-plane"},
    "agent": {"control-plane"},
    "db": {"control-plane"},
    "callback-ingress": {"callback-upstream"},
}


def compose_config(env: dict[str, str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    clean = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/"), **env}
    return subprocess.run(
        [
            "docker",
            "compose",
            "--project-directory",
            str(REPO),
            "-f",
            str(COMPOSE_FILE),
            "--env-file",
            os.devnull,
            "config",
            "--format",
            "json",
        ],
        env=clean,
        capture_output=True,
        text=True,
        check=check,
    )


def config(**overrides: str) -> dict[str, Any]:
    return json.loads(compose_config({**REQUIRED, **overrides}).stdout)


@pytest.fixture(scope="module")
def stack() -> dict[str, Any]:
    return config()


def service(stack: dict[str, Any], name: str) -> dict[str, Any]:
    return stack["services"][name]


def environment(stack: dict[str, Any], name: str) -> dict[str, str]:
    return service(stack, name).get("environment") or {}


# --- the ledger and the zones -------------------------------------------------------------


def test_the_stack_is_the_seven_services_of_the_ledger(stack: dict[str, Any]) -> None:
    assert set(stack["services"]) == LEDGER


@pytest.mark.parametrize("name", sorted(NETWORKS))
def test_each_service_is_on_exactly_its_zone_networks(stack: dict[str, Any], name: str) -> None:
    assert set(service(stack, name).get("networks") or {}) == NETWORKS[name]


def test_the_stack_declares_exactly_the_zone_networks(stack: dict[str, Any]) -> None:
    # No `default` network: a service declaring none would land on one shared with every
    # other such service, which is the zone table's opposite.
    assert set(stack["networks"]) == {"edge", "control-plane", "callback-upstream"}


def test_the_callback_upstream_is_internal_and_the_edge_is_not(stack: dict[str, Any]) -> None:
    # The ingress's only other networks are the per-instance callback networks, all internal, so
    # with this one internal too the games' one egress destination has no route out itself.
    # The edge publishes the installation's ports, which an internal network cannot.
    assert stack["networks"]["callback-upstream"].get("internal") is True
    assert not stack["networks"]["edge"].get("internal")


# --- the Docker socket ----------------------------------------------------------------------


def _mounts_docker_socket(svc: dict[str, Any]) -> bool:
    return any(volume.get("source") == DOCKER_SOCKET for volume in svc.get("volumes") or [])


def test_only_the_agent_holds_the_docker_socket(stack: dict[str, Any]) -> None:
    # ADR-0021: the agent is the sole holder of Docker access — the API holds none in any
    # environment, and neither does Traefik (ADR-0008).
    holders = {name for name, svc in stack["services"].items() if _mounts_docker_socket(svc)}
    assert holders == {"agent"}


def test_the_agent_reaches_the_socket_through_its_group_and_nothing_more(
    stack: dict[str, Any],
) -> None:
    agent = service(stack, "agent")
    assert agent["user"] == "10001:10001"
    assert agent["group_add"] == [REQUIRED["DOCKER_SOCKET_GID"]]
    assert not agent.get("privileged")
    assert agent["cap_drop"] == ["ALL"]
    assert agent["security_opt"] == ["no-new-privileges:true"]


def test_the_socket_group_follows_the_variable() -> None:
    # A second source value: the group is derived from the variable, not a constant that happens
    # to equal the first case's.
    assert service(config(DOCKER_SOCKET_GID="0"), "agent")["group_add"] == ["0"]


# --- the agent ------------------------------------------------------------------------------


def test_the_agent_listens_on_its_fixed_control_plane_address(stack: dict[str, Any]) -> None:
    # Contract §1 and §11: a specific address, never every interface — and the one the stack
    # gives the agent, so the listener and the network agree by construction.
    address = service(stack, "agent")["networks"]["control-plane"]["ipv4_address"]
    subnets = [
        ipaddress.ip_network(entry["subnet"])
        for entry in stack["networks"]["control-plane"]["ipam"]["config"]
    ]
    assert environment(stack, "agent")["GF_AGENT_LISTEN_HOST"] == address
    assert not ipaddress.ip_address(address).is_unspecified
    assert any(ipaddress.ip_address(address) in subnet for subnet in subnets)


@pytest.mark.parametrize(
    ("setting", "peer"),
    [
        ("GF_AGENT_PEER_WORKER", "worker"),
        ("GF_AGENT_PEER_INGRESS", "callback-ingress"),
        ("GF_AGENT_PEER_PROXY", "traefik"),
    ],
)
def test_each_peer_names_its_service_container(
    stack: dict[str, Any], setting: str, peer: str
) -> None:
    # Contract §11: the peers by container name. The worker setting naming the worker — never
    # the API — is what keeps the API off every management network the agent creates.
    assert environment(stack, "agent")[setting] == service(stack, peer)["container_name"]


def test_the_agent_declares_its_proxy_static_ports(stack: dict[str, Any]) -> None:
    value = environment(stack, "agent")["GF_AGENT_PROXY_STATIC_PORTS"]
    ports = [int(part) for part in value.split(",")]
    assert ports and all(1 <= port <= 65535 for port in ports)


@pytest.mark.parametrize("name", ["backend", "worker"])
def test_the_api_and_the_worker_reach_the_agent(stack: dict[str, Any], name: str) -> None:
    url = urlsplit(environment(stack, name)["GF_AGENT_URL"])
    assert url.scheme == "http"
    assert url.hostname == "agent"
    assert "control-plane" in service(stack, name)["networks"]


@pytest.mark.parametrize("secret", ["a" * 40, "b" * 48])
def test_one_agent_secret_reaches_all_three_holders(secret: str) -> None:
    # Two values, so the three are bound to the variable and not to each other by coincidence.
    stack = config(GF_AGENT_SECRET=secret)
    for name in ("agent", "backend", "worker"):
        assert environment(stack, name)["GF_AGENT_SECRET"] == secret, name


# --- the worker -----------------------------------------------------------------------------


def test_the_worker_runs_the_backend_image(stack: dict[str, Any]) -> None:
    # ADR-0021: one image, a different start command, a separate container.
    worker, backend = service(stack, "worker"), service(stack, "backend")
    assert worker["image"] == backend["image"]
    assert worker["build"] == backend["build"]
    assert worker["command"][-3:] == ["python", "-m", "gameframework.worker"]


def test_the_worker_carries_every_setting_the_api_does(stack: dict[str, Any]) -> None:
    # Task 2: the worker builds the same `Settings` as the API, so a setting the API is given and
    # the worker is not fails the worker at boot. Bound as a whole, so a setting added to the API
    # tomorrow fails here.
    backend = {k: v for k, v in environment(stack, "backend").items() if k.startswith("GF_")}
    worker = {k: v for k, v in environment(stack, "worker").items() if k.startswith("GF_")}
    assert worker == backend


def test_the_worker_publishes_nothing(stack: dict[str, Any]) -> None:
    assert not service(stack, "worker").get("ports")


# --- the guards -----------------------------------------------------------------------------


@pytest.mark.parametrize("variable", sorted(REQUIRED))
def test_a_required_variable_refuses_the_stack_by_name(variable: str) -> None:
    env = {k: v for k, v in REQUIRED.items() if k != variable}
    result = compose_config(env, check=False)
    assert result.returncode != 0
    assert f"required variable {variable} is missing" in result.stderr


def test_the_vault_key_is_optional_and_blank_when_absent(stack: dict[str, Any]) -> None:
    # `:-`: the backend reads a blank key as an absent one (M2 Task 17).
    for name in ("backend", "worker"):
        assert environment(stack, name)["GF_VAULT_KEY"] == "", name


# --- GF_DATA_DIR -----------------------------------------------------------------------------


def _image_data_dir() -> str:
    found = re.findall(r"^ENV GF_DATA_DIR=(\S+)$", BACKEND_DOCKERFILE.read_text(), re.MULTILINE)
    assert len(found) == 1, found
    return found[0]


def test_the_data_volume_is_mounted_at_the_path_the_image_fixes(stack: dict[str, Any]) -> None:
    volumes = service(stack, "backend")["volumes"]
    appdata = [volume for volume in volumes if volume.get("source") == "appdata"]
    assert [volume["target"] for volume in appdata] == [_image_data_dir()]


@pytest.mark.parametrize("host_value", [None, "/Users/someone/gameframework-data"])
def test_gf_data_dir_governs_no_container(host_value: str | None) -> None:
    # The Backlog's double-duty fix: the variable is for runs outside a container. Set or not, it
    # reaches no container's environment and moves no mount.
    stack = config() if host_value is None else config(GF_DATA_DIR=host_value)
    for name, svc in stack["services"].items():
        assert "GF_DATA_DIR" not in (svc.get("environment") or {}), name
    targets = [volume["target"] for volume in service(stack, "backend")["volumes"]]
    assert _image_data_dir() in targets
    if host_value is not None:
        assert host_value not in targets


# --- images ---------------------------------------------------------------------------------


def test_every_pulled_image_is_pinned_by_digest(stack: dict[str, Any]) -> None:
    pulled = {name: svc["image"] for name, svc in stack["services"].items() if "build" not in svc}
    assert pulled  # db, traefik and the callback ingress are pulled
    for name, image in pulled.items():
        assert re.search(r"@sha256:[0-9a-f]{64}$", image), name


def test_the_frontend_is_its_own_nginx(stack: dict[str, Any]) -> None:
    # ADR-0021: the React build served by its own nginx — the Dockerfile's `prod` stage.
    frontend = service(stack, "frontend")
    assert frontend["build"]["target"] == "prod"
    assert [port["target"] for port in frontend.get("ports") or []] == [8080]
