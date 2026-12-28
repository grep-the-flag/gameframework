"""The demo event played in the browser (M4 Task 20): the released games over the real stack, the
players at the pages of the framework and of the games, and the operator over the routes. One
player of the other team plays through H7 beside them.

It is played twice on one stack, by a person who points and clicks and by one who has the keyboard
alone. Each test is a step and rests on those before it: the module runs with `-x`."""

import json
import re
import time
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import Browser, Frame, Locator, Page, Playwright, Request, Response

from ..integration.h7.clearing import clear, images_as_they_were, last_words, sweep
from ..integration.h7.event import (
    DISPLAY_NAMES,
    FINISH_SECONDS,
    PROVISIONED_SECONDS,
    ROUTED_SECONDS,
    SOLVED_SECONDS,
    Player,
    Staff,
    change_the_script,
    log_in,
    wait_for_the_flag,
)
from ..integration.h7.look import objects
from ..integration.h7.person import Connection, Machine, captain, connection, until
from ..integration.h7.person import Person as Seated
from ..integration.h7.released import PULLING_SECONDS, pinned, pull
from ..integration.h7.seat import players_machine
from ..integration.h7.secret import Secret
from ..integration.harness import REPO, Stack, player_network, production_stack
from .conftest import Tell
from .harness import ACTION_MS, FRAMEWORK, NAVIGATION_MS, act, chromium, operator
from .people import (
    CONTROLS,
    NAMED,
    TYPED,
    Keys,
    Pointer,
    answered,
    button,
    came_from,
    card,
    code_shown,
    controls,
    copy,
    count,
    go,
    gone,
    heading,
    leads_to,
    member,
    member_of,
    new_tab,
    set_a_password,
    shown_value,
    shows,
    sign_in,
    win_the_puzzle,
)
from .recorder import Recording, handed_out, hits, outside_the_list

pytestmark = pytest.mark.browser_playthrough

DEMO = REPO / "fixtures/events/demo-heist"
GAMES = pinned(DEMO / "minigames")
OWN_HOST = urlsplit(FRAMEWORK).hostname or ""
DOMAIN = OWN_HOST.partition(".")[2]  # as a player knows it: the framework's address, less its name
HELD = "what-the-page-holds"  # stands for a value a page holds and a log may not


@dataclass(frozen=True)
class Way:
    """How one walk acts, and who walks it: North's captain and member, and South's one player."""

    hand: type[Pointer]
    captain: str
    member: str
    other: str


WAYS = [Way(Pointer, "anna", "ben", "cora"), Way(Keys, "dora", "emil", "fred")]


@dataclass(repr=False)  # a failure's output is public, and the stack's variables hold its secrets
class Stage:
    """What both walks play on."""

    stack: Stack
    staff: Staff
    browser: Browser
    there: Machine  # the players' machine
    walks: "list[Walk]" = field(default_factory=list["Walk"])


