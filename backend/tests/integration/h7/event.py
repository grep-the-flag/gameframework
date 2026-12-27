"""The demo event as those who run it and those who play it go through it: every step over a route
of the framework or a page of a game, each taken by the person it belongs to."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from gameframework.services.preflight import NO_DISK_BOUND, NO_MANDATORY_ACCESS, NO_USER_NAMESPACE

from ..harness import Stack
from .board import requests, solve
from .person import (
    Answer,
    Connection,
    NoAnswer,
    NoRoute,
    Person,
    captain,
    connection,
    error_class,
    until,
)
from .secret import Secret

RUNNING_SECONDS = 180
PROVISIONED_SECONDS = 90
SOLVED_SECONDS = 30
# The proxy asks the framework for its routes every five seconds.
ROUTED_SECONDS = 30
TEARDOWN_SECONDS = 30
FINISH_SECONDS = 60
# One minute until the job runs, and another for a script saved while it was running.
FLAG_SECONDS = 125

# The name each is shown by, none of them saying what the user name does: a read that names somebody
# is found by either.
DISPLAY_NAMES = {
    "anna": "Grace Quillfeather",
    "ben": "Tobias Marlinspike",
    "cora": "Ilse Brightwater",
    "dora": "Vera Longitude",
    "emil": "Otto Fathom",
    # Fresh names for a module that needs an account never activated, a player with no earlier
    # participation, or a run left in `created` (M4 Task 16, PLAN-T16-014, 015).
    "fred": "Marit Tidewell",
    "gina": "Ludo Seastack",
    "hugo": "Nell Halyard",
    "iris": "Pavel Gunwale",
    "jonas": "Edda Cleat",
    "kira": "Sven Bilge",
    # The accounts a forced change consumes, one for each use (M4 Task 15;
    # backend/tests/browser/harness.py).
    "fritz": "Ada Brambleton",
    "greta": "Bruno Oakhollow",
    "henrik": "Clara Pennywhistle",
    "ines": "Dario Thornfield",
    "jana": "Elin Wrenfall",
    "karl": "Frieda Dunmore",
    "lena": "Gustav Ashgrove",
    "maja": "Hedda Coldwater",
    "nico": "Ivo Fernwick",
    "olga": "Jutta Ravenhill",
    "pia": "Konrad Stonebridge",
    "quirin": "Liv Larkspur",
    # The run left in `created`, and the team with the players who are asked for a code (M4 Task 15;
    # backend/tests/browser/test_auth_runs.py).
    "rosa": "Mira Stonewort",
    "toni": "Benedek Ashcombe",
    "ursi": "Quentin Vale",
    "vroni": "Saskia Thornbury",
    # The captains' teams, one for each walk (M4 Task 18; backend/tests/browser/test_captain.py).
    "willi": "Nils Quarterdeck",
    "xeno": "Ottilie Reefpoint",
    "yara": "Lorenz Windlass",
    "zeno": "Theres Spindrift",
}

# Where an operator puts the manifests (backend/Dockerfile, GF_DATA_DIR; api-surface.md §2.18).
DROP_IN = "/var/lib/gameframework/dropin"

# What a login ends in when the game does not know the player's key.
REFUSED = "refused by the game"


def log_in(person: Person, at: Connection) -> Secret[str]:
    """Who one is at the other end, closed: what a box answers may be anything, its flag too."""
    statuses: list[int] = []

    def name() -> Secret[str] | None:
        said = person.ssh(at, "id -un")
        statuses.append(said.returncode)
        answered = said.stdout.strip()
        return Secret(answered) if said.returncode == 0 and answered else None

    try:
        return until(f"{person.name} to log in", name, ROUTED_SECONDS)
    except AssertionError as error:
        raise AssertionError(f"{error}: ssh ended with {statuses[-1]}") from None


def change_the_script(person: Person, at: Connection) -> None:
    """The script somebody else runs once a minute, in the directory called as one's group."""
    path = "/opt/maintenance/$(id -gn)/maintenance.sh"
    done = person.ssh(at, f"cat > {path}", given="#!/bin/sh\ncat ~/flag\n")
    failed = f"{person.name} could not change the script: ssh ended with {done.returncode}"
    assert done.returncode == 0, failed


def wait_for_the_flag(person: Person, at: Connection) -> Secret[str]:
    """What the changed script leaves in its log."""

    def flag() -> Secret[str] | None:
        log = person.ssh(at, "cat /opt/maintenance/$(id -gn)/maintenance.log").stdout
        found = re.search(r"^[A-Z2-7]{32}$", log, re.M)
        return Secret(found[0]) if found else None

    return until(f"{person.name} to find the flag in the log", flag, FLAG_SECONDS)


def _bounded(job: dict[str, Any]) -> dict[str, Any]:
    """A job as it is passed on: of its error the class alone."""
    error = job.get("last_error")
    return job if error is None else {**job, "last_error": error_class(error)}


def _why(job: dict[str, Any]) -> str:
    return f"{job['job_type']}: {job['last_error']}"


