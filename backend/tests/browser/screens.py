"""H8's way into each state of `frontend/src/routing/states.json` (M4-Task-Plan.md Task 13 Step 7;
M4-Plan-Findings.md Q15, Q17, PLAN-059). A state is registered once, by id and route, and reached
here and in H9 (`frontend/src/test/states.tsx`) each its own way; a state this module cannot reach
fails `test_every_state_has_a_way_in`, so a state added later joins the browser's tests or
reddens that one.

The states that need a run left in `created`, or a player who is no captain, have their ways in
`test_auth_runs.py` (PLAN-T15-014).

A way brings a person's page to the state and waits for what shows it, as the person would see it:
a role and a name, or the served text. The requests a state needs held, refused or answered
otherwise are intercepted in the browser, never in the framework."""

import itertools
import json
import re
import secrets
from collections import Counter
from collections.abc import Callable, Iterable
from functools import partial
from pathlib import Path
from typing import Any, Literal

from playwright.sync_api import Locator, Page, Route

from ..integration.h7.secret import Secret
from .harness import (
    ACTION_MS,
    FIRST_CHANGE,
    FRAMEWORK,
    OWN_PASSWORD,
    Person,
    act,
    api,
    type_into,
)

FRONTEND = Path(__file__).resolve().parents[3] / "frontend"
STATES_FILE = FRONTEND / "src" / "routing" / "states.json"
ROUTES_FILE = FRONTEND / "src" / "routing" / "routes.json"

SESSION = "**/api/v1/auth/session"
PRIVACY = "**/api/v1/privacy-notice"
NOTICE = "Responsible: the IT department.\nData is deleted seven days after the event."

State = dict[str, str]
Way = Callable[[Person, str], None]


def states() -> list[State]:
    return json.loads(STATES_FILE.read_text())


def routes() -> list[dict[str, Any]]:
    return json.loads(ROUTES_FILE.read_text())


def _visible(what: str, locator: Locator) -> None:
    act(f"waiting for {what}", lambda: locator.wait_for(state="visible", timeout=ACTION_MS))


def _hold(page: Page, pattern: str) -> None:
    """The request is sent and never answered."""
    act(f"holding {pattern}", lambda: page.route(pattern, lambda route: None))


def _refuse(page: Page, pattern: str) -> None:
    """The request fails as one does with no answer: the browser's own network error."""

    def abort(route: Route) -> None:
        route.abort()

    act(f"refusing {pattern}", lambda: page.route(pattern, abort))


def _serve(
    page: Page,
    pattern: str,
    status: int,
    body: dict[str, Any],
    content_type: str = "application/json",
) -> None:
    def fulfill(route: Route) -> None:
        route.fulfill(status=status, content_type=content_type, body=json.dumps(body))

    act(f"answering {pattern}", lambda: page.route(pattern, fulfill))


AGGREGATE = "**/api/v1/dashboard/player"
START = "**/api/v1/challenges/*/start"


def _problem(status: int, code: str, **members: Any) -> dict[str, Any]:
    """A Problem as the API serves one, to be sent as `application/problem+json`: the client reads
    no other as a Problem (api/problem.ts)."""
    return {
        "type": "about:blank",
        "title": code,
        "status": status,
        "code": code,
        "request_id": "req-h8",
        **members,
    }


def _answers(page: Page, pattern: str, answers: list[tuple[int, dict[str, Any]]]) -> None:
    """The routes answered in order, the last again and again."""
    asked: list[int] = []

    def fulfill(route: Route) -> None:
        status, body = answers[min(len(asked), len(answers) - 1)]
        asked.append(status)
        kind = "application/problem+json" if status >= 400 else "application/json"
        route.fulfill(status=status, content_type=kind, body=json.dumps(body))

    act(f"answering {pattern}", lambda: page.route(pattern, fulfill))


