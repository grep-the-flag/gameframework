"""What is compared with a release, and how often somebody outside is asked. The parties themselves,
GitHub, the registry and the agent, are asked by the play-through."""

import http.client
import ssl
import subprocess
import urllib.error
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from gameframework.services.orchestrator import command_bound_seconds

from ..harness import Stack
from . import released
from .released import (
    PULLING_SECONDS,
    Game,
    difference,
    image_at_the_tag,
    manifest_at_the_tag,
    pinned,
    pull,
    three_times,
    with_digest,
)

RELEASED = b"""\
id: a-game
version: 1.2.3
# image: not this one
image: ghcr.io/org/minigame-a-game   # where it is
http:
  port: 8000
"""
DIGEST = "sha256:" + "ab" * 32
REFERENCE = f"ghcr.io/org/minigame-a-game@{DIGEST}"


def test_a_pinned_manifest_is_the_released_one_with_the_digest_in_one_line() -> None:
    pinned_text = with_digest(RELEASED, DIGEST)

    changed = [
        (was, now)
        for was, now in zip(RELEASED.splitlines(), pinned_text.splitlines(), strict=True)
        if was != now
    ]
    assert changed == [
        (
            b"image: ghcr.io/org/minigame-a-game   # where it is",
            f"image: {REFERENCE}   # where it is".encode(),
        )
    ]


@pytest.mark.parametrize(
    ("pinned_text", "told"),
    [
        (RELEASED.rstrip(b"\n"), "-b'  port: 8000\\n'\n+b'  port: 8000'"),
        (RELEASED.replace(b"\n", b"\r\n"), "+b'id: a-game\\r\\n'"),
        (RELEASED.replace(b"8000", b"8001"), "+b'  port: 8001\\n'"),
    ],
    ids=["no last line break", "other line breaks", "another value"],
)
def test_a_pin_that_is_not_the_release_byte_for_byte_is_told_by_the_line(
    pinned_text: bytes, told: str
) -> None:
    assert told in difference(RELEASED, pinned_text)


def test_a_pin_that_is_the_release_has_no_difference() -> None:
    assert difference(RELEASED, bytes(RELEASED)) == ""


def test_the_pins_are_read_from_the_files_the_framework_installs(tmp_path: Path) -> None:
    (tmp_path / "a-game").mkdir()
    (tmp_path / "a-game" / "minigame.yaml").write_bytes(with_digest(RELEASED, DIGEST))

    [game] = pinned(tmp_path)

    assert (game.id, game.version, game.digest) == ("a-game", "1.2.3", DIGEST)
    assert (game.image, game.reference) == ("ghcr.io/org/minigame-a-game", REFERENCE)
    assert game.manifest == with_digest(RELEASED, DIGEST)


@pytest.fixture(autouse=True)
def nobody_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    def skip(seconds: float) -> None:
        pass

    monkeypatch.setattr(released.time, "sleep", skip)


def test_an_answer_that_broke_off_is_asked_for_again(monkeypatch: pytest.MonkeyPatch) -> None:
    asks: list[int] = []

    class Body:
        def __enter__(self) -> "Body":
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def read(self) -> bytes:
            asks.append(1)
            if len(asks) == 1:
                raise http.client.IncompleteRead(b"half")
            return b"whole"

    def urlopen(url: str, timeout: float) -> Body:
        return Body()

    monkeypatch.setattr(released.urllib.request, "urlopen", urlopen)
    assert manifest_at_the_tag(GAME) == b"whole"
    assert len(asks) == 2


@pytest.mark.parametrize(
    ("patched", "raised"),
    [
        ("urlopen", http.client.InvalidURL("control characters")),
        ("docker", FileNotFoundError("no")),
    ],
    ids=["an address that is none", "a tool that is not there"],
)
def test_what_is_wrong_here_is_said_at_once(
    monkeypatch: pytest.MonkeyPatch, patched: str, raised: Exception
) -> None:
    asks: list[int] = []

    def fails(*args: object, **kwargs: object) -> Any:
        asks.append(1)
        raise raised

    if patched == "urlopen":
        monkeypatch.setattr(released.urllib.request, "urlopen", fails)
        ask = manifest_at_the_tag
    else:
        monkeypatch.setattr(released, "docker", fails)
        ask = image_at_the_tag
    with pytest.raises(AssertionError, match=str(raised)):
        ask(GAME)
    assert len(asks) == 1


