"""The shape of the stack `compose.yaml` declares, and of the development overlay
`compose.dev.yaml` (M3-Task-Plan.md Task 5 Step 2).

Every assertion reads the configuration `docker compose config` resolves, never the YAML text:
interpolation, the `:?` guards, the YAML anchors and the merge of the two files are Compose's
semantics, and a parser of our own standing in for them would test itself (the
harness-stands-in standard). `docker compose config` needs the Docker CLI and no daemon; a
missing CLI fails these tests rather than skipping them.

The callback ingress's routing is bound against the running container in
test_callback_ingress.py, and the edge proxy's health and the agent's recreation of it in
test_edge_proxy.py; the stack up, the ledger and the management-network port scan in
tests/integration/test_stack.py (Step 4, H4). Those three run under the `integration` marker, in
CI's integration job; this module needs no daemon and runs in backend-test.
"""

import ipaddress
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import yaml

from gameframework.services import proxy_config
from gameframework.services.proxy_config import TRAEFIK_PLUGIN

from .compose_cli import (
    COMPOSE_FILE,
    DEV_COMPOSE_FILE,
    DOCKER_SOCKET,
    HEALTHCHECKED,
    LEDGER,
    ONE_SHOT,
    REPO,
    REQUIRED,
    compose,
)

BACKEND_DOCKERFILE = REPO / "backend" / "Dockerfile"
FRONTEND_DOCKERFILE = REPO / "frontend" / "Dockerfile"
INGRESS_CONFIG = REPO / "callback-ingress" / "default.conf"
PLUGIN_DIR = REPO / "deploy" / "traefik-plugin"
BOTH_FILES = (COMPOSE_FILE, DEV_COMPOSE_FILE)

# ADR-0021, the trust zones, as networks. The API is on no network but these three and on no
# management network (those are per-instance, and the agent joins the worker alone to them);
# PostgreSQL is on the control plane only; the agent is on no game-facing network.
NETWORKS = {
    "traefik": {"edge", "proxy-probe"},
    "frontend": {"edge"},
    "backend": {"edge", "control-plane", "callback-upstream"},
    "worker": {"control-plane"},
    "migrate": {"control-plane"},
    "agent": {"control-plane", "proxy-probe"},
    "db": {"control-plane"},
    "callback-ingress": {"callback-upstream"},
}
# Contract §5.6: the agent reaches the proxy for its ping and its connect probes over a network of
# their own, beside the zones.
PROBE = "proxy-probe"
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


def web_ports(stack: dict[str, Any]) -> list[int]:
    """The static entrypoints players reach: all of them but the one the ping answers on."""
    ping = environment(stack, "agent").get("GF_AGENT_PROXY_PING_PORT")
    web = [port for port in proxy_static_ports(stack) if str(port) != ping]
    assert web
    return web


# --- the ledger and the zones -------------------------------------------------------------


def test_the_stack_is_the_ledger_and_the_one_shot_migration(stack: dict[str, Any]) -> None:
    assert set(stack["services"]) == LEDGER | ONE_SHOT


def test_the_development_overlay_adds_no_service(dev_stack: dict[str, Any]) -> None:
    assert set(dev_stack["services"]) == LEDGER | ONE_SHOT


def _healthchecked(stack: dict[str, Any]) -> set[str]:
    return {
        name
        for name, svc in stack["services"].items()
        if (svc.get("healthcheck") or {}).get("test") and not svc["healthcheck"].get("disable")
    }


def test_every_always_on_service_but_the_worker_has_a_healthcheck(stack: dict[str, Any]) -> None:
    assert _healthchecked(stack) == HEALTHCHECKED


def test_the_development_overlay_keeps_every_healthcheck(dev_stack: dict[str, Any]) -> None:
    assert _healthchecked(dev_stack) == HEALTHCHECKED


def test_the_development_frontend_is_checked_on_its_dev_server(
    stack: dict[str, Any], dev_stack: dict[str, Any]
) -> None:
    # The dev stage's server answers on the production port too (Q12), but it is Vite and not
    # nginx, and the dev image carries wget, not curl: the production check would fail there.
    prod, dev = service(stack, "frontend"), service(dev_stack, "frontend")
    assert prod["healthcheck"]["test"][:2] == ["CMD", "curl"]
    assert dev["healthcheck"]["test"][:2] == ["CMD", "wget"]
    assert "http://127.0.0.1:8080/" in prod["healthcheck"]["test"]
    assert "http://127.0.0.1:8080/" in dev["healthcheck"]["test"]


def test_the_agents_healthcheck_asks_the_address_it_listens_on(stack: dict[str, Any]) -> None:
    # The agent listens on one specific address (contract §11): a check on loopback would never
    # answer. The check reads the same setting the listener does.
    test = " ".join(service(stack, "agent")["healthcheck"]["test"])
    assert "os.environ['GF_AGENT_LISTEN_HOST']" in test
    assert "127.0.0.1" not in test


