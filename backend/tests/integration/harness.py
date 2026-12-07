"""H4, the Compose integration harness (M3-Task-Plan.md, "How each orchestration task is verified";
Task 5 Step 4).

The production stack is brought up on the daemon from compose.yaml alone: no development overlay
and no override file, so every service runs with the image, command, networks, container name and
environment an installation runs. The project name is the one thing the harness chooses, so the
stack's volumes and networks are its own; the container names and the control-plane subnet are
compose.yaml's, which is why one H4 stack runs per daemon (compose.yaml: "one stack per Docker
daemon").

Around the stack, three things it does not hold:

- a local registry, which the fixture images are built into and pushed to, and then dropped from
  the daemon. They come back only through the agent's `preload_image`, by digest: the agent
  deploys only an image the runtime holds under a pulled digest (orchestrator-agent-contract.md
  §3.5), and that is the path a catalog image takes;
- a client on the control plane, which calls the agent the way the backend and the worker do —
  with the shared secret, at the agent's fixed address — and is joined to the edge as well, to
  reach the frontend;
- whatever a test puts on an instance's networks, which the test removes again.

Compose 2.24 or later is required (Daniel's ruling, Task 5 Step 4); an older one fails the harness
rather than skipping it.
"""

import json
import re
import secrets
import subprocess
import time
import urllib.request
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..stack.compose_cli import COMPOSE_FILE, REPO, REQUIRED, compose, socket_gid

COMPOSE_MINIMUM = (2, 24)

FIXTURES = REPO / "fixtures" / "minigames"
# The registry the agent's own harness uses (agent/tests/harness.py), on the port measured there:
# a fixed low port that Docker Desktop's daemon pushes to, and not 5000, which macOS holds.
REGISTRY_IMAGE = "registry@sha256:a3d8aaa63ed8681a604f1dea0aa03f100d5895b6a58ace528858a7b332415373"
REGISTRY_PORT = 5001
REGISTRY = f"localhost:{REGISTRY_PORT}"
# The fixtures' own base: Python, so a probe can run a script the harness hands it on stdin.
PYTHON_IMAGE = "python@sha256:c5ba3deef00c7758561a0f03c26f44f10589263d40e732b8748e0d1f38f6dd89"
# Carries curl and runs `sleep` as long as it is left alone: the callback ingress's pinned image.
CLIENT_IMAGE = (
    "nginxinc/nginx-unprivileged:alpine@sha256:"
    "b5047b9b76845eac124358373c6852377c52e4b05834a47647e955dd91cb8f1e"
)

# The two-container fixture of Task 4 (fixtures/minigames/pair-web/): a backend main container
# beside a frontend companion. Both serve on 8080; the main container's is the port its lifecycle
# endpoints answer on, the management port.
PAIR_WEB = {"main": "pair-web/main", "companion": "pair-web/companion"}
MANAGEMENT_PORT = 8080


def docker(
    *args: str, check: bool = True, timeout: float = 600
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=check, timeout=timeout
    )


def compose_version() -> tuple[int, ...]:
    short = docker("compose", "version", "--short").stdout.strip()
    return tuple(int(part) for part in re.findall(r"\d+", short)[:3])


def ensure_present(image: str) -> None:
    if docker("image", "inspect", image, check=False).returncode != 0:
        docker("pull", image)


def registry_digest(name: str, tag: str) -> str:
    """The digest the registry itself gives a tag."""
    accept = ", ".join(
        [
            "application/vnd.oci.image.index.v1+json",
            "application/vnd.oci.image.manifest.v1+json",
            "application/vnd.docker.distribution.manifest.list.v2+json",
            "application/vnd.docker.distribution.manifest.v2+json",
        ]
    )
    request = urllib.request.Request(
        f"http://{REGISTRY}/v2/{name}/manifests/{tag}", method="HEAD", headers={"Accept": accept}
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.headers["Docker-Content-Digest"]


def pushed(name: str, context: Path) -> str:
    """Build a fixture, push it to the registry, and leave the daemon holding nothing of it under
    the registry's name: neither the tag it was pushed from nor a digest an earlier run pulled.
    Returns the digest-pinned reference a deploy names."""
    repository = f"{REGISTRY}/{name}"
    docker("build", "--quiet", "--tag", f"{repository}:fixture", str(context))
    docker("push", "--quiet", f"{repository}:fixture")
    reference = f"{repository}@{registry_digest(name, 'fixture')}"
    docker("image", "rm", f"{repository}:fixture")
    docker("image", "rm", reference, check=False)
    return reference


def wait_for_registry() -> None:
    deadline = time.monotonic() + 30
    while True:
        try:
            with urllib.request.urlopen(f"http://{REGISTRY}/v2/", timeout=2):
                return
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.5)


