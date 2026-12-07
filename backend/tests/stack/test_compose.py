"""The shape of the stack `compose.yaml` declares, and of the development overlay
`compose.dev.yaml` (M3-Task-Plan.md Task 5 Step 2).

Every assertion reads the configuration `docker compose config` resolves, never the YAML text:
interpolation, the `:?` guards, the YAML anchors and the merge of the two files are Compose's
semantics, and a parser of our own standing in for them would test itself (the
harness-stands-in standard). `docker compose config` needs the Docker CLI and no daemon; a
missing CLI fails these tests rather than skipping them.

The callback ingress's routing is bound against the running container in
test_callback_ingress.py; the stack up, the ledger and the management-network port scan are
Step 4's.
"""

import ipaddress
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from .compose_cli import COMPOSE_FILE, DEV_COMPOSE_FILE, REPO, REQUIRED, compose

BACKEND_DOCKERFILE = REPO / "backend" / "Dockerfile"
INGRESS_CONFIG = REPO / "callback-ingress" / "default.conf"
DOCKER_SOCKET = "/var/run/docker.sock"
BOTH_FILES = (COMPOSE_FILE, DEV_COMPOSE_FILE)

# ADR-0021, the component ledger: seven always-on services.
LEDGER = {"traefik", "frontend", "backend", "worker", "agent", "db", "callback-ingress"}
# Beside the ledger, and not always-on: the migrations run once, before the API and the worker.
ONE_SHOT = {"migrate"}

# ADR-0021, the trust zones, as networks. The API is on no network but these three and on no
# management network (those are per-instance, and the agent joins the worker alone to them);
# PostgreSQL is on the control plane only; the agent is on no game-facing network.
NETWORKS = {
    "traefik": {"edge"},
    "frontend": {"edge"},
    "backend": {"edge", "control-plane", "callback-upstream"},
    "worker": {"control-plane"},
    "migrate": {"control-plane"},
    "agent": {"control-plane"},
    "db": {"control-plane"},
    "callback-ingress": {"callback-upstream"},
}
ZONES = {"edge", "control-plane", "callback-upstream"}
# The development overlay's one addition to the zones: a network PostgreSQL's host port is
# published through, because a port published on an internal network reaches nothing.
DEV_HOST = "dev-host"


def config(*, files: tuple[Path, ...] = (COMPOSE_FILE,), **overrides: str) -> dict[str, Any]:
    result = compose("config", "--format", "json", env={**REQUIRED, **overrides}, files=files)
    return json.loads(result.stdout)


@pytest.fixture(scope="module")
def stack() -> dict[str, Any]:
    return config()


@pytest.fixture(scope="module")
def dev_stack() -> dict[str, Any]:
    return config(files=BOTH_FILES)


def service(stack: dict[str, Any], name: str) -> dict[str, Any]:
    return stack["services"][name]


def environment(stack: dict[str, Any], name: str) -> dict[str, str]:
    return service(stack, name).get("environment") or {}


def published(stack: dict[str, Any]) -> dict[str, list[tuple[str, str, int]]]:
    """Each publishing service's ports as (host address, host port, container port)."""
    return {
        name: [(p.get("host_ip", ""), p["published"], p["target"]) for p in svc["ports"]]
        for name, svc in stack["services"].items()
        if svc.get("ports")
    }


def proxy_static_ports(stack: dict[str, Any]) -> list[int]:
    value = environment(stack, "agent")["GF_AGENT_PROXY_STATIC_PORTS"]
    return [int(part) for part in value.split(",")]


# --- the ledger and the zones -------------------------------------------------------------


def test_the_stack_is_the_ledger_and_the_one_shot_migration(stack: dict[str, Any]) -> None:
    assert set(stack["services"]) == LEDGER | ONE_SHOT


def test_the_development_overlay_adds_no_service(dev_stack: dict[str, Any]) -> None:
    assert set(dev_stack["services"]) == LEDGER | ONE_SHOT


@pytest.mark.parametrize("name", sorted(NETWORKS))
def test_each_service_is_on_exactly_its_zone_networks(stack: dict[str, Any], name: str) -> None:
    assert set(service(stack, name).get("networks") or {}) == NETWORKS[name]


def test_the_stack_declares_exactly_the_zone_networks(stack: dict[str, Any]) -> None:
    # No `default` network: a service declaring none would land on one shared with every
    # other such service, which is the zone table's opposite.
    assert set(stack["networks"]) == ZONES


def test_only_the_edge_is_not_internal(stack: dict[str, Any]) -> None:
    # The control plane and the ingress's upstream reach nothing outside the stack; the ingress's
    # only other networks are the per-instance callback networks, all internal, so the games'
    # one egress destination has no route out itself. The edge publishes Traefik's ports, which
    # an internal network cannot.
    internal = {name for name, net in stack["networks"].items() if net.get("internal")}
    assert internal == {"control-plane", "callback-upstream"}


@pytest.mark.parametrize("name", sorted(NETWORKS))
def test_development_moves_only_postgresql_onto_a_published_network(
    dev_stack: dict[str, Any], name: str
) -> None:
    expected = NETWORKS[name] | ({DEV_HOST} if name == "db" else set())
    assert set(service(dev_stack, name).get("networks") or {}) == expected


def test_the_development_network_is_not_internal(dev_stack: dict[str, Any]) -> None:
    assert set(dev_stack["networks"]) == ZONES | {DEV_HOST}
    assert not dev_stack["networks"][DEV_HOST].get("internal")
    assert dev_stack["networks"]["control-plane"].get("internal") is True


# --- publication ----------------------------------------------------------------------------