@pytest.mark.parametrize("name", sorted(NETWORKS))
def test_each_service_is_on_exactly_its_zone_networks(stack: dict[str, Any], name: str) -> None:
    assert set(service(stack, name).get("networks") or {}) == NETWORKS[name]


def test_the_stack_declares_exactly_the_zone_networks(stack: dict[str, Any]) -> None:
    # No `default` network: a service declaring none would land on one shared with every
    # other such service, which is the zone table's opposite.
    assert set(stack["networks"]) == ZONES | {PROBE}


def test_only_the_edge_is_not_internal(stack: dict[str, Any]) -> None:
    # The control plane and the ingress's upstream reach nothing outside the stack; the ingress's
    # only other networks are the per-instance callback networks, all internal, so the games'
    # one egress destination has no route out itself. The edge publishes Traefik's ports, which
    # an internal network cannot.
    internal = {name for name, net in stack["networks"].items() if net.get("internal")}
    assert internal == {"control-plane", "callback-upstream", PROBE}


@pytest.mark.parametrize("name", sorted(NETWORKS))
def test_development_moves_only_postgresql_onto_a_published_network(
    dev_stack: dict[str, Any], name: str
) -> None:
    expected = NETWORKS[name] | ({DEV_HOST} if name == "db" else set())
    assert set(service(dev_stack, name).get("networks") or {}) == expected


def test_the_development_network_is_not_internal(dev_stack: dict[str, Any]) -> None:
    assert set(dev_stack["networks"]) == ZONES | {PROBE, DEV_HOST}
    assert not dev_stack["networks"][DEV_HOST].get("internal")
    assert dev_stack["networks"]["control-plane"].get("internal") is True


# --- publication ----------------------------------------------------------------------------


def test_production_publishes_traefik_alone_on_its_web_entrypoints(stack: dict[str, Any]) -> None:
    # The edge is the installation's one way in: Traefik's static entrypoints, each published as
    # itself, except the one its ping answers on, which the agent reaches over the probe network
    # and nothing reaches from the host.
    assert published(stack) == {"traefik": [("", str(port), port) for port in web_ports(stack)]}


def test_development_publishes_the_host_side_ports(
    stack: dict[str, Any], dev_stack: dict[str, Any]
) -> None:
    # The frontend's host port reaches the Vite dev server the dev stage runs, on the port the
    # edge's upstream names (Q12).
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


# --- the development servers ----------------------------------------------------------------

DEV_SERVERS = {
    "backend": (BACKEND_DOCKERFILE, REPO / "backend" / "src"),
    "frontend": (FRONTEND_DOCKERFILE, REPO / "frontend" / "src"),
}


def _stage_command(dockerfile: Path, stage: str) -> list[str]:
    """The CMD of one stage of a Dockerfile, in its exec form."""
    stages = re.split(r"^FROM \S+ AS (\S+)$", dockerfile.read_text(), flags=re.MULTILINE)
    body = dict(zip(stages[1::2], stages[2::2], strict=True))[stage]
    commands = re.findall(r"^CMD (\[.*\])$", body, re.MULTILINE)
    assert len(commands) == 1, commands
    return json.loads(commands[0])


@pytest.mark.parametrize("name", sorted(DEV_SERVERS))
def test_development_runs_the_api_and_the_frontend_from_their_dev_stages(
    dev_stack: dict[str, Any], name: str
) -> None:
    svc = service(dev_stack, name)
    assert svc["build"]["target"] == "dev"
    if name == "backend":
        # The dev stage's own command is the dev server: no override in the overlay.
        assert svc.get("command") is None


def test_the_development_frontend_serves_where_the_edges_upstream_looks(
    dev_stack: dict[str, Any],
) -> None:
    # Q12: the edge's frontend upstream is fixed, `http://frontend:8080` (proxy_config.py), so the
    # development overlay runs Vite on that port, and a developer's browser reaches the app through
    # the edge, the same origin as in every composition. Not on 5173, which no edge reaches.
    upstream = urlsplit(proxy_config._FRONTEND_URL)  # pyright: ignore[reportPrivateUsage]
    assert (upstream.hostname, upstream.port) == ("frontend", 8080)
    svc = service(dev_stack, "frontend")
    assert svc["command"] == ["npm", "run", "dev", "--", "--host", "--port", "8080", "--strictPort"]
    assert _stage_command(FRONTEND_DOCKERFILE, "dev")[:3] == ["npm", "run", "dev"]
    assert [port["target"] for port in svc["ports"]] == [upstream.port]