def change_refuses_the_code(page: Page) -> None:
    """The password change's answer, a wrong access code, made in the browser: a real one counts
    against the source (five from one source block it)."""
    _answers(page, "**/api/v1/auth/password", [(403, _problem(403, "otp_invalid"))])


def _entry(order: int, state: str, **over: Any) -> dict[str, Any]:
    """An entry as the server serves it for `state` (api-surface.md §2.7)."""
    entry: dict[str, Any] = {
        "id": f"c{order}",
        "order": order,
        "title": {"en": f"Challenge {order}"},
        "game_title": {"en": f"Game {order}"},
        "points": 100 + order,
        "hint_cost": 0,
        "hint_cap": None,
        "requires": [],
        "offered": False,
        "state": state,
    }
    if state in ("provisioning", "provision_failed", "active", "solved"):
        entry["text"] = {"en": f"Text of {order}"}
    if state == "active":
        entry["accepts_flag"] = False
    if state == "solved":
        entry["solved_at"] = "2026-12-24T14:32:00Z"
    return {**entry, **over}


def _dashboard(
    person: Person, *entries: dict[str, Any], team: bool = True, status: str = "running"
) -> dict[str, Any]:
    return {
        "user_id": person.account.user_id,
        "event": {
            "definition": {"name": {"en": "The Event"}, "story": {"en": "Once upon a time."}},
            "run": {
                "id": "00000000-0000-4000-8000-000000000001",
                "status": status,
                "language_default": "en",
                "definition_revision": 1,
                "gamemaster_enabled": False,
                "scheduled_start": None,
                "scheduled_end": None,
                "theme_ref": None,
            },
        },
        "challenges": list(entries),
        "team": {"id": "00000000-0000-4000-8000-000000000002", "name": "Hornusser", "roster": []}
        if team
        else None,
        "active_challenge_id": None,
    }


def _page(
    person: Person,
    route: str,
    answers: list[tuple[int, dict[str, Any]]],
    waits: Callable[[Page], Locator],
) -> None:
    """A signed-in person whose aggregate is answered in the browser, and what shows then."""
    person.log_in()
    _answers(person.page, AGGREGATE, answers)
    _go(person, route)
    _visible("the page's state", waits(person.page))


def _shown(entries: list[dict[str, Any]], waits: Callable[[Page], Locator], **kwargs: Any) -> Way:
    def way(person: Person, route: str) -> None:
        _page(person, route, [(200, _dashboard(person, *entries, **kwargs))], waits)

    return way


def _text(pattern: str) -> Callable[[Page], Locator]:
    return lambda page: page.get_by_text(re.compile(pattern)).first


def _role(
    role: Literal["alert", "button", "complementary", "region"], name: str | None = None
) -> Callable[[Page], Locator]:
    return lambda page: page.get_by_role(role, name=name) if name else page.get_by_role(role).first


def read_refused_keeps_page(person: Person, route: str) -> None:
    served = _dashboard(person, _entry(1, "locked"))
    _page(
        person,
        route,
        [(200, served), (503, _problem(503, "internal_error"))],
        _role("button", "Refresh"),
    )
    act(
        "refreshing",
        lambda: person.page.get_by_role("button", name="Refresh").click(timeout=ACTION_MS),
    )
    _visible("the failure beside the page", person.page.get_by_role("alert"))


def start_refused(person: Person, route: str) -> None:
    before = _dashboard(person, _entry(1, "active"), _entry(2, "startable", offered=True))
    after = _dashboard(person, _entry(1, "active"), _entry(2, "startable"))
    _answers(
        person.page,
        START,
        [(409, _problem(409, "team_occupied", challenge_id="c1", challenge_state="active"))],
    )
    _page(person, route, [(200, before), (200, after)], _role("button", "Start"))
    act(
        "starting", lambda: person.page.get_by_role("button", name="Start").click(timeout=ACTION_MS)
    )
    _visible(
        "the refusal above the list",
        person.page.get_by_role("alert").get_by_text(re.compile("already working")),
    )