@dataclass(frozen=True)
class Loot:
    """What a solved challenge yields."""

    name: str
    type: str
    value: Secret[dict[str, str]]
    challenge: str | None = None  # the framework says it, a game does not know it


class Staff:
    """The administrator, who prepares and starts, and the gameadmin, who has the roster and looks
    after the event while it runs."""

    def __init__(self, stack: Stack, admin: Person, supervisor: Person, runs: set[str]) -> None:
        """`runs` is where the ids of the runs go that are made here, for who clears up."""
        self._stack = stack
        self.admin = admin
        self.supervisor = supervisor
        self._runs = runs
        self._definitions: dict[str, str] = {}

    def install(self, manifests: Path) -> dict[str, Any]:
        self._stack.compose("cp", f"{manifests}/.", f"backend:{DROP_IN}")
        return self.admin.api("POST", "/catalog/refresh")

    def prepare(self, event: str) -> str:
        """The event imported and published, and a run of it: the run's id."""
        file = ("event.yaml", event)
        definition = self.admin.api("POST", "/event-definitions/import", upload=file)["id"]
        self.admin.api("POST", f"/event-definitions/{definition}/publish")
        run = self.admin.api("POST", f"/event-definitions/{definition}/runs")["id"]
        self._runs.add(run)
        self._definitions[run] = definition
        return run

    def write_notice(self, run: str, text: str) -> None:
        """The privacy notice of the definition the run is of, written as the route takes it: with
        the revision the definition has (api-surface.md §2.6)."""
        path = f"/event-definitions/{self._definitions[run]}"
        read = {"If-Match": str(self.admin.api("GET", path)["revision"])}
        self.admin.api("PATCH", path, json={"privacy_notice_md": text}, headers=read)

    def enrol(
        self, run: str, *names: str, shown: Mapping[str, str] = DISPLAY_NAMES
    ) -> dict[str, dict[str, str]]:
        """Whom the import made of the names: the ids and handles, by name. Each is shown by the
        name `shown` has for them."""
        rows = [{"username": name, "name": shown[name]} for name in names]
        answer = self.supervisor.api("POST", f"/runs/{run}/users/import", json=rows)
        return {person["username"]: person for person in answer["participants"]}

    def team(self, run: str, name: str, *members: str) -> dict[str, str]:
        """A team of these user ids, the first its captain."""
        body = {"name": name, "member_user_ids": members, "captain_user_id": members[0]}
        return self.supervisor.api("POST", f"/runs/{run}/teams", json=body)

    def start(self, run: str) -> None:
        checked = self.admin.api("POST", f"/runs/{run}/preflight")
        assert (checked["passed"], checked["errors"]) == (True, []), checked
        # What the daemon beneath lacks is the machine's business and fails nothing, and the test
        # harness switches the disk bound off (M3 Task 20, item (h)).
        known = {NO_USER_NAMESPACE, NO_MANDATORY_ACCESS, NO_DISK_BOUND}
        assert set(checked["warnings"]) <= known, checked
        self.admin.api("POST", f"/runs/{run}/transition", json={"action": "start"})

        def running() -> bool:
            dead = [_why(job) for job in self.jobs("start", run) if job["state"] == "dead"]
            assert not dead, f"the run did not start: {dead}"
            now = self.admin.api("GET", "/event")["run"]
            return (now["id"], now["status"]) == (run, "running")

        # Meanwhile the proxy is replaced: it is gone, and then back and without routes. Nowhere
        # else is either of them an answer to wait past.
        until("the run to be running", running, RUNNING_SECONDS, not_yet=(NoAnswer, NoRoute))

    def games(self) -> dict[str, Any]:
        """Where the games of the run live and how they are."""
        return self.supervisor.api("GET", "/minigames?limit=200")

    def code_for(self, user_id: str) -> str:
        return self.supervisor.api("POST", "/auth/otp", json={"user_id": user_id})["otp"]

    def jobs(self, kind: str, key: str) -> list[dict[str, Any]]:
        """The jobs of a kind for one thing: a run, or a game and a team."""
        listed = self.supervisor.api("GET", f"/jobs?job_type={kind}&limit=200")
        assert listed["next_cursor"] is None
        return [_bounded(job) for job in listed["items"] if job["business_key"] == key]

    def dead_jobs(self) -> list[dict[str, Any]]:
        return [_bounded(job) for job in self.supervisor.api("GET", "/jobs?state=dead")["items"]]

    def finished(self, kind: str, key: str, seconds: float) -> bool:
        """Whether the job is through within that time. Not being so is no failure here: what it
        should have done is looked at next, and says more."""

        def through() -> bool:
            return [job["state"] for job in self.jobs(kind, key)] == ["succeeded"]

        try:
            return until(f"the {kind} job for {key}", through, seconds)
        except AssertionError:
            return False