@dataclass(repr=False)
class Walk:
    """The event as far as the steps have brought it."""

    stage: Stage
    way: Way
    hand: Pointer
    south: Player  # plays through H7 beside the browser
    machine: Seated  # the captain's own, where they type what the pages told them
    key: Secret[str] = Secret("")  # as the captain copied it
    box: Connection = Connection("", "", "")  # where the second challenge's row says to log in
    flag: Secret[str] = Secret("")  # what the captain found there
    run: str = ""
    people: dict[str, dict[str, str]] = field(default_factory=dict[str, dict[str, str]])
    pages: dict[str, Page] = field(default_factory=dict[str, Page])
    codes: dict[str, Secret[str]] = field(default_factory=dict[str, Secret[str]])
    seen: set[str] = field(default_factory=set[str])  # the controls the pages have offered
    cabin: str = ""  # the first game's address, from the story
    asked: list[Request] = field(default_factory=list[Request])  # of a game, not looked at yet
    pointed: list[str] = field(default_factory=list[str])  # who has had a pointer go down
    over: bool = False  # the last step has passed, and nothing is left to clear up
    recorded: Recording = field(default_factory=Recording)  # every browser context of the walk

    @property
    def staff(self) -> Staff:
        return self.stage.staff

    def at(self, name: str) -> Page:
        """The tab of one person, in a browser context of their own."""
        if name not in self.pages:
            watched = self.recorded.watch(self.stage.browser)
            context = watched.context
            context.on("request", self._watch)
            context.expose_function("pointed", lambda: self.pointed.append(name))
            context.add_init_script(
                """for (const kind of ["pointerdown", "mousedown"])
                  addEventListener(kind, () => window.pointed(), true);"""
            )
            self.pages[name] = watched.page()
        return self.pages[name]

    def captains(self) -> Page:
        return self.at(self.way.captain)

    def _watch(self, request: Request) -> None:
        host = urlsplit(request.url).hostname or ""
        if host.endswith(f".{DOMAIN}") and host != OWN_HOST:
            self.asked.append(request)

    def not_by_hand(self) -> list[str]:
        """Since the last look, the requests of a game that nobody may make: a page opened other
        than by an address somebody typed, and whatever else is not the game's own page's. Each is
        told by what it was and whose, never by its address."""
        asked, self.asked = self.asked, []
        cabin = urlsplit(self.cabin).netloc
        return [
            f"{'a page' if request.is_navigation_request() else 'a request'} of "
            f"{'the cabin' if urlsplit(request.url).netloc == cabin else 'another host'}"
            for request in asked
            if not (
                came_from(request) == TYPED
                if request.is_navigation_request()
                else came_from(request)[0] == "same-origin"
            )
        ]

    def password(self, name: str) -> Secret[str]:
        """The one they choose; the import's first password is the user name."""
        return Secret(f"a password of {name}")


# The address in what one of the browser's objects prints of itself: `url='...'`.
ADDRESS = re.compile(r"""url=('(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*")""")


def unaddressed(said: Callable[[Any], str]) -> Callable[[Any], str]:
    """`said` without the addresses."""
    return lambda each: ADDRESS.sub("url=...", said(each))


@pytest.fixture(scope="module", autouse=True)
def no_addresses_printed() -> Generator[None]:
    """A failing check prints what it was handed, into a log that is public: for this walk, a
    page, a frame, a locator, a request and a response print themselves without an address."""
    with pytest.MonkeyPatch.context() as patched:
        for kind in (Frame, Locator, Page, Request, Response):
            for how in ("__repr__", "__str__"):
                patched.setattr(kind, how, unaddressed(getattr(kind, how)))
        yield


@pytest.fixture(scope="module")
def stage(driver: Playwright, tell: Tell) -> Iterator[Stage]:
    """The stack with the two released games installed, and the browser on the players' network.
    Behind a walk that did not come to its end it is cleared up, and what that took is told."""
    left = objects()
    assert left == [], f"the daemon still has another run's instances: {left}"
    runs: set[str] = set()
    project: str | None = None
    staged: Stage | None = None

    def failed() -> bool:
        return staged is None or not staged.walks or not all(walk.over for walk in staged.walks)

    with images_as_they_were([game.reference for game in GAMES]) as images:
        try:
            with production_stack(fixtures=False) as stack:
                project = stack.project
                try:
                    assert stack.up.returncode == 0, stack.up.stderr[-4000:]
                    with player_network(stack) as players, players_machine(stack, players) as there:
                        admin, supervisor = Seated(there, "admin"), Seated(there, "supervisor")
                        try:
                            staff = operator(stack, admin, supervisor, runs)
                            install(stack, staff)
                            name = f"{stack.project}-browser"
                            with chromium(name, players.network, players.proxy_address) as running:
                                browser = driver.chromium.connect_over_cdp(running.endpoint)
                                staged = Stage(stack, staff, browser, there)
                                yield staged
                                browser.close()
                        finally:
                            admin.leave()
                            supervisor.leave()
                finally:
                    if failed():
                        tell("\n".join(last_words(stack, runs)))
                        tell("\n".join(clear(stack, runs)))
        finally:
            if failed():
                tell("\n".join(sweep(project, runs, images)))


def install(stack: Stack, staff: Staff) -> None:
    for game in GAMES:
        pulled = pull(stack, game.reference, time.monotonic() + PULLING_SECONDS)
        assert pulled["digest"] == game.digest, pulled
    installed = staff.install(DEMO / "minigames")
    assert installed == {
        "installed": [f"minigame/{game.id}/{game.version}" for game in GAMES],
        "errors": [],
    }


