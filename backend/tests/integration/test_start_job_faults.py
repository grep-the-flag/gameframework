"""Task 10 Step 4: the `start` job over H4 — the real stack, the real route, the worker as its own
container, a real agent and real containers (M3-Task-Plan.md Task 10; api-surface.md §2.6).

A run of two games is started through the real `POST /runs/{id}/transition`: `a-pair`, the
two-container fixture (a callback game), and `b-stream`, the single-container one (a flag game that
publishes a TCP port, so that step 1 has an entrypoint to bind). The worker that runs the job is
the stack's own `gameframework-worker`; a test that kills it kills that container with `SIGKILL`.

**What a kill costs.** A job killed mid-wait is reclaimable only when the lease it last renewed
lapses (data-model.md §3.24): up to one deploy's bound plus a lease (195 s) after the last
renewal before a deploy, 91 s after the last one before a health poll. The resumed job is the
worker's next claim after that, so these tests wait minutes, and say so.

**What is read where.** Everything about the run is read from outside the application — psql in the
database container, `docker inspect` and `docker events` on the daemon, the credential files in the
containers — never through the code under test. `Run.poll` is the one view of the run, and every
poll of it checks the acceptance criterion: a `running` run has every one of its instances, deployed
and healthy.

**Measurements.** `test_record_...` prints what it measures and asserts none of it against a budget:
it reports, and the judgment is the reader's.
"""

import json
import statistics
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from .harness import (
    Creations,
    Stack,
    credential_file,
    docker,
    managed,
    pair_web_manifest,
    prepare_run,
    remove_every_instance,
    snapshot,
    start_through_route,
    stored_credentials,
    streaming_web_manifest,
)

pytestmark = pytest.mark.integration

WORKER = "gameframework-worker"
# `start` has eight attempts, backing off 1+2+4+8+16+32+60 = 123 s (jobs.MAX_ATTEMPTS).
BACKOFF_BUDGET_SECONDS = 123
# Longer than the longest a killed job waits for its lease, and the job itself, together.
RESUME_TIMEOUT_SECONDS = 420
POLL_SECONDS = 0.1
# The event streams the tests opened, closed at the module's teardown whatever a test did.
RECORDERS: list[Creations] = []


@pytest.fixture(scope="module", autouse=True)
def fixtures_in_the_agents_store(stack: Stack) -> Iterator[None]:
    """The images a deploy names, preloaded by digest through the agent (the only way the daemon
    comes to hold them), and the stack left carrying no instance whatever a test did."""
    for reference in stack.images.values():
        status, answer = stack.command("preload_image", {"image_ref": reference})
        assert status == 200, answer
    yield
    for recorder in RECORDERS:
        recorder.stop()
    remove_every_instance(stack)


