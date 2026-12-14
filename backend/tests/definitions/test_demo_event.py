"""The demo event (fixtures/events/demo-heist/) says what it has to say, checked without a stack.
What the play-through would only show after minutes, or in one language of two, shows here."""

from typing import Any

import pytest
import yaml
from gameframework_sdk.validation import validate_event, validate_minigame

from gameframework.services.artifacts import (
    _parse_version,  # pyright: ignore[reportPrivateUsage]
    _satisfies,  # pyright: ignore[reportPrivateUsage]
)

from ..integration.h7.person import captain
from ..stack.compose_cli import REPO

DEMO = REPO / "fixtures/events/demo-heist"
EVENT: dict[str, Any] = yaml.safe_load((DEMO / "event.yaml").read_text())
MANIFESTS: dict[str, dict[str, Any]] = {
    directory.name: yaml.safe_load((directory / "minigame.yaml").read_text())
    for directory in sorted((DEMO / "minigames").iterdir())
}
LANGUAGES = {"en", "de"}


class Pinned:
    """What an operator who dropped in these two manifests has in store: a game is there for a
    range its version is in, by the framework's own reading of both."""

    def resolve(self, minigame_id: str, version_range: str) -> dict[str, Any] | None:
        manifest = MANIFESTS.get(minigame_id)
        version = _parse_version(manifest["version"]) if manifest is not None else None
        return manifest if version is not None and _satisfies(version, version_range) else None


def test_the_two_games_are_there_each_valid_and_with_a_digest() -> None:
    """Each in a directory called as the game is, which is the shape of the drop-in directory, and
    with the digest without which the framework refuses to install it."""
    assert set(MANIFESTS) == {challenge["minigame"]["id"] for challenge in EVENT["challenges"]}
    for game, manifest in MANIFESTS.items():
        assert manifest["id"] == game
        assert validate_minigame(manifest) == []
        assert "@sha256:" in manifest["image"]


@pytest.mark.parametrize("mode", ["teams", "solo"])
def test_the_event_is_valid_with_them_for_teams_and_for_one_alone(mode: str) -> None:
    assert EVENT["participation_mode"] == "teams"  # what the solo run changes, and nothing else
    assert validate_event({**EVENT, "participation_mode": mode}, Pinned()) == []


@pytest.mark.parametrize("mode", ["teams", "solo"])
def test_an_event_that_asks_for_another_version_than_the_pinned_one_is_not(mode: str) -> None:
    """As the import would say: the resolver here chooses by the range as the framework's does."""
    [first, second] = EVENT["challenges"]
    later = {**first, "minigame": {**first["minigame"], "version": ">=2.0,<3.0"}}
    event = {**EVENT, "participation_mode": mode, "challenges": [later, second]}
    errors = validate_event(event, Pinned())
    assert len(errors) == 1 and "slide-puzzle" in str(errors[0])


def texts(node: object, at: str = "") -> dict[str, dict[str, str]]:
    """Every text of the event, by where it stands."""
    found: dict[str, dict[str, str]] = {}
    if isinstance(node, dict):
        if set(node) & LANGUAGES:
            return {at: node}
        for name, value in node.items():
            found |= texts(value, f"{at}/{name}")
    elif isinstance(node, list):
        for number, value in enumerate(node):
            found |= texts(value, f"{at}/{number}")
    return found


def test_everything_a_player_reads_is_there_in_both_languages() -> None:
    read = texts(EVENT)
    assert set(read) == {
        "/name", "/story",
        "/challenges/0/title", "/challenges/0/text", "/challenges/1/title", "/challenges/1/text",
    }  # fmt: skip
    assert {
        at for at, text in read.items() if set(text) != LANGUAGES or not all(text.values())
    } == set()


@pytest.mark.parametrize("language", sorted(LANGUAGES))
def test_the_story_names_the_door_the_first_game_is_behind(language: str) -> None:
    [first] = [c for c in EVENT["challenges"] if "host_label" in c["minigame"]]
    assert captain(EVENT["story"][language]) == first["minigame"]["host_label"]
