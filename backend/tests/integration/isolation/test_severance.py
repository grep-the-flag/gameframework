"""What a session's record says about the router, on and across every boundary; and that the moment
a transition is asked for is taken after everything that has to happen before."""

import sys
import threading
import time

import pytest

from . import severance
from .severance import (
    AGAIN,
    Measured,
    OnWord,
    Record,
    Watch,
    as_recorded,
    kind_of,
    taken_up,
)

# A measurement: asked for at 100, the router surely gone at 110, watched until 170.
T0, T1, OVER = 100.0, 110.0, 170.0


def record(
    last: float = 99.0,
    sent: float = 98.9,
    ended: float | None = None,
    failed: float | None = None,
    ready: bool = True,
) -> Record:
    return Record("anybody", ready=ready, sent=sent, last=last, ended=ended, failed=failed)


@pytest.mark.parametrize(
    ("what", "found", "expected"),
    [
        ("answered a line sent at the very end", record(last=170.1, sent=170.0), "went on"),
        ("and ended a moment later", record(last=170.1, sent=170.0, ended=170.2), "went on"),
        ("only just not", record(last=170.1, sent=169.9, ended=170.3), "ended later"),
        # The change was committed, the proxy fetched it and cut the session, and only then did
        # anybody look at the document: that is the finding, not a failed measurement.
        ("ended before anybody looked", record(ended=100.2), "ended with the router"),
        ("ended when it was surely gone", record(ended=110.0), "ended with the router"),
        ("ended just after that", record(ended=110.1), "ended later"),
        ("ended before the last answer came", record(last=165.0, ended=170.05), "ended later"),
        ("ended just before it was asked for", record(ended=99.9), "void"),
        ("never was ready", record(ready=False), "void"),
        ("a line told it in time", record(last=101.0, failed=109.0), "ended with the router"),
        ("a line told it later", record(last=111.0, failed=116.0), "ended later"),
        ("a silent one, told by its last line", record(last=99.0, failed=170.5), "undetermined"),
        ("an interval across the boundary", record(last=109.0, failed=111.0), "undetermined"),
    ],
)  # fmt: skip
def test_a_record_falls_into_one_class(what: str, found: Record, expected: str) -> None:
    assert kind_of(found, T0, T1, OVER, there=True) == expected, what


def test_a_game_that_did_not_answer_makes_every_record_void() -> None:
    """A session that ends with its container says nothing about the router."""
    assert kind_of(record(ended=105.0), T0, T1, OVER, there=False) == "void"
    assert kind_of(record(last=170.1, sent=170.0), T0, T1, OVER, there=False) == "void"


def test_a_record_that_says_nothing_is_not_taken_for_one_that_does() -> None:
    with pytest.raises(ValueError, match="neither"):
        kind_of(record(), T0, T1, OVER, there=True)


def measured(
    *records: Record,
    there: bool = True,
    seen: float | None = 101.0,
    gone: float | None = T1,
    over: float | None = OVER,
) -> Measured:
    found = Measured("pause", T0, T0 + 0.1, 200, seen=seen, gone=gone, over=over)
    found.there, found.records = [True, there], list(records)
    return found


WENT_ON = record(last=170.1, sent=170.0)


def test_where_every_session_went_on_the_record_stands() -> None:
    as_recorded(measured(WENT_ON, WENT_ON))


@pytest.mark.parametrize(
    "other",
    [record(ended=105.0), record(ended=120.0), record(last=99.0, failed=170.5)],
    ids=["ended with the router", "ended later", "undetermined"],
)
def test_one_session_that_did_not_go_on_is_red_and_says_what_to_do(other: Record) -> None:
    with pytest.raises(AssertionError, match=AGAIN):
        # Whichever comes last does not stand for both.
        as_recorded(measured(other, WENT_ON))


@pytest.mark.parametrize(
    ("found", "reason"),
    [
        (measured(WENT_ON, there=False), "the game did not answer all along"),
        (measured(record(ready=False)), "it never answered a line before"),
        (measured(record(ended=99.9)), "it ended before the transition was asked for"),
        (measured(WENT_ON, seen=None, gone=None, over=None), "the document still held"),
        (measured(WENT_ON, gone=None, over=None), "new sessions were not refused"),
        (measured(), "no session was measured"),
    ],
    ids=["no game", "not ready", "gone before", "router in the document", "not refused", "empty"],
)
def test_a_void_measurement_is_red_with_its_reason_and_is_no_answer(
    found: Measured, reason: str
) -> None:
    with pytest.raises(AssertionError, match=reason) as red:
        as_recorded(found)
    assert "void" in str(red.value) and AGAIN not in str(red.value)


def test_every_record_of_every_repetition_is_in_its_report() -> None:
    """Plan section 6: one that ended early and two that went on, all of them told."""
    early = record(ended=105.0)
    for found in (measured(early, WENT_ON), measured(WENT_ON, WENT_ON), measured(WENT_ON, WENT_ON)):
        lines = [line for line in found.told().splitlines() if "anybody" in line]
        assert len(lines) == len(found.records)
    assert "ended with the router" in measured(early, WENT_ON).told()


def test_a_watcher_that_breaks_makes_the_measurement_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unexpected error ends the thread. The answers before and after it would look complete."""
    monkeypatch.setattr(severance, "BEAT_SECONDS", 0.01)
    answers = iter([True, ValueError("no JSON")])

    def there() -> bool:
        answer = next(answers, True)
        if isinstance(answer, Exception):
            raise answer
        return answer

    watch = Watch([], there)
    time.sleep(0.2)
    with pytest.raises(AssertionError, match="the watcher of the measurement failed"):
        watch.stop()


def test_a_watcher_that_does_not_stop_makes_the_measurement_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(severance, "STOP_SECONDS", 0.1, raising=False)
    release = threading.Event()

    def there() -> bool:
        release.wait(5)
        return True

    watch = Watch([], there)
    try:
        with pytest.raises(AssertionError, match="did not stop"):
            watch.stop()
    finally:
        release.set()


def test_the_removal_is_timed_from_the_job_seen_as_taken_up() -> None:
    assert not taken_up("pending")
    assert taken_up("leased")


@pytest.mark.parametrize("state", ["succeeded", "dead"])
def test_a_job_first_seen_past_being_taken_up_cannot_be_timed(state: str) -> None:
    with pytest.raises(AssertionError, match="cannot be timed"):
        taken_up(state)


SLOW = """\
import sys, time
time.sleep(0.4)
print('"ready"', flush=True)
sys.stdin.readline()
print('{"status": 200}', flush=True)
"""


def test_the_moment_of_asking_is_after_the_login_and_before_the_answer() -> None:
    """M3 Task 18, the measurement's protocol: a start-up and a login take a second, and a session
    that ended meanwhile would have been counted as ended by the router."""
    began = time.monotonic()
    with OnWord([sys.executable, "-c", SLOW]) as asking:
        assert time.monotonic() - began >= 0.4  # it is ready, and nothing has been asked yet
        asked, answer, answered = asking.go()
    assert began + 0.4 <= asked <= answered
    assert answer == {"status": 200}


def test_somebody_who_never_gets_ready_is_a_failure_with_what_he_said() -> None:
    with pytest.raises(AssertionError, match="no such user"):
        with OnWord([sys.executable, "-c", "import sys; sys.exit('no such user')"]):
            pass
