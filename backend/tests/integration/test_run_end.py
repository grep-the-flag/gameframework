"""M3-Task-Plan.md Task 13a Step 3: the end of a run over H4 — the real stack, the real route, the
worker as its own container, a real agent and real containers (api-surface.md §2.6, "The end of a
run removes its instances"; orchestrator-agent-contract.md §5.2, §5.6; data-model.md §3.16).

One run of a game that publishes a TCP port is started through the real route and finished through
the real route, and the test reads what is left, from outside, with psql and `docker`:

1. before the finish, the agent holds the instance and **refuses a changed entrypoint set**
   (`409 instances_present`, contract §5.6) — the reason the end of a run removes its instances and
   does not stop them, since a stopped instance is still held;
2. the finishing transaction has released the run's host ports, at the run's `finished_at`;
3. the worker's `finish` job removes the instance: the daemon holds no container and no network
   labelled `gf.managed`, and no instance row still holds a credential;
4. the agent now accepts a changed entrypoint set: what the next run's `start` asks first.
"""

import time
import uuid
from collections.abc import Callable, Iterator

import pytest

from .harness import (
    STREAMING_WEB_PORT,
    Stack,
    docker,
    managed,
    prepare_run,
    remove_every_instance,
    snapshot,
    sql,
    start_through_route,
    streaming_web_manifest,
    transition_through_route,
)

pytestmark = pytest.mark.integration

POLL_SECONDS = 0.5
START_TIMEOUT_SECONDS = 180.0
# The worker polls every second, a removal is bounded by the agent's 60 s deadline, and a retry
# backs off: a generous bound on the wait.
FINISH_TIMEOUT_SECONDS = 150.0
PROXY_TIMEOUT_SECONDS = 60.0
# A host port no run of the suite allocates: the next run's set, as far as the agent can tell.
NEXT_RUNS_PORT = 63111


@pytest.fixture(scope="module", autouse=True)
def fixtures_in_the_agents_store(stack: Stack) -> Iterator[None]:
    """The images a deploy names, preloaded by digest through the agent, and the stack left
    carrying no instance and the proxy carrying no entrypoint whatever the test did."""
    for reference in stack.images.values():
        status, answer = stack.command("preload_image", {"image_ref": reference})
        assert status == 200, answer
    yield
    remove_every_instance(stack)
    stack.command("apply_proxy_entrypoints", {"run_id": str(uuid.uuid4()), "ports": []})
    # The proxy was recreated twice: the next module reads the ledger, which wants it healthy.
    proxy = stack.container("traefik")
    _wait(
        lambda: stack.inspect(proxy)["State"].get("Health", {}).get("Status") == "healthy",
        "the recreated proxy to be healthy",
        PROXY_TIMEOUT_SECONDS,
    )
    # What the preload pulled, so that nothing stays on the daemon: `test_stack` asserts that each
    # fixture arrives through a preload that pulls it.
    for reference in stack.images.values():
        docker("image", "rm", reference, check=False)


def _wait(done: Callable[[], bool], what: str, timeout: float) -> float:
    began = time.monotonic()
    while not done():
        assert time.monotonic() - began < timeout, f"timed out waiting for {what}"
        time.sleep(POLL_SECONDS)
    return time.monotonic() - began


def test_finishing_a_run_removes_its_instances_frees_its_ports_and_lets_the_next_set_in(
    stack: Stack,
) -> None:
    remove_every_instance(stack)
    prepared = prepare_run(
        stack, [streaming_web_manifest(stack.images, health_port=STREAMING_WEB_PORT)]
    )
    run = prepared["run_id"]
    started = start_through_route(stack, prepared)
    assert started["status"] == 202, started
    _wait(
        lambda: sql(stack, f"select status from event_run where id = '{run}'") == "running",
        "the run to be running",
        START_TIMEOUT_SECONDS,
    )

    live_ports = (
        "select count(*) from minigame_port p join minigame_instance i "
        f"on i.id = p.minigame_instance_id where i.event_run_id = '{run}' and p.released_at is null"
    )
    assert int(sql(stack, live_ports)) >= 1, "the run published no port"
    assert managed("container"), "the agent holds no instance of the running run"
    # 1. the premise: a held instance keeps the proxy's entrypoint set from changing (§5.6).
    status, answer = stack.command(
        "apply_proxy_entrypoints", {"run_id": str(uuid.uuid4()), "ports": [NEXT_RUNS_PORT]}
    )
    assert (status, answer.get("code")) == (409, "instances_present"), answer

    finished = transition_through_route(stack, prepared, "finish")
    assert finished["status"] == 200, finished

    # 2. the finishing transaction freed the ports, at the instant the run finished.
    assert int(sql(stack, live_ports)) == 0
    released_at_finished_at = sql(
        stack,
        "select bool_and(p.released_at = r.finished_at) from minigame_port p "
        "join minigame_instance i on i.id = p.minigame_instance_id "
        f"join event_run r on r.id = i.event_run_id where r.id = '{run}'",
    )
    assert released_at_finished_at == "t"

    # 3. the worker's job removes the instance, and clears what marked it deployed.
    _wait(
        lambda: (
            sql(
                stack, f"select state from job where job_type = 'finish' and business_key = '{run}'"
            )
            == "succeeded"
        ),
        "the finish job to succeed",
        FINISH_TIMEOUT_SECONDS,
    )
    assert managed("container") == [], "a container the run deployed is still there"
    assert managed("network") == [], "a network the run deployed is still there"
    for instance in snapshot(stack, run)["instances"]:
        assert instance["credentials"] is False, instance
        assert instance["container"] is None, instance

    # 4. nothing is held now, so the agent takes the next run's entrypoint set.
    status, answer = stack.command(
        "apply_proxy_entrypoints", {"run_id": str(uuid.uuid4()), "ports": [NEXT_RUNS_PORT]}
    )
    assert status == 200, answer
    assert answer["configured"] == [NEXT_RUNS_PORT], answer
    assert answer["proxy"]["healthy"] is True, answer
    assert answer["missing"] == [], answer
