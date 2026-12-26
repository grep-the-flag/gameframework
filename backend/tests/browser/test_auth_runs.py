"""The auth screens that need a run of their own (M4-Task-Plan.md Task 15 Step 5;
M4-Plan-Findings.md PLAN-T15-003, PLAN-T15-014, PLAN-T16-014, PLAN-T16-015): a run left in
`created`, and a team with players who are no captain, each on fresh accounts. Their states, the way
into each, H8's reading of each, and the registry's comparison with the ways of both modules.

The tests of the run in `created` stand before those of the coded team, and the one that starts that
run is the last of them, so it is prepared once.
"""

from collections.abc import Callable
from functools import partial

import pytest
from playwright.sync_api import Page

from ..integration.h7.secret import Secret
from ..integration.harness import sql
from . import screens
from .conftest import Arrives, Scheme
from .harness import (
    ACTION_MS,
    BASE,
    FRAMEWORK,
    OWN_PASSWORD,
    BrowserStack,
    Person,
    Setup,
    act,
    api,
    type_into,
    value_of,
)
from .screens import State, change_refuses_the_code, states, unreachable
from .test_auth_screens import at, heading, shown, sign_in
from .test_shell import SCHEMES, read_in_both_token_sets, scan_state

pytestmark = pytest.mark.browser

CREATED = Setup(BASE, "created", roster=(("rosa",),))
# The first is the captain: `ursi` and `vroni` are asked for an access code.
CODED = Setup(BASE, roster=(("toni", "ursi", "vroni"),))
WRONG_CODE = "This access code is wrong, expired or already used."
NOT_BEGUN = "The event has not begun"

Way = Callable[[BrowserStack, Person], None]


# --- the pages, as a person uses them ------------------------------------------------------------


def scheduled(browser_stack: BrowserStack, start: str) -> None:
    """The run's start time, written to the database: no route sets it before M5 (Q17; Backlog,
    "Before M5")."""
    run = browser_stack.switcher.run
    sql(browser_stack.stack, f"UPDATE event_run SET scheduled_start = {start} WHERE id = '{run}'")


def splash(browser_stack: BrowserStack, visitor: Person, *, start: str, title: str) -> None:
    """A participant's login before the run's start, with the start time set to `start`."""
    scheduled(browser_stack, start)
    sign_in(visitor, visitor.account.name, visitor.account.password)
    shown("the splash", heading(visitor.page, title))


def forced_form(page: Page) -> None:
    shown("the forced change", heading(page, "Set a new password"))


def change(page: Page, *, code: Secret[str], new: Secret[str]) -> None:
    type_into(page.get_by_label("Access code"), code)
    type_into(page.get_by_label("New password", exact=True), new)
    act(
        "saving",
        lambda: page.get_by_role("button", name="Save password").click(timeout=ACTION_MS),
    )


def mark(page: Page) -> None:
    """A value on the page's window, which a reload would lose."""
    act("marking the page", lambda: page.evaluate("() => { window.h8 = true }"))


def marked(page: Page) -> bool:
    return act("reading the mark", lambda: page.evaluate("() => window.h8 === true"))


# --- the states ----------------------------------------------------------------------------------


def change_forced_code(browser_stack: BrowserStack, visitor: Person) -> None:
    """A player signing in through the form, so the password typed is held, and a code that is
    refused. A code is outstanding first: without one the player may not sign in."""
    browser_stack.staff.code_for(visitor.account.user_id)
    sign_in(visitor, visitor.account.name, visitor.account.password)
    forced_form(visitor.page)
    change_refuses_the_code(visitor.page)
    change(visitor.page, code=Secret("not-the-code"), new=Secret("a new password"))
    shown("the refusal at the field", visitor.page.get_by_text(WRONG_CODE))


def change_forced_code_current(browser_stack: BrowserStack, visitor: Person) -> None:
    """The same form reached by a reload: the current password is asked for, and a wrong one is the
    server's own refusal."""
    account, page = visitor.account, visitor.page
    code = Secret(browser_stack.staff.code_for(account.user_id))
    visitor.open(f"{FRAMEWORK}/")
    api(
        page,
        "POST",
        "/auth/login",
        json={"username": account.name, "password": account.password},
    )
    visitor.open(f"{FRAMEWORK}/password")
    forced_form(page)
    type_into(page.get_by_label("Current password"), Secret("not-the-password"))
    change(page, code=code, new=Secret("a new password"))
    shown("the refusal at the field", page.get_by_text("The current password is wrong."))


WAYS: dict[str, Way] = {
    "auth.splash-countdown": partial(
        splash, start="now() + interval '2 days 3 hours'", title="The event starts soon"
    ),
    "auth.splash-no-countdown": partial(splash, start="NULL", title=NOT_BEGUN),
    "auth.splash-countdown-ended": partial(
        splash, start="now() - interval '1 minute'", title="The event should have begun"
    ),
    "auth.change-forced-code": change_forced_code,
    "auth.change-forced-code-current": change_forced_code_current,
}


def states_on(route: str) -> list[State]:
    return [state for state in states() if state["id"] in WAYS and state["route"] == route]


def reach(browser_stack: BrowserStack, visitor: Person, state: State) -> None:
    WAYS[state["id"]](browser_stack, visitor)
    at(visitor.page, state["route"])


def test_every_state_has_a_way_in() -> None:
    """A state registered in `states.json` that neither `screens.py` nor this module reaches fails,
    as does one both reach; no state is an exception. The controls: a state planted in the
    registry, and a way held twice."""
    assert unreachable(states(), WAYS) == []
    assert sorted([*screens.WAYS, *WAYS]) == sorted(state["id"] for state in states())
    planted = [*states(), {"id": "shell.planted", "route": "/"}]
    assert unreachable(planted, WAYS) == ["shell.planted"]
    assert unreachable(states(), WAYS, ["shell.privacy-failed"]) == ["shell.privacy-failed"]