def vite_allows(entries: list[str], hostname: str) -> bool:
    """Vite's own rule (`isHostAllowedInternal`, vite/dist/node/chunks/node.js): an entry is the
    host, or starts with a dot and is the host without it or a suffix of it."""
    return any(
        entry == hostname
        or (entry.startswith(".") and (entry[1:] == hostname or hostname.endswith(entry)))
        for entry in entries
    )


@pytest.mark.parametrize(
    ("domain", "host"),
    [
        ("ctf.event.test", "app.ctf.event.test"),
        # The backend accepts a leading dot and normalizes it (services/sessions.py): so does this.
        (".ctf.event.test", "app.ctf.event.test"),
        ("events.example.org", "app.events.example.org"),
        (".events.example.org", "app.events.example.org"),
    ],
)
def test_the_development_frontend_allows_the_frameworks_host(domain: str, host: str) -> None:
    # Vite answers a Host header it was not told with a 403 (measured, Q12). The framework's host
    # sits under the cookie domain, which a session's cookies need: that domain and its subdomains,
    # whichever way the domain is spelled; and a host outside it stays refused (the control).
    svc = service(config(files=BOTH_FILES, GF_COOKIE_DOMAIN=domain), "frontend")
    entries = svc["environment"]["__VITE_ADDITIONAL_SERVER_ALLOWED_HOSTS"].split(",")
    assert vite_allows(entries, host)
    assert not vite_allows(entries, "app.other.test")


def test_the_dev_stages_reload() -> None:
    # uvicorn's --reload, and Vite's dev server, which reloads by default (`npm run dev` = vite).
    assert "--reload" in _stage_command(BACKEND_DOCKERFILE, "dev")
    assert _stage_command(FRONTEND_DOCKERFILE, "dev")[:3] == ["npm", "run", "dev"]


@pytest.mark.parametrize("name", sorted(DEV_SERVERS))
def test_development_mounts_the_checkouts_source_into_the_dev_servers(
    dev_stack: dict[str, Any], name: str
) -> None:
    # The source a reload picks up is the working tree's, read-only: a dev server reads the
    # checkout and writes nothing into it.
    binds = [v for v in service(dev_stack, name).get("volumes") or [] if v["type"] == "bind"]
    assert [(v["source"], v["target"], v.get("read_only")) for v in binds] == [
        (str(DEV_SERVERS[name][1]), "/app/src", True)
    ]


@pytest.mark.parametrize("name", ["worker", "migrate"])
def test_development_keeps_the_worker_and_the_migrations_on_the_production_image(
    stack: dict[str, Any], dev_stack: dict[str, Any], name: str
) -> None:
    # The overlay takes the API and the frontend to their dev stages, and nothing else. The worker
    # builds nothing in either: it runs the migration's build.
    assert service(dev_stack, name).get("build") == service(stack, name).get("build")
    assert service(dev_stack, name)["image"] == service(stack, name)["image"]


def test_no_image_name_is_built_from_two_stages(dev_stack: dict[str, Any]) -> None:
    # The API's dev build and the worker's production build under one tag would leave whichever
    # built last running both.
    targets: dict[str, set[str]] = {}
    for svc in dev_stack["services"].values():
        if "build" in svc and "image" in svc:
            targets.setdefault(svc["image"], set()).add(svc["build"]["target"])
    assert all(len(stages) == 1 for stages in targets.values()), targets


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


@pytest.mark.parametrize("cidr", ["198.51.100.0/24", "2001:db8:7::/48"])
def test_the_player_network_reaches_every_backend_process(cidr: str) -> None:
    # M3 Task 6: the renderer's allowlist source (ADR-0008 rule 7). Two values, so the variable and
    # not a constant is what each process carries; its `:?` guard is
    # test_a_required_variable_refuses_the_stack_by_name's row.
    stack = config(GF_PLAYER_NETWORK_CIDR=cidr)
    for name in ("backend", "worker", "migrate"):
        assert environment(stack, name)["GF_PLAYER_NETWORK_CIDR"] == cidr, name


# --- M3 Task 20, item (e): the one peer the API trusts --------------------------------------------

# M3 Task 20, item (e): the edge network and the proxy's address on it, beside the control plane's
# 10.213.0.0/24. The production values, asserted here; the further Compose projects of
# test_edge_proxy.py and test_traefik_plugin.py override them with a free range.
EDGE_SUBNET = "10.213.1.0/24"
PROXY_EDGE_ADDRESS = "10.213.1.10"