def solved_open(person: Person, route: str) -> None:
    _page(person, route, [(200, _dashboard(person, _entry(1, "solved")))], _text("Show text"))
    act("opening the text", lambda: person.page.get_by_text("Show text").click(timeout=ACTION_MS))
    _visible("the served text", person.page.get_by_text("Text of 1"))


FLAG = "**/api/v1/challenges/*/flag"
REWARDS = "**/api/v1/me/team/rewards"


def _submit_a_flag(person: Person) -> None:
    """A flag typed into the one field shown, and submitted."""
    page = person.page
    act(
        "typing a flag",
        lambda: page.get_by_role("textbox", name="Flag").fill("not-a-flag", timeout=ACTION_MS),
    )
    act(
        "submitting",
        lambda: page.get_by_role("button", name="Submit").click(timeout=ACTION_MS),
    )


def _flag_field(person: Person, route: str, reads: list[tuple[int, dict[str, Any]]]) -> None:
    """The page of an active challenge that takes a flag, its aggregate answered by `reads`."""
    _page(person, route, reads, lambda page: page.get_by_role("textbox", name="Flag"))


def _open_challenge(person: Person) -> dict[str, Any]:
    return _dashboard(person, _entry(3, "active", accepts_flag=True))


def flag_field(person: Person, route: str) -> None:
    """The field, drawn with a refusal at it: the route's own answer is made in the browser."""
    _answers(person.page, FLAG, [(422, _problem(422, "flag_incorrect"))])
    _flag_field(person, route, [(200, _open_challenge(person))])
    _submit_a_flag(person)
    _visible("the refusal at the field", person.page.get_by_text("That is not the right flag."))


def solved_unread(person: Person, route: str) -> None:
    """Solved by the answer to the flag, and the read that follows it failed."""
    _answers(person.page, FLAG, [(200, {"state": "solved"})])
    _flag_field(
        person, route, [(200, _open_challenge(person)), (503, _problem(503, "internal_error"))]
    )
    _submit_a_flag(person)
    _visible("the failure beside the page", person.page.get_by_role("alert"))


# Synthetic loot: a one-line token, and a key pair whose private half ends in a newline.
LOOT = [
    {"challenge_id": "c1", "name": "terminal_flag", "type": "token", "value": "gf_synthetic"},
    {
        "challenge_id": "c2",
        "name": "stall_door",
        "type": "ssh_keypair",
        "value": {
            "private_key": "-----BEGIN SYNTHETIC KEY-----\nc3ludGhldGlj\n-----END-----\n",
            "public_key": "ssh-ed25519 AAAAsynthetic stall@synthetic",
        },
    },
]


def _loot(
    person: Person,
    route: str,
    status: int,
    body: dict[str, Any],
    waits: Callable[[Page], Locator],
) -> None:
    """A signed-in person whose loot read is answered in the browser, and what shows then."""
    person.log_in()
    _answers(person.page, REWARDS, [(status, body)])
    _go(person, route)
    _visible("the view's state", waits(person.page))


def _held_loot(items: list[dict[str, Any]], waits: Callable[[Page], Locator]) -> Way:
    def way(person: Person, route: str) -> None:
        _loot(person, route, 200, {"user_id": person.account.user_id, "items": items}, waits)

    return way


def loot_read_failed(person: Person, route: str) -> None:
    refused = _problem(409, "run_not_running", run_status="created")
    _loot(person, route, 409, refused, _role("button", "Try again"))


def _stop_the_clock(page: Page) -> None:
    """An installed clock still runs until it is paused; the pause must lie ahead of it."""
    page.clock.pause_at(page.evaluate("() => Date.now()") / 1000 + 1)


