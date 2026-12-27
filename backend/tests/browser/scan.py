"""The accessibility scan of Q24 (M4-Task-Plan.md Task 13 Step 7; PLAN-032), to WCAG 2.1 AA:
axe-core's script, from the frontend's lock-file install, injected by this harness. It is not in the
served image and is never fetched at run time: a checkout without the install fails the scan
with the command that makes it, and the planted violation shows the scan finds what it is for.

The script runs through the DevTools protocol's evaluation, which a page's content security policy
does not govern, and only rule ids, impacts and counts come back: a violation's nodes quote the
page, which on a walk may hold what a person typed."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from playwright.sync_api import Page

from .harness import act

AXE = Path(__file__).resolve().parents[3] / "frontend" / "node_modules" / "axe-core" / "axe.min.js"
BLOCKING = ("serious", "critical")

# The standard a page is held to (PRODUCT.md): WCAG 2.1 AA, by axe's four tag sets for it, and
# axe's best-practice rules beside them.
WCAG_2_1_AA = ("wcag2a", "wcag2aa", "wcag21a", "wcag21aa")
RUN = """(values) => axe.run(document, {
  runOnly: {type: "tag", values}, resultTypes: ["violations"]
}).then((result) => ({
  ran: result.toolOptions.runOnly.values,
  found: result.violations.map((v) => ({rule: v.id, impact: v.impact, nodes: v.nodes.length})),
}))"""
# An image with no alternative text: axe's `image-alt`, critical.
PLANT = """() => {
  const image = document.createElement("img");
  image.src = "data:image/gif;base64,R0lGODlhAQABAAAAACw=";
  document.body.appendChild(image);
}"""


@dataclass(frozen=True)
class Violation:
    rule: str
    impact: str
    nodes: int


def scanner() -> str:
    assert AXE.is_file(), f"axe-core is not installed at {AXE}: run `npm ci` in frontend/"
    return AXE.read_text()


def _run(page: Page) -> dict[str, Any]:
    act("injecting the scanner", lambda: page.evaluate(scanner()))
    tags = [*WCAG_2_1_AA, "best-practice"]
    return act("scanning the page", lambda: page.evaluate(RUN, tags))


def scan(page: Page) -> list[Violation]:
    """Every violation axe finds in the page as it stands."""
    found = _run(page)["found"]
    return [Violation(each["rule"], str(each["impact"]), each["nodes"]) for each in found]


def standard(page: Page) -> list[str]:
    """The tag sets axe says it held the page to."""
    return _run(page)["ran"]


def blocking(violations: list[Violation]) -> list[Violation]:
    return [each for each in violations if each.impact in BLOCKING]


def plant(page: Page) -> None:
    act("planting a violation", lambda: page.evaluate(PLANT))