def test_the_api_trusts_exactly_the_proxys_fixed_edge_address(stack: dict[str, Any]) -> None:
    # Item (e): the API trusts one peer, the proxy's fixed address on `edge`, as one /32 written in
    # the composition like GF_AGENT_URL — the stack's own address, not an operator's choice.
    # Settings reads the list as JSON. The frontend and the API are the only other members of
    # `edge`.
    assert stack["networks"]["edge"]["ipam"]["config"] == [{"subnet": EDGE_SUBNET}]
    assert service(stack, "traefik")["networks"]["edge"]["ipv4_address"] == PROXY_EDGE_ADDRESS
    for name in ("backend", "worker", "migrate"):
        trusted = json.loads(environment(stack, name)["GF_TRUSTED_PROXIES"])
        assert trusted == [f"{PROXY_EDGE_ADDRESS}/32"], name
    on_edge = {name for name, svc in stack["services"].items() if "edge" in svc["networks"]}
    assert on_edge == {"traefik", "frontend", "backend"}
    fixed = {
        name
        for name, svc in stack["services"].items()
        if (svc["networks"].get("edge") or {}).get("ipv4_address")
    }
    assert fixed == {"traefik"}


def test_the_development_overlay_keeps_the_trusted_peer(dev_stack: dict[str, Any]) -> None:
    # Item (e): the overlay's direct port to the API stays untrusted; nothing widens the set.
    trusted = json.loads(environment(dev_stack, "backend")["GF_TRUSTED_PROXIES"])
    assert trusted == [f"{PROXY_EDGE_ADDRESS}/32"]


# --- M3 Task 20, item (n): the instance networks' pool --------------------------------------------

RULED_POOL = "10.213.128.0/17"


@pytest.mark.parametrize("pool", [None, "10.99.0.0/16", "172.30.4.0/28"])
def test_one_instance_network_pool_reaches_the_backend_and_the_agent(pool: str | None) -> None:
    # M3 Task 20, item (n): one composition variable, read by the backend (its player-network check)
    # and the agent (the networks it creates and its check at start, under its own prefix: Daniel's
    # ruling, PR 2); its default when unset.
    stack = config() if pool is None else config(GF_INSTANCE_NETWORK_POOL=pool)
    expected = pool or RULED_POOL
    for name in ("backend", "worker", "migrate"):
        assert environment(stack, name)["GF_INSTANCE_NETWORK_POOL"] == expected, name
    assert environment(stack, "agent")["GF_AGENT_INSTANCE_NETWORK_POOL"] == expected


@pytest.mark.parametrize("cap", [None, "64"])
def test_the_tcp_connection_cap_reaches_the_backend(cap: str | None) -> None:
    # M3 Task 20, item (i): the API renders the cap into every TCP router; its default when unset.
    stack = config() if cap is None else config(GF_TCP_CONNECTIONS_PER_SOURCE=cap)
    for name in ("backend", "worker", "migrate"):
        assert environment(stack, name)["GF_TCP_CONNECTIONS_PER_SOURCE"] == (cap or "16"), name


@pytest.mark.parametrize(("value", "expected"), [(None, "1g"), ("", ""), ("512m", "512m")])
def test_the_disk_bound_reaches_the_agent_and_an_empty_value_stays_empty(
    value: str | None, expected: str
) -> None:
    # M3 Task 20, item (h): the composition's default is 1g, and an empty value switches
    # the bound off, so the composition keeps it empty rather than filling in the default.
    stack = config() if value is None else config(GF_AGENT_CONTAINER_DISK_LIMIT=value)
    assert environment(stack, "agent")["GF_AGENT_CONTAINER_DISK_LIMIT"] == expected


# --- M4 security gate, (n): the app's policy ------------------------------------------------------

RELAXED_POLICY = "GF_DEVELOPMENT_ONLY_RELAXED_CSP"


@pytest.mark.parametrize("named", [None, "true"])
def test_the_stack_alone_never_relaxes_the_apps_policy(named: str | None) -> None:
    # Every installation gets the full policy: compose.yaml hands the setting to no service, a
    # value in the operator's environment or .env included.
    stack = config() if named is None else config(GF_DEVELOPMENT_ONLY_RELAXED_CSP=named)
    holding = [
        name
        for name, svc in stack["services"].items()
        if RELAXED_POLICY in (svc.get("environment") or {})
    ]
    assert holding == []


def test_the_development_overlay_relaxes_the_apps_policy_for_the_api() -> None:
    # The dev server's inline script and injected styles; the API renders the edge's headers.
    developer = config(files=BOTH_FILES)
    assert environment(developer, "backend")[RELAXED_POLICY] == "true"


def test_the_development_overlay_switches_the_disk_bound_off() -> None:
    # M3 Task 20, item (h): a development daemon enforces no quota (Docker Desktop's store takes the
    # option and writes past it), and with a bound configured every preflight would fail.
    developer = config(files=BOTH_FILES, GF_AGENT_CONTAINER_DISK_LIMIT="1g")
    assert environment(developer, "agent")["GF_AGENT_CONTAINER_DISK_LIMIT"] == ""


