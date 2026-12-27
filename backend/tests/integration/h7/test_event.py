"""What those who run and play the event make of the answers they get. The answers are written down
here, one after the other for each address; the real ones come in the play-through."""

import base64
import json
import sys
from pathlib import Path
from typing import Any, Protocol

import pytest

from gameframework.services.preflight import NO_DISK_BOUND, NO_MANDATORY_ACCESS, NO_USER_NAMESPACE

from ..harness import Stack
from . import event as events
from . import person as persons
from .event import (
    REFUSED,
    Loot,
    Player,
    Staff,
    change_the_script,
    log_in,
    wait_for_the_flag,
)
from .person import Connection, Machine, NoAnswer, Person
from .secret import Secret

# Answers each address with what is written down for it, the last answer for good.
BROWSER = """\
import json, sys
answers = json.loads(sys.argv[1])
for line in sys.stdin:
    asked = json.loads(line)
    given = answers[asked["method"] + " " + asked["url"].removeprefix("https://app.event.test/api/v1")]
    print(json.dumps(given.pop(0) if len(given) > 1 else given[0]), flush=True)
"""
RUN = "0b5c"
AT = Connection("p-1a2b3c", "tcp.event.test", "20007")


def said(status: int, body: object) -> dict[str, Any]:
    text = body if isinstance(body, str) else json.dumps(body)
    data = base64.b64encode(text.encode()).decode()
    return {"status": status, "headers": [], "body": data}


TOKEN = [said(200, {"csrf_token": "t"})]
NOBODY = {"error": "Connection refused"}
BARE = said(404, "404 page not found\n")  # the proxy's own, where it has no route
RUNNING = said(200, {"run": {"id": RUN, "status": "running"}})
STARTING = said(200, {"run": {"id": RUN, "status": "starting"}})


class Sits(Protocol):
    def __call__(
        self, name: str, answers: dict[str, list[Any]], run: tuple[str, ...] = ()
    ) -> Person: ...


@pytest.fixture
def sits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Sits:
    """Somebody whose browser gets these answers."""
    monkeypatch.setattr(persons, "POLL_SECONDS", 0)

    def somebody(name: str, answers: dict[str, list[Any]], run: tuple[str, ...] = ()) -> Person:
        """`run` stands in front of what they run beside the browser."""
        browser = (sys.executable, "-c", BROWSER, json.dumps(answers))
        person = Person(Machine(run, browser, str(tmp_path), "https://app.event.test"), name)
        request.addfinalizer(person.leave)
        return person

    return somebody


def staff(
    sits: Sits,
    event: list[Any],
    jobs: list[Any] | None = None,
    checked: dict[str, Any] | None = None,
) -> Staff:
    none = [said(200, {"items": [], "next_cursor": None})]
    # As the play-through's own daemon answers: the test harness switches the disk bound off.
    passed = {
        "passed": True,
        "errors": [],
        "warnings": [NO_USER_NAMESPACE, NO_MANDATORY_ACCESS, NO_DISK_BOUND],
    }
    admin = sits(
        "admin",
        {
            "GET /auth/csrf": TOKEN,
            f"POST /runs/{RUN}/preflight": [said(200, checked or passed)],
            f"POST /runs/{RUN}/transition": [said(202, {})],
            "GET /event": event,
        },
    )
    listed = jobs or none
    supervisor = sits(
        "supervisor",
        {"GET /jobs?job_type=start&limit=200": listed, "GET /jobs?state=dead": listed},
    )
    return Staff(STACK, admin, supervisor, set())


STACK = Stack("p", {}, None, "10.0.0.10", "c", {})  # pyright: ignore[reportArgumentType]


# ---------------------------------------------------------------- the preflight before it


@pytest.mark.parametrize(
    "checked",
    [
        {"passed": False, "errors": ["something"], "warnings": []},
        {"passed": True, "errors": [], "warnings": [NO_USER_NAMESPACE, "something new"]},
    ],
    ids=["it failed", "a warning nobody knows"],
)
def test_a_run_is_started_after_a_pass_with_no_other_warning_than_the_daemons(
    sits: Sits, checked: dict[str, Any]
) -> None:
    """Which of the two a daemon earns is the machine's; every other start here has both."""
    with pytest.raises(AssertionError, match="something"):
        staff(sits, [RUNNING], checked=checked).start(RUN)


# ---------------------------------------------------------------- while `start` replaces the proxy


def test_the_wait_for_a_started_run_goes_on_past_a_proxy_that_is_being_replaced(
    sits: Sits,
) -> None:
    """It is gone for a moment, and when it is back it has no routes for another."""
    staff(sits, [STARTING, NOBODY, BARE, STARTING, RUNNING]).start(RUN)


