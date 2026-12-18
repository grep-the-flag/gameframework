"""The edge proxy and the agent that recreates it, running (M3-Task-Plan.md Task 5 Step 3).

Both are the stack's own: `docker compose up` of the `traefik` and `agent` services from
compose.yaml, so Traefik's command line, healthcheck and networks and the agent's image, user,
socket group and settings are the ones production runs. An override gives the test project names
of its own — container names, the probe network, a control-plane and an edge subnet nobody else
holds, with the agent's and the proxy's addresses on them — so it never collides with a stack on
the same daemon, and publishes on loopback only. Nothing else of
the stack runs: Traefik polls an API that is not there, which is the empty route set it must be
healthy against.

The agent is called the way the backend calls it, from a container on the control plane, and it
probes the proxy from its own container over the probe network: this is where the agent's socket
prober is bound against the real proxy.
"""

import json
import secrets
import socket
import subprocess
import time
from collections.abc import Iterator
from typing import Any

import pytest

from .compose_cli import COMPOSE_FILE, NO_DISK_BOUND, REQUIRED, compose, free_subnets, socket_gid

# Live against the daemon: run by CI's integration job, never by backend-test.
pytestmark = pytest.mark.integration

# Carries curl; runs `sleep` as long as it is left alone. The ingress's pinned image.
CLIENT_IMAGE = (
    "nginxinc/nginx-unprivileged:alpine@sha256:"
    "b5047b9b76845eac124358373c6852377c52e4b05834a47647e955dd91cb8f1e"
)
RUN_ID = "9b0c2d4e-6f81-4a3b-8c5d-7e9f1a2b3c4d"
# The API's stand-in on the edge, under the name Traefik polls: it records the secret header each
# poll carries and answers an empty configuration. The real route is Task 6's.
STUB_API = """\
log_format poll 'POLL $request_uri secret=[$http_x_gameframework_proxy_secret]';
server {
    listen 8000;
    access_log /dev/stdout poll;
    location / {
        default_type application/json;
        return 200 '{}';
    }
}
"""
LOOPBACK = "127.0.0.1"


def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check)


def _free_ports(count: int) -> list[int]:
    sockets = [socket.socket() for _ in range(count)]
    try:
        for sock in sockets:
            sock.bind((LOOPBACK, 0))
        return sorted(sock.getsockname()[1] for sock in sockets)
    finally:
        for sock in sockets:
            sock.close()


