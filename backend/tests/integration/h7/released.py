"""The two games as they were released, and the images as the operator gets them.

A pinned manifest is the released one with one thing added, the digest of the release's image. The
file itself says which release that is: its `version` is the tag. What can differ is asked of those
who know, GitHub for the manifest and the registry for the digest, and each failure names who."""

import difflib
import http.client
import re
import ssl
import subprocess
import time
import urllib.error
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
PAUSE_SECONDS = 5
# How long pulls are tried again, all of them together. One that has begun gets the agent's own
# time, ten minutes, and each image gets one try: that is what the job's limit leaves room for.
PULLING_SECONDS = 300
# What asking again cannot change, whatever else is said with it.
LASTING = re.compile(r"x509|certificate|permission denied", re.I)
# The registry's tool where asking again may help: the registry was not reached, is broken, or has
# had enough of us. Anything else it says is an answer, ours or theirs, and will not change.
PASSING = re.compile(
    r"failed to do request|dial tcp|i/o timeout|connection (reset|refused)|TLS handshake"
    r"|unexpected EOF|context deadline exceeded|: (5\d\d|429)\b"
)


@dataclass(frozen=True)
class Game:
    id: str
    version: str
    image: str
    digest: str
    manifest: bytes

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
        content = path.read_bytes()
        manifest = yaml.safe_load(content)
        image, _, digest = manifest["image"].partition("@")
        games.append(Game(manifest["id"], manifest["version"], image, digest, content))
    return games


def with_digest(released: bytes, digest: str) -> bytes:
    """The released manifest with the digest in its image line, and nothing else touched."""
    put = rb"\1@" + digest.encode()
    pinned_content, lines = re.subn(rb"(?m)^(image: [^\s@]+)", put, released)
    assert lines == 1, "a manifest has one image line"
    return pinned_content


def difference(released: bytes, pinned: bytes) -> str:
    """What a pin is not the release in, by the line, each with its line break. Empty for the same
    bytes and for nothing else."""
    was, now = (
        [repr(line) for line in each.splitlines(keepends=True)] for each in (released, pinned)
    )
    return "\n".join(difflib.unified_diff(was, now, "released", "pinned here", lineterm=""))


class Refused(Exception):
    """An answer, and one that asking again does not change."""


def three_times[T](who: str, ask: Callable[[], T]) -> T:
    """What somebody outside answers. Not answering may pass, so it is asked again; whoever does
    not answer at all is named, with what came instead. A refusal is an answer, and final."""
    said = ""
    for attempt in range(TRIES):
        if attempt:
            time.sleep(PAUSE_SECONDS)
        try:
            return ask()
        except Refused as answer:
            raise AssertionError(f"{who} answered: {answer}") from None
        except (FileNotFoundError, PermissionError) as error:
            # Ours to repair: nobody outside has been asked.
            raise AssertionError(f"{who} could not be asked: {error}") from None
        except http.client.IncompleteRead as error:
            said = f"the answer broke off after {len(error.partial)} bytes"
        except subprocess.CalledProcessError as error:
            said = str(error.stderr).strip()
        except (OSError, subprocess.TimeoutExpired) as error:
            said = str(error)
    raise AssertionError(f"{who} did not answer, asked {TRIES} times: {said}")


def manifest_at_the_tag(game: Game) -> bytes:
    repository = game.image.removeprefix("ghcr.io/")
    url = f"https://raw.githubusercontent.com/{repository}/{game.tag}/minigame.yaml"

    def ask() -> bytes:
        try:
            with urllib.request.urlopen(url, timeout=30) as answer:
                return answer.read()
        except http.client.InvalidURL as error:
            raise Refused(str(error)) from None
        except urllib.error.HTTPError as error:
            if error.code < 500:
                raise Refused(str(error)) from None
            raise
        except urllib.error.URLError as error:
            if isinstance(error.reason, ssl.SSLCertVerificationError | PermissionError):
                raise Refused(str(error)) from None
            raise

    return three_times(f"GitHub, for {url},", ask)


def image_at_the_tag(game: Game) -> tuple[str, set[str]]:
    """The digest the registry gives the tag, and the platforms behind it."""
    name = f"{game.image}:{game.tag}"
    wanted = (
        "{{.Manifest.Digest}}{{range .Manifest.Manifests}} "
        "{{.Platform.OS}}/{{.Platform.Architecture}}{{end}}"
    )

    def ask() -> str:
        try:
            return docker(
                "buildx", "imagetools", "inspect", name, "--format", wanted, timeout=60
            ).stdout
        except subprocess.CalledProcessError as error:
            if LASTING.search(error.stderr) or not PASSING.search(error.stderr):
                raise Refused(error.stderr.strip()) from None
            raise

    digest, *platforms = three_times(f"the registry, for {name},", ask).split()
    return digest, set(platforms)


def pull(stack: Stack, reference: str, last_start: float) -> dict[str, Any]:
    """The image, through the agent, as no route does it yet. Tried again where the agent says that
    this may help (orchestrator-agent-contract.md §7, the transient class), and where it said
    nothing in the time it gives itself, but not once the clock has passed `last_start`."""
    while True:
        try:
            status, answer = stack.command(
                "preload_image",
                {"image_ref": reference},
                timeout=command_bound_seconds("preload_image"),
            )
        except (subprocess.SubprocessError, ValueError) as error:
            # Nothing, or a document that broke off: asked again, as that may pass.
            status, answer = 0, {"code": "no answer", "detail": str(error)}
        if status == 200:
            return answer
        may_pass = status == 0 or status >= 500
        if may_pass and time.monotonic() + PAUSE_SECONDS <= last_start:
            time.sleep(PAUSE_SECONDS)
            if time.monotonic() <= last_start:  # a pause may last longer than it was asked to
                continue
        said = f"{answer.get('code')}: {answer.get('detail')}"
        raise AssertionError(f"{reference} was not pulled: {said}")