# --- the run left in `created` -------------------------------------------------------------------


@pytest.mark.run_setup(CREATED)
@pytest.mark.parametrize("scheme", SCHEMES)
@pytest.mark.parametrize("state", states_on("/login"), ids=lambda state: state["id"])
def test_the_splash_reads_in_both_token_sets(
    browser_stack: BrowserStack, person: Arrives, state: State, scheme: Scheme
) -> None:
    visitor = person("rosa", color_scheme=scheme)
    read_in_both_token_sets(visitor, scheme, partial(reach, browser_stack, visitor, state))


@pytest.mark.run_setup(CREATED)
@pytest.mark.parametrize("scheme", SCHEMES)
@pytest.mark.parametrize("state", states_on("/login"), ids=lambda state: state["id"])
def test_the_splash_has_no_serious_or_critical_violation(
    browser_stack: BrowserStack, person: Arrives, state: State, scheme: Scheme
) -> None:
    visitor = person("rosa", color_scheme=scheme)
    scan_state(visitor, partial(reach, browser_stack, visitor, state))


@pytest.mark.run_setup(CREATED)
def test_a_participant_before_a_set_start_sees_the_countdown(
    browser_stack: BrowserStack, person: Arrives
) -> None:
    visitor = person("rosa")
    page = visitor.page
    splash(
        browser_stack,
        visitor,
        start="now() + interval '2 days 3 hours'",
        title="The event starts soon",
    )
    timer = page.get_by_role("timer")
    before = act("reading the countdown", lambda: timer.get_attribute("aria-label"))
    assert before is not None and before.startswith("2 days "), before
    act(
        "waiting for the countdown to move",
        lambda: page.wait_for_function(
            "label => document.querySelector('[role=timer]').ariaLabel !== label",
            arg=before,
            timeout=ACTION_MS,
        ),
    )


@pytest.mark.run_setup(CREATED)
def test_a_participant_before_the_start_lands_on_the_splash_without_a_countdown(
    browser_stack: BrowserStack, person: Arrives
) -> None:
    visitor = person("rosa")
    splash(browser_stack, visitor, start="NULL", title=NOT_BEGUN)
    assert visitor.page.get_by_role("timer").count() == 0


@pytest.mark.run_setup(CREATED)
def test_staff_in_the_same_state_land_on_the_placeholder_page(person: Arrives) -> None:
    visitor = person("rosa")
    sign_in(visitor, "supervisor", Secret(OWN_PASSWORD))
    at(visitor.page, "/staff")
    shown("the staff area", heading(visitor.page, "Staff area"))


@pytest.mark.run_setup(CREATED)
def test_from_the_splash_through_the_start_back_to_a_login(
    browser_stack: BrowserStack, person: Arrives
) -> None:
    """The last test of the run in `created`: it starts it. The page stays the one it was."""
    visitor = person("rosa")
    page = visitor.page
    splash(browser_stack, visitor, start="NULL", title=NOT_BEGUN)
    mark(page)
    browser_stack.switcher.start()
    act(
        "going back",
        lambda: page.get_by_role("button", name="Back to sign-in").click(timeout=ACTION_MS),
    )
    shown("the sign-in form", heading(page, "Sign in"))
    username = page.get_by_label("Username")
    password = page.get_by_label("Password", exact=True)
    assert act("reading the user name", username.input_value) == "rosa"
    assert value_of(password) == Secret("")
    type_into(password, visitor.account.password)
    act("signing in", lambda: page.get_by_role("button", name="Sign in").click(timeout=ACTION_MS))
    forced_form(page)
    # A captain, and the password just typed is held: neither a code nor the current password.
    assert page.get_by_label("Access code").count() == 0
    assert page.get_by_label("Current password").count() == 0
    assert marked(page)


# --- the players who are asked for a code --------------------------------------------------------


@pytest.mark.run_setup(CODED)
@pytest.mark.parametrize("scheme", SCHEMES)
@pytest.mark.parametrize("state", states_on("/password"), ids=lambda state: state["id"])
def test_the_form_with_a_code_reads_in_both_token_sets(
    browser_stack: BrowserStack, person: Arrives, state: State, scheme: Scheme
) -> None:
    visitor = person("ursi", color_scheme=scheme)
    read_in_both_token_sets(visitor, scheme, partial(reach, browser_stack, visitor, state))


@pytest.mark.run_setup(CODED)
@pytest.mark.parametrize("scheme", SCHEMES)
@pytest.mark.parametrize("state", states_on("/password"), ids=lambda state: state["id"])
def test_the_form_with_a_code_has_no_serious_or_critical_violation(
    browser_stack: BrowserStack, person: Arrives, state: State, scheme: Scheme
) -> None:
    visitor = person("ursi", color_scheme=scheme)
    scan_state(visitor, partial(reach, browser_stack, visitor, state))


@pytest.mark.run_setup(CODED)
def test_a_wrong_code_then_the_right_one_without_a_reload(
    browser_stack: BrowserStack, person: Arrives
) -> None:
    visitor = person("vroni")
    page = visitor.page
    code = Secret(browser_stack.staff.code_for(visitor.account.user_id))
    sign_in(visitor, visitor.account.name, visitor.account.password)
    forced_form(page)
    mark(page)
    assert page.get_by_label("Current password").count() == 0
    new = Secret("a password of vroni")
    change(page, code=Secret("not-the-code"), new=new)
    shown("the refusal at the field", page.get_by_text(WRONG_CODE))
    # The password typed at the login is still held.
    assert page.get_by_label("Current password").count() == 0
    change(page, code=code, new=new)
    at(page, "/")
    assert marked(page)
