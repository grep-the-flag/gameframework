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
  with the shared secret, at the agent's fixed address;
- whatever a test puts on an instance's networks, which the test removes again;
- for the proxy-hygiene suite (Task 8 Step 3), a network whose subnet is GF_PLAYER_NETWORK_CIDR,
  the proxy attached to it and a client on it — the players' side of the edge — and the event
  state a request through the edge is decided on, seeded straight into the database through the
  backend image (`seed_event`). That seed stands in for the start job and provisioning (Tasks 10
  and 12), which do not exist yet: once they do, the state is theirs to produce.

Compose 2.24 or later is required (Daniel's ruling, Task 5 Step 4); an older one fails the harness
rather than skipping it.
"""

import ipaddress
import json
import os
import re
import secrets
import subprocess
import threading
import time
import urllib.request
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gameframework.services.orchestrator import CONNECT_TIMEOUT_SECONDS, command_bound_seconds

from ..stack.compose_cli import (
    COMPOSE_FILE,
    NO_DISK_BOUND,
    REPO,
    REQUIRED,
    compose,
    socket_gid,
)

COMPOSE_MINIMUM = (2, 24)

# The proxy's address on the players' network. Fixed, because `start` replaces the proxy: the agent
# gives the new container the address the old one was given, not one the daemon chose (§5.6), and a
# client that was told where the edge is finds it there afterwards.
EDGE_ADDRESS = str(ipaddress.ip_network(REQUIRED["GF_PLAYER_NETWORK_CIDR"])[10])

# The stack's vault key: the run preflight and the start job refuse to go on without one. A test
# value of the key's form (`<version>:<base64 of 32 bytes>`), never an installation's.
VAULT_KEY = "1:dGVzdC12YXVsdC1rZXktMDEyMzQ1Njc4OWFiY2RlZmc="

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
# The single-container flag game of Task 12 (fixtures/minigames/lifecycle-web/): the whole
# lifecycle of SDK contract §4, with a per-team record in memory, on the management port.
LIFECYCLE_WEB = "lifecycle-web"
MANAGEMENT_PORT = 8080
# The single-container callback game of Task 13 (fixtures/minigames/callback-web/): the same
# lifecycle, a player page on the same port, and a trust store it does not have; it reports a solve
# by calling the callback it was handed, from a hook a test fires.
CALLBACK_WEB = "callback-web"
# The single-container web fixture of Task 7 (fixtures/minigames/streaming-web/), on 8000, whose
# /headers path answers every request header it received.
STREAMING_WEB = "streaming-web"
STREAMING_WEB_PORT = 8000
# The TCP port the start tests publish it under: a declared port may not be its `http.port`.
STREAMING_WEB_TCP_PORT = 9000


def docker(
    *args: str, check: bool = True, timeout: float = 600
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=check, timeout=timeout
    )


class PsqlError(subprocess.CalledProcessError):
    """A statement `psql` refused. A `CalledProcessError` keeps what the process printed in
    `.stderr` and leaves it out of its message, so a failed statement read "returned non-zero exit
    status 1" and nothing of why. This one is the same error, caught and read as before, whose
    message says what psql said. Only `sql()` raises it: another command's stderr can carry what
    was passed to it, and the repository's CI logs are public."""

    def __str__(self) -> str:
        return f"{super().__str__()}\npsql said: {(self.stderr or '').strip()}"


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


def pushed(project: str, name: str, context: Path) -> str:
    """Build a fixture, push it to the registry, and leave the daemon holding nothing of it.
    Returns the digest-pinned reference a deploy names.

    It lives under the stack's own name, which no run before this one had: whatever the daemon holds
    there is this run's, and `forget_images` takes it when the stack goes."""
    repository = f"{REGISTRY}/{project}/{name}"
    docker("build", "--quiet", "--tag", f"{repository}:fixture", str(context))
    docker("push", "--quiet", f"{repository}:fixture")
    reference = f"{repository}@{registry_digest(f'{project}/{name}', 'fixture')}"
    forget_images(project, name)
    return reference


def forget_images(project: str, name: str = "*") -> None:
    """Every image the daemon holds under a stack's own name, or one fixture's, by every tag and
    digest it has there. Asked of the daemon and not remembered: a build or a push that was cut
    short left something that nobody wrote down."""
    listed = docker(
        "image", "ls", "--digests", "--filter", f"reference={REGISTRY}/{project}/{name}",
        "--format", "{{.Repository}} {{.Tag}} {{.Digest}}", check=False,
    ).stdout  # fmt: skip
    for repository, tag, digest in (line.split() for line in listed.splitlines()):
        if tag != "<none>":
            docker("image", "rm", f"{repository}:{tag}", check=False)
        if digest != "<none>":
            docker("image", "rm", f"{repository}@{digest}", check=False)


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

    def compose(self, *args: str, timeout: float = 1800) -> subprocess.CompletedProcess[str]:
        return compose(*args, env=self.env, project=self.project, timeout=timeout)

    def services(self, timeout: float = 1800) -> dict[str, dict[str, Any]]:
        """Every container of the project, running or not, by service."""
        listed = self.compose("ps", "--all", "--format", "json", timeout=timeout).stdout
        rows = [json.loads(line) for line in listed.splitlines() if line.strip()]
        return {row["Service"]: row for row in rows}

    def container(self, service: str, timeout: float = 1800) -> str:
        return self.services(timeout)[service]["Name"]

    def inspect(self, container: str) -> dict[str, Any]:
        return json.loads(docker("inspect", container).stdout)[0]

    def command(
        self, name: str, body: dict[str, Any], timeout: float = 300, margin: float = 30
    ) -> tuple[int, dict[str, Any]]:
        """A command to the agent, as the backend and the worker send it: over the control plane,
        with the shared secret. `timeout` is how long it may take; one that takes longer raises.
        The agent gives some commands more than the default (orchestrator-agent-contract.md §1).
        The process that runs the call may last `margin` longer, and no longer."""
        output = docker(
            "exec", self.client, "curl", "--silent", "--max-time", str(timeout),
            "--header", f"Authorization: Bearer {REQUIRED['GF_AGENT_SECRET']}",
            "--header", "Content-Type: application/json", "--data-binary", json.dumps(body),
            "--write-out", "\n%{http_code}",
            f"http://{self.agent_address}:8000/v1/commands/{name}",
            timeout=timeout + margin,
        ).stdout  # fmt: skip
        text, _, status = output.rpartition("\n")
        return int(status), json.loads(text)


def _fixture_images(project: str, registry: str) -> dict[str, str]:
    """The suites' minigame images, built and pushed to a registry of that name."""
    ensure_present(REGISTRY_IMAGE)
    docker(
        "run", "--detach", "--name", registry, "--publish", f"{REGISTRY_PORT}:5000",
        REGISTRY_IMAGE,
    )  # fmt: skip
    wait_for_registry()
    images = {
        role: pushed(project, f"pair-web-{role}", FIXTURES / at) for role, at in PAIR_WEB.items()
    }
    for name in (STREAMING_WEB, LIFECYCLE_WEB, CALLBACK_WEB):
        images[name] = pushed(project, name, FIXTURES / name)
    return images


@contextmanager
def production_stack(*, fixtures: bool = True) -> Generator[Stack]:
    """The stack, up. With `fixtures` the suites' own minigame images are built and pushed to a
    registry beside it; without, neither exists and `images` is empty: what a run of released games
    needs comes from where they were released."""
    version = compose_version()
    assert version >= COMPOSE_MINIMUM, f"Compose {version} is older than {COMPOSE_MINIMUM}"
    project = f"gfh4-{secrets.token_hex(4)}"
    registry = f"{project}-registry"
    client = f"{project}-client"
    env = {
        **REQUIRED,
        **NO_DISK_BOUND,
        # The one setting taken from the run's own environment: the CI jobs bind the edge to
        # loopback, since a runner may already hold 443 on another address. No test reaches the
        # edge through its published 80 and 443; the clients are on the players' network.
        "GF_AGENT_PROXY_BIND_ADDRESS": os.environ.get("GF_AGENT_PROXY_BIND_ADDRESS", ""),
        "GF_VAULT_KEY": VAULT_KEY,
        "DOCKER_SOCKET_GID": socket_gid(CLIENT_IMAGE),
    }
    resolved = json.loads(compose("config", "--format", "json", env=env).stdout)
    agent_address = resolved["services"]["agent"]["networks"]["control-plane"]["ipv4_address"]
    images: dict[str, str] = {}
    try:
        ensure_present(PYTHON_IMAGE)
        if fixtures:
            images.update(_fixture_images(project, registry))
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
        yield Stack(project, env, up, agent_address, client, images)
    finally:
        docker("rm", "--force", client, check=False)
        compose(
            "down", "--volumes", "--remove-orphans", "--rmi", "local",
            env=env, files=(COMPOSE_FILE,), project=project, check=False, timeout=600,
        )  # fmt: skip
        docker("rm", "--force", "--volumes", registry, check=False)
        # What was built and what the agent's preload pulled, so that nothing of a run stays.
        forget_images(project)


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


async def worker(queue, found, unanswered):
    for host, port in queue:
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), 1.0)
        except (TimeoutError, asyncio.TimeoutError):
            unanswered.append((host, port))
            continue
        except OSError:
            continue
        writer.close()
        found.append([host, port])