def test_the_default_pool_holds_neither_the_control_plane_nor_the_edge(
    stack: dict[str, Any],
) -> None:
    pool = ipaddress.ip_network(RULED_POOL)
    for name in ("control-plane", "edge"):
        for entry in stack["networks"][name]["ipam"]["config"]:
            assert not ipaddress.ip_network(entry["subnet"]).overlaps(pool), name


# --- the edge proxy -------------------------------------------------------------------------

_ENTRYPOINT = re.compile(r"--entrypoints\.([\w-]+)\.address=:(\d+)", re.IGNORECASE)


def proxy_flags(stack: dict[str, Any]) -> list[str]:
    return service(stack, "traefik").get("command") or []


def proxy_entrypoints(stack: dict[str, Any]) -> dict[str, int]:
    found = [_ENTRYPOINT.fullmatch(flag) for flag in proxy_flags(stack)]
    return {match.group(1): int(match.group(2)) for match in found if match}


def test_the_proxys_static_configuration_is_its_command_line_alone(stack: dict[str, Any]) -> None:
    # Contract §5.6 and F7: the agent recreates the proxy with its TCP entrypoints as flags, and
    # Traefik reads one static source — with a flag given, a configuration file or TRAEFIK_*
    # variables are not read at all. So every static setting is a flag, and there is no file.
    traefik = service(stack, "traefik")
    assert proxy_flags(stack)
    assert all(flag.startswith("--") for flag in proxy_flags(stack))
    assert not traefik.get("volumes")
    assert not any(key.startswith("TRAEFIK_") for key in traefik.get("environment") or {})


def test_the_proxy_takes_its_routes_from_the_backend_alone(stack: dict[str, Any]) -> None:
    # ADR-0008/0021: providers.http polling /internal/traefik-config — no Docker provider, which
    # would need the socket, and no other provider beside it.
    providers = {
        flag.split(".")[1].split("=")[0].lower()
        for flag in proxy_flags(stack)
        if flag.lower().startswith("--providers.")
    }
    assert providers == {"http"}
    endpoint = [f for f in proxy_flags(stack) if f.lower().startswith("--providers.http.endpoint=")]
    assert endpoint == ["--providers.http.endpoint=http://backend:8000/internal/traefik-config"]
    assert "edge" in service(stack, "backend")["networks"]


def test_the_proxys_static_entrypoints_are_the_agents_static_ports(stack: dict[str, Any]) -> None:
    # Contract §5.6 and §11: `port_reserved` refuses a run's TCP port that one of the proxy's own
    # entrypoints binds — every one Traefik declares, so none can collide with a gf-tcp one.
    entrypoints = proxy_entrypoints(stack)
    assert not any(name.lower().startswith("gf-tcp-") for name in entrypoints)
    assert sorted(entrypoints.values()) == sorted(proxy_static_ports(stack))


def test_the_proxy_answers_its_ping_where_the_agent_pings_it(stack: dict[str, Any]) -> None:
    # Contract §5.6 step 2: the agent waits for the proxy's ping, on the port its configuration
    # names (§11), over the probe network.
    flags = [flag.lower() for flag in proxy_flags(stack)]
    assert "--ping=true" in flags
    assert "--ping.entrypoint=traefik" in flags
    ping = environment(stack, "agent").get("GF_AGENT_PROXY_PING_PORT")
    assert ping == str(proxy_entrypoints(stack).get("traefik"))


def test_the_proxy_reports_its_health_through_its_ping(stack: dict[str, Any]) -> None:
    # Contract §6: the observed state reports the runtime's healthcheck status, `none` without
    # one. Healthy against an empty route set is bound live, in test_edge_proxy.py.
    healthcheck = service(stack, "traefik").get("healthcheck") or {}
    assert healthcheck.get("test") == ["CMD", "traefik", "healthcheck", "--ping"]


def test_the_proxy_never_calls_home(stack: dict[str, Any]) -> None:
    # Traefik checks for new releases from the edge by default; an installation decides its own
    # outbound traffic.
    flags = [flag.lower() for flag in proxy_flags(stack)]
    assert "--global.checknewversion=false" in flags
    assert "--global.sendanonymoususage=false" in flags


def player_entrypoints(stack: dict[str, Any]) -> set[str]:
    """The entrypoints a player reaches: those whose port the stack publishes from Traefik. Derived
    from the ports, so an entrypoint published later is one of them without anyone listing it."""
    targets = {target for _, _, target in published(stack)["traefik"]}
    # Lowercase: Traefik reads its flags case-insensitively.
    return {name.lower() for name, port in proxy_entrypoints(stack).items() if port in targets}


# An entrypoint's own strategy, in either spelling: it would override the global default.
_ENTRYPOINT_ALIAS_STRATEGY = re.compile(
    r"--entrypoints\.[\w-]+\.http\.(aliasheadersstrategy|underscoreheadersstrategy)=.*",
    re.IGNORECASE,
)