@pytest.fixture(scope="module", params=WAYS, ids=["pointer", "keyboard"])
def walk(request: pytest.FixtureRequest, stage: Stage) -> Iterator[Walk]:
    way: Way = request.param
    other, own = Seated(stage.there, way.other), Seated(stage.there, way.captain)
    try:
        south = Player(other, "en", stage.there.app)
        walking = Walk(stage, way, way.hand(), south, own)
        stage.walks.append(walking)
        yield walking
        for page in walking.pages.values():
            page.context.close()
    finally:
        other.leave()
        own.leave()


def test_the_operator_prepares_the_event(walk: Walk) -> None:
    way = walk.way
    walk.run = walk.staff.prepare((DEMO / "event.yaml").read_text())
    walk.people = walk.staff.enrol(walk.run, way.captain, way.member, way.other)
    for team, members in (("North", (way.captain, way.member)), ("South", (way.other,))):
        walk.staff.team(walk.run, team, *(walk.people[each]["user_id"] for each in members))


def test_before_the_start_the_captain_is_told_that_the_event_has_not_begun(walk: Walk) -> None:
    page, name = walk.captains(), walk.way.captain
    go(page, f"{FRAMEWORK}/")
    assert sign_in(walk.hand, page, name, Secret(name)) == 409
    shows("the splash", heading(page, "The event has not begun"))
    walk.hand.press(button(page, "Back to sign-in"))
    shows("the sign-in form", heading(page, "Sign in"))


def test_the_operator_starts_the_run(walk: Walk) -> None:
    walk.staff.start(walk.run)


def test_the_captain_signs_in_and_sets_a_password_of_their_own(walk: Walk) -> None:
    page, name = walk.captains(), walk.way.captain
    assert sign_in(walk.hand, page, name, Secret(name)) == 200
    shows("the password screen", heading(page, "Set a new password"))
    # The captain is asked for no code, and not again for the password just typed.
    assert count(page.get_by_label("Access code")) == 0
    assert count(page.get_by_label("Current password")) == 0
    set_a_password(walk.hand, page, walk.password(name))
    shows("the team", page.get_by_role("complementary").get_by_text("North", exact=True))


def test_the_captain_issues_an_access_code_and_then_another(walk: Walk) -> None:
    page = walk.captains()
    dialog = page.get_by_role("dialog")
    shown_as = DISPLAY_NAMES[walk.way.member]

    def issue(control: Locator) -> None:
        press = lambda: walk.hand.press(control)  # noqa: E731
        assert answered(page, "POST", "/api/v1/auth/otp", press).status == 200

    issue(button(member(page, shown_as), "Issue access code"))
    shows("whose code it is", heading(page, f"Access code for {shown_as}"))
    first = code_shown(dialog)
    # The dialog is a state of the team panel like any other: nothing in it leads to the cabin.
    walk.cabin = cabin_of(page)
    here = ["button:Rename team", "button:Issue access code", "button:Start"]
    here += ["button:Close", "button:Issue a new code"]
    offers(walk, page, walk.way.captain, [*PLAY, *here])
    issue(button(dialog, "Issue a new code"))
    until("another code", lambda: code_shown(dialog) != first, ACTION_MS / 1000)
    walk.codes[walk.way.member] = code_shown(dialog)
    walk.hand.press(button(dialog, "Close"))
    gone("the dialog", dialog)


def test_the_member_signs_in_with_the_code_and_the_captain_sees_it(walk: Walk) -> None:
    name = walk.way.member
    captains, page = walk.captains(), walk.at(name)
    line = member(captains, DISPLAY_NAMES[name])
    shows("them not yet activated", line.get_by_text("Not activated", exact=True))

    go(page, f"{FRAMEWORK}/")
    assert sign_in(walk.hand, page, name, Secret(name)) == 200  # a code is waiting for them
    shows("the password screen", heading(page, "Set a new password"))
    assert count(page.get_by_label("Current password")) == 0
    walk.hand.write(page.get_by_label("Access code", exact=True), walk.codes[name])
    set_a_password(walk.hand, page, walk.password(name))

    walk.hand.press(button(captains, "Refresh"))
    shows("them activated", line.get_by_text("Activated", exact=True))
    assert count(button(line, "Issue access code")) == 0


