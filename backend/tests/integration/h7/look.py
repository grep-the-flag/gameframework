"""What a test looks at from outside: the files of a container, the lines of a key in them, and the
objects the orchestrator agent has made. Nothing here changes anything."""

import base64
import json
import subprocess
import tarfile
from collections.abc import Mapping
from dataclasses import dataclass
from typing import IO

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_ssh_private_key

from gameframework.services.rewards import (
    _generate_ssh_keypair,  # pyright: ignore[reportPrivateUsage]
)

from ..harness import docker
from .secret import Secret


class Files(dict[str, bytes]):
    """Every regular file of a container by its path, without the slash in front. Printed, it is
    their number: a failed assertion shows what it compared, and these hold keys and flags."""

    def __repr__(self) -> str:
        return f"<{len(self)} files>"


def files_of(container: str) -> Files:
    """A copy of the container's files, taken once. The daemon reads them, so it is all of them:
    root inside a game may not open what belongs to a player."""
    with subprocess.Popen(["docker", "export", container], stdout=subprocess.PIPE) as export:
        assert export.stdout is not None
        files = read_archive(export.stdout)
    assert export.returncode == 0, f"{container} could not be read"
    return files


def read_archive(stream: IO[bytes]) -> Files:
    files = Files()
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for entry in archive:
            if entry.isfile() and (content := archive.extractfile(entry)) is not None:
                files[entry.name] = content.read()
    return files


def holding(files: Mapping[str, bytes], text: str | Secret[str]) -> list[str]:
    """The files the text is in."""
    looked_for = (text.value if isinstance(text, Secret) else text).encode()
    return [path for path, content in files.items() if looked_for in content]


def reward_in(files: Mapping[str, bytes], record: str, name: str) -> Secret[dict[str, str]]:
    """The value of a reward in a game's record. A record that cannot be read is said to be just
    that: it holds keys, and a parser's own trace would show it."""
    try:
        return Secret(json.loads(files[record])["rewards"][name]["value"])
    except (KeyError, ValueError, TypeError):
        raise AssertionError(f"{record} holds no reward {name} that can be read") from None


def named_in(document: object, names: Mapping[str, str]) -> list[str]:
    """Which of the names of somebody, by what each is, are anywhere in a decoded JSON document:
    in a value or in the name of a member, however it is written there."""
    text = json.dumps(document, ensure_ascii=False).casefold()
    return [what for what, name in names.items() if name.casefold() in text]


def private_lines(key: Secret[str]) -> list[Secret[str]]:
    """The lines of a private key that are its own: all but those an unrelated key of the same kind
    has as well, which are the format's and stand in a game's own host key too. One of them found
    somewhere is a piece of this key; between them they have the whole secret."""
    unrelated = _generate_ssh_keypair()["private_key"].splitlines()
    lines = [line for line in key.value.splitlines() if line not in unrelated]
    private = load_ssh_private_key(key.value.encode(), password=None)
    assert isinstance(private, Ed25519PrivateKey)
    whole = private.private_bytes_raw() in base64.b64decode("".join(lines))
    assert whole, "the lines a key has for itself do not hold its secret"
    return [Secret(line) for line in lines]


@dataclass(frozen=True)
class Object:
    """A container or a network the agent made for an instance, as its labels say (§3.1)."""

    kind: str
    id: str
    run: str
    game: str
    part: str  # a container's role, a network's kind


def objects() -> list[Object]:
    """All of them, of every run, running or not: one entry for each the daemon has."""
    found: list[Object] = []
    for kind, part, options in (("container", "gf.role", ["--all"]), ("network", "gf.kind", [])):
        labels = [f'{{{{.Label "{name}"}}}}' for name in ("gf.run", "gf.minigame", part)]
        listed = docker(
            kind, "ls", *options, "--no-trunc", "--filter", "label=gf.managed=1",
            "--format", "\t".join(["{{.ID}}", *labels]),
        )  # fmt: skip
        found += parse_objects(kind, listed.stdout)
    return found


def volumes_of(found: list[Object]) -> list[str]:
    """The volumes their containers mount. The agent gives them none; a game's image may."""
    containers = [each.id for each in found if each.kind == "container"]
    names = '{{range .Mounts}}{{if eq .Type "volume"}}{{.Name}}\n{{end}}{{end}}'
    return docker("inspect", "--format", names, *containers).stdout.split()


def parse_objects(kind: str, listed: str) -> list[Object]:
    return [Object(kind, *line.split("\t")) for line in listed.splitlines()]