def provisioning(person: Person, route: str) -> None:
    """The page polls a preparing challenge every two seconds. The page's clock is the test's and is
    paused once the state shows, so the state stands still while a test looks at it, and a poll
    comes when the test moves the clock (PLAN-T16-017, 021)."""
    act("taking the page's clock", lambda: person.page.clock.install())
    _page(
        person,
        route,
        [(200, _dashboard(person, _entry(3, "provisioning")))],
        _text("Being prepared"),
    )
    act("stopping the page's clock", lambda: _stop_the_clock(person.page))
    person.clock_stopped = True


def first_read_failed(person: Person, route: str) -> None:
    _page(person, route, [(503, _problem(503, "internal_error"))], _role("button", "Try again"))


def no_run(person: Person, route: str) -> None:
    _page(person, route, [(404, _problem(404, "object_not_found"))], _text("No event was found"))


def _go(person: Person, route: str) -> None:
    assert person.open(f"{FRAMEWORK}{route}").status == 200, route


def session_loading(person: Person, route: str) -> None:
    _hold(person.page, SESSION)
    _go(person, route)
    _visible("the session's spinner", person.page.get_by_role("status", name="Loading"))


def session_unanswered(person: Person, route: str) -> None:
    _refuse(person.page, SESSION)
    _go(person, route)
    _visible("the notice that the server did not answer", person.page.get_by_role("alert"))


def privacy_loading(person: Person, route: str) -> None:
    _hold(person.page, PRIVACY)
    _go(person, route)
    page = person.page.locator("section", has=person.page.get_by_role("heading", level=1))
    _visible("the page's own spinner", page.get_by_role("status", name="Loading"))


def privacy_with_notice(person: Person, route: str) -> None:
    _serve(person.page, PRIVACY, 200, {"privacy_notice_md": NOTICE})
    _go(person, route)
    _visible("the served notice", person.page.get_by_text("Responsible: the IT department."))


def privacy_without_notice(person: Person, route: str) -> None:
    """The run's event serves no notice: the route's own `404 object_not_found`."""
    _go(person, route)
    _visible("the page of a run without a notice", person.page.get_by_text("no privacy notice"))


def privacy_failed(person: Person, route: str) -> None:
    problem = {
        "type": "about:blank",
        "title": "Unavailable",
        "status": 503,
        "code": "internal_error",
    }
    _serve(person.page, PRIVACY, 503, problem)
    _go(person, route)
    _visible("the failure", person.page.get_by_role("alert"))


def user_menu_open(person: Person, route: str) -> None:
    person.log_in()
    _go(person, route)
    act(
        "opening the menu",
        lambda: person.page.get_by_role("button", name="Account").click(timeout=ACTION_MS),
    )
    _visible("the menu", person.page.get_by_role("menu"))


# --- the auth screens (M4 Task 15) -------------------------------------------------------------

SESSION_COOKIE = "__Secure-gf_session"
LOGIN = "**/api/v1/auth/login"
# The two states that consume an account's first password change, each under both system settings
# and for each of the two tests that read every state (the token sets, the scan): eight accounts.
FORCED_STATES = ("auth.change-forced-plain", "auth.change-forced-plain-current")
_FORCED: dict[tuple[str, str, str], str] = dict(
    zip(
        itertools.product(FORCED_STATES, ("dark", "light"), ("tokens", "scan")),
        FIRST_CHANGE,
        strict=False,
    )
)
# The states a modal dialog stands over: the page behind it is not reachable, the toggle with it.
DIALOG_STATES = (
    "auth.change-voluntary",
    "auth.change-voluntary-success",
    "team.rename-dialog",
    "team.otp-dialog-issued",
    "team.otp-dialog-expired",
)


def account_for(state: State, scheme: str, purpose: str) -> str:
    """The name of the account a state is reached with: one that has not yet changed its password,
    used once, for a state that is the forced change; any logged-in account for the rest."""
    return _FORCED.get((state["id"], scheme, purpose), "emil")


def _fill_login(person: Person, username: str, password: Secret[str]) -> None:
    page = person.page
    act(
        "typing the user name",
        lambda: page.get_by_label("Username").fill(username, timeout=ACTION_MS),
    )
    type_into(page.get_by_label("Password", exact=True), password)
    act("signing in", lambda: page.get_by_role("button", name="Sign in").click(timeout=ACTION_MS))


