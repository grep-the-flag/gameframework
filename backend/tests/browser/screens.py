"""H8's way into each state of `frontend/src/routing/states.json` (M4-Task-Plan.md Task 13 Step 7;
M4-Plan-Findings.md Q15, Q17, PLAN-059). A state is registered once, by id and route, and reached
here and in H9 (`frontend/src/test/states.tsx`) each its own way; a state this module cannot reach
fails `test_every_state_has_a_way_in`, so a state added later joins the browser's tests or
reddens that one.

A way brings a person's page to the state and waits for what shows it, as the person would see it:
a role and a name, or the served text. The requests a state needs held, refused or answered
otherwise are intercepted in the browser, never in the framework."""

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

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


WAYS: dict[str, Way] = {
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


def unreachable(registry: list[State]) -> list[str]:
    """The registered states no way here reaches, and the ways here for no registered state."""
    ids = {state["id"] for state in registry}
    return sorted(ids - WAYS.keys()) + sorted(WAYS.keys() - ids)


def reach(person: Person, state: State) -> None:
    WAYS[state["id"]](person, state["route"])