def test_somebody_who_does_not_answer_is_asked_three_times_and_then_named() -> None:
    asked: list[int] = []

    def silent() -> str:
        asked.append(1)
        raise OSError("no route to host")

    with pytest.raises(AssertionError, match="the registry.*no route to host"):
        three_times("the registry", silent)
    assert len(asked) == 3


def test_an_answer_the_second_time_is_an_answer() -> None:
    answers = iter([OSError("reset"), "here"])

    def second() -> str:
        answer = next(answers)
        if isinstance(answer, OSError):
            raise answer
        return answer

    assert three_times("the registry", second) == "here"


GAME = Game("a-game", "1.2.3", "ghcr.io/org/minigame-a-game", DIGEST, b"")


@pytest.mark.parametrize(("status", "asked"), [(404, 1), (403, 1), (503, 3)])
def test_github_is_asked_again_only_when_it_could_not_answer(
    monkeypatch: pytest.MonkeyPatch, status: int, asked: int
) -> None:
    asks: list[str] = []

    def urlopen(url: str, timeout: float) -> Any:
        asks.append(url)
        raise urllib.error.HTTPError(url, status, "Some Reason", Message(), None)

    monkeypatch.setattr(released.urllib.request, "urlopen", urlopen)
    with pytest.raises(AssertionError) as raised:
        manifest_at_the_tag(GAME)
    assert len(asks) == asked
    assert "GitHub" in str(raised.value) and str(status) in str(raised.value)
    assert ("did not answer" in str(raised.value)) is (asked == 3)


@pytest.mark.parametrize(
    ("words", "asked"),
    [
        ("ERROR: ghcr.io/org/minigame-a-game:v1.2.3: not found\n", 1),
        ("ERROR: failed to fetch anonymous token: unexpected status from GET request to "
         "https://ghcr.io/token: 403 Forbidden\n", 1),
        ("ERROR: unexpected status from HEAD request to https://ghcr.io/v2: 502 Bad Gateway\n", 3),
        ("ERROR: failed to do request: dial tcp: lookup ghcr.io: no such host\n", 3),
        ("ERROR: unexpected status from HEAD request to https://ghcr.io/v2: "
         "429 Too Many Requests\n", 3),
        ("ERROR: failed to copy: httpReadSeeker: unexpected EOF\n", 3),
        ('ERROR: template: :1: function "x" not defined\n', 1),
        ("ERROR: failed to do request: Head \"https://ghcr.io/v2\": tls: failed to verify "
         "certificate: x509: certificate signed by unknown authority\n", 1),
        ("ERROR: failed to do request: dial tcp: connect: permission denied\n", 1),
        ("ERROR: unexpected status from HEAD request to https://ghcr.io/v2: 503\n", 3),
    ],
    ids=[
        "no such tag", "no such game", "broken", "not there", "too often", "cut off", "our fault",
        "bad certificate", "no permission", "broken, no reason",
    ],
)  # fmt: skip
def test_the_registry_is_asked_again_only_when_it_could_not_answer(
    monkeypatch: pytest.MonkeyPatch, words: str, asked: int
) -> None:
    """The words are the tool's own, as `docker buildx imagetools inspect` said them."""
    asks: list[int] = []

    def docker(*args: str, check: bool = True, timeout: float = 600) -> Any:
        asks.append(1)
        raise subprocess.CalledProcessError(1, args, stderr=words)

    monkeypatch.setattr(released, "docker", docker)
    with pytest.raises(AssertionError) as raised:
        image_at_the_tag(GAME)
    assert len(asks) == asked
    assert "the registry" in str(raised.value) and words.strip() in str(raised.value)
    assert ("did not answer" in str(raised.value)) is (asked == 3)