@pytest.mark.parametrize(
    ("answer", "told"),
    [
        (said(404, {"code": "run_not_found"}), "404 .*run_not_found"),
        (said(502, "Bad Gateway"), "502 with 11 bytes"),
        (said(401, {"code": "session_required"}), "session_required"),
    ],
    ids=["the framework's own 404", "a proxy without the framework", "a lost session"],
)
def test_nothing_else_is_taken_for_not_yet(sits: Sits, answer: Any, told: str) -> None:
    with pytest.raises(AssertionError, match=told):
        staff(sits, [STARTING, answer, RUNNING]).start(RUN)


@pytest.mark.parametrize("answer", [NOBODY, BARE], ids=["nobody there", "no route"])
def test_in_no_other_wait_is_either_of_them_not_yet(sits: Sits, answer: Any) -> None:
    challenge = {"id": "b", "order": 2, "state": "provisioning"}
    solved = said(200, {"items": [challenge | {"state": "solved"}]})
    player = Player(sits("anna", {"GET /challenges": [answer, solved]}), "en", "https://app.x")
    with pytest.raises((AssertionError, NoAnswer), match="refused|404 page not found"):
        player.sees_solved(2)


# ---------------------------------------------------------------- whose run it is


def test_a_run_is_noted_as_the_tests_own_as_soon_as_the_route_has_answered(sits: Sits) -> None:
    """What may be removed behind a failed run hangs on it."""
    admin = sits(
        "admin",
        {
            "GET /auth/csrf": TOKEN,
            "POST /event-definitions/import": [said(201, {"id": "d"})],
            "POST /event-definitions/d/publish": [said(200, {})],
            "POST /event-definitions/d/runs": [said(201, {"id": RUN})],
        },
    )
    runs: set[str] = set()
    assert Staff(STACK, admin, admin, runs).prepare("id: x\n") == RUN
    assert runs == {RUN}


# ---------------------------------------------------------------- the key a player logs in with


PAIR = {"private_key": "a private half\n", "public_key": "a public half"}
BOARD = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 0, 15]


def kept(home: Path) -> str:
    return (home / "cora" / "key").read_text()


def test_the_winner_keeps_the_key_of_the_winning_answer(sits: Sits, tmp_path: Path) -> None:
    cabin = "https://ahab.event.test/api"
    loot = [{"name": "key", "type": "ssh_keypair", "value": PAIR}]
    story = {"en": "Her captain, Ahab, has locked a key away."}
    cora = Player(
        sits(
            "cora",
            {
                "GET /event": [said(200, {"definition": {"story": story}})],
                f"GET {cabin}/state": [said(200, {"moves": 0, "tiles": BOARD})],
                f"POST {cabin}/moves": [said(200, {"solved": True, "loot": loot})],
            },
        ),
        "en",
        "https://app.event.test",
    )
    assert cora.finish_the_puzzle() == [Loot("key", "ssh_keypair", Secret(PAIR))]
    cora.take_the_key()
    assert kept(tmp_path) == PAIR["private_key"]


def test_a_teammate_keeps_the_key_the_framework_holds_for_the_team(
    sits: Sits, tmp_path: Path
) -> None:
    items = [{"name": "key", "type": "ssh_keypair", "value": PAIR, "challenge_id": "a"}]
    cora = Player(sits("cora", {"GET /me/team/rewards": [said(200, {"items": items})]}), "en", "")
    cora.loot()
    cora.take_the_key()
    assert kept(tmp_path) == PAIR["private_key"]


def test_who_was_given_nothing_has_no_key_to_keep(sits: Sits) -> None:
    """There is no way to hand a player one: what a test has read elsewhere stays with the test."""
    cora = Player(sits("cora", {"GET /me/team/rewards": [said(200, {"items": []})]}), "en", "")
    assert cora.loot() == []
    with pytest.raises(AssertionError, match="cora has no key"):
        cora.take_the_key()


# ---------------------------------------------------------------- a login that is refused


@pytest.mark.parametrize(
    ("words", "refused"),
    [
        ("p-1a2b3c@tcp.event.test: Permission denied (publickey).", True),
        ("p-1a2b3c@tcp.event.test: Permission denied (password).", False),
        (
            "Warning: Identity file /home/anna/key not accessible: No such file or directory.\n"
            "p-1a2b3c@tcp.event.test: Permission denied (publickey).",
            False,
        ),
        ("ssh: connect to host tcp.event.test port 20007: Connection refused", False),
        ("ssh: Could not resolve hostname tcp.event.test: Name does not resolve", False),
        ("Connection timed out during banner exchange", False),
        ("", False),
    ],
)
def test_a_login_is_refused_by_the_game_or_it_failed_for_another_reason(
    sits: Sits, words: str, refused: bool
) -> None:
    text = {"en": f"ssh -i <key file> {AT.user}@{AT.host} -p {AT.port}"}
    challenge = {"id": "b", "order": 2, "text": text}
    anna = Player(
        sits(
            "anna",
            {
                "GET /challenges": [said(200, {"items": [challenge]})],
                "GET /challenges/b": [said(200, challenge)],
            },
            ("sh", "-c", 'printf "%s\\n" "$0" >&2; exit 255', words),
        ),
        "en",
        "",
    )
    anna.read_where_to_log_in(2)
    assert anna.try_to_log_in() == (REFUSED if refused else "ssh ended with 255")