async def pass_over(targets, found):
    queue, unanswered = iter(targets), []
    await asyncio.gather(*(worker(queue, found, unanswered) for _ in range(1024)))
    return unanswered


async def main():
    found = []
    # A first packet lost among so many is sent again after a second, which is when a try gives up:
    # what stayed unanswered is asked once more. A port that refused has answered.
    await pass_over(await pass_over(TARGETS, found), found)
    print(json.dumps(sorted(found)))


asyncio.run(main())
"""


def scan(container: str, hosts: list[str]) -> list[tuple[str, int]]:
    result = subprocess.run(
        ["docker", "exec", "--interactive", container, "python", "-", json.dumps(hosts)],
        input=SCAN, capture_output=True, text=True, check=True, timeout=900,
    )  # fmt: skip
    return [(host, port) for host, port in json.loads(result.stdout)]


def streaming_web_body(
    images: dict[str, str], instance_id: str, run_id: str, minigame_id: str
) -> dict[str, Any]:
    """A deploy of the single-container web fixture as the worker sends it, under the instance id
    the seeded `minigame_instance` row carries — the id the proxy configuration names its upstream
    by (gf-<id>-main): the main container publishes its page; no companion, no callback."""
    return {
        "instance_id": instance_id,
        "run_id": run_id,
        "minigame_id": minigame_id,
        "callback": None,
        "main": {
            "image": images[STREAMING_WEB],
            "alias": None,
            "publishes": True,
            "resources": {"cpu": "0.5", "memory": "128M", "pids": 64},
        },
        "companion": None,
        "credentials": {"management_token": secrets.token_urlsafe(32), "peer_token": None},
    }


# --- Task 8 Step 3: the event state, seeded through the backend image -------------------------

# Stands in for the start job and provisioning (Tasks 10 and 12), which do not exist yet: the
# rows they will leave behind, written directly. Run inside the backend container as
# `python - <event domain>`, so the sessions are signed with the installation's own key and the
# rows land in the stack's own database. One running run of three games: `ahab` and `moby`, whose
# pinned artifacts are in the local store (so their routers are rendered), and `gone`, whose
# artifact is not (so its router is skipped and its host falls to the catch-all). Team A has ahab
# active, team B has gone active, team C has nothing active, team D has moby active; player E, with
# nothing active, is the other user whose session a game's page plants. Team F has ahab active and
# moby startable, for the case that solves the one and starts the other (M3 Task 20, item (l)):
# both routed games are flag games, team F's flag for ahab stands in the vault, and both instances
# hold a management credential, without which the worker provisions nothing. Players A and F also
# get a password, for the browser's real login. Prints the ids, hostnames, session tokens, the flag
# and that password as JSON.
SEED = """\
import json, sys, uuid

from gameframework.config import get_settings
from gameframework.db.models.authoring import (
    Challenge, DefinitionStatus, EventDefinition, RewardDefinition, RewardType, ScoringMode,
    UnlockMode,
)
from gameframework.db.models.identity import Role, User
from gameframework.db.models.infrastructure import ArtifactType, InstalledArtifact
from gameframework.db.models.play import TeamChallenge, TeamChallengeState
from gameframework.db.models.runs import EventParticipation, EventRun, ExportState, RunStatus, Team
from gameframework.db.models.runtime import InstanceHealth, MinigameInstance, SolveMode
from gameframework.db.session import get_engine
from gameframework.services.passwords import hash_password
from gameframework.services.sessions import issue_session, session_binding
from gameframework.services.vault import VaultCrypto, store_vault_value
from sqlalchemy.orm import Session

domain = sys.argv[1]
settings = get_settings()
DIGEST = {g: "sha256:" + c * 64 for g, c in (("ahab", "a"), ("gone", "b"), ("moby", "c"))}
PASSWORD = "correct horse battery staple"
FLAG = "flag{left-open}"
# The reward each routed game produces; a name is unique in an event.
REWARD = {"ahab": "flag", "moby": "flag_moby"}