class Agent:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, *answers: Any) -> None:
        self.answers, self.times = list(answers), list[float]()
        self.now, self.takes = 1000.0, 0.0  # the clock, and what a call adds to it
        self.late = 0.0  # how much longer a pause lasts than asked
        monkeypatch.setattr(Stack, "command", self.command)
        monkeypatch.setattr(released.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(released.time, "sleep", self.wait)

    def wait(self, seconds: float) -> None:
        self.now += seconds + self.late

    def command(self, name: str, body: dict[str, Any], timeout: float = 300) -> Any:
        assert (name, body) == ("preload_image", {"image_ref": REFERENCE})
        self.times.append(timeout)
        self.now += self.takes
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


STACK = Stack("p", {}, subprocess.CompletedProcess[str]([], 0, "", ""), "10.0.0.10", "c", {})
HERE = (200, {"digest": DIGEST, "pulled": True})


def test_a_pull_gets_longer_than_the_agent_gives_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = Agent(monkeypatch, HERE)
    assert pull(STACK, REFERENCE, agent.now + PULLING_SECONDS) == HERE[1]
    assert agent.times == [command_bound_seconds("preload_image")]


@pytest.mark.parametrize(
    "first",
    [(502, {"code": "registry_unreachable"}), subprocess.CalledProcessError(28, "curl")],
    ids=["said so", "said nothing"],
)
def test_a_pull_that_may_still_succeed_is_tried_again(
    monkeypatch: pytest.MonkeyPatch, first: Any
) -> None:
    agent = Agent(monkeypatch, first, HERE)
    assert pull(STACK, REFERENCE, agent.now + PULLING_SECONDS) == HERE[1]
    assert len(agent.times) == 2


def test_a_pull_the_registry_refuses_is_over_at_once_and_says_why(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(monkeypatch, (404, {"code": "image_not_found", "detail": "no such digest"}))
    with pytest.raises(AssertionError, match="image_not_found.*no such digest"):
        pull(STACK, REFERENCE, agent.now + PULLING_SECONDS)
    assert len(agent.times) == 1


def test_no_pull_is_tried_again_after_five_minutes_the_pause_before_it_included(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(monkeypatch, *[(502, {"code": "registry_unreachable"})] * 9)
    agent.takes = 146  # the second answer comes at 297 s: after the pause it would be 302
    with pytest.raises(AssertionError, match="registry_unreachable"):
        pull(STACK, REFERENCE, agent.now + PULLING_SECONDS)
    assert len(agent.times) == 2


def test_the_second_image_gets_its_try_and_no_five_minutes_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two slow images, each tried again and again, would take longer than the job has."""
    agent = Agent(monkeypatch, HERE, *[(502, {"code": "registry_unreachable"})] * 9)
    last_start = agent.now + PULLING_SECONDS
    agent.takes = 400
    assert pull(STACK, REFERENCE, last_start) == HERE[1]
    agent.takes = 1
    with pytest.raises(AssertionError, match="registry_unreachable"):
        pull(STACK, REFERENCE, last_start)
    assert len(agent.times) == 2


def test_no_pull_begins_after_the_time_even_if_the_pause_lasted_too_long(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(monkeypatch, *[(502, {"code": "registry_unreachable"})] * 9)
    agent.late = PULLING_SECONDS
    with pytest.raises(AssertionError, match="registry_unreachable"):
        pull(STACK, REFERENCE, agent.now + PULLING_SECONDS)
    assert len(agent.times) == 1


def test_a_pull_whose_answer_broke_off_is_tried_again(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = Agent(monkeypatch, ValueError("half a document"), HERE)
    assert pull(STACK, REFERENCE, agent.now + PULLING_SECONDS) == HERE[1]
    assert len(agent.times) == 2


def test_a_game_knows_its_tag_and_its_reference() -> None:
    assert (GAME.tag, GAME.reference) == ("v1.2.3", REFERENCE)


@pytest.mark.parametrize(
    ("reason", "asked"),
    [
        (ssl.SSLCertVerificationError(1, "certificate verify failed"), 1),
        (PermissionError(13, "Permission denied"), 1),
        (TimeoutError("timed out"), 3),
    ],
    ids=["a certificate that is none", "no permission", "no answer"],
)
def test_why_github_was_not_reached_decides_whether_it_is_asked_again(
    monkeypatch: pytest.MonkeyPatch, reason: OSError, asked: int
) -> None:
    asks: list[int] = []

    def urlopen(url: str, timeout: float) -> Any:
        asks.append(1)
        raise urllib.error.URLError(reason)

    monkeypatch.setattr(released.urllib.request, "urlopen", urlopen)
    with pytest.raises(AssertionError):
        manifest_at_the_tag(GAME)
    assert len(asks) == asked
