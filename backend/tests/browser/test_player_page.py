"""The player page as the browser serves it (M4-Task-Plan.md Task 16 Step 4; M4-Plan-Findings.md
Q13, Q18, PLAN-012, 015, 026, 034, 035, PLAN-T16-004, 017, 021).

Each test plays on the run its marker or its module names (`harness.Switcher`): a person is a
captain of a team of one, and the game's own test hooks hold a provision, fire a report and refuse a
provision from inside its container, so that "being prepared" and a failure are observed, not
assumed. What a test arms it lifts again, so that the next test is not its victim."""

import re
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

import pytest
from playwright.sync_api import Locator, Page, expect

from ..integration.h7.person import until
from . import screens
from .conftest import Arrives
from .harness import (
    ACTION_MS,
    CALLBACK_GAME,
    FRAMEWORK,
    GUIDED,
    LANGUAGE,
    LIFECYCLE_GAME,
    NAVIGATION_MS,
    STATES,
    BrowserStack,
    Person,
    Setup,
    api,
)

pytestmark = pytest.mark.browser

PEOPLE = ("anna", "ben", "cora", "dora", "emil", "fred", "gina", "hugo", "iris")
STATES_SETUP = Setup(STATES, roster=tuple((name,) for name in PEOPLE))
GUIDED_SETUP = Setup(GUIDED, roster=(("anna",),))
LANGUAGE_SETUP = Setup(LANGUAGE, roster=(("anna",), ("ben",)))
SETUP = STATES_SETUP

LABEL = {
    "locked": "Locked",
    "startable": "Startable",
    "provisioning": "Being prepared",
    "active": "Active",
    "provision_failed": "Failed",
    "solved": "Solved",
}
PROVISIONED_SECONDS = 90.0


def served(person: Person) -> dict[str, Any]:
    """The aggregate, asked from the page's own origin by the session the person holds."""
    body: dict[str, Any] = api(person.page, "GET", "/dashboard/player")
    return body


def entry_of(person: Person, order: int) -> dict[str, Any]:
    [found] = [each for each in served(person)["challenges"] if each["order"] == order]
    return found


def start(person: Person, order: int) -> None:
    api(person.page, "POST", f"/challenges/{entry_of(person, order)['id']}/start")


def reaches(person: Person, order: int, state: str, seconds: float = PROVISIONED_SECONDS) -> None:
    until(
        f"{person.account.name}'s challenge {order} to be {state}",
        lambda: entry_of(person, order)["state"] == state,
        seconds,
    )


def rows_of(page: Page) -> Locator:
    return page.get_by_role("region", name="Challenges").get_by_role("listitem")


def row_of(page: Page, order: int) -> Locator:
    """The row of the challenge of `order`: the rows stand in the served order, and these events
    number from one without a gap. Not found by its text, since a row that requires another shows
    that one's title too."""
    return rows_of(page).nth(order - 1)


def rows_shown(page: Page) -> None:
    expect(page.get_by_role("listitem").first).to_be_visible(timeout=NAVIGATION_MS)


def sees(person: Person) -> Page:
    person.open(f"{FRAMEWORK}/")
    rows_shown(person.page)
    return person.page


def flat(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "")


@contextmanager
def armed(browser_stack: BrowserStack, game: str, on: str, off: str) -> Generator[None]:
    """A switch of a fixture game's, armed for the length of the block and lifted after it."""
    switcher = browser_stack.switcher
    assert switcher.in_game(game, on)["status"] == 200
    try:
        yield
    finally:
        assert switcher.in_game(game, off)["status"] == 200


def fire(browser_stack: BrowserStack, person: Person) -> None:
    """The callback game's report of a win, as the game's own hook makes it."""
    team = person.session()["team_id"]
    answer = browser_stack.switcher.in_game(
        CALLBACK_GAME, f"/internal/test/fire?team_id={team}&mode=read"
    )
    assert (answer["status"], answer["body"]["status"]) == (200, 200)


def check_row(row: Locator, entry: dict[str, Any]) -> None:
    """One served entry against the row in its place: its title, which the row begins with, game
    title, points, state, text and solve time, each as served."""
    text = flat(row.text_content())
    assert text.startswith(entry["title"]["en"]), (entry["order"], text)
    assert f"Game: {entry['game_title']['en']}" in text, entry["order"]
    assert str(entry["points"]) in text
    assert LABEL[entry["state"]] in text
    for required in entry["requires"]:
        assert required["title"]["en"] in text
    if "text" in entry:
        assert entry["text"]["en"] in text
    if "solved_at" in entry:
        assert row.locator("time").get_attribute("datetime") == entry["solved_at"]