# What every view of a player offers beside the account menu, and the player's page in every state.
EVERYWHERE = ["a:Privacy notice", "button:Dark mode"]
PLAY = ["a:Team loot", "button:Refresh"]


def test_the_story_names_the_cabin_and_nothing_on_the_page_leads_there(walk: Walk) -> None:
    # Both checks find what they are there for, on a page of nobody's.
    nobody = walk.recorded.watch(walk.stage.browser)
    page = nobody.page()
    go(page, f"{FRAMEWORK}/login")
    shows("the sign-in form", heading(page, "Sign in"))
    planted = f"""document.body.insertAdjacentHTML("beforeend",
      '<a href="https://ahab.{DOMAIN}/">there</a><button>planted</button>')"""
    act("planting a link and a button", lambda: page.evaluate(planted))
    assert leads_to(page, DOMAIN) == [f"ahab.{DOMAIN}"]
    assert {"a:there", "button:planted"} <= set(controls(page))
    walk.recorded.close(nobody)

    for name, own in ((walk.way.captain, ["button:Rename team"]), (walk.way.member, [])):
        page = walk.at(name)
        assert cabin_of(page) == walk.cabin
        offers(walk, page, name, [*PLAY, *own, "button:Start"])


def cabin_of(page: Page) -> str:
    """The first game's address, as whoever reads the story works it out."""
    story = page.locator("section[aria-labelledby=story-heading]")
    read = lambda: story.inner_text(timeout=ACTION_MS)  # noqa: E731
    told = act("reading the story", read)
    # The name, and how doors are named: without either nobody finds the address.
    assert "every door carries the name of the one who lives behind it" in told
    label = captain(told)
    assert label == "ahab"
    return f"https://{label}.{DOMAIN}"


def typed(request: Request) -> bool:
    """Whether it says that no page made it. Looked at here, so that a failed check prints none of
    what it says: one of the two is an address."""
    return came_from(request) == TYPED


def shut(walk: Walk, page: Page) -> None:
    """Nothing on the view leads to the cabin or says where it is."""
    assert leads_to(page, DOMAIN) == []
    # The page is read first and asserted on after: a failed check quotes nothing it holds.
    named = urlsplit(walk.cabin).netloc in act("reading the page", page.content)
    assert not named, "the page names the cabin"


def offers(walk: Walk, page: Page, name: str, here: list[str]) -> None:
    """The view offers these controls beside those of every view, and no other, and is shut."""
    found = controls(page)
    assert found == sorted([*EVERYWHERE, f"button:Account {name}", *here])
    walk.seen.update(found)
    shut(walk, page)


def looks_over(walk: Walk, page: Page) -> None:
    """A view of the account's or the team's own, opened on the way: what it offers is to be
    pressed like anything else, and it is shut."""
    walk.seen.update(controls(page))
    shut(walk, page)


def test_the_other_team_is_in_the_cabin_already(walk: Walk) -> None:
    """The route to the cabin is live from here on: what turns the captain away next is the
    framework."""
    walk.south.join()
    walk.south.start(1, walk.staff)
    walk.south.go_to_the_cabin()
    assert walk.south.ask_for_the_board().status == 200


@pytest.fixture(autouse=True)
def looked_after(walk: Walk) -> Iterator[None]:
    """After each step, the history and the jar of every context, as the step left them."""
    yield
    walk.recorded.look()


def link(url: str, rel: str) -> str:
    return f'<a id="planted" target="_blank" rel="{rel}" href="{url}">planted</a>'


# A click on what was planted with `data-opens` opens that address.
OPENS = """() => {
  const planted = document.querySelector('#planted[data-opens]');
  planted?.addEventListener('click', () => {
    window.open(planted.dataset.opens, '_blank', 'noreferrer');
  });
}"""


@contextmanager
def planted(page: Page, markup: str) -> Generator[None]:
    """Something put into the page for a while, for a check to find. What opens a tab does it by a
    listener: the app's policy runs no inline handler."""
    insert = "m => document.body.insertAdjacentHTML('afterbegin', m)"
    act("planting something", lambda: page.evaluate(insert, markup))
    act("giving it its action", lambda: page.evaluate(OPENS))
    yield
    act("taking it away", lambda: page.evaluate("document.querySelector('#planted').remove()"))