# ---------------------------------------------------------------- what a failure says (PLAN-033)

# Words of a process or of a job that no failure may repeat.
TOLD = "Ab3kZ9qL"


def dead(job_type: str) -> list[Any]:
    job = {"job_type": job_type, "business_key": RUN, "state": "dead"}
    job["last_error"] = f"RuntimeError: the answer was {TOLD}"
    return [said(200, {"items": [job], "next_cursor": None})]


def test_a_jobs_error_leaves_the_operator_as_its_class_alone(sits: Sits) -> None:
    operator = staff(sits, [STARTING], jobs=dead("start"))

    with pytest.raises(AssertionError) as failed:
        operator.start(RUN)

    assert "start: RuntimeError" in str(failed.value) and TOLD not in str(failed.value)
    [listed] = operator.jobs("start", RUN)
    [gone] = operator.dead_jobs()
    assert (listed["last_error"], gone["last_error"]) == ("RuntimeError", "RuntimeError")


def test_a_failed_challenge_names_the_job_and_the_errors_class(sits: Sits) -> None:
    challenge = {"id": "b", "order": 2, "state": "provision_failed"}
    listed = said(200, {"items": [challenge]})
    anna = sits(
        "anna",
        {
            "GET /auth/csrf": TOKEN,
            "GET /challenges": [listed],
            "POST /challenges/b/start": [said(200, {})],
        },
    )
    operator = staff(sits, [RUNNING], jobs=dead("provision"))

    with pytest.raises(AssertionError) as failed:
        Player(anna, "en", "").start(2, operator)

    assert "provision: RuntimeError" in str(failed.value) and TOLD not in str(failed.value)


# `ssh`, on the players' machine, that says words of its own and ends with a status.
def failing(status: int) -> tuple[str, ...]:
    return ("sh", "-c", f'printf "%s\\n" "$0" >&2; exit {status}', TOLD)


def test_a_login_that_never_works_tells_the_status_ssh_ended_with(
    sits: Sits, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(events, "ROUTED_SECONDS", 0.2)
    anna = sits("anna", {}, failing(255))

    with pytest.raises(AssertionError, match="ssh ended with 255") as failed:
        log_in(anna, AT)

    assert TOLD not in str(failed.value)


def test_a_script_that_was_not_changed_tells_the_status_alone(sits: Sits) -> None:
    anna = sits("anna", {}, failing(3))

    with pytest.raises(AssertionError, match="ssh ended with 3") as failed:
        change_the_script(anna, AT)

    assert TOLD not in str(failed.value)


def test_who_logs_in_and_finds_the_flag_needs_the_line_and_a_machine_alone(sits: Sits) -> None:
    flag = "MFRGGZDFMZTWQ2LKNNWG23TPOBYXE43U"
    anna = sits("anna", {}, ("sh", "-c", 'printf "%s\\n" "$0"', flag))

    assert log_in(anna, AT) == Secret(flag)  # whatever the other end names it
    change_the_script(anna, AT)
    assert wait_for_the_flag(anna, AT) == Secret(flag)


def test_a_command_that_hangs_leaves_what_it_had_said_out_of_the_trace(
    sits: Sits, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Made here, so that the source a trace shows does not hold it.
    flag = "".join(reversed("MFRGGZDFMZTWQ2LKNNWG23TPOBYXE43U"))
    (tmp_path / "said").write_text(flag)
    monkeypatch.setattr(persons, "SSH_SECONDS", 1)
    anna = sits("anna", {}, ("sh", "-c", 'cat "$0"; exec sleep 30', str(tmp_path / "said")))

    with pytest.raises(Exception) as failed:  # noqa: PT011
        anna.ssh(AT, "id -un")

    # As pytest writes it into a log: every frame of the trace with what it was handed.
    assert flag not in str(failed.getrepr(funcargs=True, style="long"))


def test_a_failed_check_of_who_logged_in_prints_nothing_the_other_end_said(sits: Sits) -> None:
    flag = "MFRGGZDFMZTWQ2LKNNWG23TPOBYXE43U"
    anna = sits("anna", {}, ("sh", "-c", 'printf "%s\\n" "$0"', flag))

    with pytest.raises(AssertionError) as failed:
        assert log_in(anna, AT) == Secret(AT.user)

    assert flag not in str(failed.value)