def test_titles_and_texts_are_what_the_api_serves(
    person: Arrives, browser_stack: BrowserStack
) -> None:
    """The page's rows against the aggregate's body for the same session, over teams that between
    them hold a row in every state: solved and active (anna), being prepared (ben, a provision
    held), failed (cora, a provision refused), startable and locked (dora)."""
    anna, ben, cora, dora = (person(name) for name in ("anna", "ben", "cora", "dora"))
    for somebody in (anna, ben, cora, dora):
        somebody.log_in()
    start(anna, 1)
    reaches(anna, 1, "active")
    fire(browser_stack, anna)
    reaches(anna, 1, "solved")
    start(anna, 2)
    reaches(anna, 2, "active")
    held = armed(browser_stack, CALLBACK_GAME, "/internal/test/hold", "/internal/test/release")
    refused = armed(browser_stack, LIFECYCLE_GAME, "/internal/test/refuse", "/internal/test/accept")
    with held, refused:
        start(ben, 1)
        reaches(ben, 1, "provisioning")
        start(cora, 3)
        reaches(cora, 3, "provision_failed")
        states: set[str] = set()
        for somebody in (anna, ben, cora, dora):
            body = served(somebody)
            page = sees(somebody)
            assert len(body["challenges"]) == 3
            expect(rows_of(page)).to_have_count(3)
            for entry in body["challenges"]:
                check_row(row_of(page, entry["order"]), entry)
                states.add(entry["state"])
    assert states == set(LABEL), states


@pytest.mark.run_setup(GUIDED_SETUP)
def test_start_is_offered_where_the_aggregate_says_so(person: Arrives) -> None:
    """In guided mode two challenges are eligible and one is offered, the lowest order, and the page
    offers Start on that one alone (PLAN-035)."""
    anna = person("anna")
    anna.log_in()
    entries = served(anna)["challenges"]
    assert [each["order"] for each in entries if each["state"] == "startable"] == [1, 2]
    assert [each["order"] for each in entries if each["offered"]] == [1]
    page = sees(anna)
    assert page.get_by_role("button", name="Start").count() == 1
    assert row_of(page, 1).get_by_role("button", name="Start").count() == 1
    assert row_of(page, 2).get_by_role("button").count() == 0


def test_a_started_challenge_is_being_prepared_and_then_active(
    person: Arrives, browser_stack: BrowserStack
) -> None:
    """On a game that holds its provision until the test releases it: the page says that the
    challenge is being prepared, observed while the provision is held, and that it is active once
    it is released (PLAN-015)."""
    emil = person("emil")
    emil.log_in()
    with armed(browser_stack, CALLBACK_GAME, "/internal/test/hold", "/internal/test/release"):
        page = sees(emil)
        row = row_of(page, 1)
        row.get_by_role("button", name="Start").click(timeout=ACTION_MS)
        expect(row.get_by_text("Being prepared", exact=True)).to_be_visible(timeout=NAVIGATION_MS)
        assert entry_of(emil, 1)["state"] == "provisioning"
        assert (
            browser_stack.switcher.in_game(CALLBACK_GAME, "/internal/test/release")["status"] == 200
        )
        expect(row.get_by_text("Active", exact=True)).to_be_visible(
            timeout=PROVISIONED_SECONDS * 1000
        )
    assert page.get_by_role("alert").count() == 0


def test_a_challenge_that_is_ready_at_once_becomes_active_without_a_failure(
    person: Arrives,
) -> None:
    """The sibling, on a game that is not held: the page reaches Active and shows no failure."""
    fred = person("fred")
    fred.log_in()
    page = sees(fred)
    row = row_of(page, 3)
    row.get_by_role("button", name="Start").click(timeout=ACTION_MS)
    expect(row.get_by_text("Active", exact=True)).to_be_visible(timeout=PROVISIONED_SECONDS * 1000)
    assert page.get_by_role("alert").count() == 0