with Session(get_engine()) as db:
    definition = EventDefinition(
        slug="hygiene", source_version="1.0.0", name={"en": "Hygiene"}, story={"en": "Story"},
        status=DefinitionStatus.draft, revision=1, unlock_mode=UnlockMode.manual,
        scoring_mode=ScoringMode.casual, language_default="en", contract_version=">=0.1,<1.0",
        gamemaster_enabled=False, privacy_notice_md="notice",
    )
    db.add(definition)
    db.flush()
    run = EventRun(
        event_definition_id=definition.id, definition_revision=1, status=RunStatus.running,
        unlock_mode=UnlockMode.manual, scoring_mode=ScoringMode.casual,
        participation_mode="teams", gamemaster_enabled=False, language_default="en",
        grace_period_days=7, export_state=ExportState.pending,
    )
    db.add(run)
    db.flush()
    challenges, instances = {}, {}
    for order, game in enumerate(("ahab", "gone", "moby"), start=1):
        challenges[game] = Challenge(
            event_definition_id=definition.id, slug=game, order_num=order,
            title={"en": game}, text={"en": game}, minigame_id=game,
            minigame_version_range=">=1.0,<2.0", minigame_version="1.0.0",
            minigame_image_digest=DIGEST[game], minigame_host_label=game, points=10,
            hint_cost=1, hint_cap=10,
        )
        instances[game] = MinigameInstance(
            id=uuid.uuid4(), event_run_id=run.id, minigame_id=game, solve_mode=SolveMode.flag,
            image_ref=f"registry/{game}:1.0.0", image_digest=DIGEST[game],
            health=InstanceHealth.unknown, hostname=f"{game}.{domain}",
        )
    db.add_all([*challenges.values(), *instances.values()])
    # gone's pin is not in the local store.
    # Both are flag games, each producing the token it is solved by (data-model.md §3.15).
    for game in ("ahab", "moby"):
        db.add(InstalledArtifact(
            type=ArtifactType.minigame, artifact_id=game, version="1.0.0", verified=False,
            image_digest=DIGEST[game],
            manifest={
                "schema_version": 1, "contract": ">=0.1,<1.0", "id": game, "version": "1.0.0",
                "name": {"en": game}, "description": {"en": game},
                "image": f"ghcr.io/org/{game}", "http": {"port": 8000}, "solve_mode": "flag",
                "rewards": {"produces": [{"name": REWARD[game], "type": "token"}]},
                "resources": {"cpu": "0.5", "memory": "512M"},
            },
        ))
    db.flush()
    for game in ("ahab", "moby"):
        instances[game].management_token_encrypted = VaultCrypto(settings).encrypt(
            b"management-token-of-the-seed", instances[game].id
        )
    produced = {
        game: RewardDefinition(
            producer_challenge_id=challenges[game].id, name=name, type=RewardType.token
        )
        for game, name in REWARD.items()
    }
    db.add_all(produced.values())
    db.flush()
    active = {"a": "ahab", "b": "gone", "c": None, "d": "moby", "e": None, "f": "ahab"}

    def session_of(user):
        token, row = issue_session(db, user, settings)
        return {"token": token, "binding": session_binding(row.id, settings)}

    out = {
        "run_id": str(run.id),
        "instances": {game: str(row.id) for game, row in instances.items()},
        "hosts": {game: row.hostname for game, row in instances.items()},
        "challenges": {game: str(row.id) for game, row in challenges.items()},
        "flag": FLAG,
        "players": {},
    }
    for label, game in active.items():
        user = User(
            username=f"player-{label}-{uuid.uuid4().hex[:8]}",
            password_hash=hash_password(PASSWORD) if label in ("a", "f") else "hash",
            role=Role.player, is_active=True, must_change_password=False,
            preferred_language="en",
        )
        db.add(user)
        db.flush()
        team = Team(
            event_run_id=run.id, name=f"Team {label}", handle=f"team-{label}",
            captain_user_id=user.id,
        )
        db.add(team)
        db.flush()
        db.add(EventParticipation(
            user_id=user.id, event_run_id=run.id, handle=f"p-{label}", team_id=team.id,
        ))
        for name, challenge in challenges.items():
            state = TeamChallengeState.active if name == game else TeamChallengeState.startable
            db.add(TeamChallenge(
                team_id=team.id, challenge_id=challenge.id, state=state, provision_attempts=0,
            ))
        if label == "f":
            store_vault_value(
                db, run=run, team=team, reward_definition=produced["ahab"],
                value=json.dumps({"token": FLAG}).encode(), settings=settings,
            )
        db.commit()
        out["players"][label] = {
            "user": str(user.id), "team": str(team.id), "username": user.username,
        }
        if label == "e":
            # The other user of the planted cookie: its sessions are the ones a test plants in a
            # browser, each its own, so that a case which revokes one leaves the others live.
            out["plants"] = [session_of(user) for _ in range(4)]
        else:
            out["players"][label].update(session_of(user))
    out["password"] = PASSWORD
    print(json.dumps(out))
"""

# Sets the seeded run's status, as the pause and resume actions will (Task 10 and later). Run
# inside the backend container as `python - <run id> <status>`.
SET_RUN_STATUS = """\
import sys, uuid

from gameframework.db.models.runs import EventRun, RunStatus
from gameframework.db.session import get_engine
from sqlalchemy.orm import Session

with Session(get_engine()) as db:
    run = db.get(EventRun, uuid.UUID(sys.argv[1]))
    run.status = RunStatus(sys.argv[2])
    db.commit()
"""


def in_backend(stack: Stack, script: str, *args: str, timeout: float = 120) -> str:
    """Run `script` with the backend image's Python inside the stack's backend container. `timeout`
    bounds each of the two calls it takes: finding the container, and running the script."""
    backend = stack.container("backend", timeout=timeout)
    done = subprocess.run(
        ["docker", "exec", "--interactive", backend, "python", "-", *args],
        input=script, capture_output=True, text=True, check=False, timeout=timeout,
    )  # fmt: skip
    assert done.returncode == 0, f"the script failed ({done.returncode}):\n{done.stderr[-4000:]}"
    return done.stdout


def seed_event(stack: Stack) -> dict[str, Any]:
    return json.loads(in_backend(stack, SEED, REQUIRED["GF_EVENT_DOMAIN"]))


def set_run_status(stack: Stack, run_id: str, status: str) -> None:
    in_backend(stack, SET_RUN_STATUS, run_id, status)


# --- Task 8 Step 3: a player's client, on the player network ----------------------------------

# Sends each request it is given, as given, over TLS to the proxy's websecure entrypoint, and
# prints every response: status, every header in order, the body. Run as `python - <proxy address>`
# with the requests as JSON on stdin: [{"method", "host", "path", "headers": [[name, value]],
# "body"?}]. The Host header is the request's `host`, verbatim — a spelling the client chose, never
# normalized. A `body`, if there is one, is sent as UTF-8 with its Content-Length. No SNI: the
# address is an IP, and every router uses the default TLS options.
REQUEST = """\
import base64, http.client, json, ssl, sys

context = ssl.create_default_context()
context.check_hostname = False
context.verify_mode = ssl.CERT_NONE
answers = []
for request in json.load(sys.stdin):
    connection = http.client.HTTPSConnection(sys.argv[1], 443, context=context, timeout=30)
    connection.putrequest(
        request["method"], request["path"], skip_host=True, skip_accept_encoding=True
    )
    connection.putheader("Host", request["host"])
    for name, value in request["headers"]:
        connection.putheader(name, value)
    sent = request.get("body")
    data = sent.encode() if sent is not None else None
    if data is not None:
        connection.putheader("Content-Length", str(len(data)))
    connection.putheader("Connection", "close")
    connection.endheaders(data)
    response = connection.getresponse()
    body = response.read()
    answers.append({
        "status": response.status,
        "headers": [[name, value] for name, value in response.getheaders()],
        "body": base64.b64encode(body).decode(),
    })
    connection.close()
print(json.dumps(answers))
"""


@dataclass
class Player:
    """A client on a network whose subnet is GF_PLAYER_NETWORK_CIDR, which the proxy is attached
    to: the source address every published route's allowlist accepts (ADR-0008 rule 7)."""

    container: str
    proxy_address: str
    network: str

    def send(self, requests: list[dict[str, Any]]) -> list[dict[str, Any]]:
        result = subprocess.run(
            ["docker", "exec", "--interactive", self.container, "python", "-c", REQUEST,
             self.proxy_address],
            input=json.dumps(requests), capture_output=True, text=True, check=True, timeout=600,
        )  # fmt: skip
        return json.loads(result.stdout)


@contextmanager
def player_network(stack: Stack) -> Generator[Player]:
    network = f"{stack.project}-players"
    client = f"{stack.project}-player"
    proxy = stack.container("traefik")
    try:
        docker("network", "create", "--subnet", REQUIRED["GF_PLAYER_NETWORK_CIDR"], network)
        docker("network", "connect", "--ip", EDGE_ADDRESS, network, proxy)
        docker(
            "run", "--detach", "--name", client, "--network", network,
            "--entrypoint", "sleep", PYTHON_IMAGE, "7200",
        )  # fmt: skip
        attached = stack.inspect(proxy)["NetworkSettings"]["Networks"][network]
        yield Player(client, attached["IPAddress"], network)
    finally:
        docker("rm", "--force", client, check=False)
        docker("network", "disconnect", "--force", network, proxy, check=False)
        docker("network", "rm", network, check=False)


@contextmanager
def ssh_client(
    name: str, network: str, image: str, hosts: dict[str, str] | None = None
) -> Generator[None]:
    """A throwaway container holding the `ssh` client, on the player network. Removed before the
    network is: a network with a container on it is not removed. `hosts` are the names it knows
    beside the network's own, each with its address."""
    known = [f"--add-host={host}:{address}" for host, address in (hosts or {}).items()]
    docker(
        "run", "--detach", "--name", name, "--network", network, *known,
        "--entrypoint", "sleep", image, "1800",
    )  # fmt: skip
    try:
        yield
    finally:
        docker("rm", "--force", name, check=False)


