"""The app as it stands, through H8 (M4-Task-Plan.md Task 11 Step 4; M3 Task 20, E-a-1;
M4-Plan-Findings.md "Task 11, ruled at its section review", the framing control)."""

import pytest

from .conftest import Arrives
from .harness import FRAMEWORK, BrowserStack, titled

pytestmark = pytest.mark.browser

# What Chromium shows in a frame it refused to fill.
REFUSED_FRAME = "chrome-error://chromewebdata/"


def test_the_app_is_served_through_the_edge_and_cannot_be_framed(
    browser_stack: BrowserStack, person: Arrives
) -> None:
    """The scaffold's page loads on the framework's host, and a page on a game's host that frames
    it shows nothing. The positive control first: a frame of a page that allows framing, the game's
    own, renders in the same page."""
    emil = person("emil")
    emil.log_in()
    emil.start_the_game(browser_stack.game)

    served = emil.open(f"{FRAMEWORK}/")
    assert served.status == 200
    assert titled(emil.page, "Browser harness · Gameframework")

    page = f"{browser_stack.game}/plant?later=1"
    assert emil.open(page).status == 200
    allowed = emil.framed(f"{page}&framed=1")
    assert (allowed.url, allowed.title()) == (f"{page}&framed=1", "plant")

    refused = emil.framed(f"{FRAMEWORK}/")
    assert refused.url == REFUSED_FRAME
    assert emil.refused_to_frame(f"{FRAMEWORK}/")
