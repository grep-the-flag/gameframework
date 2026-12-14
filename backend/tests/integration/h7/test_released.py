"""What is compared with a release, and how often somebody outside is asked. The parties themselves,
GitHub, the registry and the agent, are asked by the play-through."""

import subprocess
from pathlib import Path
from typing import Any

import pytest

from gameframework.services.orchestrator import command_bound_seconds

from ..harness import Stack
from . import released
from .released import Game, pinned, pull, three_times, with_digest

RELEASED = """\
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
            "image: ghcr.io/org/minigame-a-game   # where it is",
            f"image: {REFERENCE}   # where it is",
        )
    ]


def test_the_pins_are_read_from_the_files_the_framework_installs(tmp_path: Path) -> None:
    (tmp_path / "a-game").mkdir()
    (tmp_path / "a-game" / "minigame.yaml").write_text(with_digest(RELEASED, DIGEST))

    [game] = pinned(tmp_path)

    assert (game.id, game.version, game.digest) == ("a-game", "1.2.3", DIGEST)
    assert (game.image, game.reference) == ("ghcr.io/org/minigame-a-game", REFERENCE)
    assert game.manifest == with_digest(RELEASED, DIGEST)


@pytest.fixture(autouse=True)
def nobody_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    def skip(seconds: float) -> None:
        pass

    monkeypatch.setattr(released.time, "sleep", skip)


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


class Agent:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, *answers: Any) -> None:
        self.answers, self.times = list(answers), list[float]()
        monkeypatch.setattr(Stack, "command", self.command)

    def command(self, name: str, body: dict[str, Any], timeout: float = 300) -> Any:
        assert (name, body) == ("preload_image", {"image_ref": REFERENCE})
        self.times.append(timeout)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


STACK = Stack("p", {}, subprocess.CompletedProcess[str]([], 0, "", ""), "10.0.0.10", "c", {})
HERE = (200, {"digest": DIGEST, "pulled": True})


def test_a_pull_gets_longer_than_the_agent_gives_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = Agent(monkeypatch, HERE)
    assert pull(STACK, REFERENCE) == HERE[1]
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
    assert pull(STACK, REFERENCE) == HERE[1]
    assert len(agent.times) == 2


def test_a_pull_the_registry_refuses_is_over_at_once_and_says_why(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(monkeypatch, (404, {"code": "image_not_found", "detail": "no such digest"}))
    with pytest.raises(AssertionError, match="image_not_found.*no such digest"):
        pull(STACK, REFERENCE)
    assert len(agent.times) == 1


def test_no_pull_begins_after_five_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = iter([0.0, 200.0, 301.0])
    monkeypatch.setattr(released.time, "monotonic", lambda: next(clock))
    agent = Agent(monkeypatch, *[(502, {"code": "registry_unreachable"})] * 9)
    with pytest.raises(AssertionError, match="registry_unreachable"):
        pull(STACK, REFERENCE)
    assert len(agent.times) == 2


def test_a_game_knows_its_tag_and_its_reference() -> None:
    game = Game("a-game", "1.2.3", "ghcr.io/org/minigame-a-game", DIGEST, "")
    assert (game.tag, game.reference) == ("v1.2.3", REFERENCE)