class Stack:
    def __init__(
        self, project: str, proxy: str, agent_address: str, client: str, api: str, edge: str
    ) -> None:
        self.api = api
        self.project = project
        self.proxy = proxy
        self.agent_address = agent_address
        self.client = client
        # The proxy's fixed address on `edge`, as this project sets it.
        self.edge_address = edge

    def inspect_proxy(self) -> dict[str, Any]:
        return json.loads(docker("inspect", self.proxy).stdout)[0]

    def command(self, name: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """A command to the agent, as the backend sends it: over the control plane, with the
        shared secret."""
        output = docker(
            "exec", self.client, "curl", "--silent", "--max-time", "120",
            "--header", f"Authorization: Bearer {REQUIRED['GF_AGENT_SECRET']}",
            "--header", "Content-Type: application/json", "--data-binary", json.dumps(body),
            "--write-out", "\n%{http_code}",
            f"http://{self.agent_address}:8000/v1/commands/{name}",
        ).stdout  # fmt: skip
        text, _, status = output.rpartition("\n")
        return int(status), json.loads(text)


@pytest.fixture(scope="module")
def stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Stack]:
    project = f"gftest-edge-{secrets.token_hex(4)}"
    # compose.yaml fixes the control plane's subnet and edge's (M3 Task 20, item (e)), which the
    # session's H4 stack holds: this project takes free ones, with the addresses in the same places.
    subnet, edge_subnet = free_subnets(2)
    agent_address = str(subnet.network_address + 10)
    edge_address = str(edge_subnet.network_address + 10)
    proxy = f"{project}-traefik"
    client = f"{project}-client"
    api = f"{project}-api"
    workdir = tmp_path_factory.mktemp("edge")
    stub = workdir / "stub.conf"
    stub.write_text(STUB_API)
    override = workdir / "override.yaml"
    override.write_text(
        f"""\
services:
  traefik:
    container_name: {proxy}
    ports: !override
      - "{LOOPBACK}::80"
      - "{LOOPBACK}::443"
    networks:
      edge:
        ipv4_address: "{edge_address}"
  agent:
    environment:
      GF_AGENT_LISTEN_HOST: "{agent_address}"
      GF_AGENT_PEER_WORKER: {project}-worker
      GF_AGENT_PEER_INGRESS: {project}-ingress
      GF_AGENT_PEER_PROXY: {proxy}
      GF_AGENT_PROXY_PROBE_NETWORK: {project}-probe
      GF_AGENT_PROXY_BIND_ADDRESS: "{LOOPBACK}"
    networks:
      control-plane:
        ipv4_address: "{agent_address}"
networks:
  control-plane:
    ipam:
      config: !override
        - subnet: "{subnet}"
  edge:
    ipam:
      config: !override
        - subnet: "{edge_subnet}"
  proxy-probe:
    name: {project}-probe
"""
    )
    env = {**REQUIRED, **NO_DISK_BOUND, "DOCKER_SOCKET_GID": socket_gid(CLIENT_IMAGE)}
    files = (COMPOSE_FILE, override)
    try:
        compose(
            "up", "--detach", "--build", "--wait", "--wait-timeout", "120", "traefik", "agent",
            env=env, files=files, project=project, timeout=600,
        )  # fmt: skip
        docker(
            "run", "--detach", "--name", client, "--network", f"{project}_control-plane",
            "--entrypoint", "sleep", CLIENT_IMAGE, "600",
        )  # fmt: skip
        docker(
            "run", "--detach", "--name", api, "--network", f"{project}_edge",
            "--network-alias", "backend", "--volume", f"{stub}:/etc/nginx/conf.d/default.conf:ro",
            CLIENT_IMAGE,
        )  # fmt: skip
        ready = Stack(project, proxy, agent_address, client, api, edge_address)
        deadline = time.monotonic() + 60
        while docker(
            "exec", client, "curl", "--silent", "--fail", "--max-time", "2",
            f"http://{agent_address}:8000/v1/health", check=False,
        ).returncode != 0:  # fmt: skip
            assert time.monotonic() < deadline, "the agent never answered its health route"
            time.sleep(1)
        yield ready
    finally:
        docker("rm", "--force", client, api, check=False)
        compose(
            "down", "--volumes", "--remove-orphans", "--rmi", "local",
            env=env, files=files, project=project, check=False, timeout=300,
        )  # fmt: skip


@pytest.fixture(scope="module")
def ports() -> list[int]:
    return _free_ports(2)


@pytest.fixture(scope="module")
def applied(stack: Stack, ports: list[int]) -> tuple[int, dict[str, Any]]:
    return stack.command("apply_proxy_entrypoints", {"run_id": RUN_ID, "ports": ports})


def test_the_proxy_is_healthy_against_an_empty_route_set(stack: Stack) -> None:
    # Contract §6: the runtime's healthcheck status, which the agent reports. No route exists:
    # the backend that would render them is not running.
    state = stack.inspect_proxy()["State"]
    assert (state.get("Health") or {}).get("Status") == "healthy"


def test_the_agent_recreates_the_stacks_proxy_with_a_runs_entrypoints(
    stack: Stack, ports: list[int], applied: tuple[int, dict[str, Any]]
) -> None:
    # The ping answered and every connect was accepted, both from the agent's container over the
    # probe network.
    assert applied == (
        200,
        {
            "run_id": RUN_ID,
            "recreated": True,
            "proxy": {"handle": stack.proxy, "state": "running", "healthy": True},
            "configured": ports,
            "bound": ports,
            "missing": [],
        },
    )