def test_every_entrypoint_deletes_headers_aliasing_another(stack: dict[str, Any]) -> None:
    # Task 8 Step 2, ADR-0008 rule 1: forwardAuth's authResponseHeaders and the headers middleware
    # manage the canonical names only, so X_Team_Id or X.Team.Id would reach a game that reads
    # headers CGI-style as HTTP_X_TEAM_ID. `delete` drops every request header naming anything but
    # letters, digits and dashes before routing. Set globally, it "applies to every entry point that
    # does not set http.aliasHeadersStrategy explicitly and does not use the deprecated
    # http.underscoreHeadersStrategy" (Traefik's configuration-options.md, global
    # aliasHeadersStrategy) — so every player entrypoint, published later ones included, and no
    # entrypoint may set its own.
    flags = [flag.lower() for flag in proxy_flags(stack)]
    assert [f for f in flags if f.startswith("--global.aliasheadersstrategy=")] == [
        "--global.aliasheadersstrategy=delete"
    ]
    assert not [f for f in proxy_flags(stack) if _ENTRYPOINT_ALIAS_STRATEGY.fullmatch(f)]


@pytest.mark.parametrize("which", ["production", "development"])
def test_the_proxy_exposes_neither_its_api_nor_a_debug_log(
    stack: dict[str, Any], dev_stack: dict[str, Any], which: str
) -> None:
    # Task 8: the dynamic configuration carries the proxy secret (the headers middleware that sets
    # it on every forward-auth call), so neither Traefik's API — which serves that configuration
    # back — nor a log level that writes it may be switched on. The command line is the proxy's
    # only static source (above), so the flags are the whole of it.
    flags = [flag.lower() for flag in proxy_flags(stack if which == "production" else dev_stack)]
    assert not [f for f in flags if f.startswith("--api")]
    levels = [f.split("=", 1)[1] for f in flags if f.startswith("--log.level=")]
    assert not {"debug", "trace"} & set(levels)


_FORWARDED_TRUST = re.compile(
    r"--entrypoints\.([\w-]+)\.forwardedheaders\.(trustedips|insecure)=.*", re.IGNORECASE
)


def test_no_player_entrypoint_trusts_a_clients_forwarded_headers(stack: dict[str, Any]) -> None:
    # Daniel's ruling on trustForwardHeader (Task 8 Step 2): the entrypoint is the first of the two
    # layers. Trusting no source, it deletes every X-Forwarded-* a client sends and sets
    # X-Forwarded-Host from the request (pkg/middlewares/forwardedheaders/forwarded_header.go).
    # M3 Task 20, item (e) (Daniel's ruling, PR 2): it is also what drops a client's own
    # X-Forwarded-For, so that the one entry the API reads is the one the proxy writes.
    trusted = {
        match.group(1).lower()
        for match in (_FORWARDED_TRUST.fullmatch(flag) for flag in proxy_flags(stack))
        if match
    }
    assert not trusted & player_entrypoints(stack)


SECRET_HEADER = "X-Gameframework-Proxy-Secret"


@pytest.mark.parametrize("secret", ["p" * 40, "q" * 48])
def test_the_proxy_sends_the_proxy_secret_on_every_poll(secret: str) -> None:
    # Daniel's ruling: GF_PROXY_SECRET, filled into providers.http's header flag by Compose — the
    # one static source Traefik reads. Two values, so the flag is bound to the variable.
    flags = proxy_flags(config(GF_PROXY_SECRET=secret))
    headers = [flag for flag in flags if flag.lower().startswith("--providers.http.headers.")]
    assert headers == [f"--providers.http.headers.{SECRET_HEADER}={secret}"]


@pytest.mark.parametrize("secret", ["q" * 40, "r" * 48])
def test_the_proxy_and_the_backend_hold_one_proxy_secret(secret: str) -> None:
    # M3 Task 6: the backend compares the poll's header against the same GF_PROXY_SECRET Traefik
    # sends. Two values, so both ends are bound to the variable and not to each other by chance.
    stack = config(GF_PROXY_SECRET=secret)
    assert f"--providers.http.headers.{SECRET_HEADER}={secret}" in proxy_flags(stack)
    for name in ("backend", "worker", "migrate"):
        assert environment(stack, name)["GF_PROXY_SECRET"] == secret, name