def login_form(person: Person, route: str) -> None:
    """The form, drawn with one refusal: the login's answer is made in the browser, so that no
    wrong password counts against the source (five from one source block it)."""
    _answers(person.page, LOGIN, [(401, _problem(401, "invalid_credentials"))])
    _go(person, route)
    _visible("the sign-in form", person.page.get_by_role("heading", name="Sign in"))
    _fill_login(person, "nobody", Secret("not-a-password"))
    _visible("the refusal", person.page.get_by_role("alert"))


def login_session_ended(person: Person, route: str) -> None:
    """A session cookie with no binding beside it is one the server cannot honour."""
    cookie = {"name": SESSION_COOKIE, "value": "not.a.session", "url": FRAMEWORK}
    act(
        "planting a session the server cannot honour",
        lambda: person.context.add_cookies([{**cookie, "secure": True, "httpOnly": True}]),  # type: ignore[list-item]
    )
    _go(person, route)
    _visible(
        "the line that the session has ended", person.page.get_by_text("Your session has ended")
    )


def change_forced_plain(person: Person, route: str) -> None:
    """A first-change account signing in through the form, so the password typed is held and no
    current password is asked for; its new password is the one it has, which the server refuses."""
    account = person.account
    _go(person, "/login")
    _fill_login(person, account.name, account.password)
    _visible("the forced change", person.page.get_by_role("heading", name="Set a new password"))
    type_into(person.page.get_by_label("New password", exact=True), account.password)
    act(
        "saving",
        lambda: person.page.get_by_role("button", name="Save password").click(timeout=ACTION_MS),
    )
    _visible("the refusal at the field", person.page.get_by_text("This input is not accepted."))


def change_forced_plain_current(person: Person, route: str) -> None:
    """The same form reached by a reload: nothing is held, so the current password is asked for,
    and a wrong one is the server's own refusal."""
    account = person.account
    _go(person, "/")
    api(
        person.page,
        "POST",
        "/auth/login",
        json={"username": account.name, "password": account.password},
    )
    _go(person, route)
    _visible("the forced change", person.page.get_by_role("heading", name="Set a new password"))
    type_into(person.page.get_by_label("Current password"), Secret("not-the-password"))
    type_into(person.page.get_by_label("New password", exact=True), Secret("a new password"))
    act(
        "saving",
        lambda: person.page.get_by_role("button", name="Save password").click(timeout=ACTION_MS),
    )
    _visible("the refusal at the field", person.page.get_by_text("The current password is wrong."))


def change_voluntary(person: Person, route: str, *, success: bool) -> None:
    """The dialog from the user menu: a wrong current password is refused by the server, and the
    right one is changed, after which the account holds the new password."""
    page = person.page
    person.log_in()
    _go(person, route)
    act(
        "opening the menu",
        lambda: page.get_by_role("button", name="Account").click(timeout=ACTION_MS),
    )
    act(
        "choosing the change",
        lambda: page.get_by_role("menuitem", name="Change password").click(timeout=ACTION_MS),
    )
    dialog = page.get_by_role("dialog", name="Change password")
    _visible("the dialog", dialog)
    # A new password each time: the server refuses one that is the current password.
    new = Secret(f"a password of {person.account.name}, {secrets.token_hex(4)}")
    current = person.account.password if success else Secret("not-the-password")
    type_into(dialog.get_by_label("Current password"), current)
    type_into(dialog.get_by_label("New password"), new)
    act(
        "saving",
        lambda: dialog.get_by_role("button", name="Save", exact=True).click(timeout=ACTION_MS),
    )
    if success:
        _visible("the success", dialog.get_by_text("Your password has been changed."))
        person.account.password = new
    else:
        _visible("the refusal at the field", dialog.get_by_text("The current password is wrong."))


