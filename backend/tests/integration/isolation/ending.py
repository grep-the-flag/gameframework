"""The end of a run that a suite started on a stack another suite may use after it.

The ordinary end is the product's: `finish` through its route, its job, and nothing left. Whether it
came to that is looked at and not assumed: what carries the run's id on the daemon, and which of its
instances still hold a credential, which is the framework's own record that one may be deployed
(data-model.md §3.15). A start job whose last answer was a time-out can be over before its
containers appear.

Only where it did not come to that, the run is cleared up the way the play-through is
(`h7/clearing.py`), and the stack put in order for whoever comes next: the worker started, and the
framework left to clear its own records. A run that did not end by itself is a failure, also when
clearing up behind it went well."""

import json
import time
from collections.abc import Callable
from typing import Any

from ...stack.compose_cli import REQUIRED
from ..h7.clearing import FAILED, clear, last_words
from ..h7.look import Object, objects
from ..harness import Stack, in_backend, sql, transition_through_route
from ..test_provisioning_lifecycle import CALL

FINISH_SECONDS = 150
ORDER_SECONDS = 60
POLL_SECONDS = 0.5


def ends_run(stack: Stack, prepared: dict[str, Any], session: Any) -> Callable[..., None]:
    """The release of a run, for `ExitStack.push`, made when the run is. It knows whether something
    has failed since: a test of this pytest `session`, or what was still being set up."""
    before: int = session.testsfailed

    def release(kind: type[BaseException] | None, *_: object) -> None:
        end_run(stack, prepared, failed=kind is not None or session.testsfailed > before)

    return release


def end_run(stack: Stack, prepared: dict[str, Any], failed: bool = False) -> None:
    """`failed`: a test of the run has failed. What the run's containers said is then collected
    before anything is taken away, however well the end goes."""
    run: str = prepared["run_id"]
    if failed:
        print("\n".join(last_words(stack, {run})))
    problem = _ordinary_end(stack, prepared)
    if problem is None:
        return
    if not failed:
        print("\n".join(last_words(stack, {run})))
    unconfirmed: dict[str, str] = {}
    said = [f"run {run}: {problem}", *clear(stack, {run}, unconfirmed)]
    said += _put_in_order(stack, prepared)
    said += [f"still there: {found}" for found in _ours(run)]
    said += [f"never confirmed: {instance}" for instance in unconfirmed]
    raise AssertionError("\n".join(said))


def _ordinary_end(stack: Stack, prepared: dict[str, Any]) -> str | None:
    """None when the run is over and nothing of it is left, else what is in the way."""
    run: str = prepared["run_id"]
    try:
        status = _status(stack, run)
        if status in ("running", "paused"):
            answer = transition_through_route(stack, prepared, "finish")
            if answer["status"] != 200:
                return f"finish was refused: {answer}"
            status = "finished"
        if status == "finished":
            _wait(lambda: _job(stack, "finish", run) not in ("pending", "leased"), FINISH_SECONDS)
        work = _job(stack, "finish" if status == "finished" else "start", run)
        if work in ("pending", "leased", "dead") and status == "finished":
            return f"its finish job is {work}"
        if work in ("pending", "leased"):
            return f"its start job is {work}"
        if holding := _holding(stack, run):
            return f"instances may still be deployed: {holding}"
        if left := _ours(run):
            return f"still on the daemon: {left}"
    except (*FAILED, AssertionError) as error:
        return f"it could not be ended: {error}"
    return None


def _put_in_order(stack: Stack, prepared: dict[str, Any]) -> list[str]:
    """The worker at work again, and the framework given the time to find the instances gone: the
    finish job, or the sweep for a run that never started, clears the credentials it holds. All of
    it within `ORDER_SECONDS` (M3 Task 18, Clearing up): each call gets what is left, and no
    more."""
    run: str = prepared["run_id"]
    deadline = time.monotonic() + ORDER_SECONDS

    def left() -> float:
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError(f"the {ORDER_SECONDS} s to put the stack in order are over")
        return seconds

    try:
        # As `prepare_run` does with a start an earlier test left: no worker shall resume it.
        sql(
            stack,
            "update job set state = 'dead', lease_owner = null, lease_expires_at = null "
            f"where job_type = 'start' and business_key = '{run}' "
            "and state in ('pending', 'leased')",
            timeout=left(),
        )
        if _status(stack, run, left()) in ("running", "paused"):
            transition_through_route(stack, prepared, "finish", timeout=left())
        # Made anew and not started again: the networks it stood on when it was stopped are gone
        # with the instances, and Docker does not start a container that still names one.
        stack.compose(
            "up", "--detach", "--no-deps", "--no-build", "--force-recreate", "worker",
            timeout=left(),
        )  # fmt: skip
        if _job(stack, "finish", run, timeout=left()) == "dead":
            # The sweep leaves a dead job to the operator, so this is the operator's way.
            job = _job(stack, "finish", run, column="id", timeout=left())
            _retry(stack, prepared, job, left())
        if not _wait(lambda: not _holding(stack, run, left()), left()):
            return [f"the framework still holds credentials: {_holding(stack, run)}"]
    except (*FAILED, AssertionError) as error:
        return [f"the stack was not put in order: {error}"]
    return ["the stack is in order again"]


def _retry(stack: Stack, prepared: dict[str, Any], job: str, within: float) -> None:
    config = {
        "origin": REQUIRED["GF_FRONTEND_ORIGIN"], "method": "POST", "path": f"/jobs/{job}/retry",
        "username": prepared["username"], "password": prepared["password"],
    }  # fmt: skip
    answer = json.loads(in_backend(stack, CALL, json.dumps(config), timeout=within))
    assert answer["status"] < 300, answer


def _status(stack: Stack, run: str, within: float = 600) -> str:
    return sql(stack, f"select status from event_run where id = '{run}'", timeout=within)


def _job(stack: Stack, kind: str, run: str, column: str = "state", timeout: float = 600) -> str:
    """The run's latest job of this kind, or nothing where it never had one."""
    return sql(
        stack,
        f"select {column} from job where job_type = '{kind}' and business_key = '{run}' "
        "order by created_at desc limit 1",
        timeout=timeout,
    )


def _holding(stack: Stack, run: str, within: float = 600) -> list[str]:
    return sql(
        stack,
        f"select id from minigame_instance where event_run_id = '{run}' "
        "and management_token_encrypted is not null",
        timeout=within,
    ).split()


def _ours(run: str) -> list[Object]:
    return [found for found in objects() if found.run == run]


def _wait(done: Any, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while not done():
        if time.monotonic() > deadline:
            return False
        time.sleep(POLL_SECONDS)
    return True