def followed(walk: Walk, page: Page, markup: str) -> Page:
    """The tab that a planted thing opens when the person presses it."""

    def press() -> Page:
        with page.expect_popup(timeout=NAVIGATION_MS) as opened:
            walk.hand.press(page.locator("#planted"))
        opened.value.wait_for_load_state(timeout=NAVIGATION_MS)
        return opened.value

    with planted(page, markup):
        return act("following something planted", press)


def test_a_new_tab_to_the_cabin_is_turned_away_before_the_start(walk: Walk) -> None:
    page = walk.captains()
    door = f"{walk.cabin}/"
    tab, answer = new_tab(page, door)
    refused = answer.status, act("reading the answer", answer.json)["code"]
    assert refused == (403, "forward_auth_denied")
    assert typed(answer.request)
    assert walk.not_by_hand() == []
    act("closing the tab", tab.close)

    # A link that is followed is told apart from that, with `noreferrer` and without.
    framework, _ = new_tab(page, f"{FRAMEWORK}/")
    shows("the page", heading(framework, "Challenges"))
    followers = [followed(walk, framework, link(door, rel)) for rel in ("", "noreferrer")]
    found = walk.not_by_hand()

    # The log of a run is public. What a failing check prints names no address, of a request or
    # of a page, and never a page as a whole, which on the loot view holds the key and the flag.
    netloc = urlsplit(door).netloc
    with pytest.raises(AssertionError) as told:
        assert found == []
    holding = f'<p id="planted">{netloc} {HELD}</p>'
    with planted(framework, holding), pytest.raises(AssertionError) as named:
        shut(walk, framework)
    printed = [str(told.value), str(named.value)]
    printed += map(repr, (answer, answer.request, framework, framework.main_frame))
    printed.append(repr(framework.locator("body")))
    # `str` is what an f-string takes, as a failed action's message does.
    printed += map(str, (answer, answer.request, framework, framework.main_frame))
    printed.append(str(framework.locator("body")))
    quoted = [HELD in each or netloc in each or OWN_HOST in each for each in printed]
    assert quoted == [False] * len(printed)
    assert found == ["a page of the cabin"] * 2
    for each in (*followers, framework):
        act("closing a tab", each.close)


# Every state a row goes through: whether it then shows that it is being prepared, whether anything
# on the page names the cabin, and what the page offers.
RECORD = f"""([cabin, at]) => {{
  window.walked = [];
  const note = () => {{
    const row = document.querySelectorAll("li[data-state]")[at];
    if (row === undefined) return;
    const said = JSON.stringify([
      row.dataset.state,
      row.innerText.toLowerCase().includes("being prepared"),
      document.documentElement.outerHTML.includes(cabin),
      [...document.querySelectorAll({CONTROLS!r})].filter(e => e.checkVisibility())
        .map({NAMED}).sort(),
    ]);
    if (window.walked.at(-1) !== said) window.walked.push(said);
  }};
  const all = {{subtree: true, childList: true, attributes: true, characterData: true}};
  new MutationObserver(note).observe(document.body, all);
  note();
}}"""


@contextmanager
def dashboard_reads(page: Page) -> Generator[list[Response]]:
    """The page's own reads of its dashboard, for as long as this lasts."""
    reads: list[Response] = []

    def read(response: Response) -> None:
        if response.url == f"{FRAMEWORK}/api/v1/dashboard/player":
            reads.append(response)

    page.on("response", read)
    yield reads
    page.remove_listener("response", read)


def served(reads: list[Response], order: int) -> list[dict[str, Any]]:
    """What each read said of one challenge."""
    return [act("reading an answer", each.json)["challenges"][order - 1] for each in reads]


