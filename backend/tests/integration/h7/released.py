"""The two games as they were released, and the images as the operator gets them.

A pinned manifest is the released one with one thing added, the digest of the release's image. The
file itself says which release that is: its `version` is the tag. What can differ is asked of those
who know, GitHub for the manifest and the registry for the digest, and each failure names who."""

import re
import subprocess
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from gameframework.services.orchestrator import command_bound_seconds

from ..harness import Stack, docker

PLATFORMS = {"linux/amd64", "linux/arm64"}
TRIES = 3
# No pull begins later than this; one that has begun gets the agent's own time.
PULLING_SECONDS = 300


@dataclass(frozen=True)
class Game:
    id: str
    version: str
    image: str
    digest: str
    manifest: str

    @property
    def tag(self) -> str:
        return f"v{self.version}"

    @property
    def reference(self) -> str:
        return f"{self.image}@{self.digest}"


def pinned(directory: Path) -> list[Game]:
    """The games in a directory shaped as the drop-in directory is."""
    games: list[Game] = []
    for path in sorted(directory.glob("*/minigame.yaml")):
        text = path.read_text()
        manifest = yaml.safe_load(text)
        image, _, digest = manifest["image"].partition("@")
        games.append(Game(manifest["id"], manifest["version"], image, digest, text))
    return games


def with_digest(released: str, digest: str) -> str:
    """The released manifest with the digest in its image line, and nothing else touched."""
    pinned_text, lines = re.subn(r"(?m)^(image: [^\s@]+)", rf"\1@{digest}", released)
    assert lines == 1, "a manifest has one image line"
    return pinned_text


def three_times[T](who: str, ask: Callable[[], T]) -> T:
    """What somebody outside answers. Not answering may pass, so it is asked again; whoever does
    not answer at all is named, with what came instead."""
    said = ""
    for attempt in range(TRIES):
        if attempt:
            time.sleep(5)
        try:
            return ask()
        except subprocess.CalledProcessError as error:
            said = str(error.stderr).strip()
        except (OSError, subprocess.TimeoutExpired) as error:
            said = str(error)
    raise AssertionError(f"{who} did not answer, asked {TRIES} times: {said}")


def manifest_at_the_tag(game: Game) -> str:
    repository = game.image.removeprefix("ghcr.io/")
    url = f"https://raw.githubusercontent.com/{repository}/{game.tag}/minigame.yaml"

    def ask() -> str:
        with urllib.request.urlopen(url, timeout=30) as answer:
            return answer.read().decode()

    return three_times(f"GitHub, for {url},", ask)


def image_at_the_tag(game: Game) -> tuple[str, set[str]]:
    """The digest the registry gives the tag, and the platforms behind it."""
    name = f"{game.image}:{game.tag}"
    wanted = (
        "{{.Manifest.Digest}}{{range .Manifest.Manifests}} "
        "{{.Platform.OS}}/{{.Platform.Architecture}}{{end}}"
    )

    def ask() -> str:
        return docker(
            "buildx", "imagetools", "inspect", name, "--format", wanted, timeout=60
        ).stdout

    digest, *platforms = three_times(f"the registry, for {name},", ask).split()
    return digest, set(platforms)


def pull(stack: Stack, reference: str) -> dict[str, Any]:
    """The image, through the agent, as no route does it yet. Tried again where the agent says that
    this may help (orchestrator-agent-contract.md §7, the transient class), and where it said
    nothing in the time it gives itself."""
    began = time.monotonic()
    while True:
        try:
            status, answer = stack.command(
                "preload_image",
                {"image_ref": reference},
                timeout=command_bound_seconds("preload_image"),
            )
        except subprocess.SubprocessError as error:
            status, answer = 0, {"code": "no answer", "detail": str(error)}
        if status == 200:
            return answer
        may_pass = status == 0 or status >= 500
        if not may_pass or time.monotonic() - began > PULLING_SECONDS:
            said = f"{answer.get('code')}: {answer.get('detail')}"
            raise AssertionError(f"{reference} was not pulled: {said}")
        time.sleep(5)