def test_production_publishes_traefik_alone_on_its_static_ports(stack: dict[str, Any]) -> None:
    # The edge is the installation's one way in. Traefik's ports are the agent's static ports
    # (contract §5.6), each published as itself.
    ports = proxy_static_ports(stack)
    assert published(stack) == {"traefik": [("", str(port), port) for port in ports]}


def test_development_publishes_the_host_side_ports(
    stack: dict[str, Any], dev_stack: dict[str, Any]
) -> None:
    assert published(dev_stack) == {
        "db": [("127.0.0.1", "5432", 5432)],
        "backend": [("", "8000", 8000)],
        "frontend": [("", "5173", 8080)],
        "traefik": published(stack)["traefik"],
    }


def test_the_development_ports_follow_their_variables() -> None:
    # A second source value: the defaults above are the variables', not constants.
    ports = published(
        config(
            files=BOTH_FILES,
            POSTGRES_BIND_ADDRESS="127.0.0.2",
            POSTGRES_PORT="55432",
            BACKEND_PORT="58000",
            FRONTEND_PORT="55173",
        )
    )
    assert ports["db"] == [("127.0.0.2", "55432", 5432)]
    assert ports["backend"] == [("", "58000", 8000)]
    assert ports["frontend"] == [("", "55173", 8080)]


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
    ports = proxy_static_ports(stack)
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


# --- the backend image: API, worker, migrations ---------------------------------------------


@pytest.mark.parametrize("name", ["backend", "worker", "migrate"])
def test_the_backend_image_runs_its_production_target(stack: dict[str, Any], name: str) -> None:
    # ADR-0021: one image, three start commands, separate containers — the shipped image.
    svc, backend = service(stack, name), service(stack, "backend")
    assert svc["build"]["target"] == "prod"
    assert svc["build"] == backend["build"]
    assert svc["image"] == backend["image"]


@pytest.mark.parametrize("name", ["backend", "worker", "migrate"])
def test_the_backend_image_runs_from_its_own_code(stack: dict[str, Any], name: str) -> None:
    # The production image carries its source and its migrations; a bind mount from the
    # checkout would run whatever the working tree holds instead.
    binds = [v for v in service(stack, name).get("volumes") or [] if v["type"] == "bind"]
    assert binds == []


def test_the_api_runs_the_image_command(stack: dict[str, Any]) -> None:
    # The prod stage's CMD: uvicorn without --reload. An override here is how a dev server
    # would reach production.
    assert service(stack, "backend").get("command") is None


def test_the_worker_runs_the_job_loop(stack: dict[str, Any]) -> None:
    assert service(stack, "worker")["command"] == ["python", "-m", "gameframework.worker"]


def test_the_migrations_run_once_before_the_api_and_the_worker(stack: dict[str, Any]) -> None:
    migrate = service(stack, "migrate")
    assert migrate["command"] == ["alembic", "upgrade", "head"]
    assert migrate.get("restart", "no") == "no"
    assert migrate["depends_on"]["db"]["condition"] == "service_healthy"
    for name in ("backend", "worker"):
        dependency = service(stack, name)["depends_on"]["migrate"]
        assert dependency["condition"] == "service_completed_successfully", name


@pytest.mark.parametrize("name", ["worker", "migrate"])
def test_each_backend_process_carries_every_setting_the_api_does(
    stack: dict[str, Any], name: str
) -> None:
    # Task 2: the worker builds the same `Settings` as the API, and so does alembic's env.py —
    # a setting the API is given and they are not fails them at boot. Bound as a whole, so a
    # setting added to the API tomorrow fails here.
    backend = {k: v for k, v in environment(stack, "backend").items() if k.startswith("GF_")}
    other = {k: v for k, v in environment(stack, name).items() if k.startswith("GF_")}
    assert other == backend


# --- the callback ingress -------------------------------------------------------------------


def test_the_ingress_runs_the_repository_configuration_read_only(stack: dict[str, Any]) -> None:
    volumes = service(stack, "callback-ingress").get("volumes") or []
    binds = [v for v in volumes if v["type"] == "bind"]
    assert [(v["source"], v["target"], v.get("read_only")) for v in binds] == [
        (str(INGRESS_CONFIG), "/etc/nginx/conf.d/default.conf", True)
    ]
    assert INGRESS_CONFIG.is_file()


def test_the_ingress_defines_a_healthcheck(stack: dict[str, Any]) -> None:
    # Contract §6: the agent reports the ingress's health from the runtime's healthcheck status,
    # `none` without one — and the preflight's callback check reads it.
    healthcheck = service(stack, "callback-ingress").get("healthcheck") or {}
    assert not healthcheck.get("disable")
    assert healthcheck.get("test", [""])[0] in ("CMD", "CMD-SHELL")


def test_the_ingress_may_bind_port_80_unprivileged(stack: dict[str, Any]) -> None:
    # The games' callback URL is http://callback.<event_domain>/... (api-surface.md §2.9): port
    # 80, from an image that runs as an unprivileged user. Stated, not left to a daemon default.
    sysctls = service(stack, "callback-ingress").get("sysctls")
    assert sysctls == {"net.ipv4.ip_unprivileged_port_start": "0"}


# --- the guards -----------------------------------------------------------------------------


@pytest.mark.parametrize("variable", sorted(REQUIRED))
def test_a_required_variable_refuses_the_stack_by_name(variable: str) -> None:
    env = {k: v for k, v in REQUIRED.items() if k != variable}
    result = compose("config", env=env, check=False)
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


def test_the_image_declares_its_data_directory_a_volume() -> None:
    # A run without Compose still keeps the signing key off the container's writable layer.
    volumes = re.findall(r"^VOLUME (\S+)$", BACKEND_DOCKERFILE.read_text(), re.MULTILINE)
    assert volumes == [_image_data_dir()]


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
    assert service(stack, "frontend")["build"]["target"] == "prod"
