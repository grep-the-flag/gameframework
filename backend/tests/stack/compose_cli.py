"""The `docker compose` invocation the stack tests share (M3-Task-Plan.md Task 5).

The environment is controlled completely: an empty `--env-file` keeps a developer's `.env` out,
and the subprocess inherits none of the `GF_*` values `conftest.py` sets, so a variable is
present only because a test supplied it.
"""

import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
COMPOSE_FILE = REPO / "compose.yaml"
DEV_COMPOSE_FILE = REPO / "compose.dev.yaml"

# Every variable the stack refuses to start without, each with a value of its form.
REQUIRED = {
    "GF_FRONTEND_ORIGIN": "https://app.event.test",
    "GF_COOKIE_DOMAIN": "event.test",
    "GF_PLAYER_TCP_HOST": "tcp.event.test",
    "GF_EVENT_DOMAIN": "event.test",
    "GF_TCP_PORT_RANGE": "20000-20099",
    "GF_AGENT_SECRET": "s" * 40,
    "GF_PROXY_SECRET": "p" * 40,
    "DOCKER_SOCKET_GID": "991",
}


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