# --- Task 8 Step 3: what Traefik made of the backend's configuration ---------------------------

# The line Traefik logs when it refuses a polled document; it then keeps the last one it
# accepted, so a refusal shows here and not in what the edge answers.
DECODE_ERROR = "cannot decode configuration data"
POLL = '"GET /internal/traefik-config HTTP/1.1" 200'


def proxy_log(stack: Stack) -> str:
    logs = docker("logs", stack.container("traefik"))
    return logs.stdout + logs.stderr


def polls(stack: Stack) -> int:
    """How many configuration polls the backend has answered: its access log's count."""
    logs = docker("logs", stack.container("backend"))
    return (logs.stdout + logs.stderr).count(POLL)


def await_poll(stack: Stack, after: int) -> None:
    """Until Traefik has polled the backend at least twice more than `after` — so a document
    rendered before the first of them has been fetched whole by the second."""
    deadline = time.monotonic() + 60
    while polls(stack) < after + 2:
        assert time.monotonic() < deadline, "Traefik stopped polling the backend"
        time.sleep(1)


def send_from(container: str, proxy_address: str, requests: list[dict[str, Any]]) -> list[Any]:
    """The REQUEST client run inside any container that has Python — a deployed game's included —
    against the proxy at `proxy_address` on a network that container shares with it."""
    result = subprocess.run(
        ["docker", "exec", "--interactive", container, "python", "-c", REQUEST, proxy_address],
        input=json.dumps(requests), capture_output=True, text=True, check=True, timeout=600,
    )  # fmt: skip
    return json.loads(result.stdout)


# --- Task 8 Step 3: a real browser, for the client-side half of cookie planting -----------------

# Headless Chromium as Playwright ships it, by digest (Daniel's ruling, Task 8 Step 3): the image
# carries the browser builds and Python, not the playwright package, so the harness drives the
# browser over the DevTools protocol from a stdlib-only script. The script runs inside the browser
# container, whose debugging port listens on the container's own loopback and is never published.
BROWSER_IMAGE = (
    "mcr.microsoft.com/playwright/python@sha256:"
    "480ed4660a817474a498c4d4f8cd58871a6d4354e57aa048d8ed53c3f2cc17f6"
)

# Run as `python3 - <config as JSON>`. Every host resolves to the proxy's address on the player
# network; the proxy's default certificate is accepted. Each step is a navigation to a page of an
# origin and a same-origin fetch with credentials from it, so every status is read through the
# browser's own cookie jar. Every wait is bounded: a browser that cannot be driven raises, and the
# script exits non-zero. Each script is this prelude — the browser and the client that drives it —
# followed by one scenario's steps, and prints what it observed as JSON.
BROWSER_PRELUDE = r"""
import base64, glob, json, os, socket, struct, subprocess, sys, time, urllib.request

config = json.loads(sys.argv[1])
TIMEOUT = 30
PORT = 9222
chrome = glob.glob(
    "/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-linux*/chrome-headless-shell"
)
assert len(chrome) == 1, chrome
browser = subprocess.Popen(
    [chrome[0], "--headless", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
     f"--remote-debugging-port={PORT}", "--remote-debugging-address=127.0.0.1",
     "--user-data-dir=/tmp/profile", "--ignore-certificate-errors",
     f"--host-resolver-rules=MAP * {config['proxy']}", "about:blank"],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)


def until(what, check, seconds=TIMEOUT):
    deadline = time.monotonic() + seconds
    while True:
        try:
            value = check()
            if value:
                return value
        except OSError:
            pass
        if time.monotonic() > deadline:
            raise TimeoutError(f"timed out waiting for {what}")
        time.sleep(0.2)


def http(method, path):
    request = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", method=method)
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read())


class DevTools:
    # RFC 6455 client framing, enough for the DevTools protocol: masked text frames out, text and
    # continuation frames in.
    def __init__(self, url):
        host_port, _, path = url.removeprefix("ws://").partition("/")
        host, _, port = host_port.partition(":")
        self.sock = socket.create_connection((host, int(port)), timeout=TIMEOUT)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(
            f"GET /{path} HTTP/1.1\r\nHost: {host_port}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            .encode()
        )
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(1)
            if not chunk:
                raise ConnectionError("the DevTools handshake closed")
            head += chunk
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise ConnectionError(head)
        self.next_id = 0
        self.events = []

    def exactly(self, size):
        data = b""
        while len(data) < size:
            chunk = self.sock.recv(size - len(data))
            if not chunk:
                raise ConnectionError("the DevTools connection closed")
            data += chunk
        return data

    def receive(self):
        message = b""
        while True:
            first, second = self.exactly(2)
            length = second & 0x7F
            if length == 126:
                (length,) = struct.unpack(">H", self.exactly(2))
            elif length == 127:
                (length,) = struct.unpack(">Q", self.exactly(8))
            message += self.exactly(length)
            if first & 0x80:
                return json.loads(message)

    def send(self, payload):
        data = json.dumps(payload).encode()
        mask = os.urandom(4)
        if len(data) < 126:
            head = struct.pack(">BB", 0x81, 0x80 | len(data))
        elif len(data) < 1 << 16:
            head = struct.pack(">BBH", 0x81, 0x80 | 126, len(data))
        else:
            head = struct.pack(">BBQ", 0x81, 0x80 | 127, len(data))
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def call(self, method, **params):
        self.next_id += 1
        self.send({"id": self.next_id, "method": method, "params": params})
        deadline = time.monotonic() + TIMEOUT
        while time.monotonic() < deadline:
            message = self.receive()
            if message.get("id") == self.next_id:
                if "error" in message:
                    raise RuntimeError(f"{method}: {message['error']}")
                return message["result"]
            self.events.append(message)
        raise TimeoutError(method)

    def navigate(self, url):
        self.events.clear()
        result = self.call("Page.navigate", url=url)
        if result.get("errorText"):
            raise RuntimeError(f"{url}: {result['errorText']}")
        deadline = time.monotonic() + TIMEOUT
        while not any(e.get("method") == "Page.loadEventFired" for e in self.events):
            if time.monotonic() > deadline:
                raise TimeoutError(f"load of {url}")
            self.events.append(self.receive())

    def fetch(self, path, method="GET", headers=None, body=None):
        options = {"method": method, "credentials": "include", "headers": headers or {}}
        if body is not None:
            options["body"] = json.dumps(body)
        expression = (
            f"fetch({json.dumps(path)}, {json.dumps(options)}).then(async r => ({{"
            "status: r.status, body: await r.text(), headers: [...r.headers.entries()]}))"
        )
        result = self.call(
            "Runtime.evaluate", expression=expression, awaitPromise=True, returnByValue=True
        )
        if "exceptionDetails" in result:
            raise RuntimeError(f"fetch {path}: {result['exceptionDetails']}")
        return result["result"]["value"]

    def jar(self):
        cookies = self.call("Network.getAllCookies")["cookies"]
        return [
            {key: c[key] for key in ("name", "value", "domain", "path", "httpOnly")}
            for c in cookies if c["name"] in ("__Secure-gf_session", "__Host-gf_binding")
        ]

    def evaluate(self, expression):
        result = self.call(
            "Runtime.evaluate", expression=expression, awaitPromise=True, returnByValue=True
        )
        if "exceptionDetails" in result:
            raise RuntimeError(f"{expression}: {result['exceptionDetails']}")
        return result["result"].get("value")


def new_tab():
    target = http("PUT", "/json/new?about:blank")
    tab = DevTools(target["webSocketDebuggerUrl"])
    tab.call("Page.enable")
    tab.call("Network.enable")
    return tab


def post_as_the_player(tools, path, body=None):
    # From a page of the framework's origin, with the CSRF token its own pages fetch.
    token = json.loads(tools.fetch("/api/v1/auth/csrf")["body"])["csrf_token"]
    headers = {"X-CSRF-Token": token}
    if body is not None:
        headers["Content-Type"] = "application/json"
    return tools.fetch(path, "POST", headers, body)


def log_in(tools, framework):
    # Through the real route, from a page of the framework's origin.
    tools.navigate(f"{framework}/")
    credentials = {"username": config["username"], "password": config["password"]}
    return post_as_the_player(tools, "/api/v1/auth/login", credentials)
"""