def follows_the_start(walk: Walk, page: Page, order: int) -> None:
    """Start pressed, and the page followed until the challenge's row shows it active."""
    row = page.locator("li[data-state]").nth(order - 1)
    before = set(controls(page))
    watched = [urlsplit(walk.cabin).netloc, order - 1]
    with dashboard_reads(page) as reads:
        act("watching the row", lambda: page.evaluate(RECORD, watched))
        walk.hand.press(button(page, "Start"))
        shows("it active", row.get_by_text("Active", exact=True), PROVISIONED_SECONDS * 1000)

    noted = act("reading what the row showed", lambda: page.evaluate("window.walked"))
    walked = [json.loads(each) for each in noted]
    states = [(state, preparing) for state, preparing, _, _ in walked]
    assert (states[0], states[-1]) == (("startable", False), ("active", False))
    # It may be active by the first read. Where a read says it is not yet, the row has said so too.
    said = [entry["state"] for entry in served(reads, order)]
    assert said[-1] == "active"
    assert "provisioning" not in said or ("provisioning", True) in states
    # In no state on the way was the cabin named, or anything offered that the page offers neither
    # before nor after, but the start itself while it is under way.
    assert not any(named for _, _, named, _ in walked)
    either = before | set(controls(page)) | {"button:Starting"}
    assert [each for *_, offered in walked for each in offered if each not in either] == []


def test_the_captain_starts_the_first_challenge_and_the_page_follows_it(walk: Walk) -> None:
    page, name = walk.captains(), walk.way.captain
    follows_the_start(walk, page, 1)
    here = [*PLAY, "button:Rename team"]
    offers(walk, page, name, here)

    # Planted while the challenge is active, a link and a button that opens the cabin are each
    # found by the checks of the state, and the button, pressed, by who watches the requests.
    door = f"{walk.cabin}/"
    opener = f'<button id="planted" data-opens="{door}">planted</button>'
    with planted(page, link(door, "")):
        assert leads_to(page, DOMAIN) == [urlsplit(door).netloc]
    with planted(page, opener):
        assert "button:planted" in controls(page)
        named = urlsplit(door).netloc in act("reading the page", page.content)
        assert named
    tab = followed(walk, page, opener)
    assert walk.not_by_hand() == ["a page of the cabin"]
    act("closing the tab", tab.close)


def test_the_address_from_the_story_opens_the_puzzle(walk: Walk) -> None:
    door = f"{walk.cabin}/"
    tab, first = new_tab(walk.captains(), door)
    answers = [first]

    def opened() -> bool:
        # Typed again, as long as the proxy has not heard of the route.
        if answers[-1].status != 200:
            answers.append(go(tab, door))
        return answers[-1].status == 200

    until("the puzzle to be routed", opened, ROUTED_SECONDS)
    assert typed(answers[-1].request)
    shows("the first tile", button(tab, "Tile 1"))
    assert count(tab.get_by_role("button", name=re.compile(r"^Tile \d+$"))) == 15
    assert walk.not_by_hand() == []
    walk.pages["cabin"] = tab


def test_the_captain_wins_the_puzzle_by_its_tiles(walk: Walk) -> None:
    game = walk.at("cabin")
    win_the_puzzle(walk.hand, game)
    won = heading(game, "Your team has solved the puzzle")
    shows("the puzzle solved", won, SOLVED_SECONDS * 1000)
    # What the game's own page asked of it, it asked itself.
    assert walk.not_by_hand() == []


def test_the_captains_page_shows_the_puzzle_solved_and_offers_the_next(walk: Walk) -> None:
    page = walk.captains()
    first = page.locator("li[data-state]").first

    def solved() -> bool:
        walk.hand.press(button(page, "Refresh"))
        return count(page.locator("li[data-state=solved]")) == 1

    with dashboard_reads(page) as reads:
        until("the row to be solved", solved, SOLVED_SECONDS)
        shows("its title", first.get_by_text("Break In", exact=True))
    # The title is shown from a read that says the challenge is solved.
    assert ("solved", "Break In") in [(e["state"], e["title"]["en"]) for e in served(reads, 1)]
    walk.hand.press(first.get_by_text("Show text", exact=True))
    shows("its text", first.locator("details p"))
    here = ["button:Rename team", "button:Start", "summary:Show text"]
    offers(walk, page, walk.way.captain, [*PLAY, *here])


def link_named(page: Page, name: str) -> Locator:
    return page.get_by_role("link", name=name, exact=True)


