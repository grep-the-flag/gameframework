"""H8's way into each state of `frontend/src/routing/states.json` (M4-Task-Plan.md Task 13 Step 7;
M4-Plan-Findings.md Q15, Q17, PLAN-059). A state is registered once, by id and route, and reached
here and in H9 (`frontend/src/test/states.tsx`) each its own way; a state this module cannot reach
fails `test_every_state_has_a_way_in`, so a state added later joins the browser's tests or
reddens that one.

A way brings a person's page to the state and waits for what shows it, as the person would see it:
a role and a name, or the served text. The requests a state needs held, refused or answered
otherwise are intercepted in the browser, never in the framework."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from playwright.sync_api import Locator, Page, Route

from .harness import ACTION_MS, FRAMEWORK, Person, act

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


def _serve(page: Page, pattern: str, status: int, body: dict[str, Any]) -> None:
    def fulfill(route: Route) -> None:
        route.fulfill(status=status, content_type="application/json", body=json.dumps(body))

    act(f"answering {pattern}", lambda: page.route(pattern, fulfill))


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


WAYS: dict[str, Way] = {
    "shell.session-loading": session_loading,
    "shell.session-unanswered": session_unanswered,
    "shell.privacy-loading": privacy_loading,
    "shell.privacy-with-notice": privacy_with_notice,
    "shell.privacy-without-notice": privacy_without_notice,
    "shell.privacy-failed": privacy_failed,
    "shell.user-menu-open": user_menu_open,
}


def unreachable(registry: list[State]) -> list[str]:
    """The registered states no way here reaches, and the ways here for no registered state."""
    ids = {state["id"] for state in registry}
    return sorted(ids - WAYS.keys()) + sorted(WAYS.keys() - ids)


def reach(person: Person, state: State) -> None:
    WAYS[state["id"]](person, state["route"])