# The planted cookie (M3 Task 8 Step 3): one record per case.
BROWSER = (
    BROWSER_PRELUDE
    + r"""
try:
    version = until("the DevTools endpoint", lambda: http("GET", "/json/version"))
    tools = new_tab()
    framework, game = f"https://{config['framework']}", f"https://{config['game']}"
    records = []
    for case, plan in config["cases"].items():
        tools.call("Network.clearBrowserCookies")
        record = {"case": case, "browser": version.get("Browser")}
        path = plan["path"]
        probe = path.rstrip("/") + "/probe"
        record["login"] = log_in(tools, framework)
        # The positive control: the same calls as the logged-in player.
        record["control_api"] = tools.fetch("/api/v1/auth/session")
        tools.navigate(f"{game}/")
        record["control_game"] = tools.fetch(probe)
        # The game's page plants the other user's session for a parent domain of its host.
        plant = f"{game}/plant?value={plan['planted']}&path={path}&above={plan.get('above', 1)}"
        page = tools
        if plan.get("logout"):
            # Opened in a tab of its own while the player holds a session, and still there, to
            # plant, after they logged out: the proxy serves a game to no one without a session.
            page = new_tab()
            page.navigate(f"{plant}&later=1")
            # No app document either: the shell would read the session beside the log out.
            tools.navigate(f"{framework}/no-app.txt")
            record["logout"] = post_as_the_player(tools, "/api/v1/auth/logout")
            record["jar_after_logout"] = tools.jar()
            page.evaluate("plant()")
        else:
            page.navigate(plant)
        record["jar_after_plant"] = tools.jar()
        record["game_after"] = page.fetch(probe)
        # A document of the framework's origin that is no app: the shell reads the session when
        # it loads, and its read would be the first answer after the planted cookie (M4 Task 13).
        tools.navigate(f"{framework}/no-app.txt")
        record["api_first"] = tools.fetch("/api/v1/auth/session")
        record["jar_after_first"] = tools.jar()
        record["api_second"] = tools.fetch("/api/v1/auth/session")
        record["jar_after_second"] = tools.jar()
        records.append(record)
    print(json.dumps(records))
finally:
    browser.kill()
"""
)

# A game's page puts the framework's page in a frame, the player logged in (M3 Task 20, E-a-1).
# The wait ends with the frame's load, which the browser's own error page raises too.
FRAMED = (
    BROWSER_PRELUDE
    + r"""
try:
    until("the DevTools endpoint", lambda: http("GET", "/json/version"))
    tools = new_tab()
    framework, game = f"https://{config['framework']}", f"https://{config['game']}"
    record = {"login": log_in(tools, framework)}
    tools.navigate(f"{game}/")
    record["loaded"] = tools.evaluate(
        "new Promise(resolve => { const frame = document.createElement('iframe');"
        f" frame.src = {json.dumps(framework + '/')}; frame.onload = () => resolve(true);"
        " setTimeout(() => resolve(false), 10000); document.body.appendChild(frame); })"
    )
    tree = tools.call("Page.getFrameTree")["frameTree"]
    record["frames"] = [
        {"url": c["frame"]["url"], "unreachable": c["frame"].get("unreachableUrl")}
        for c in tree.get("childFrames", [])
    ]
    print(json.dumps(record))
finally:
    browser.kill()
"""
)

# The logged-in player opens a game's page that is answered with Clear-Site-Data (E-b-1).
CLEARED = (
    BROWSER_PRELUDE
    + r"""
try:
    until("the DevTools endpoint", lambda: http("GET", "/json/version"))
    tools = new_tab()
    framework, game = f"https://{config['framework']}", f"https://{config['game']}"
    record = {"login": log_in(tools, framework), "jar_before": tools.jar()}
    tools.navigate(f"{game}/clear-site-data")
    record["jar_after"] = tools.jar()
    tools.navigate(f"{framework}/")
    record["session_after"] = tools.fetch("/api/v1/auth/session")
    print(json.dumps(record))
finally:
    browser.kill()
"""
)

# A page of the first game stays open while the player solves it and starts the second, and then
# acts on the second (M3 Task 20, item (l)). The second game's own page does the same first, the
# control.
LEFT_OPEN = (
    BROWSER_PRELUDE
    + r"""
def opened(url):
    return (
        "new Promise(resolve => { const socket = new WebSocket(" + json.dumps(url) + ");"
        " socket.onopen = () => { socket.close(); resolve('open'); };"
        " socket.onerror = () => resolve('refused'); })"
    )


try:
    until("the DevTools endpoint", lambda: http("GET", "/json/version"))
    tools = new_tab()
    framework = f"https://{config['framework']}"
    second = config["second_host"]
    record = {"login": log_in(tools, framework)}
    page = new_tab()
    page.navigate(f"https://{config['first_host']}/?by=first-page")
    # In the framework's tab the player solves the first challenge and starts the second.
    record["flag"] = post_as_the_player(
        tools, f"/api/v1/challenges/{config['first']}/flag", {"flag": config["flag"]}
    )
    record["start"] = post_as_the_player(tools, f"/api/v1/challenges/{config['second']}/start")

    def state():
        answer = tools.fetch(f"/api/v1/challenges/{config['second']}")
        record["second_state"] = json.loads(answer["body"]).get("state")
        return record["second_state"] == "active"

    until("the second challenge to be active", state, 90)
    own = new_tab()
    own.navigate(f"https://{second}/")
    record["own_post"] = own.fetch("/posted?by=own", "POST")
    record["own_socket"] = own.evaluate(opened(f"wss://{second}/ws?by=own"))
    record["left_post"] = page.evaluate(
        f"fetch({json.dumps(f'https://{second}/posted?by=left-open')}, "
        "{method: 'POST', mode: 'no-cors', credentials: 'include', body: 'x'})"
        ".then(() => 'sent', error => 'failed: ' + error)"
    )
    record["left_socket"] = page.evaluate(opened(f"wss://{second}/ws?by=left-open"))
    print(json.dumps(record))
finally:
    browser.kill()
"""
)


def browse(network: str, config: dict[str, Any], script: str = BROWSER) -> Any:
    """A browser script, in a throwaway container of BROWSER_IMAGE on `network`."""
    result = subprocess.run(
        ["docker", "run", "--rm", "--interactive", "--network", network, "--shm-size", "256m",
         "--entrypoint", "python3", BROWSER_IMAGE, "-", json.dumps(config)],
        input=script, capture_output=True, text=True, timeout=600,
    )  # fmt: skip
    assert result.returncode == 0, result.stderr[-4000:]
    return json.loads(result.stdout)


# --- Task 8 Step 4: forward-auth's cost --------------------------------------------------------

