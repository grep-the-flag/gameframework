"""What a red run prints. pytest shows what a failed assertion compared, what the calls in it were
given, and the arguments of the function it failed in: none of that may be a key or a flag, because
a run's output is read by more people than its games are. So the failures here are real ones, in a
pytest of their own, and its report is what is looked at."""

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from ...stack.compose_cli import REPO
from .secret import Secret, opened

KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nc3ludGhldGljLWtleS1saW5l\n-----END-----\n"
LINE = KEY.splitlines()[1]
FLAG = "SYNTHETICFLAGSYNTHETICFLAGSYNTHE"

# Each test fails as a test of the play-through would. The values come from outside: pytest prints
# the lines of a failed test as well.
FAILURES = """
import base64, json, logging, os, sys

from tests.integration.h7.event import Loot
from tests.integration.h7.look import Files, holding, reward_in
from tests.integration.h7.person import Machine, Person
from tests.integration.h7.secret import Secret
from tests.leaks import closed, kept_log, logged

KEY, FLAG = os.environ["A_KEY"], os.environ["A_FLAG"]
PAIR = Secret({"private_key": KEY, "public_key": "ssh-ed25519 " + KEY.splitlines()[1]})
LINE = Secret(KEY.splitlines()[1])
OTHER = Secret({"private_key": "another", "public_key": "another"})

def person(*answers, run=()):
    said = [json.dumps(answer) for answer in answers]
    says = "import sys\\nfor said in sys.argv[1:]: sys.stdin.readline(); print(said, flush=True)"
    browser = (sys.executable, "-c", says, *said)
    return Person(Machine(run, browser, "/nowhere", "https://a.b"), "anna")

def raw(status, text):
    data = base64.b64encode(text.encode()).decode()
    return {"status": status, "headers": [["Set-Cookie", FLAG]], "body": data}

def answer(status, body):
    return raw(status, json.dumps(body))

TOKEN = answer(200, {"csrf_token": "t"})

def test_two_flags_that_should_differ():
    north, south = Secret(FLAG), Secret(FLAG)
    assert north != south

def test_two_keys_that_should_be_the_same():
    assert PAIR == OTHER

def test_loot_nobody_should_have():
    assert [Loot("key", "ssh_keypair", PAIR)] == []

def test_loot_that_should_be_another():
    assert Loot("key", "ssh_keypair", PAIR) == Loot("key", "ssh_keypair", OTHER)

def test_a_line_where_it_should_not_be():
    for line in [LINE]:
        assert holding(Files({"record": KEY.encode()}), line) == []

def test_a_half_where_it_should_not_be():
    pair = PAIR
    assert holding(Files({"record": KEY.encode()}), pair.part("private_key")) == ["elsewhere"]

def test_a_flag_that_should_have_been_taken():
    anna = person(TOKEN, answer(422, {"code": "flag_incorrect"}))
    anna.api("POST", "/flag", json={"flag": Secret(FLAG)})

def test_a_flag_nobody_answers_to():
    person(TOKEN, {"error": "reset"}).api("POST", "/flag", json={"flag": Secret(FLAG)})

def test_a_browser_that_is_gone_when_the_flag_goes_out():
    person(TOKEN).api("POST", "/flag", json={"flag": Secret(FLAG)})

def test_loot_served_where_a_refusal_was_expected():
    person(answer(200, {"items": [KEY, FLAG]})).refused("GET", "/me/team/rewards", 403, "no")

def test_a_key_that_could_not_be_kept():
    person(run=("sh", "-c", "exit 3")).keep_key(PAIR.part("private_key"))

def test_an_error_that_echoes_what_was_sent():
    anna = person(TOKEN, answer(422, {"code": "invalid", "detail": FLAG}))
    anna.api("POST", "/flag", json={"flag": Secret(FLAG)})

def test_an_error_that_is_no_json_where_a_refusal_was_expected():
    person(raw(500, "boom " + KEY)).refused("GET", "/me/team/rewards", 500, "no")

def test_a_success_that_is_no_json():
    person(raw(200, "not json " + KEY)).api("GET", "/me/team/rewards")

def test_a_record_that_cannot_be_read():
    reward_in(Files({"r": (KEY + "no json").encode()}), "r", "key")

def test_a_projection_with_a_half_too_many():
    sent = closed({"value": {"private_key": KEY, "public_key": "p"}})
    expected = closed({"value": {"public_key": "p"}})
    assert sent == expected

def test_a_log_line_that_should_not_be_there():
    with kept_log() as lines:
        logging.getLogger("gameframework.x").error("wrote %s", KEY)
    found = logged("\\n".join(lines), KEY)
    assert not found
"""