@pytest.mark.parametrize("address", [None, "", "192.0.2.7", "2001:db8::7"])
def test_one_bind_address_places_the_web_ports_and_the_entrypoints(address: str | None) -> None:
    # Contract §5.6 and §11: one setting for the proxy's static 80 and 443 and every entrypoint
    # port. Unset or blank is no host address in the composition, which Docker publishes on every
    # interface, IPv4 and IPv6; `0.0.0.0` would leave IPv6 out. The entrypoint ports are the
    # agent's to publish, so the composition hands it the same value.
    stack = config() if address is None else config(GF_AGENT_PROXY_BIND_ADDRESS=address)
    expected = address or ""
    assert environment(stack, "agent").get("GF_AGENT_PROXY_BIND_ADDRESS") == expected
    assert published(stack) == {
        "traefik": [(expected, str(port), port) for port in web_ports(stack)]
    }


def test_the_agent_probes_the_proxy_over_the_network_they_alone_share(
    stack: dict[str, Any],
) -> None:
    # Contract §5.6: a static network joined by the agent and the proxy alone, created by the
    # stack, named in the agent's configuration (§11).
    members = {
        name for name, svc in stack["services"].items() if PROBE in (svc.get("networks") or {})
    }
    assert members == {"agent", "traefik"}
    name = stack["networks"][PROBE]["name"]
    assert environment(stack, "agent").get("GF_AGENT_PROXY_PROBE_NETWORK") == name


# --- the backend image: API, worker, migrations ---------------------------------------------


@pytest.mark.parametrize("name", ["backend", "worker", "migrate"])
def test_the_backend_image_runs_its_production_target(stack: dict[str, Any], name: str) -> None:
    # ADR-0021: one image, three start commands, separate containers — the shipped image, built
    # once, by the migration (the one-builder tests below).
    migrate = service(stack, "migrate")
    assert migrate["build"]["target"] == "prod"
    assert service(stack, name)["image"] == migrate["image"]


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


def test_the_data_volume_is_the_apis_to_write_and_the_workers_to_read(
    stack: dict[str, Any], dev_stack: dict[str, Any]
) -> None:
    # api-surface.md §2.9: the worker mints the callback token under a key derived from the
    # signing key the API created on this volume. Mounted read-write it could create a key of
    # its own; unmounted, `ensure`-style code in the image would create one in the image's
    # anonymous volume. Either way every token it minted would be refused, and no unit test
    # would show it. Bound in both compositions, for every service, so a mount added to a third
    # service fails here.
    for composition in (stack, dev_stack):
        mounts = {
            name: [v for v in svc.get("volumes") or [] if v.get("source") == "appdata"]
            for name, svc in composition["services"].items()
        }
        assert {name for name, found in mounts.items() if found} == {"backend", "worker"}
        [api] = mounts["backend"]
        [worker] = mounts["worker"]
        assert api["target"] == worker["target"] == "/var/lib/gameframework"
        assert not api.get("read_only")
        assert worker["read_only"] is True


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
    # M3 Task 20, item (m): beside it, forwarding off.
    sysctls = service(stack, "callback-ingress").get("sysctls")
    assert sysctls == {"net.ipv4.ip_unprivileged_port_start": "0", "net.ipv4.ip_forward": "0"}


# --- M3 Task 20, item (m): the three peers on the instances' networks forward nothing ----------


def test_the_worker_and_the_proxy_forward_no_ipv4_packets(stack: dict[str, Any]) -> None:
    # M3 Task 20, item (m): the peers proxy through sockets and route for no one. The ingress
    # carries the same key beside its port key (above).
    for name in ("worker", "traefik"):
        assert service(stack, name).get("sysctls") == {"net.ipv4.ip_forward": "0"}, name


@pytest.mark.parametrize("composition", ["production", "development"])
def test_no_service_sets_an_ipv6_key(
    stack: dict[str, Any], dev_stack: dict[str, Any], composition: str
) -> None:
    # Item (m): on a host whose kernel has IPv6 switched off the key does not exist, and a
    # container that sets it does not start. The isolation suite reads the effect instead.
    chosen = stack if composition == "production" else dev_stack
    keys = {
        (name, key)
        for name, svc in chosen["services"].items()
        for key in svc.get("sysctls") or {}
        if key.startswith("net.ipv6.")
    }
    assert keys == set()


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
    # Not the names a service of the stack builds: the API and the worker run the migration's.
    built = _builders(stack)
    pulled = {
        name: svc["image"]
        for name, svc in stack["services"].items()
        if "build" not in svc and svc["image"] not in built
    }
    assert pulled  # db and the callback ingress are pulled; traefik is built, below
    for name, image in pulled.items():
        assert re.search(r"@sha256:[0-9a-f]{64}$", image), name


def _plugin_module() -> str:
    found = re.search(r"^module (\S+)$", (PLUGIN_DIR / "go.mod").read_text(), re.MULTILINE)
    assert found is not None
    return found.group(1)