def test_the_captain_takes_the_key_from_the_loot_view_to_their_machine(walk: Walk) -> None:
    page = walk.captains()
    act(
        "allowing the framework's page the clipboard",
        lambda: page.context.grant_permissions(
            ["clipboard-read", "clipboard-write"], origin=FRAMEWORK
        ),
    )
    walk.hand.press(link_named(page, "Team loot"))
    private = member_of(page, "player_ssh_keypair", "private_key")
    shows("the key", private)
    shows("its type", page.get_by_text("key pair", exact=True))
    here = ["a:Back to the page", "button:Copy of private_key", "button:Copy of public_key"]
    offers(walk, page, walk.way.captain, here)

    walk.key = copy(walk.hand, page, private)
    assert walk.key == shown_value(private)
    walk.machine.keep_key(walk.key)
    walk.hand.press(link_named(page, "Back to the page"))
    shows("the page", heading(page, "Challenges"))


def test_the_captain_starts_the_second_challenge_and_reads_where_to_log_in(walk: Walk) -> None:
    page, name = walk.captains(), walk.way.captain
    follows_the_start(walk, page, 2)
    second = page.locator("li[data-state]").nth(1)
    walk.box = connection(act("reading the row", lambda: second.inner_text(timeout=ACTION_MS)))
    assert (walk.box.user, walk.box.host) == (walk.people[name]["handle"], f"tcp.{DOMAIN}")
    here = ["button:Rename team", "button:Submit", "input:Flag", "summary:Show text"]
    offers(walk, page, name, [*PLAY, *here])


def test_the_captain_gets_the_flag_out_of_the_box(walk: Walk) -> None:
    assert log_in(walk.machine, walk.box) == Secret(walk.box.user)
    change_the_script(walk.machine, walk.box)
    walk.flag = wait_for_the_flag(walk.machine, walk.box)


def test_the_captain_submits_the_flag_and_both_challenges_are_solved(walk: Walk) -> None:
    page = walk.captains()
    walk.hand.write(page.get_by_label("Flag", exact=True), walk.flag)
    second = page.locator("li[data-state]").nth(1)
    with dashboard_reads(page) as reads:
        walk.hand.press(button(page, "Submit"))
        # The row is marked solved at once; the title comes with the read that confirms it.
        shows("its title", second.get_by_text("Own the Box", exact=True), SOLVED_SECONDS * 1000)
    assert ("solved", "Own the Box") in [(e["state"], e["title"]["en"]) for e in served(reads, 2)]
    assert count(page.locator("li[data-state=solved]")) == 2
    shows("both solved", page.get_by_role("complementary").get_by_text("2/2", exact=True))
    here = ["button:Rename team", "summary:Show text", "summary:Show text"]
    offers(walk, page, walk.way.captain, [*PLAY, *here])


def reads_the_loot(walk: Walk, page: Page) -> None:
    """The loot view shows the key as the captain copied it, and as the box's token the flag."""
    private = member_of(page, "player_ssh_keypair", "private_key")
    shows("the key", private)
    assert shown_value(private) == walk.key
    assert shown_value(card(page, "cron_flag_token")) == walk.flag
    here = ["a:Back to the page", "button:Copy of private_key", "button:Copy of public_key"]
    offers(walk, page, walk.way.captain, [*here, "button:Copy of cron_flag_token"])


def test_the_loot_holds_the_key_and_the_flag_while_the_event_runs(walk: Walk) -> None:
    page = walk.captains()
    shows("the run's state", page.get_by_text("Event running", exact=True))
    walk.hand.press(link_named(page, "Team loot"))
    reads_the_loot(walk, page)


