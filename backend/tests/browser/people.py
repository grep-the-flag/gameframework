"""What a person does at the pages of the event, one function for each thing, with the hand they do
it with (M4 Task 20). A failure names the thing and the kind of Playwright's error, and nothing that
was typed or shown (PLAN-033)."""

from collections.abc import Callable
from dataclasses import dataclass, field

from playwright.sync_api import Locator, Page, Request, Response

from ..integration.h7.board import solve
from ..integration.h7.person import until
from ..integration.h7.secret import Secret
from .harness import ACTION_MS, FRAMEWORK, NAVIGATION_MS, act, type_into

# What a request says that somebody made by typing its address.
TYPED = ("none", None)

# Whatever a person can act on, and the name it goes by: its kind and its label or words. A dialog's
# focus guards take the focus to hand it on, out of sight; nobody acts on them.
CONTROLS = (
    "a[href], area[href], button, input, select, textarea, summary, [role=button], [role=link], "
    "[role=menuitem], [tabindex]:not([tabindex='-1']):not([data-base-ui-focus-guard]), "
    "[contenteditable=true]"
)
NAMED = """e => {
  const label = e.getAttribute("aria-label") ?? e.labels?.[0]?.textContent ?? e.textContent;
  // What it is described by tells apart controls of one label: the three Copy of the loot.
  const of = document.getElementById(e.getAttribute("aria-describedby"))?.textContent;
  return `${e.tagName.toLowerCase()}:${label.trim()}${of ? ` of ${of}` : ""}`;
}"""
# The hosts of everything a page can be left by, or loads from.
HOSTS = """all => all.flatMap(e => ["href", "src", "action", "formaction"]
  .map(a => e.getAttribute(a)).filter(v => v !== null)
  .map(v => new URL(v, location.href).hostname))"""


@dataclass
class Pointer:
    """A person who points and clicks."""

    pressed: set[str] = field(default_factory=set[str])  # the names of what has been acted on

    def press(self, control: Locator) -> None:
        self._note(control)
        act(f"pressing {control}", lambda: control.click(timeout=ACTION_MS))

    def write(self, field: Locator, value: Secret[str]) -> None:
        self._note(field)
        type_into(field, value)

    def slide(self, page: Page, cells: list[int], number: int) -> None:
        """One tile of the puzzle, moved into the gap."""
        self.press(button(page, f"Tile {number}"))

    def _note(self, control: Locator) -> None:
        named = lambda: control.evaluate(NAMED, timeout=ACTION_MS)  # noqa: E731
        self.pressed.add(act(f"finding {control}", named))


# The arrow that pushes a tile into the gap, by how far the tile's place is from the gap's.
ARROWS = {4: "ArrowUp", -4: "ArrowDown", 1: "ArrowLeft", -1: "ArrowRight"}
TABS = 100  # no view has as many controls


@dataclass
class Keys(Pointer):
    """A person with no pointer: Tab to what they mean, in a menu the arrow down, then Space on a
    button and Enter on whatever else, and in the puzzle the arrow keys."""

    def press(self, control: Locator) -> None:
        self._note(control)
        kind = self._reach(control)
        if kind != "input":  # a field is in use once it has the focus
            key = "Space" if kind == "button" else "Enter"
            act(f"pressing {control}", lambda: control.page.keyboard.press(key))

    def write(self, field: Locator, value: Secret[str]) -> None:
        self._note(field)
        self._reach(field)
        act(f"typing into {field}", lambda: field.page.keyboard.type(value.value))

    def slide(self, page: Page, cells: list[int], number: int) -> None:
        key = ARROWS[cells.index(number) - cells.index(0)]
        act(f"pressing {key}", lambda: page.keyboard.press(key))

    def _reach(self, control: Locator) -> str:
        """Tab until the control has the focus, or the arrow down where it is a menu's item: what
        kind of element it is."""
        enabled = lambda: control.is_enabled(timeout=ACTION_MS)  # noqa: E731
        until(f"{control} to be enabled", lambda: act(f"finding {control}", enabled), 10)
        role = lambda: control.get_attribute("role", timeout=ACTION_MS)  # noqa: E731
        key = "ArrowDown" if act(f"reading {control}", role) == "menuitem" else "Tab"
        focused = lambda: control.evaluate("e => e === document.activeElement")  # noqa: E731
        for _ in range(TABS):
            if act(f"looking for the focus on {control}", focused):
                kind = lambda: control.evaluate("e => e.tagName.toLowerCase()")  # noqa: E731
                return act(f"reading {control}", kind)
            act(f"pressing {key}", lambda: control.page.keyboard.press(key))
        raise AssertionError(f"{key} does not reach {control}")


def go(page: Page, url: str) -> Response:
    response = act("opening an address", lambda: page.goto(url, timeout=NAVIGATION_MS))
    assert response is not None, "the address gave no response"
    return response


def new_tab(page: Page, url: str) -> tuple[Page, Response]:
    """A new tab of the person's own, sent to an address they type."""
    tab = act("opening a new tab", page.context.new_page)
    return tab, go(tab, url)


def came_from(request: Request) -> tuple[str | None, str | None]:
    """What a request says of where it was made from: `Sec-Fetch-Site` and `Referer`."""
    headers = act("reading a request's headers", request.all_headers)
    return headers.get("sec-fetch-site"), headers.get("referer")