def test_the_proxy_is_the_pinned_traefik_with_the_owned_plugin_built_in(
    stack: dict[str, Any],
) -> None:
    # ADR-0008: the plugin ships and is pinned with the stack files that load it. Daniel's ruling
    # (Task 7 Step 3): a built image, so the Traefik pin lives in the Dockerfile Dependabot tracks,
    # and the proxy has no volume (the static-configuration test above).
    build = service(stack, "traefik")["build"]
    assert Path(build["context"]) == PLUGIN_DIR
    assert build["target"] == "proxy"
    dockerfile = (PLUGIN_DIR / "Dockerfile").read_text()
    bases = {
        stage: image for image, stage in re.findall(r"^FROM (\S+) AS (\S+)$", dockerfile, re.M)
    }
    assert re.fullmatch(r"traefik:v[\d.]+@sha256:[0-9a-f]{64}", bases["proxy"])
    assert re.fullmatch(r"golang:[\w.-]+@sha256:[0-9a-f]{64}", bases["toolchain"])
    proxy_stage = dockerfile.split(f"FROM {bases['proxy']} AS proxy", 1)[1]
    copies = re.findall(r"^COPY (.+) (\S+)$", proxy_stage, re.MULTILINE)
    assert copies == [("go.mod plugin.go .traefik.yml", f"/plugins-local/src/{_plugin_module()}/")]


def test_the_proxy_loads_the_owned_plugin_under_the_name_the_routers_use(
    stack: dict[str, Any],
) -> None:
    # The flag names the module the image carries and the manifest imports, under the name the
    # rendered middlewares give it; the manifest runs it on Yaegi v2 (Daniel's ruling, Task 7).
    module = _plugin_module()
    manifest = yaml.safe_load((PLUGIN_DIR / ".traefik.yml").read_text())
    assert manifest["import"] == module
    assert manifest["runtimeVersion"] == "v2"
    plugins = [f for f in proxy_flags(stack) if f.lower().startswith("--experimental.")]
    assert plugins == [f"--experimental.localplugins.{TRAEFIK_PLUGIN}.modulename={module}"]


def test_the_frontend_is_its_own_nginx(stack: dict[str, Any]) -> None:
    # ADR-0021: the React build served by its own nginx — the Dockerfile's `prod` stage.
    assert service(stack, "frontend")["build"]["target"] == "prod"


@pytest.mark.parametrize("which", ["production", "development"])
def test_every_build_context_holds_the_dockerfile_it_names(
    configs: dict[str, dict[str, Any]], which: str
) -> None:
    # An overlay that sets only a build's target inherits its context from the base file; where
    # the base declares no build, the context falls back to the project directory, which holds no
    # Dockerfile.
    dockerfiles = {
        name: Path(svc["build"]["context"]) / svc["build"].get("dockerfile", "Dockerfile")
        for name, svc in configs[which]["services"].items()
        if "build" in svc
    }
    assert dockerfiles
    assert {name: str(path) for name, path in dockerfiles.items() if not path.is_file()} == {}


# --- one builder per image name -------------------------------------------------------------
#
# Compose builds an image name once per service that declares a build for it, and the builds
# differ. Compose 5.1.3 (CI's) then labels every container of that name with the digest of
# whichever build its map iteration visits last, not the one the tag ended on, and the next `up`
# reads the mismatch as an outdated image and recreates them: a frontend release recreated the API
# and the worker (PR #81). One builder per name gives one build and one digest.


def _builders(stack: dict[str, Any]) -> dict[str, list[str]]:
    """Each image name a service of the stack builds, with the services that build it."""
    builders: dict[str, list[str]] = {}
    for name, svc in sorted(stack["services"].items()):
        if "build" in svc and "image" in svc:
            builders.setdefault(svc["image"], []).append(name)
    return builders


@pytest.fixture(scope="module")
def configs(stack: dict[str, Any], dev_stack: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {"production": stack, "development": dev_stack}


@pytest.mark.parametrize("which", ["production", "development"])
def test_each_built_image_name_has_one_builder(
    configs: dict[str, dict[str, Any]], which: str
) -> None:
    builders = _builders(configs[which])
    assert builders  # the backend's images are built
    assert {image: names for image, names in builders.items() if len(names) > 1} == {}


@pytest.mark.parametrize("which", ["production", "development"])
def test_every_reference_to_a_built_image_name_has_its_builder_in_the_same_config(
    configs: dict[str, dict[str, Any]], which: str
) -> None:
    # A name built in either config is a local one, never pulled: where a config references it
    # without building it, `up` on a fresh daemon has nothing to run, and on an old one runs a
    # stale image. The overlay retargets the API's build — which is why the migration, not the
    # API, builds the production image.
    built = {image for config in configs.values() for image in _builders(config)}
    stack = configs[which]
    references = {
        name: svc["image"]
        for name, svc in stack["services"].items()
        if "build" not in svc and svc.get("image") in built
    }
    builders = _builders(stack)
    assert {name: image for name, image in references.items() if image not in builders} == {}