def test_a_win_recorded_late_still_shows(person: Arrives, browser_stack: BrowserStack) -> None:
    """The report of a win is held back past the first re-read: the page shows the challenge active,
    and when the report is made the person's next read shows it solved, its title revealed."""
    gina = person("gina")
    gina.log_in()
    page = sees(gina)
    row = row_of(page, 1)
    row.get_by_role("button", name="Start").click(timeout=ACTION_MS)
    expect(row.get_by_text("Active", exact=True)).to_be_visible(timeout=PROVISIONED_SECONDS * 1000)
    fire(browser_stack, gina)
    reaches(gina, 1, "solved")
    expect(row.get_by_text("Active", exact=True)).to_be_visible()
    page.get_by_role("button", name="Refresh").click(timeout=ACTION_MS)
    expect(row.get_by_text("Solved", exact=True)).to_be_visible(timeout=NAVIGATION_MS)
    assert flat(row.text_content()).startswith("The stable door")
    expect(page.get_by_role("complementary").get_by_text("1/3")).to_be_visible()


def test_a_provisioning_failure_is_shown_to_the_team(
    person: Arrives, browser_stack: BrowserStack
) -> None:
    """The three proofs of PLAN-026: without the switch the team's challenge becomes active; with it
    the row reaches `provision_failed`; the browser shows that state."""
    hugo, iris = person("hugo"), person("iris")
    hugo.log_in()
    iris.log_in()
    start(hugo, 3)
    reaches(hugo, 3, "active")
    with armed(browser_stack, LIFECYCLE_GAME, "/internal/test/refuse", "/internal/test/accept"):
        start(iris, 3)
        reaches(iris, 3, "provision_failed")
        page = sees(iris)
        row = row_of(page, 3)
        expect(row.get_by_text("Failed", exact=True)).to_be_visible()
        expect(row.get_by_role("alert")).to_have_text(re.compile("Tell a member of staff"))


@pytest.mark.run_setup(LANGUAGE_SETUP)
def test_the_connection_instruction_is_on_the_page(person: Arrives) -> None:
    """The review's case: an event name in English alone, a story in English and German with the way
    in in the German one alone, the active challenge's text in German alone, English as the caller's
    and the run's language. The instruction is on the page (PLAN-012)."""
    anna = person("anna")
    anna.log_in()
    start(anna, 1)
    reaches(anna, 1, "active")
    page = sees(anna)
    expect(page.get_by_text("Der Text steht nur auf Deutsch.")).to_be_visible()
    expect(page.get_by_text("Der Weg hinein: die Tür links.", exact=False)).to_be_visible()
    assert page.get_by_text("An English story without the way in.").count() == 0
    expect(page.get_by_text("Language event")).to_be_visible()


@pytest.mark.run_setup(LANGUAGE_SETUP)
def test_a_person_reads_their_own_language(person: Arrives) -> None:
    """A person whose `preferred_language` differs from the run's default reads the story in their
    own. How the preference came to differ is not the test's subject: it is set through the route
    and put back (Q13, PLAN-034)."""
    ben = person("ben")
    ben.log_in()
    api(ben.page, "PUT", "/me/language", json={"preferred_language": "de"})
    try:
        page = sees(ben)
        expect(page.get_by_text("Eine deutsche Geschichte.", exact=False)).to_be_visible()
        assert page.get_by_text("An English story without the way in.").count() == 0
    finally:
        api(ben.page, "PUT", "/me/language", json={"preferred_language": "en"})


def test_a_preparing_page_stands_still_until_its_clock_moves(person: Arrives) -> None:
    """The control of the toggle's observation (PLAN-T16-017, 021): the preparing state of the
    registry is taken with the page's clock stopped, so no poll is scheduled while a test looks at
    it; the same page, its clock moved by two seconds, asks for the aggregate. The recorder is
    unfiltered."""
    visitor = person("emil")
    sent: list[str] = []
    visitor.page.on("request", lambda request: sent.append(request.url))
    screens.reach(visitor, {"id": "play.row-provisioning", "route": "/"})
    sent.clear()
    visitor.page.wait_for_timeout(2_500)
    assert [url for url in sent if url.endswith("/dashboard/player")] == []
    visitor.page.clock.run_for(2_000)
    visitor.page.wait_for_timeout(500)
    assert [url for url in sent if url.endswith("/dashboard/player")] != []