def shows(what: str, element: Locator, milliseconds: float = ACTION_MS) -> None:
    act(f"waiting for {what}", lambda: element.wait_for(timeout=milliseconds))


def gone(what: str, element: Locator) -> None:
    act(f"waiting for {what} to go", lambda: element.wait_for(state="hidden", timeout=ACTION_MS))


def count(element: Locator) -> int:
    return act(f"counting {element}", element.count)


def controls(page: Page) -> list[str]:
    """What the page shows that can be acted on."""
    listed = f"all => all.filter(e => e.checkVisibility()).map({NAMED})"
    found = lambda: page.locator(CONTROLS).evaluate_all(listed)  # noqa: E731
    return sorted(act("listing the controls", found))


def leads_to(page: Page, domain: str) -> list[str]:
    """The other hosts of the event's domain that anything in the page points to."""
    pointing = page.locator("[href], [src], [action], [formaction]")
    hosts = act("reading where the page leads", lambda: pointing.evaluate_all(HOSTS))
    own = f"app.{domain}"
    return sorted({host for host in hosts if host.endswith(f".{domain}") and host != own})


def heading(page: Page, name: str) -> Locator:
    return page.get_by_role("heading", name=name, exact=True)


def button(page: Page | Locator, name: str) -> Locator:
    return page.get_by_role("button", name=name, exact=True)


def answered(page: Page, method: str, path: str, do: Callable[[], None]) -> Response:
    """`do`, and the framework's answer to the request of the page's own that it leads to."""

    def asked(response: Response) -> bool:
        return response.request.method == method and response.url == f"{FRAMEWORK}{path}"

    def both() -> Response:
        with page.expect_response(asked, timeout=NAVIGATION_MS) as caught:
            do()
        return caught.value

    return act(f"waiting for {method} {path}", both)


def sign_in(hand: Pointer, page: Page, username: str, password: Secret[str]) -> int:
    """The sign-in form filled and sent: the status the framework answers with."""
    shows("the sign-in form", heading(page, "Sign in"))
    hand.write(page.get_by_label("Username"), Secret(username))
    hand.write(page.get_by_label("Password", exact=True), password)
    send = button(page, "Sign in")
    return answered(page, "POST", "/api/v1/auth/login", lambda: hand.press(send)).status


def member(page: Page, name: str) -> Locator:
    """Somebody's line in the team panel."""
    return page.get_by_role("complementary").get_by_role("listitem").filter(has_text=name)


def code_shown(dialog: Locator) -> Secret[str]:
    """The access code a captain reads off the dialog."""
    code = dialog.locator("p.font-mono")
    read = act("reading the access code", lambda: code.inner_text(timeout=ACTION_MS))
    return Secret(read.strip())


PLACED = """all => all.map(e => { const at = e.getBoundingClientRect();
  return [Number(e.textContent), Math.round(at.top), Math.round(at.left)]; })"""


def board_shown(page: Page) -> list[int]:
    """The puzzle as a person reads it off the screen: the number in each place, row by row, and 0
    for the gap. It is read once every tile has come to rest in a place."""
    tiles = page.locator("#board button")

    def read() -> list[int] | None:
        placed = act("reading the board", lambda: tiles.evaluate_all(PLACED))
        tops = sorted({top for _, top, _ in placed})
        lefts = sorted({left for _, _, left in placed})
        if (len(placed), len(tops), len(lefts)) != (15, 4, 4):
            return None
        cells = [0] * 16
        for number, top, left in placed:
            cells[tops.index(top) * 4 + lefts.index(left)] = number
        return cells if sorted(cells) == list(range(16)) else None

    return until("the board to be shown", read, ACTION_MS / 1000)


def win_the_puzzle(hand: Pointer, page: Page) -> None:
    """Tile by tile, from the board as it is shown."""
    cells = board_shown(page)
    for number in solve(cells):
        hand.slide(page, cells, number)
        gap, at = cells.index(0), cells.index(number)
        cells[gap], cells[at] = number, 0


def card(page: Page, reward: str) -> Locator:
    """A reward in the loot view."""
    return page.get_by_role("listitem").filter(has=heading(page, reward))


def member_of(page: Page, reward: str, name: str) -> Locator:
    """One member of a reward's value, under the name it is shown by."""
    return card(page, reward).locator("dl > div").filter(has=page.get_by_text(name, exact=True))


def shown_value(of: Locator) -> Secret[str]:
    read = lambda: of.locator("pre").text_content(timeout=ACTION_MS)  # noqa: E731
    return Secret(act(f"reading {of}", read) or "")


def copy(hand: Pointer, page: Page, of: Locator) -> Secret[str]:
    """The value's own Copy pressed: what is then on the clipboard."""
    hand.press(button(of, "Copy"))
    shows("that it is copied", button(of, "Copied"))
    read = lambda: page.evaluate("navigator.clipboard.readText()")  # noqa: E731
    return Secret(act("reading the clipboard", read))


def set_a_password(hand: Pointer, page: Page, password: Secret[str]) -> None:
    """The forced change, to the page the player then lands on."""
    hand.write(page.get_by_label("New password", exact=True), password)
    hand.press(button(page, "Save password"))
    shows("the player's page", heading(page, "Challenges"))