def staff_placeholder(person: Person, route: str) -> None:
    """The gameadmin the operator made, in a browser of its own: the placeholder page."""
    _go(person, "/")
    api(
        person.page,
        "POST",
        "/auth/login",
        json={"username": "supervisor", "password": Secret(OWN_PASSWORD)},
    )
    _go(person, route)
    _visible("the staff area", person.page.get_by_role("heading", name="Staff area"))


# --- the captain surfaces (M4 Task 18) ---------------------------------------------------------

CODES = "**/api/v1/auth/otp"
# Served in the browser in place of a code of the server's: no account has it.
MADE_UP_CODE = "H8-CODE-0000"


def _member(
    user_id: str,
    username: str | None,
    name: str | None,
    *,
    captain: bool = False,
    activated: bool = False,
) -> dict[str, Any]:
    """A member as the aggregate's roster serves one (api-surface.md §2.15)."""
    return {
        "user_id": user_id,
        "username": username,
        "display_name": name,
        "is_captain": captain,
        "activated": activated,
    }


ACTIVATED = _member("m-a", "anna.meier", "Anna Meier", activated=True)
WAITING = _member("m-r", "reto.keller", "Reto Keller")
ERASED = _member("m-g", None, None)


def _teamed(person: Person, team_id: str, *roster: dict[str, Any]) -> dict[str, Any]:
    team = {"id": team_id, "name": "Hornusser", "roster": list(roster)}
    return {**_dashboard(person, _entry(1, "locked")), "team": team}


def _captains(person: Person, route: str, *others: dict[str, Any]) -> None:
    """The signed-in account on its own team's captain surfaces. The session is the server's own,
    and the account captains its team of one; the aggregate, answered in the browser, names that
    team, so the two agree as the actions require (PLAN-T18-013), with `others` beside it."""
    person.log_in()
    session = person.session()
    assert session["is_captain"], "the account is no captain"
    own = _member(person.account.user_id, person.account.name, None, captain=True, activated=True)
    body = _teamed(person, session["team_id"], own, *others)
    _answers(person.page, AGGREGATE, [(200, body)])
    _go(person, route)
    _visible("the captain's action", person.page.get_by_role("button", name="Rename team"))


def panel_player(person: Person, route: str) -> None:
    captain = _member("m-c", "res.mueller", "Res Müller", captain=True, activated=True)
    own = _member(person.account.user_id, person.account.name, None)
    body = _teamed(person, "00000000-0000-4000-8000-000000000002", captain, own, ERASED)
    _page(person, route, [(200, body)], _text("Deleted user"))


def panel_captain(person: Person, route: str) -> None:
    _captains(person, route, ACTIVATED, WAITING, ERASED)
    _visible("the code's action", person.page.get_by_role("button", name="Issue access code"))


def panel_captain_no_eligible_member(person: Person, route: str) -> None:
    _captains(person, route, ACTIVATED, ERASED)


def rename_dialog(person: Person, route: str) -> None:
    """A name of spaces only, which the server itself refuses, so nothing is renamed."""
    page = person.page
    _captains(person, route, ACTIVATED)
    act(
        "opening the rename",
        lambda: page.get_by_role("button", name="Rename team").click(timeout=ACTION_MS),
    )
    dialog = page.get_by_role("dialog", name="Rename team")
    act("typing", lambda: dialog.get_by_label("Team name").fill("   ", timeout=ACTION_MS))
    act("saving", lambda: dialog.get_by_role("button", name="Save").click(timeout=ACTION_MS))
    _visible("the refusal at the field", dialog.get_by_text("This input is not accepted."))


def _code_dialog(person: Person, route: str, expires_at: str, shows: str) -> None:
    page = person.page
    _answers(page, CODES, [(200, {"otp": MADE_UP_CODE, "expires_at": expires_at})])
    _captains(person, route, WAITING)
    act(
        "asking for a code",
        lambda: page.get_by_role("button", name="Issue access code").click(timeout=ACTION_MS),
    )
    _visible("the dialog's content", page.get_by_role("dialog").get_by_text(shows))


