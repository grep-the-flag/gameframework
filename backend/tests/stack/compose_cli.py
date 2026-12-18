"""The `docker compose` invocation the stack tests share (M3-Task-Plan.md Task 5).

The environment is controlled completely: an empty `--env-file` keeps a developer's `.env` out,
and the subprocess inherits none of the `GF_*` values `conftest.py` sets, so a variable is
present only because a test supplied it.
"""

import ipaddress
import json
import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
COMPOSE_FILE = REPO / "compose.yaml"
DEV_COMPOSE_FILE = REPO / "compose.dev.yaml"
DOCKER_SOCKET = "/var/run/docker.sock"

# ADR-0021, the component ledger: seven always-on services.
LEDGER = {"traefik", "frontend", "backend", "worker", "agent", "db", "callback-ingress"}
# Beside the ledger, and not always-on: the migrations run once, before the API and the worker.
ONE_SHOT = {"migrate"}
# Daniel's ruling (Task 5 Step 4): every always-on service but the worker declares a healthcheck,
# and the ledger reads it. The worker listens on nothing; it is checked directly.
HEALTHCHECKED = LEDGER - {"worker"}

# Every variable the stack refuses to start without, each with a value of its form.
REQUIRED = {
    # An event domain of three labels, the corporate shape: it has a parent a page may set a cookie
    # for, which a two-label domain has not (test_proxy_hygiene.py, the planted cookie).
    "GF_FRONTEND_ORIGIN": "https://app.ctf.event.test",
    "GF_COOKIE_DOMAIN": "ctf.event.test",
    "GF_PLAYER_TCP_HOST": "tcp.ctf.event.test",
    "GF_EVENT_DOMAIN": "ctf.event.test",
    "GF_TCP_PORT_RANGE": "20000-20099",
    "GF_PLAYER_NETWORK_CIDR": "198.51.100.0/24",
    "GF_AGENT_SECRET": "s" * 40,
    "GF_PROXY_SECRET": "p" * 40,
    "DOCKER_SOCKET_GID": "991",
}

# What every stack the tests run with an agent is given beside them (M3 Task 20, item (h)): the
# disk bound switched off. No daemon these stacks run on enforces a storage quota, and with a
# bound configured every preflight would fail; the agent's own tests of the bound set it themselves.
NO_DISK_BOUND = {"GF_AGENT_CONTAINER_DISK_LIMIT": ""}


def compose(
    *args: str,
    env: dict[str, str],
    files: tuple[Path, ...] = (COMPOSE_FILE,),
    project: str | None = None,
    check: bool = True,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    clean = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/"), **env}
    command = ["docker", "compose", "--project-directory", str(REPO)]
    if project is not None:
        command += ["--project-name", project]
    for file in files:
        command += ["-f", str(file)]
    command += ["--env-file", os.devnull, *args]
    return subprocess.run(
        command, env=clean, capture_output=True, text=True, check=check, timeout=timeout
    )


def free_subnets(count: int) -> list[ipaddress.IPv4Network]:
    """`count` /24s under 10.214.0.0/16 that no network on this daemon overlaps: for a Compose
    project of a test's own beside the H4 stack, whose control plane and edge are compose.yaml's
    fixed subnets."""
    names = subprocess.run(
        ["docker", "network", "ls", "--quiet"], capture_output=True, text=True, check=True
    ).stdout.split()
    inspected = subprocess.run(
        ["docker", "network", "inspect", *names], capture_output=True, text=True, check=True
    ).stdout
    held: list[ipaddress.IPv4Network] = []
    for network in json.loads(inspected):
        for entry in (network.get("IPAM") or {}).get("Config") or []:
            if "Subnet" in entry and ":" not in entry["Subnet"]:
                held.append(ipaddress.IPv4Network(entry["Subnet"]))
    free = [
        candidate
        for candidate in ipaddress.IPv4Network("10.214.0.0/16").subnets(new_prefix=24)
        if not any(candidate.overlaps(other) for other in held)
    ]
    assert len(free) >= count, f"fewer than {count} free /24s under 10.214.0.0/16"
    return free[:count]


def socket_gid(image: str) -> str:
    """The group that owns the Docker socket as a container sees it, read from inside `image`: 0 on
    Docker Desktop, the docker group's id on most Linux hosts. What DOCKER_SOCKET_GID must be for
    the agent to reach the socket on this daemon."""
    return subprocess.run(
        [
            "docker", "run", "--rm", "--entrypoint", "stat",
            "--volume", f"{DOCKER_SOCKET}:{DOCKER_SOCKET}", image, "-c", "%g", DOCKER_SOCKET,
        ],
        capture_output=True, text=True, check=True,
    ).stdout.strip()  # fmt: skip