# Run as `python - <secret> <cookie> <host> <warm-up> <calls>` in a container on the edge network:
# `GET /internal/forward-auth` exactly as Traefik's forwardAuth sends it — the proxy secret, the
# client's Cookie header, X-Forwarded-Host — over one kept-alive connection, sequentially. Prints
# every timed call's wall time in seconds; a warm-up of untimed calls comes first.
FORWARD_AUTH_TIMING = """\
import http.client, json, sys, time

secret, cookie, host, warm, calls = sys.argv[1:4] + [int(n) for n in sys.argv[4:6]]
headers = {"X-Gameframework-Proxy-Secret": secret, "Cookie": cookie, "X-Forwarded-Host": host}
connection = http.client.HTTPConnection("backend", 8000, timeout=10)
timings = []
for index in range(warm + calls):
    started = time.perf_counter()
    connection.request("GET", "/internal/forward-auth", headers=headers)
    response = connection.getresponse()
    response.read()
    elapsed = time.perf_counter() - started
    assert response.status == 200, response.status
    if index >= warm:
        timings.append(elapsed)
print(json.dumps(timings))
"""


def time_forward_auth(stack: Stack, cookie: str, host: str, warm: int, calls: int) -> list[float]:
    result = subprocess.run(
        ["docker", "run", "--rm", "--interactive", "--network", f"{stack.project}_edge",
         "--entrypoint", "python", PYTHON_IMAGE, "-", REQUIRED["GF_PROXY_SECRET"], cookie, host,
         str(warm), str(calls)],
        input=FORWARD_AUTH_TIMING, capture_output=True, text=True, timeout=900,
    )  # fmt: skip
    assert result.returncode == 0, result.stderr[-4000:]
    return json.loads(result.stdout)


# --- Task 10 Step 4: a run started through the real route ---------------------------------------

# Run inside the backend container as `python - <config as JSON>`: everything a start needs short of
# the start itself, through the real application — the real routes (authoring, publication, run
# creation, the preflight, which asks the stack's own agent) over the stack's own database. The
# application is driven in-process (`TestClient`, over the real `app`) because the API's port is not
# published and its session cookies are `Secure`; nothing of the application is replaced.
#
# What it writes directly is what no route writes: an administrator with a password, the installed
# artifacts (the drop-in import is Task 14's), and the roster — one team of one. Any run still
# running or paused from an earlier test is finished first, since a start is refused beside one,
# and any start job still live is parked.
# Prints the run's id and the administrator's login.
SETUP_RUN = """\
import json, sys, uuid
from datetime import UTC, datetime

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from gameframework.db.models.identity import Role, User
from gameframework.db.models.infrastructure import ArtifactType, InstalledArtifact, Job, JobState
from gameframework.db.models.runs import EventParticipation, EventRun, RunStatus, Team
from gameframework.db.session import get_engine
from gameframework.main import app
from gameframework.services.passwords import hash_password

config = json.loads(sys.argv[1])
PASSWORD = "correct horse battery staple"
username = f"admin-{uuid.uuid4().hex[:8]}"

with Session(get_engine()) as db:
    active = (RunStatus.running, RunStatus.paused)
    for run in db.execute(select(EventRun).where(EventRun.status.in_(active))).scalars():
        run.status = RunStatus.finished
        run.paused_at = None
        run.finished_at = datetime.now(UTC)
    # And any `start` job an earlier test left live, which the worker would otherwise run for a run
    # that is no longer the one under test.
    for job in db.execute(select(Job).where(
        Job.job_type == "start", Job.state.in_((JobState.pending, JobState.leased))
    )).scalars():
        job.state = JobState.dead
        job.lease_owner = None
        job.lease_expires_at = None
    db.add(User(
        username=username, password_hash=hash_password(PASSWORD), role=Role.admin,
        is_active=True, must_change_password=False, preferred_language="en",
    ))
    for game in config["games"]:
        stale = db.execute(select(InstalledArtifact).where(
            InstalledArtifact.type == ArtifactType.minigame,
            InstalledArtifact.artifact_id == game["id"],
        )).scalars().all()
        for row in stale:
            db.delete(row)
        db.flush()
        db.add(InstalledArtifact(
            type=ArtifactType.minigame, artifact_id=game["id"], version="1.0.0", verified=False,
            image_digest=game["digest"], companion_image_digest=game.get("companion_digest"),
            manifest=game["manifest"],
        ))
    db.commit()

challenges = []
for order, game in enumerate(config["games"], start=1):
    challenge = {
        "id": f"chal-{order}", "order": order, "title": {"en": game["id"]},
        "text": {"en": game["id"]}, "points": 10,
        "minigame": {"id": game["id"], "version": ">=1.0,<2.0"},
    }
    if game.get("tcp_port"):
        port = game["tcp_port"]
        challenge["text"] = {"en": "ssh p@{{minigame.host}} -p {{minigame.port.%d}}" % port}
    if "produces" in game:
        challenge["rewards"] = {"produces": game["produces"]}
    elif game.get("tcp_port") or game.get("flag"):
        # A reward name is unique in an event: a game that is not the first names its own.
        name = game["flag"] if isinstance(game.get("flag"), str) else "flag"
        challenge["rewards"] = {"produces": [{"name": name, "type": "token"}]}
    challenges.append(challenge)

with TestClient(app, base_url=config["origin"], client=("127.0.0.1", 50000)) as client:
    def call(method, path, **kwargs):
        headers = kwargs.pop("headers", {})
        if method != "GET":
            headers["X-CSRF-Token"] = client.get("/api/v1/auth/csrf").json()["csrf_token"]
        response = client.request(method, "/api/v1" + path, headers=headers, **kwargs)
        assert response.status_code < 300, (method, path, response.status_code, response.text)
        return response.json()

    call("POST", "/auth/login", json={"username": username, "password": PASSWORD})
    draft = call("POST", "/event-definitions")
    patched = call(
        "PATCH", f"/event-definitions/{draft['id']}", json={"challenges": challenges},
        headers={"If-Match": "1"},
    )
    published = call("POST", f"/event-definitions/{patched['id']}/publish")
    run = call("POST", f"/event-definitions/{published['id']}/runs")
    players = []
    with Session(get_engine()) as db:
        for handle in config.get("teams", ["team"]):
            user = User(
                username=f"player-{uuid.uuid4().hex[:8]}", password_hash=hash_password(PASSWORD),
                role=Role.player, is_active=True, must_change_password=False,
                preferred_language="en",
            )
            db.add(user)
            db.flush()
            team = Team(
                event_run_id=uuid.UUID(run["id"]), name=f"Team {handle}", handle=handle,
                captain_user_id=user.id,
            )
            db.add(team)
            db.flush()
            db.add(EventParticipation(
                user_id=user.id, event_run_id=uuid.UUID(run["id"]), handle=f"p-{handle}",
                team_id=team.id,
            ))
            players.append({"team": handle, "team_id": str(team.id), "username": user.username})
        db.commit()
    preflight = call("POST", f"/runs/{run['id']}/preflight")
    assert preflight["passed"], preflight["errors"]
    print(json.dumps({
        "run_id": run["id"], "username": username, "password": PASSWORD, "players": players,
        "warnings": preflight["warnings"],
    }))
"""

# Run inside the backend container as `python - <config as JSON>`: the administrator logs in and
# sends `action` (`start` unless the config names another), through the real route, and the answer
# is printed. The job it enqueues is the worker container's to run.
START_RUN = """\
import json, sys

from fastapi.testclient import TestClient

from gameframework.main import app

config = json.loads(sys.argv[1])
with TestClient(app, base_url=config["origin"], client=("127.0.0.1", 50000)) as client:
    def post(path, **kwargs):
        token = client.get("/api/v1/auth/csrf").json()["csrf_token"]
        return client.post("/api/v1" + path, headers={"X-CSRF-Token": token}, **kwargs)

    credentials = {"username": config["username"], "password": config["password"]}
    login = post("/auth/login", json=credentials)
    assert login.status_code == 200, login.text
    answer = post(
        f"/runs/{config['run_id']}/transition", json={"action": config.get("action", "start")}
    )
    print(json.dumps({"status": answer.status_code, "body": answer.json()}))
"""