def test_the_captain_presses_whatever_else_is_offered_and_none_of_it_asks_a_game(
    walk: Walk,
) -> None:
    page = walk.captains()
    public = member_of(page, "player_ssh_keypair", "public_key")
    assert copy(walk.hand, page, public) == shown_value(public)
    assert copy(walk.hand, page, card(page, "cron_flag_token")) == walk.flag
    walk.hand.press(link_named(page, "Back to the page"))
    second = page.locator("li[data-state]").nth(1)
    walk.hand.press(second.get_by_text("Show text", exact=True))
    shows("its text", second.locator("details p"))

    theme = lambda: page.evaluate("document.documentElement.className")  # noqa: E731
    before = act("reading the mode", theme)
    walk.hand.press(button(page, "Dark mode"))
    assert act("reading the mode", theme) != before

    walk.hand.press(link_named(page, "Privacy notice"))
    shows("the notice's view", heading(page, "Privacy notice"))
    looks_over(walk, page)
    walk.hand.press(link_named(page, "Back to the page"))
    shows("the page", heading(page, "Challenges"))

    dialog = page.get_by_role("dialog")
    walk.hand.press(button(page, f"Account {walk.way.captain}"))
    looks_over(walk, page)
    walk.hand.press(page.get_by_role("menuitem", name="Change password", exact=True))
    shows("the password dialog", dialog)
    looks_over(walk, page)
    for named in ("Current password", "New password"):
        walk.hand.press(dialog.get_by_label(named, exact=True))
    for each in ("Save", "Cancel"):
        walk.hand.press(button(dialog, each))
    gone("the password dialog", dialog)

    # The name saved as it is, and the dialog opened again to be left.
    for leaving in ("Save", "Cancel"):
        walk.hand.press(button(page, "Rename team"))
        shows("the rename dialog", dialog)
        looks_over(walk, page)
        walk.hand.press(dialog.get_by_label("Team name", exact=True))
        walk.hand.press(button(dialog, leaving))
        gone("the rename dialog", dialog)
    shut(walk, page)
    assert walk.asked == []


def test_the_other_team_finishes_and_the_run_ends_by_itself(walk: Walk) -> None:
    south = walk.south
    south.finish_the_puzzle()
    south.take_the_key()
    south.sees_solved(1)
    south.start(2, walk.staff)
    south.read_where_to_log_in(2)
    south.log_in()
    south.change_the_script()
    south.submit(2, south.wait_for_the_flag())
    assert south.person.api("GET", "/event")["run"]["status"] == "finished"
    through = walk.staff.finished("finish", walk.run, FINISH_SECONDS)
    assert through, walk.staff.jobs("finish", walk.run)
    assert objects() == []


def test_the_captain_still_has_the_loot_after_the_event(walk: Walk) -> None:
    page = walk.captains()
    link = link_named(page, "Team loot")
    rewards = "/api/v1/me/team/rewards"
    read = answered(page, "GET", rewards, lambda: walk.hand.press(link))
    assert read.status == 200
    reads_the_loot(walk, page)


def test_the_captain_logs_out_and_everything_offered_has_been_pressed(walk: Walk) -> None:
    page = walk.captains()
    walk.hand.press(button(page, f"Account {walk.way.captain}"))
    looks_over(walk, page)
    walk.hand.press(page.get_by_role("menuitem", name="Log out", exact=True))
    shows("the sign-in form", heading(page, "Sign in"))

    # The account menu is one control, whoever is signed in.
    menu = re.compile(r"^button:Account \w+$")
    seen = {menu.sub("button:Account", each) for each in walk.seen}
    pressed = {menu.sub("button:Account", each) for each in walk.hand.pressed}
    assert seen - pressed == set()
    assert walk.not_by_hand() == []
    # Whoever points was heard doing it on these pages; the keyboard's walk has pointed at none.
    assert bool(walk.pointed) is (walk.way.hand is Pointer)
    walk.over = True


def test_the_walk_kept_nothing_it_may_not_and_put_no_value_in_an_address(walk: Walk) -> None:
    """Claims (a) and (b) of the M4 security gate over the whole walk, from what every browser
    context of it held and asked (recorder.py)."""
    recorded = walk.recorded
    values, differs = handed_out(recorded)
    names = (walk.way.captain, walk.way.member)
    values |= {
        "a first password": [Secret(name) for name in names],
        "a chosen password": [walk.password(name) for name in names],
        "the flag": [walk.flag],
    }
    assert differs == []
    assert walk.codes[walk.way.member] in values["an access code"]
    assert walk.flag in values["the loot"] and walk.key in values["the loot"]
    assert (recorded.failures, recorded.watched_late()) == ([], 0)

    assert outside_the_list(recorded, values) == []
    assert hits(recorded, values) == []
    held = recorded.second_look(values)
    assert held.pop("local") in ([], ["gf-theme"])
    assert not any(held.values())