def test_the_recreated_proxy_keeps_its_fixed_edge_address(
    stack: Stack, applied: tuple[int, dict[str, Any]]
) -> None:
    # M3 Task 20, item (e): the API trusts the proxy's fixed address on `edge` alone, so the
    # recreation must keep it (contract §5.6: the network attachments carried over). The project
    # sets it as compose.yaml does, in a range of its own (PLAN-032).
    assert applied[0] == 200
    attached = stack.inspect_proxy()["NetworkSettings"]["Networks"][f"{stack.project}_edge"]
    assert attached["IPAddress"] == stack.edge_address


def test_each_entrypoint_is_published_and_answers_from_the_host(
    stack: Stack, ports: list[int], applied: tuple[int, dict[str, Any]]
) -> None:
    assert applied[0] == 200
    bindings = stack.inspect_proxy()["HostConfig"]["PortBindings"]
    for port in ports:
        assert bindings[f"{port}/tcp"] == [{"HostIp": LOOPBACK, "HostPort": str(port)}]
        with socket.create_connection((LOOPBACK, port), timeout=5):
            pass


def test_the_recreated_proxy_is_still_the_stacks_traefik(
    stack: Stack, applied: tuple[int, dict[str, Any]]
) -> None:
    # Compose's labels came across, so the stack still owns it: `ps` lists it as the service.
    assert applied[0] == 200
    listed = compose(
        "ps", "--format", "json", "traefik",
        env={**REQUIRED, "DOCKER_SOCKET_GID": "0"}, project=stack.project,
    ).stdout  # fmt: skip
    rows = [json.loads(line) for line in listed.splitlines() if line.strip()]
    assert [(row["Name"], row["State"]) for row in rows] == [(stack.proxy, "running")]


def test_the_observed_state_reports_the_entrypoints_and_the_proxys_health(
    stack: Stack, ports: list[int], applied: tuple[int, dict[str, Any]]
) -> None:
    assert applied[0] == 200
    deadline = time.monotonic() + 60
    while True:
        status, observed = stack.command(
            "query_observed_state", {"instance_ids": [], "image_refs": []}
        )
        proxy = observed["services"]["proxy"]
        if proxy["health"] == "healthy" or time.monotonic() > deadline:
            break
        time.sleep(1)
    assert status == 200
    assert proxy == {
        "handle": stack.proxy,
        "state": "running",
        "health": "healthy",
        "configured_entrypoints": ports,
    }


def test_the_same_set_again_recreates_nothing_and_is_verified(
    stack: Stack, ports: list[int], applied: tuple[int, dict[str, Any]]
) -> None:
    assert applied[0] == 200
    before = stack.inspect_proxy()["Id"]
    status, body = stack.command("apply_proxy_entrypoints", {"run_id": RUN_ID, "ports": ports})
    assert stack.inspect_proxy()["Id"] == before
    assert (status, body["recreated"], body["proxy"]["healthy"], body["bound"]) == (
        200,
        False,
        True,
        ports,
    )


def _polls(stack: Stack) -> list[str]:
    logs = docker("logs", stack.api)
    return [line for line in (logs.stdout + logs.stderr).splitlines() if line.startswith("POLL ")]


def test_every_poll_carries_the_proxy_secret(stack: Stack) -> None:
    # Daniel's ruling: X-Gameframework-Proxy-Secret, from GF_PROXY_SECRET, on providers.http.
    deadline = time.monotonic() + 60
    while not _polls(stack):
        assert time.monotonic() < deadline, "Traefik never polled the API"
        time.sleep(1)
    secret = REQUIRED["GF_PROXY_SECRET"]
    assert set(_polls(stack)) == {f"POLL /internal/traefik-config secret=[{secret}]"}


def test_the_recreated_proxy_keeps_the_secret_flag(
    stack: Stack, applied: tuple[int, dict[str, Any]]
) -> None:
    assert applied[0] == 200
    flag = f"--providers.http.headers.X-Gameframework-Proxy-Secret={REQUIRED['GF_PROXY_SECRET']}"
    assert flag in stack.inspect_proxy()["Config"]["Cmd"]
