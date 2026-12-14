"""The looks see what they claim to see. Each of them is used to say that something is **not**
there, and that says nothing unless it would have been found."""

import base64
import io
import json
import tarfile

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_ssh_private_key

from gameframework.services.rewards import (
    _generate_ssh_keypair,  # pyright: ignore[reportPrivateUsage]
)

from .look import Files, Object, holding, named_in, parse_objects, private_lines, read_archive
from .secret import Secret

# As the framework makes them, for a team and for somebody else.
PAIR, OTHER = _generate_ssh_keypair(), _generate_ssh_keypair()
KEY = PAIR["private_key"]
LINES = [line.value for line in private_lines(Secret(KEY))]

# ---------------------------------------------------------------- the lines of a private key


def test_a_keys_own_lines_hold_its_whole_secret_between_them() -> None:
    private = load_ssh_private_key(KEY.encode(), password=None)
    assert isinstance(private, Ed25519PrivateKey)
    secret = private.private_bytes_raw()

    assert len(LINES) == 4
    together = secret in base64.b64decode("".join(LINES))
    alone = [secret in base64.b64decode(line) for line in LINES]
    assert together
    assert alone == [False] * 4  # why each one is looked for


def test_what_every_key_of_the_kind_has_is_none_of_its_own_lines() -> None:
    shared = set(LINES) & set(OTHER["private_key"].splitlines())
    assert len(shared) == 0


def found(files: dict[str, bytes]) -> list[str]:
    """Where anything of the key is, as a test asks it."""
    lines = private_lines(Secret(KEY))
    return sorted({path for line in lines for path in holding(files, line)})


@pytest.mark.parametrize("at", range(4))
def test_one_line_of_the_key_is_enough_to_find_it(at: int) -> None:
    files = {"etc/motd": b"harmless", "var/log/job": f"a {LINES[at]} b".encode()}
    assert found(files) == ["var/log/job"]


def test_the_key_is_found_in_a_games_record_where_its_line_breaks_are_escaped() -> None:
    record = json.dumps({"rewards": {"key": {"value": {"private_key": KEY}}}})
    assert found({"var/lib/game/teams/t.json": record.encode()}) == ["var/lib/game/teams/t.json"]


def test_another_key_and_the_public_half_are_not_the_key() -> None:
    files = {
        "etc/ssh/ssh_host_ed25519_key": OTHER["private_key"].encode(),
        "etc/ssh/game-keys/p-1": PAIR["public_key"].encode(),
    }
    assert found(files) == []
    assert holding(files, PAIR["public_key"]) == ["etc/ssh/game-keys/p-1"]


# ---------------------------------------------------------------- a container's files


def test_a_copy_holds_every_file_whoever_may_read_it_and_whatever_is_in_it() -> None:
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as tar:
        for name, content, mode in (
            ("etc/passwd", b"root:x:0:0\n", 0o644),
            ("home/team/svc/flag", b"FLAG", 0o400),
            ("var/empty", b"", 0o600),
            ("bin/tool", b"\x00\xff\xfe", 0o755),
        ):
            entry = tarfile.TarInfo(name)
            entry.size, entry.mode, entry.uid = len(content), mode, 20001
            tar.addfile(entry, io.BytesIO(content))
        link, directory = tarfile.TarInfo("etc/link"), tarfile.TarInfo("home")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        directory.type = tarfile.DIRTYPE
        tar.addfile(link)
        tar.addfile(directory)
    archive.seek(0)

    assert read_archive(archive) == {
        "etc/passwd": b"root:x:0:0\n",
        "home/team/svc/flag": b"FLAG",
        "var/empty": b"",
        "bin/tool": b"\x00\xff\xfe",
    }


# ---------------------------------------------------------------- what the agent deployed


def test_every_object_is_counted_also_one_too_many_and_one_without_a_name() -> None:
    """`harness.managed` answers instance ids, each once and none that is empty: a second container
    of an instance, or one whose label is missing, would not show. Here each has its own line."""
    listed = "c1\trun\tslide-puzzle\tmain\nc2\trun\tslide-puzzle\tmain\nc3\t\t\t\n"

    assert parse_objects("container", listed) == [
        Object("container", "c1", "run", "slide-puzzle", "main"),
        Object("container", "c2", "run", "slide-puzzle", "main"),
        Object("container", "c3", "", "", ""),
    ]


def test_nothing_listed_is_no_object() -> None:
    assert parse_objects("network", "") == []


def test_a_failed_comparison_does_not_print_what_the_container_holds() -> None:
    """Keys and flags are in there, and a run's output is read by more people than its games are."""
    files = Files({"var/lib/game/teams/t.json": KEY.encode()})
    assert repr(files) == "<1 files>"


# ---------------------------------------------------------------- what names somebody

NAMES = {
    "id": "7f3a9c1e",
    "user name": "anna",
    "handle": "p-45dfa4",
    "display name": "Grace Quillfeather",
}


@pytest.mark.parametrize(
    ("read", "named"),
    [
        ({"items": [{"solved_by": "Grace Quillfeather"}]}, ["display name"]),
        ({"solver": "ANNA"}, ["user name"]),
        ({"p-45dfa4": True}, ["handle"]),
        ({"state": "solved", "by": ["7f3a9c1e"]}, ["id"]),
        ({"state": "solved"}, []),
    ],
    ids=["display name", "user name", "handle", "id", "nobody"],
)
def test_somebody_is_found_in_what_was_read_by_anything_that_names_them(
    read: object, named: list[str]
) -> None:
    assert named_in(read, NAMES) == named