WAYS: dict[str, Way] = {
    "team.panel-player": panel_player,
    "team.panel-captain": panel_captain,
    "team.panel-captain-no-eligible-member": panel_captain_no_eligible_member,
    "team.rename-dialog": rename_dialog,
    "team.otp-dialog-issued": partial(
        _code_dialog, expires_at="2999-01-01T16:42:00Z", shows=MADE_UP_CODE
    ),
    "team.otp-dialog-expired": partial(
        _code_dialog, expires_at="2000-01-01T00:00:00Z", shows="This access code has expired."
    ),
    "auth.login-form": login_form,
    "auth.login-session-ended": login_session_ended,
    "auth.change-forced-plain": change_forced_plain,
    "auth.change-forced-plain-current": change_forced_plain_current,
    "auth.change-voluntary": partial(change_voluntary, success=False),
    "auth.change-voluntary-success": partial(change_voluntary, success=True),
    "staff.placeholder": staff_placeholder,
    "shell.session-loading": session_loading,
    "shell.session-unanswered": session_unanswered,
    "shell.privacy-loading": privacy_loading,
    "shell.privacy-with-notice": privacy_with_notice,
    "shell.privacy-without-notice": privacy_without_notice,
    "shell.privacy-failed": privacy_failed,
    "shell.user-menu-open": user_menu_open,
    "play.story": _shown([_entry(1, "locked")], _role("region", "The story")),
    "play.row-locked": _shown(
        [_entry(5, "locked", requires=[{"order": 3, "title": {"en": "Challenge 3"}}])],
        _text("Challenge 5"),
    ),
    "play.row-startable-offered": _shown(
        [_entry(3, "active"), _entry(4, "startable", offered=True)], _role("button", "Start")
    ),
    "play.row-startable-not-offered": _shown([_entry(4, "startable")], _text("Challenge 4")),
    "play.start-refused": start_refused,
    "play.row-provisioning": provisioning,
    "play.row-provision-failed": _shown([_entry(3, "provision_failed")], _role("alert")),
    "play.row-active": _shown([_entry(3, "active")], _text("Text of 3")),
    "play.row-solved": _shown([_entry(1, "solved")], _text("Show text")),
    "play.row-solved-open": solved_open,
    "play.row-active-flag-field": flag_field,
    "play.row-solved-unread": solved_unread,
    "loot.items": _held_loot(LOOT, _text("terminal_flag")),
    "loot.empty": _held_loot([], _text("no loot yet")),
    "loot.read-failed": loot_read_failed,
    "play.read-refused-keeps-page": read_refused_keeps_page,
    "play.first-read-failed": first_read_failed,
    "play.no-team": _shown([], _text("not in a team yet"), team=False),
    "play.no-run": no_run,
    "play.no-rows": _shown([], _text("challenges appear when the event begins"), status="created"),
    "play.run-status": _shown([_entry(1, "locked")], _text("Event running")),
    "play.rail": _shown(
        [
            _entry(1, "solved"),
            _entry(2, "solved"),
            _entry(3, "active"),
            _entry(4, "locked"),
            _entry(5, "locked"),
        ],
        _role("complementary"),
    ),
}


def unreachable(registry: list[State], *ways: Iterable[str]) -> list[str]:
    """The registry against the ways of every module that holds some, this one's and the ones
    given: the registered states with no way, the ways for no registered state, and the states
    with a way in two modules (PLAN-T15-014)."""
    ids = {state["id"] for state in registry}
    held = Counter([*WAYS, *(each for more in ways for each in more)])
    twice = [name for name, times in held.items() if times > 1]
    return sorted(ids - held.keys()) + sorted(held.keys() - ids) + sorted(twice)


def reach(person: Person, state: State) -> None:
    WAYS[state["id"]](person, state["route"])