class Run:
    """One run, started through the route, and the eyes on it."""

    def __init__(self, stack: Stack, health_port: int = 8000) -> None:
        remove_every_instance(stack)
        self.stack = stack
        self.prepared = prepare_run(
            stack,
            [
                pair_web_manifest(stack.images),
                streaming_web_manifest(stack.images, health_port=health_port),
            ],
        )
        self.id = self.prepared["run_id"]
        self.creations = Creations()
        RECORDERS.append(self.creations)
        self.samples: list[tuple[float, dict[str, Any]]] = []
        self.started_at = 0.0

    def start(self) -> None:
        answered = start_through_route(self.stack, self.prepared)
        assert answered["status"] == 202, answered
        assert answered["body"]["status"] == "created"
        self.started_at = time.monotonic()

    def poll(self) -> dict[str, Any]:
        """The run as the database holds it now — and the acceptance criterion, read on every poll:
        a run that is `running` has every instance of it deployed and healthy."""
        snap = snapshot(self.stack, self.id)
        self.samples.append((time.monotonic() - self.started_at, snap))
        if snap["run"] == "running":
            self.assert_instances_stand(snap)
        return snap

    def assert_instances_stand(self, snap: dict[str, Any]) -> None:
        assert snap["instances"], "a running run with no instance rows"
        for instance in snap["instances"]:
            assert instance["health"] == "healthy", snap
            assert instance["container"], snap
            expected = 2 if instance["game"] == "a-pair" else 1
            running = docker(
                "ps", "--quiet", "--filter", f"label=gf.instance={instance['id']}",
                "--filter", "status=running",
            ).stdout.split()  # fmt: skip
            assert len(running) == expected, (
                f"run is running but instance {instance['game']} has {len(running)} of "
                f"{expected} containers running"
            )

    def wait_until(
        self, done: Callable[[dict[str, Any]], bool], timeout: float = RESUME_TIMEOUT_SECONDS
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            snap = self.poll()
            if done(snap):
                return snap
            assert time.monotonic() < deadline, f"timed out: {json.dumps(snap, default=str)}"
            time.sleep(POLL_SECONDS)

    def converge(self) -> dict[str, Any]:
        snap = self.wait_until(lambda s: s["run"] == "running" or job_is_dead(s))
        assert snap["run"] == "running", snap["job"]
        return snap


def job_is_dead(snap: dict[str, Any]) -> bool:
    return bool(snap["job"]) and snap["job"]["state"] == "dead"


def step_2_has_begun(snap: dict[str, Any]) -> bool:
    """An instance's credentials are committed before the call that sends them."""
    return any(instance["credentials"] for instance in snap["instances"])


def first_instance_is_deployed(snap: dict[str, Any]) -> bool:
    """The deploy's handles are committed with the renewal before the first health poll."""
    return any(instance["container"] for instance in snap["instances"])


def kill_the_worker() -> None:
    """`SIGKILL` to the worker's container, and then the restart: a new process. The compose
    restart policy does not do it — the runtime treats a `docker kill` as a stop an operator asked
    for — so the test starts the container, as the operator or the supervisor would."""
    before = docker("inspect", "--format", "{{.State.StartedAt}}", WORKER).stdout.strip()
    docker("kill", "--signal", "KILL", WORKER)
    docker("start", WORKER)
    state = docker("inspect", "--format", "{{.State.Running}} {{.State.StartedAt}}", WORKER)
    running, _, after = state.stdout.strip().partition(" ")
    assert running == "true" and after != before, "the worker did not come back as a new process"


def assert_converged(run: Run, snap: dict[str, Any]) -> None:
    """The run is running, every instance is healthy, nothing was deployed twice, and the
    credentials in the database are the ones the containers hold."""
    run.creations.stop()
    assert snap["run"] == "running"
    assert snap["job"]["state"] == "succeeded", snap["job"]
    assert [i["health"] for i in snap["instances"]] == ["healthy", "healthy"]

    # No instance deployed twice. A deploy the kill interrupted is unfinished, and the contract has
    # the agent roll it back and the next deploy redo it (§5.1), so an object may have been created
    # more than once — but every life before the last ended in its removal without the object ever
    # having run, and the last is the one that runs. An object that ran and was created again is a
    # complete deploy done twice.
    instance_ids = {i["id"].replace("-", "") for i in snap["instances"]}
    for kind in ("container", "network"):
        for name, lives in run.creations.lifecycles(kind).items():
            *earlier, last = lives
            assert all("destroy" in life and "start" not in life for life in earlier), (
                f"{name} ran and was created again\n{run.creations.timeline()}"
            )
            assert "destroy" not in last, f"{name} was removed\n{run.creations.timeline()}"
    containers = run.creations.lifecycles("container")
    redone = sorted(name for name, lives in containers.items() if len(lives) > 1)
    print(f"\nREDONE after the kill (rolled back unfinished, created again): {redone or 'nothing'}")
    assert len(containers) == 3, run.creations.timeline()  # the pair's two and the stream's one
    assert {name.split("-")[1] for name in containers} == instance_ids
    assert all("start" in lives[-1] for lives in containers.values()), run.creations.timeline()
    assert run.creations.lifecycles("network"), "no network was created"

    # The credentials the database holds are the ones the containers were started with: the agent
    # never rewrites a credential file, so a value drawn twice would leave one of them wrong.
    held = stored_credentials(run.stack, run.id)
    for instance in snap["instances"]:
        stored = held[instance["id"]]
        main = instance["container"]
        assert stored["management"], instance
        assert credential_file(main, "management-token") == stored["management"], instance["game"]
        if instance["game"] == "a-pair":
            companion = main.removesuffix("-main") + "-companion"
            assert stored["peer"]
            assert credential_file(main, "peer-token") == stored["peer"]
            assert credential_file(companion, "peer-token") == stored["peer"]
        else:
            assert stored["peer"] is None
            assert credential_file(main, "peer-token") is None


# ---------------------------------------------------------------------------
# a worker killed between step 1 and step 3
# ---------------------------------------------------------------------------


@pytest.mark.fault
def test_a_worker_killed_after_step_1_resumes_and_converges(stack: Stack) -> None:
    run = Run(stack)
    run.start()
    # Step 1 is done when step 2 has begun: the first instance's credentials are committed, which is
    # before the call that sends them, and the deploy itself takes tens of seconds.
    run.wait_until(step_2_has_begun)

    kill_the_worker()

    killed = run.poll()
    assert killed["run"] == "created"
    assert killed["job"]["state"] == "leased"
    assert not any(i["container"] for i in killed["instances"]), killed
    snap = run.converge()
    assert snap["job"]["attempts"] == 2, snap["job"]
    assert_converged(run, snap)


@pytest.mark.fault
def test_a_worker_killed_after_the_first_instances_deploy_resumes_and_converges(
    stack: Stack,
) -> None:
    run = Run(stack)
    run.start()
    run.wait_until(first_instance_is_deployed)

    kill_the_worker()

    killed = run.poll()
    assert killed["run"] == "created", killed
    first = next(i for i in killed["instances"] if i["game"] == "a-pair")
    assert first["container"], killed
    snap = run.converge()
    assert snap["job"]["attempts"] == 2, snap["job"]
    assert_converged(run, snap)


# ---------------------------------------------------------------------------
# a named failure of step 2
# ---------------------------------------------------------------------------


def test_an_instance_that_never_answers_health_fails_the_job_and_leaves_nothing_of_the_run(
    stack: Stack,
) -> None:
    """`b-stream` is the fixture whose container runs and never answers health: its management port
    is declared where nothing listens. Step 2 deploys `a-pair` first, healthy, then waits the
    instance's 60 s for `b-stream`, and fails by name."""
    run = Run(stack, health_port=8001)
    run.start()

    snap = run.wait_until(job_is_dead)

    assert snap["run"] == "created"
    error = snap["job"]["error"]
    assert error.startswith("InstanceUnhealthyError"), error
    stream = next(i for i in snap["instances"] if i["game"] == "b-stream")
    assert stream["id"] in error and "b-stream" in error
    # Nothing of the run remains on the daemon — no container, no network, the healthy `a-pair`'s
    # included.
    left = docker("ps", "--all", "--quiet", "--filter", f"label=gf.run={run.id}").stdout.split()
    assert left == [], f"containers of the failed run remain: {left}"
    networks = docker("network", "ls", "--quiet", "--filter", f"label=gf.run={run.id}")
    assert networks.stdout.split() == [], "networks of the failed run remain"
    assert managed("container") == [] and managed("network") == [], "gf.managed objects remain"
    # The credentials, and everything else the job recorded of an instance, are reset.
    for instance in snap["instances"]:
        assert instance["credentials"] is False, instance
        assert instance["container"] is None and instance["health"] == "unknown", instance
    assert stored_credentials(stack, run.id) == {
        i["id"]: {"management": None, "peer": None} for i in snap["instances"]
    }


# ---------------------------------------------------------------------------
# measurements — reported, not judged
# ---------------------------------------------------------------------------


def _agent_answers(stack: Stack) -> int | None:
    """The status of one `query_observed_state`, or None while the agent is not reachable."""
    try:
        status, _ = stack.command("query_observed_state", {"instance_ids": [], "image_refs": []})
    except Exception:  # curl writes no status when it cannot connect, and `docker exec` fails
        return None
    return status


def test_record_the_jobs_duration_and_the_agents_return_after_a_restart(stack: Stack) -> None:
    """What `start` costs on the real stack, and how long the agent is away when its container is
    restarted, which a retry has to outlast: the backoff of eight attempts sums to 123 s."""
    run = Run(stack)
    run.start()
    snap = run.converge()

    seen: dict[str, float] = {}
    for at, sample in run.samples:
        if (sample["job"] or {}).get("state") == "leased":
            seen.setdefault("claimed", at)
        for instance in sample["instances"]:
            if instance["credentials"]:
                seen.setdefault(f"{instance['game']} credentials", at)
            if instance["health"] == "healthy":
                seen.setdefault(f"{instance['game']} healthy", at)
        if sample["run"] == "running":
            seen.setdefault("running", at)
    pair = seen["a-pair healthy"] - seen["a-pair credentials"]
    stream = seen["b-stream healthy"] - seen["b-stream credentials"]
    print(
        "\nMEASURED start, two instances, polled every ~0.3 s:"
        f"\n  claimed {seen['claimed']:.1f} s after the 202, "
        f"running {seen['running']:.1f} s after it"
        f"\n  step 1, claim to the first credentials stored: "
        f"{seen['a-pair credentials'] - seen['claimed']:.1f} s"
        f"\n  a-pair, two containers, credentials stored to healthy: {pair:.1f} s"
        f"\n  b-stream, one container, credentials stored to healthy: {stream:.1f} s"
        f"\n  the job, claim to running: {seen['running'] - seen['claimed']:.1f} s"
    )

    agent = f"{stack.project}-agent-1"
    returns: list[tuple[float, float]] = []
    for _ in range(3):
        began = time.monotonic()
        docker("restart", agent)
        restarted = time.monotonic() - began
        while _agent_answers(stack) != 200:
            assert time.monotonic() - began < 300, "the agent did not answer again"
            time.sleep(0.25)
        returns.append((restarted, time.monotonic() - began))
    print(
        "\nMEASURED agent restart (`docker restart`, then query_observed_state until it answers):"
        + "".join(
            f"\n  restart {n}: `docker restart` returned after {stopped:.1f} s, "
            f"first answer {answered:.1f} s after it was issued"
            for n, (stopped, answered) in enumerate(returns, start=1)
        )
        + f"\n  longest {max(a for _, a in returns):.1f} s, median "
        f"{statistics.median(a for _, a in returns):.1f} s, against the {BACKOFF_BUDGET_SECONDS} s "
        "of backoff `start` has across its eight attempts"
    )
    assert snap["run"] == "running"