def test_no_failure_prints_a_key_or_a_flag(tmp_path: Path) -> None:
    (tmp_path / "test_failures.py").write_text(FAILURES)
    (tmp_path / "pytest.ini").write_text("[pytest]\n")

    report = subprocess.run(
        [sys.executable, "-m", "pytest", "-c", tmp_path / "pytest.ini", "-p", "no:cacheprovider",
         "-vv", tmp_path],
        cwd=REPO / "backend", env={**os.environ, "A_KEY": KEY, "A_FLAG": FLAG},
        capture_output=True, text=True, timeout=120, check=False,
    ).stdout  # fmt: skip

    [failed] = re.findall(r"^=+ (\d+) failed, ?.* in ", report, re.M) or ["none"]
    assert failed == str(FAILURES.count("def test_"))
    blocks = [block.strip("_\n ") for block in report.split("\n_____")]
    told = [
        block.split(" ", 1)[0] for block in blocks if any(part in block for part in (LINE, FLAG))
    ]
    assert told == []


def test_no_assertion_of_the_play_through_reads_a_route_inside_itself() -> None:
    """pytest shows what the calls in a failed assertion were given, and an answer of the framework
    or a game is not for printing: it is read first, and what is compared is taken out of it."""
    source = (REPO / "backend/tests/integration/test_playthrough.py").read_text()
    reading = {"api", "challenge", "board", "move", "json", "ask_for_the_board"}

    lines = sorted(
        {
            node.lineno
            for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Assert)
            for inner in ast.walk(node.test)
            if isinstance(inner, ast.Call)
            and isinstance(inner.func, ast.Attribute)
            and inner.func.attr in reading
        }
    )

    assert lines == []


def test_no_assertion_of_a_browser_test_opens_a_secret() -> None:
    """pytest shows what the calls in a failed assertion were given, so a secret opened inside one
    is printed with it: what is compared is taken out of it first."""
    opened_in = [
        f"{module.name}:{node.lineno}"
        for module in sorted((REPO / "backend/tests/browser").glob("*.py"))
        for node in ast.walk(ast.parse(module.read_text()))
        if isinstance(node, ast.Assert)
        for inner in ast.walk(node)
        if isinstance(inner, ast.Attribute) and inner.attr == "value"
    ]

    assert opened_in == []


def test_a_secret_goes_out_as_what_it_is() -> None:
    sent = json.dumps({"flag": Secret(FLAG), "other": 1}, default=opened)
    assert json.loads(sent) == {"flag": FLAG, "other": 1}
    with pytest.raises(TypeError, match="Path"):
        json.dumps({"flag": Path("x")}, default=opened)


def test_secrets_are_the_same_when_what_they_hold_is() -> None:
    pair = {"private_key": KEY, "public_key": "p"}
    assert Secret(pair) == Secret(dict(reversed(pair.items())))
    assert Secret(pair).part("public_key") == Secret("p")
    assert Secret(FLAG) != Secret(FLAG[:-1])
    assert Secret(FLAG) != FLAG  # whoever compares with the thing itself would print it
    assert len({Secret(FLAG), Secret(FLAG), Secret(KEY)}) == 2