# Run inside the backend container as `python - <config>`: the player logs in through the real
# route, and the session cookie and its binding are printed — to the harness, never to a log.
LOGIN = """\
import json, sys

from fastapi.testclient import TestClient

from gameframework.main import app

config = json.loads(sys.argv[1])
with TestClient(app, base_url=config["origin"], client=("127.0.0.1", 50000)) as client:
    token = client.get("/api/v1/auth/csrf").json()["csrf_token"]
    login = client.post(
        "/api/v1/auth/login", headers={"X-CSRF-Token": token},
        json={"username": config["username"], "password": config["password"]},
    )
    assert login.status_code == 200, login.text
    jar = {c.name: c.value for c in client.cookies.jar}
    cookies = {"cookie": jar["__Secure-gf_session"], "binding": jar.get("__Host-gf_binding", "")}
    print(json.dumps(cookies))
"""


def pair_web_manifest(images: dict[str, str]) -> dict[str, Any]:
    """The `minigame.yaml` of the two-container fixture: a callback game whose main container
    answers its lifecycle endpoints on the management port and whose companion serves the page."""
    main, companion = images["main"], images["companion"]
    return {
        "digest": main.split("@", 1)[1],
        "companion_digest": companion.split("@", 1)[1],
        "manifest": {
            "schema_version": 1,
            "contract": ">=0.1,<1.0",
            "id": "a-pair",
            "version": "1.0.0",
            "name": {"en": "pair"},
            "description": {"en": "pair"},
            "image": main.split("@", 1)[0],
            "http": {"port": MANAGEMENT_PORT, "player_facing": False},
            "solve_mode": "callback",
            "rewards": {},
            "resources": {"cpu": "0.5", "memory": "128M", "pids": 64},
            "companion": {
                "image": companion,
                "http_port": MANAGEMENT_PORT,
                "resources": {"cpu": "0.5", "memory": "128M", "pids": 64},
            },
        },
        "id": "a-pair",
    }


def lifecycle_web_manifest(images: dict[str, str]) -> dict[str, Any]:
    """The single-container lifecycle fixture as a flag game: no player surface, no TCP port,
    nothing but the four lifecycle endpoints on the management port."""
    reference = images[LIFECYCLE_WEB]
    return {
        "digest": reference.split("@", 1)[1],
        "manifest": {
            "schema_version": 1,
            "contract": ">=0.1,<1.0",
            "id": "d-life",
            "version": "1.0.0",
            "name": {"en": "life"},
            "description": {"en": "life"},
            "image": reference.split("@", 1)[0],
            "http": {"port": MANAGEMENT_PORT, "player_facing": False},
            "solve_mode": "flag",
            "rewards": {"produces": [{"name": "flag", "type": "token"}]},
            "resources": {"cpu": "0.5", "memory": "128M", "pids": 64},
        },
        "id": "d-life",
        "flag": True,
    }


def callback_web_manifest(images: dict[str, str]) -> dict[str, Any]:
    """The callback fixture as a game: a player page and the four lifecycle endpoints on one port,
    `solve_mode: callback`, no reward and no TCP port (SDK contract §3.4, check 11)."""
    reference = images[CALLBACK_WEB]
    return {
        "digest": reference.split("@", 1)[1],
        "manifest": {
            "schema_version": 1,
            "contract": ">=0.1,<1.0",
            "id": "e-callback",
            "version": "1.0.0",
            "name": {"en": "callback"},
            "description": {"en": "callback"},
            "image": reference.split("@", 1)[0],
            "http": {"port": MANAGEMENT_PORT, "player_facing": True},
            "solve_mode": "callback",
            "resources": {"cpu": "0.5", "memory": "128M", "pids": 64},
        },
        "id": "e-callback",
    }


def pair_flag_manifest(images: dict[str, str]) -> dict[str, Any]:
    """The two-container fixture as a flag game: the same images as `pair_web_manifest`, which a
    provision can serve (a callback game it refuses until its token exists)."""
    game = pair_web_manifest(images)
    game["id"] = "c-pair"
    game["flag"] = "pair_flag"
    game["manifest"] = {
        **game["manifest"],
        "id": "c-pair",
        "solve_mode": "flag",
        "rewards": {"produces": [{"name": "pair_flag", "type": "token"}]},
    }
    return game


def streaming_web_manifest(images: dict[str, str], *, health_port: int) -> dict[str, Any]:
    """The single-container fixture as a flag game publishing a TCP port: what the proxy binds in
    step 1, whatever listens behind it. The port its `/internal/health` is probed on is
    `health_port`: the container's own (8000) for a game that comes up healthy, any other for one
    that never does."""
    reference = images[STREAMING_WEB]
    return {
        "digest": reference.split("@", 1)[1],
        "manifest": {
            "schema_version": 1,
            "contract": ">=0.1,<1.0",
            "id": "b-stream",
            "version": "1.0.0",
            "name": {"en": "stream"},
            "description": {"en": "stream"},
            "image": reference.split("@", 1)[0],
            "http": {"port": health_port, "player_facing": False},
            "tcp_ports": [{"port": STREAMING_WEB_TCP_PORT, "protocol": "tcp"}],
            "solve_mode": "flag",
            "rewards": {"produces": [{"name": "flag", "type": "token"}]},
            "resources": {"cpu": "0.5", "memory": "128M", "pids": 64},
        },
        "id": "b-stream",
        "tcp_port": STREAMING_WEB_TCP_PORT,
    }


def prepare_run(
    stack: Stack, games: list[dict[str, Any]], teams: list[str] | None = None
) -> dict[str, Any]:
    """A published definition of `games`, a run of it with one team — or the teams `teams` names,
    each of one player — and a passed preflight, with what it warned of."""
    config = json.dumps(
        {"origin": REQUIRED["GF_FRONTEND_ORIGIN"], "games": games, "teams": teams or ["team"]}
    )
    return json.loads(in_backend(stack, SETUP_RUN, config))


def transition_through_route(
    stack: Stack, prepared: dict[str, Any], action: str, timeout: float = 120
) -> dict[str, Any]:
    """`POST /runs/{id}/transition` `action` through the real route: the status and the body."""
    config = json.dumps({"origin": REQUIRED["GF_FRONTEND_ORIGIN"], "action": action, **prepared})
    return json.loads(in_backend(stack, START_RUN, config, timeout=timeout))


def start_through_route(stack: Stack, prepared: dict[str, Any]) -> dict[str, Any]:
    """`POST /runs/{id}/transition` `start` through the real route: the status and the body."""
    return transition_through_route(stack, prepared, "start")


# --- Task 10 Step 4: watching a start from outside --------------------------------------------


def sql(stack: Stack, statement: str, *, read_only: bool = False, timeout: float = 600) -> str:
    """One statement against the stack's database, through psql in its own container: the rows as
    a test outside the stack sees them, with no application in between. With `read_only` the
    database itself refuses a statement that would write."""
    session = ["--env", "PGOPTIONS=-c default_transaction_read_only=on"] if read_only else []
    done = docker(
        "exec", *session, f"{stack.project}-db-1",
        "psql", "--username", "gameframework", "--dbname", "gameframework",
        "--no-align", "--tuples-only", "--command", statement,
        check=False, timeout=timeout,
    )  # fmt: skip
    if done.returncode:
        raise PsqlError(done.returncode, done.args, done.stdout, done.stderr)
    return done.stdout.strip()