@dataclass
class Stack:
    project: str
    env: dict[str, str]
    up: subprocess.CompletedProcess[str]
    agent_address: str
    client: str
    images: dict[str, str]

    def compose(self, *args: str) -> subprocess.CompletedProcess[str]:
        return compose(*args, env=self.env, project=self.project, timeout=1800)

    def services(self) -> dict[str, dict[str, Any]]:
        """Every container of the project, running or not, by service."""
        listed = self.compose("ps", "--all", "--format", "json").stdout
        rows = [json.loads(line) for line in listed.splitlines() if line.strip()]
        return {row["Service"]: row for row in rows}

    def container(self, service: str) -> str:
        return self.services()[service]["Name"]

    def inspect(self, container: str) -> dict[str, Any]:
        return json.loads(docker("inspect", container).stdout)[0]

    def get(self, url: str) -> tuple[int, str]:
        """A GET from the client, which is on the control plane and the edge."""
        output = docker(
            "exec", self.client, "curl", "--silent", "--max-time", "10",
            "--write-out", "\n%{http_code}", url, check=False,
        ).stdout  # fmt: skip
        body, _, status = output.rpartition("\n")
        return int(status or 0), body

    def command(self, name: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """A command to the agent, as the backend and the worker send it: over the control plane,
        with the shared secret."""
        output = docker(
            "exec", self.client, "curl", "--silent", "--max-time", "300",
            "--header", f"Authorization: Bearer {REQUIRED['GF_AGENT_SECRET']}",
            "--header", "Content-Type: application/json", "--data-binary", json.dumps(body),
            "--write-out", "\n%{http_code}",
            f"http://{self.agent_address}:8000/v1/commands/{name}",
        ).stdout  # fmt: skip
        text, _, status = output.rpartition("\n")
        return int(status), json.loads(text)


@contextmanager
def production_stack() -> Generator[Stack]:
    version = compose_version()
    assert version >= COMPOSE_MINIMUM, f"Compose {version} is older than {COMPOSE_MINIMUM}"
    project = f"gfh4-{secrets.token_hex(4)}"
    registry = f"{project}-registry"
    client = f"{project}-client"
    env = {**REQUIRED, "DOCKER_SOCKET_GID": socket_gid(CLIENT_IMAGE)}
    resolved = json.loads(compose("config", "--format", "json", env=env).stdout)
    agent_address = resolved["services"]["agent"]["networks"]["control-plane"]["ipv4_address"]
    try:
        ensure_present(REGISTRY_IMAGE)
        ensure_present(PYTHON_IMAGE)
        docker(
            "run", "--detach", "--name", registry, "--publish", f"{REGISTRY_PORT}:5000",
            REGISTRY_IMAGE,
        )  # fmt: skip
        wait_for_registry()
        images = {role: pushed(f"pair-web-{role}", FIXTURES / at) for role, at in PAIR_WEB.items()}
        # Not checked: a stack that does not come up whole is what the ledger test asserts, and
        # the outcome is kept for its message.
        up = compose(
            "up", "--detach", "--build", "--wait", "--wait-timeout", "300",
            env=env, files=(COMPOSE_FILE,), project=project, check=False, timeout=1800,
        )  # fmt: skip
        docker(
            "run", "--detach", "--name", client, "--network", f"{project}_control-plane",
            "--entrypoint", "sleep", CLIENT_IMAGE, "7200",
        )  # fmt: skip
        docker("network", "connect", f"{project}_edge", client)
        stack = Stack(project, env, up, agent_address, client, images)
        # Neither the API nor the agent has a healthcheck in the stack, so `--wait` returns when
        # their processes exist, not when they answer.
        deadline = time.monotonic() + 120
        for url in ("http://backend:8000/api/v1/health", f"http://{agent_address}:8000/v1/health"):
            while stack.get(url)[0] != 200 and time.monotonic() < deadline:
                time.sleep(1)  # past the deadline, the liveness tests say which one is missing
        yield stack
    finally:
        docker("rm", "--force", client, check=False)
        compose(
            "down", "--volumes", "--remove-orphans",
            env=env, files=(COMPOSE_FILE,), project=project, check=False, timeout=600,
        )  # fmt: skip
        docker("rm", "--force", "--volumes", registry, check=False)


def pair_web_body(images: dict[str, str]) -> dict[str, Any]:
    """A deploy of the two-container fixture as the worker sends it: the companion publishes its
    page, the main container publishes nothing, and there is no callback."""
    resources = {"cpu": "0.5", "memory": "128M", "pids": 64}
    return {
        "instance_id": str(uuid.uuid4()),
        "run_id": str(uuid.uuid4()),
        "minigame_id": "pair-web",
        "callback": None,
        "main": {
            "image": images["main"],
            "alias": "main",
            "publishes": False,
            "resources": resources,
        },
        "companion": {
            "image": images["companion"],
            "alias": "companion",
            "publishes": True,
            "resources": resources,
        },
        "credentials": {
            "management_token": secrets.token_urlsafe(32),
            "peer_token": secrets.token_urlsafe(32),
        },
    }


# Every TCP port of every address given, from inside a container: an address and port it can open
# a connection to is a listening service. Run as `python - <addresses as JSON>`.
SCAN = """\
import asyncio, json, sys

TARGETS = [(host, port) for host in json.loads(sys.argv[1]) for port in range(1, 65536)]


async def worker(queue, found):
    for host, port in queue:
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), 1.0)
        except (OSError, asyncio.TimeoutError):
            continue
        writer.close()
        found.append([host, port])


async def main():
    found, queue = [], iter(TARGETS)
    await asyncio.gather(*(worker(queue, found) for _ in range(1024)))
    print(json.dumps(sorted(found)))


asyncio.run(main())
"""


def scan(container: str, hosts: list[str]) -> list[tuple[str, int]]:
    result = subprocess.run(
        ["docker", "exec", "--interactive", container, "python", "-", json.dumps(hosts)],
        input=SCAN, capture_output=True, text=True, check=True, timeout=900,
    )  # fmt: skip
    return [(host, port) for host, port in json.loads(result.stdout)]