class Player:
    """Somebody who plays, in the language they read."""

    def __init__(self, person: Person, language: str, app: str) -> None:
        self.person = person
        self.language = language
        # The domain the player is on already: everything of the event is under it.
        self._domain = (urlsplit(app).hostname or "").partition(".")[2]
        self._at: Connection | None = None
        self._given: list[Loot] = []

    # ------------------------------------------------------------ the framework

    def join(self, code: str | None = None) -> None:
        """The first login, on one's own name, and a password of one's own."""
        name = self.person.name
        self.person.api("POST", "/auth/login", json={"username": name, "password": name})
        change = {"old_password": name, "new_password": f"a password of {name}"}
        if code is not None:
            change["otp"] = code
        self.person.api("POST", "/auth/password", json=change)

    def challenge(self, order: int) -> dict[str, Any]:
        listed = self.person.api("GET", "/challenges")["items"]
        [found] = [challenge for challenge in listed if challenge["order"] == order]
        return found

    def start(self, order: int, staff: Staff) -> None:
        """The challenge started, and ready to be played."""
        self.person.api("POST", f"/challenges/{self.challenge(order)['id']}/start")

        def active() -> bool:
            state = self.challenge(order)["state"]
            why = [_why(job) for job in staff.dead_jobs()] if "failed" in state else []
            assert state != "provision_failed", f"challenge {order} is {state}: {why}"
            return state == "active"

        until(f"challenge {order} to be active for {self.person.name}", active, PROVISIONED_SECONDS)

    def sees_solved(self, order: int) -> None:
        """Until the framework has it. The game tells the winner first and the framework after."""

        def solved() -> bool:
            return self.challenge(order)["state"] == "solved"

        until(f"{self.person.name} to see challenge {order} solved", solved, SOLVED_SECONDS)

    def loot(self) -> list[Loot]:
        """What the framework holds for the team."""
        items = self.person.api("GET", "/me/team/rewards")["items"]
        self._given = [
            Loot(i["name"], i["type"], Secret(i["value"]), i["challenge_id"]) for i in items
        ]
        return self._given

    # ------------------------------------------------------------ the puzzle

    def cabin(self) -> str:
        """The address of the first game, from the story alone."""
        story = self.person.api("GET", "/event")["definition"]["story"][self.language]
        return f"https://{captain(story)}.{self._domain}"

    def go_to_the_cabin(self) -> None:
        def there() -> bool:
            return self.person.open(f"{self.cabin()}/").status == 200

        until(f"{self.person.name} to get into the cabin", there, ROUTED_SECONDS)

    def ask_for_the_board(self) -> Answer:
        return self.person.fetch("GET", f"{self.cabin()}/api/state")

    def board(self) -> dict[str, Any]:
        answer = self.ask_for_the_board()
        assert answer.status == 200, answer
        return answer.json()

    def move(self, made: int, tiles: list[int]) -> dict[str, Any]:
        """The moves made, and what the game says after the last of them."""
        said: dict[str, Any] = {}
        for request in requests(made, tiles):
            answer = self.person.fetch("POST", f"{self.cabin()}/api/moves", json=request)
            assert answer.status == 200, answer
            said = answer.json()
        return said

    def finish_the_puzzle(self) -> list[Loot]:
        """The puzzle won, and what the answer to the last move holds."""
        board = self.board()
        answer = self.move(board["moves"], solve(board["tiles"]))
        assert answer["solved"] is True
        self._given = [Loot(i["name"], i["type"], Secret(i["value"])) for i in answer["loot"]]
        return self._given

    def take_the_key(self) -> None:
        """The private half of the pair this player was given last, by the game that was won or by
        the framework, put where their `ssh` finds it. No other key can be put there: what a test
        has read in a container is for comparing."""
        assert self._given, f"{self.person.name} has no key"
        [pair] = self._given
        self.person.keep_key(pair.value.part("private_key"))

    # ------------------------------------------------------------ the box

    def read_where_to_log_in(self, order: int) -> Connection:
        challenge = self.person.api("GET", f"/challenges/{self.challenge(order)['id']}")
        self._at = connection(challenge["text"][self.language])
        return self._at

    def knock(self) -> str:
        return self.person.knock(self.at)

    @property
    def at(self) -> Connection:
        assert self._at is not None, "nobody logs in before they have read where"
        return self._at

    def log_in(self) -> Secret[str]:
        return log_in(self.person, self.at)

    def try_to_log_in(self) -> str:
        """Once: REFUSED when the game does not know the player's key, in these words and no
        others, of a missing key file or a name not found least of all; else how `ssh` ended."""
        tried = self.person.ssh(self.at, "true")
        refusal = f"{self.at.user}@{self.at.host}: Permission denied (publickey)."
        if (tried.returncode, tried.stderr.strip()) == (255, refusal):
            return REFUSED
        return f"ssh ended with {tried.returncode}"

    def change_the_script(self) -> None:
        change_the_script(self.person, self.at)

    def wait_for_the_flag(self) -> Secret[str]:
        return wait_for_the_flag(self.person, self.at)

    def submit(self, order: int, flag: Secret[str]) -> None:
        path = f"/challenges/{self.challenge(order)['id']}/flag"
        assert self.person.api("POST", path, json={"flag": flag}) == {"state": "solved"}