SNAPSHOT = """
select json_build_object(
  'run', (select status from event_run where id = '{run}'),
  'job', (select json_build_object('state', state, 'attempts', attempts, 'error', last_error)
          from job where job_type = 'start' and business_key = '{run}'
          order by created_at desc limit 1),
  'instances', coalesce((select json_agg(json_build_object(
          'game', minigame_id, 'id', id, 'credentials', management_token_encrypted is not null,
          'container', container_ref, 'health', health, 'healthy_at', last_health_at)
          order by minigame_id)
      from minigame_instance where event_run_id = '{run}'), '[]'::json))
"""


def snapshot(stack: Stack, run_id: str) -> dict[str, Any]:
    """The run, its start job and its instances, as the database holds them this instant."""
    return json.loads(sql(stack, SNAPSHOT.format(run=run_id)))


def managed(*kind: str) -> list[str]:
    """The instance ids of every `gf.managed` object of `kind` (`container` or `network`) the
    daemon holds, running or not — what a run leaves behind if it is not removed."""
    listed = docker(
        *kind, "ls", "--all" if kind == ("container",) else "--no-trunc",
        "--filter", "label=gf.managed=1", "--format", '{{.Label "gf.instance"}}',
    ).stdout  # fmt: skip
    return sorted({line for line in listed.splitlines() if line})


def remove_instances(
    stack: Stack, instances: list[str], seconds: float | None = None
) -> dict[str, str]:
    """Each instance removed through the agent, and no row written. Answers what could not be
    confirmed: the instances the agent did not answer `200` for, each with its last answer.

    Without `seconds` each is asked for once. With them, an answer that asking again can change —
    `5xx`, the agent's transient class (contract §7), or none at all — is asked for again; a deploy
    still under way holds its instance and answers `instance_busy`. No removal begins after
    `seconds`. One that has begun gets the whole of what the worker would give it, so all of it is
    over within `seconds` and one call's time; one cut short is not confirmed, as the agent may
    still be at it."""
    deadline = None if seconds is None else time.monotonic() + seconds
    asked, unconfirmed = list(instances), dict[str, str]()
    while True:
        again: list[str] = []
        for instance_id in asked:
            limit: dict[str, float] = {}
            if deadline is not None:
                if time.monotonic() >= deadline:
                    unconfirmed.setdefault(instance_id, "not asked for, the time was up")
                    continue
                # The contract's caller waits for the connection and then for the answer, and the
                # process that does both lasts as long as that together.
                limit = {
                    "timeout": command_bound_seconds("remove_instance") - CONNECT_TIMEOUT_SECONDS,
                    "margin": CONNECT_TIMEOUT_SECONDS,
                }
            body = {"instance_id": instance_id}
            try:
                status, answer = stack.command("remove_instance", body, **limit)
            except (subprocess.SubprocessError, ValueError):
                status, unconfirmed[instance_id] = 0, "no answer"
            else:
                unconfirmed[instance_id] = f"{status} {answer.get('code')}"
            if status == 200:
                del unconfirmed[instance_id]
            elif status == 0 or status >= 500:
                again.append(instance_id)
        asked = again
        if not asked or deadline is None or time.monotonic() >= deadline:
            return unconfirmed
        time.sleep(1)


def remove_every_instance(stack: Stack) -> None:
    """Every instance the agent holds, removed through the agent: a test's own clean-up, so the
    next one starts on a stack that carries no instance (the agent refuses a changed entrypoint
    set while one exists).

    It clears what the framework clears once a removal succeeded — the stored credentials and the
    handles (data-model.md §3.15) — because the next `start` is refused while an instance of
    another run still holds a credential, and a test that flips a run to `finished` with SQL has
    run no `finish` job to do it."""
    unconfirmed = remove_instances(stack, sorted({*managed("container"), *managed("network")}))
    assert unconfirmed == {}
    sql(
        stack,
        "update minigame_instance set management_token_encrypted = null, "
        "peer_token_encrypted = null, container_ref = null, companion_container_ref = null, "
        "health = 'unknown', last_health_at = null",
    )


# Run inside the backend container as `python - <run id>`: the credentials the database holds for
# each instance of the run, decrypted under the stack's own vault key — what the containers' files
# are compared against. Prints {instance id: {"management": ..., "peer": ... or null}}.
STORED_CREDENTIALS = """\
import json, sys, uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from gameframework.config import get_settings
from gameframework.db.models.runtime import MinigameInstance
from gameframework.db.session import get_engine
from gameframework.services.vault import VaultCrypto

crypto = VaultCrypto(get_settings())
out = {}
with Session(get_engine()) as db:
    for instance in db.execute(
        select(MinigameInstance).where(MinigameInstance.event_run_id == uuid.UUID(sys.argv[1]))
    ).scalars():
        def plain(column):
            return None if column is None else crypto.decrypt(column, instance.id).decode()
        out[str(instance.id)] = {
            "management": plain(instance.management_token_encrypted),
            "peer": plain(instance.peer_token_encrypted),
        }
print(json.dumps(out))
"""


def stored_credentials(stack: Stack, run_id: str) -> dict[str, dict[str, str | None]]:
    return json.loads(in_backend(stack, STORED_CREDENTIALS, run_id))


def credential_file(container: str, name: str) -> str | None:
    """What a container holds in `/run/gameframework/<name>` (contract §4), or None if it holds no
    such file."""
    result = docker(
        "exec", container, "cat", f"/run/gameframework/{name}", check=False
    )  # fmt: skip
    return result.stdout if result.returncode == 0 else None


class Creations:
    """What the daemon does to the agent's containers and networks (named `gf-...`, contract §3)
    from construction until `stop`, read live from `docker events`: each creation, start, exit and
    removal, in order, with the time it was seen. Live, because the daemon keeps only the most
    recent events: a stack whose health checks run every few seconds has dropped a run's from its
    history within minutes, and a count read afterwards would find too few.

    Each creation is one entry, so an object created twice — a deploy done twice — appears twice."""

    def __init__(self) -> None:
        self.events: list[tuple[float, str, str, str]] = []
        self._begun = time.monotonic()
        self._process = subprocess.Popen(
            ["docker", "events", "--filter", "type=container", "--filter", "type=network",
             "--filter", "event=create", "--filter", "event=start", "--filter", "event=die",
             "--filter", "event=destroy",
             "--format", "{{.Type}} {{.Action}} {{.Actor.Attributes.name}}"],
            stdout=subprocess.PIPE, text=True,
        )  # fmt: skip
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()
        # The stream is established before the caller does anything that creates.
        time.sleep(1)

    def _read(self) -> None:
        assert self._process.stdout is not None
        for line in self._process.stdout:
            kind, action, name = line.strip().split(" ", 2)
            if name.startswith("gf-"):
                self.events.append((time.monotonic() - self._begun, kind, action, name))

    def of(self, kind: str, action: str) -> list[str]:
        return [name for _, k, a, name in self.events if (k, a) == (kind, action)]

    def lifecycles(self, kind: str) -> dict[str, list[list[str]]]:
        """Per object, each life it had: the actions seen from its creation on, a new life at each
        creation. An object deployed once has one life; one the agent rolled back and created
        again has two, the first ending in its removal."""
        lives: dict[str, list[list[str]]] = {}
        for _, k, action, name in self.events:
            if k != kind:
                continue
            if action == "create":
                lives.setdefault(name, []).append([])
            lives[name][-1].append(action)
        return lives

    def timeline(self) -> str:
        return "\n".join(
            f"{at:8.1f} s  {kind} {action} {name}" for at, kind, action, name in self.events
        )

    def stop(self) -> None:
        time.sleep(1)  # whatever the daemon had already sent
        self._process.terminate()
        self._process.wait(timeout=30)
        self._reader.join(timeout=30)
