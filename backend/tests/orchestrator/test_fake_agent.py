"""H2 — `FakeAgent`: what a downstream unit test relies on. It must answer as the contract says
the agent does, so these assert the contract's semantics (§5, §6), not the double's internals."""

import pytest
from pydantic import SecretStr

from gameframework.services.orchestrator import AgentError, Orchestrator
from gameframework.services.orchestrator_models import (
    ApplyProxyEntrypointsRequest,
    Callback,
    Container,
    ContainerDiskLimit,
    Credentials,
    DeployInstanceRequest,
    InstanceRequest,
    ObservedInstance,
    PreloadImageRequest,
    QueryObservedStateRequest,
    Resources,
)

from ..fake_agent import FakeAgent
from .conftest import (
    COMPANION_REF,
    INSTANCE_ID,
    MAIN_REF,
    MANAGEMENT_TOKEN,
    OTHER_INSTANCE_ID,
    PEER_TOKEN,
    RUN_ID,
)

RESOURCES = Resources(cpu="0.5", memory="256M", pids=256)


def deploy(
    two: bool = False,
    instance_id: str = INSTANCE_ID,
    callback: bool = True,
    publishes: bool = True,
    ref: str = MAIN_REF,
) -> DeployInstanceRequest:
    return DeployInstanceRequest(
        instance_id=instance_id,
        run_id=RUN_ID,
        minigame_id="demo",
        callback=Callback(host="callback.event.example.com") if callback else None,
        main=Container(
            image=ref, alias="main" if two else None, publishes=publishes, resources=RESOURCES
        ),
        companion=Container(
            image=COMPANION_REF, alias="companion", publishes=True, resources=RESOURCES
        )
        if two
        else None,
        credentials=Credentials(
            management_token=SecretStr(MANAGEMENT_TOKEN),
            peer_token=SecretStr(PEER_TOKEN) if two else None,
        ),
    )


@pytest.fixture
def agent() -> FakeAgent:
    fake = FakeAgent()
    fake.set_image(MAIN_REF)
    fake.set_image(COMPANION_REF)
    return fake


def test_the_fake_is_an_orchestrator(agent: FakeAgent) -> None:
    # Structural: pyright checks that the double implements every command of the interface.
    orchestrator: Orchestrator = agent
    assert orchestrator is agent


def test_it_records_every_command_it_receives_in_order(agent: FakeAgent) -> None:
    agent.deploy_instance(deploy())
    agent.query_observed_state(QueryObservedStateRequest(instance_ids=None, image_refs=[]))
    agent.remove_instance(InstanceRequest(instance_id=INSTANCE_ID))
    assert [name for name, _ in agent.calls] == [
        "deploy_instance",
        "query_observed_state",
        "remove_instance",
    ]
    assert agent.calls[0][1] == deploy()


def test_a_recorded_credential_is_not_rendered(agent: FakeAgent) -> None:
    agent.deploy_instance(deploy(two=True))
    assert MANAGEMENT_TOKEN not in repr(agent.calls) + str(agent.calls)
    assert PEER_TOKEN not in repr(agent.calls) + str(agent.calls)


def test_a_one_container_deploy_runs_one_container_and_the_networks_it_needs(
    agent: FakeAgent,
) -> None:
    response = agent.deploy_instance(deploy())
    assert response.already_deployed is False
    assert [(c.role, c.state) for c in response.containers] == [("main", "running")]
    assert response.containers[0].handle == "gf-" + INSTANCE_ID.replace("-", "") + "-main"
    assert response.containers[0].image_digest == "sha256:" + "a" * 64
    assert [n.kind for n in response.networks] == ["mgmt", "callback", "proxy-main"]
    assert response.networks[0].name == "gf-mgmt-" + INSTANCE_ID.replace("-", "")


def test_the_networks_follow_the_matrix_of_section_3_3(agent: FakeAgent) -> None:
    # No callback for a flag game; no proxy attachment for a game that publishes nothing.
    flag = agent.deploy_instance(deploy(instance_id=OTHER_INSTANCE_ID, callback=False))
    assert [n.kind for n in flag.networks] == ["mgmt", "proxy-main"]
    silent = agent.deploy_instance(deploy(callback=False, publishes=False))
    assert [n.kind for n in silent.networks] == ["mgmt"]


def test_a_two_container_deploy_runs_both_main_first_on_a_game_network(agent: FakeAgent) -> None:
    response = agent.deploy_instance(deploy(two=True, callback=False, publishes=False))
    assert [(c.role, c.state) for c in response.containers] == [
        ("main", "running"),
        ("companion", "running"),
    ]
    assert [n.kind for n in response.networks] == ["mgmt", "proxy-companion", "game"]


def test_a_repeated_deploy_converges_and_never_duplicates(agent: FakeAgent) -> None:
    agent.deploy_instance(deploy())
    again = agent.deploy_instance(deploy())
    assert again.already_deployed is True
    state = agent.query_observed_state(QueryObservedStateRequest(instance_ids=None, image_refs=[]))
    assert len(state.instances) == 1


def test_a_deploy_that_differs_from_an_instance_that_has_run_is_a_conflict(
    agent: FakeAgent,
) -> None:
    agent.deploy_instance(deploy())
    with pytest.raises(AgentError) as excinfo:
        agent.deploy_instance(deploy(two=True))
    assert (excinfo.value.status, excinfo.value.code, excinfo.value.transient) == (
        409,
        "instance_conflict",
        False,
    )


def test_a_deploy_never_pulls(agent: FakeAgent) -> None:
    missing = "ghcr.io/grep-the-flag/other@sha256:" + "c" * 64
    with pytest.raises(AgentError) as excinfo:
        agent.deploy_instance(deploy(ref=missing))
    assert (excinfo.value.status, excinfo.value.code) == (422, "image_not_present")
    assert (
        agent.query_observed_state(
            QueryObservedStateRequest(instance_ids=None, image_refs=[missing])
        )
        .images[0]
        .present
        is False
    )


def test_the_observed_state_reports_each_container_and_the_images_asked(agent: FakeAgent) -> None:
    agent.deploy_instance(deploy(two=True))
    unknown = "ghcr.io/grep-the-flag/other@sha256:" + "c" * 64
    state = agent.query_observed_state(
        QueryObservedStateRequest(instance_ids=None, image_refs=[MAIN_REF, unknown])
    )
    assert state.contract_version == 1
    [instance] = state.instances
    assert (instance.instance_id, instance.run_id, instance.minigame_id) == (
        INSTANCE_ID,
        RUN_ID,
        "demo",
    )
    assert [(c.role, c.state, c.health) for c in instance.containers] == [
        ("main", "running", "none"),
        ("companion", "running", "none"),
    ]
    assert instance.containers[0].image_digest == "sha256:" + "a" * 64
    assert [(i.image_ref, i.present, i.digest) for i in state.images] == [
        (MAIN_REF, True, "sha256:" + "a" * 64),
        (unknown, False, None),
    ]


def test_every_requested_image_is_present_only_when_the_fake_is_told_so() -> None:
    ask = QueryObservedStateRequest(instance_ids=None, image_refs=[MAIN_REF])
    strict = FakeAgent().query_observed_state(ask)
    permissive = FakeAgent(all_images_present=True).query_observed_state(ask)
    assert [(i.present, i.digest) for i in strict.images] == [(False, None)]
    assert [(i.present, i.digest) for i in permissive.images] == [(True, "sha256:" + "a" * 64)]


def test_the_observed_state_can_be_narrowed_to_instances(agent: FakeAgent) -> None:
    agent.deploy_instance(deploy())
    agent.deploy_instance(deploy(instance_id=OTHER_INSTANCE_ID))
    both = agent.query_observed_state(QueryObservedStateRequest(instance_ids=None, image_refs=[]))
    one = agent.query_observed_state(
        QueryObservedStateRequest(instance_ids=[OTHER_INSTANCE_ID], image_refs=[])
    )
    unknown = agent.query_observed_state(
        QueryObservedStateRequest(instance_ids=[RUN_ID], image_refs=[])
    )
    assert sorted(i.instance_id for i in both.instances) == sorted([INSTANCE_ID, OTHER_INSTANCE_ID])
    assert [i.instance_id for i in one.instances] == [OTHER_INSTANCE_ID]
    assert unknown.instances == []


def test_a_stopped_instance_stays_and_a_started_one_runs_again(agent: FakeAgent) -> None:
    agent.deploy_instance(deploy(two=True))
    stopped = agent.stop_instance(InstanceRequest(instance_id=INSTANCE_ID))
    # companion first on stop, main first on start
    assert [(c.role, c.state) for c in stopped.containers] == [
        ("companion", "exited"),
        ("main", "exited"),
    ]
    state = agent.query_observed_state(QueryObservedStateRequest(instance_ids=None, image_refs=[]))
    assert [c.state for c in state.instances[0].containers] == ["exited", "exited"]
    started = agent.start_instance(InstanceRequest(instance_id=INSTANCE_ID))
    assert [(c.role, c.state) for c in started.containers] == [
        ("main", "running"),
        ("companion", "running"),
    ]


def test_stopping_an_instance_with_no_objects_is_an_empty_success_and_starting_it_is_not_found(
    agent: FakeAgent,
) -> None:
    assert agent.stop_instance(InstanceRequest(instance_id=INSTANCE_ID)).containers == []
    with pytest.raises(AgentError) as excinfo:
        agent.start_instance(InstanceRequest(instance_id=INSTANCE_ID))
    assert (excinfo.value.status, excinfo.value.code) == (404, "instance_not_found")


def test_removing_an_instance_removes_everything_and_removing_it_again_succeeds(
    agent: FakeAgent,
) -> None:
    deployed = agent.deploy_instance(deploy(two=True))
    removed = agent.remove_instance(InstanceRequest(instance_id=INSTANCE_ID))
    assert removed.already_absent is False
    assert removed.removed.containers == [c.handle for c in deployed.containers]
    assert removed.removed.networks == [n.name for n in deployed.networks]
    assert (
        agent.query_observed_state(
            QueryObservedStateRequest(instance_ids=None, image_refs=[])
        ).instances
        == []
    )
    again = agent.remove_instance(InstanceRequest(instance_id=INSTANCE_ID))
    assert (again.already_absent, again.removed.containers, again.removed.networks) == (
        True,
        [],
        [],
    )


def test_a_pull_adds_an_image_and_a_second_pull_is_a_success_without_one(agent: FakeAgent) -> None:
    ref = "ghcr.io/grep-the-flag/other@sha256:" + "d" * 64
    first = agent.preload_image(PreloadImageRequest(image_ref=ref))
    second = agent.preload_image(PreloadImageRequest(image_ref=ref))
    assert (first.pulled, second.pulled) == (True, False)
    assert first.digest == second.digest == "sha256:" + "d" * 64
    assert (
        agent.query_observed_state(QueryObservedStateRequest(instance_ids=None, image_refs=[ref]))
        .images[0]
        .present
        is True
    )


def test_a_tag_reference_is_not_pinned(agent: FakeAgent) -> None:
    with pytest.raises(AgentError) as excinfo:
        agent.preload_image(PreloadImageRequest(image_ref="ghcr.io/grep-the-flag/other:latest"))
    assert (excinfo.value.status, excinfo.value.code) == (400, "reference_not_pinned")


def test_the_proxy_entrypoints_are_replaced_and_reported(agent: FakeAgent) -> None:
    first = agent.apply_proxy_entrypoints(
        ApplyProxyEntrypointsRequest(run_id=RUN_ID, ports=[20001, 20002])
    )
    same = agent.apply_proxy_entrypoints(
        ApplyProxyEntrypointsRequest(run_id=RUN_ID, ports=[20001, 20002])
    )
    assert (first.recreated, first.configured, first.bound, first.missing) == (
        True,
        [20001, 20002],
        [20001, 20002],
        [],
    )
    assert (same.recreated, same.proxy.healthy) == (False, True)
    state = agent.query_observed_state(QueryObservedStateRequest(instance_ids=None, image_refs=[]))
    assert state.services.proxy.configured_entrypoints == [20001, 20002]


def test_a_changed_entrypoint_set_is_refused_while_an_instance_exists(agent: FakeAgent) -> None:
    agent.apply_proxy_entrypoints(ApplyProxyEntrypointsRequest(run_id=RUN_ID, ports=[20001]))
    agent.deploy_instance(deploy())
    # the same set still verifies
    assert (
        agent.apply_proxy_entrypoints(
            ApplyProxyEntrypointsRequest(run_id=RUN_ID, ports=[20001])
        ).recreated
        is False
    )
    with pytest.raises(AgentError) as excinfo:
        agent.apply_proxy_entrypoints(ApplyProxyEntrypointsRequest(run_id=RUN_ID, ports=[20002]))
    assert (excinfo.value.status, excinfo.value.code) == (409, "instances_present")


def test_a_reserved_port_is_refused(agent: FakeAgent) -> None:
    with pytest.raises(AgentError) as excinfo:
        agent.apply_proxy_entrypoints(ApplyProxyEntrypointsRequest(run_id=RUN_ID, ports=[443]))
    assert (excinfo.value.status, excinfo.value.code) == (400, "port_reserved")


def test_a_port_the_proxy_did_not_bind_is_reported_missing(agent: FakeAgent) -> None:
    agent.script_unbound_ports({20002})
    response = agent.apply_proxy_entrypoints(
        ApplyProxyEntrypointsRequest(run_id=RUN_ID, ports=[20001, 20002])
    )
    assert (response.configured, response.bound, response.missing) == (
        [20001, 20002],
        [20001],
        [20002],
    )


def test_a_scripted_failure_is_raised_once_and_the_command_is_still_recorded(
    agent: FakeAgent,
) -> None:
    error = AgentError(503, "runtime_unavailable", None, transient=True)
    agent.fail_next("remove_instance", error)
    with pytest.raises(AgentError) as excinfo:
        agent.remove_instance(InstanceRequest(instance_id=INSTANCE_ID))
    assert excinfo.value is error
    assert agent.remove_instance(InstanceRequest(instance_id=INSTANCE_ID)).already_absent is True
    assert [name for name, _ in agent.calls] == ["remove_instance", "remove_instance"]


def test_a_scripted_failure_belongs_to_its_command(agent: FakeAgent) -> None:
    agent.fail_next("remove_instance", AgentError(503, "runtime_unavailable", None, transient=True))
    assert agent.stop_instance(InstanceRequest(instance_id=INSTANCE_ID)).containers == []


def test_the_services_and_the_runtime_are_scriptable(agent: FakeAgent) -> None:
    agent.script_callback_ingress(state="exited", health="unhealthy")
    agent.script_runtime(
        driver="swarm", security_options=["name=userns"], container_disk_limit=None
    )
    state = agent.query_observed_state(QueryObservedStateRequest(instance_ids=None, image_refs=[]))
    assert (state.services.callback_ingress.state, state.services.callback_ingress.health) == (
        "exited",
        "unhealthy",
    )
    assert (state.runtime.driver, state.runtime.security_options) == ("swarm", ["name=userns"])
    assert state.runtime.container_disk_limit is None


def test_the_runtime_reports_the_compositions_disk_bound_enforced_unless_scripted(
    agent: FakeAgent,
) -> None:
    # Contract §6 (M3 Task 20, item (h)): as an installation with the composition's bound, on a
    # daemon whose probe saw a quota enforced, so that a test not about the bound sees none of it.
    state = agent.query_observed_state(QueryObservedStateRequest(instance_ids=None, image_refs=[]))
    assert state.runtime.container_disk_limit == ContainerDiskLimit(bytes=1024**3, enforced=True)


def test_a_container_can_be_made_to_exit_and_is_then_reported_so(agent: FakeAgent) -> None:
    agent.deploy_instance(deploy())
    agent.script_container_state(INSTANCE_ID, "main", "exited", exit_code=137)
    container = (
        agent.query_observed_state(QueryObservedStateRequest(instance_ids=None, image_refs=[]))
        .instances[0]
        .containers[0]
    )
    assert (container.state, container.exit_code) == ("exited", 137)


def test_each_network_holds_exactly_the_members_of_section_3_3(agent: FakeAgent) -> None:
    # Per instance: its own containers, and the long-lived peer each network exists for.
    agent.deploy_instance(deploy(two=True))
    [instance] = agent.query_observed_state(
        QueryObservedStateRequest(instance_ids=None, image_refs=[])
    ).instances
    main = "gf-" + INSTANCE_ID.replace("-", "") + "-main"
    companion = "gf-" + INSTANCE_ID.replace("-", "") + "-companion"
    assert {n.kind: sorted(n.members) for n in instance.networks} == {
        "mgmt": sorted([main, "gf-worker"]),
        "callback": sorted([main, "gf-callback-ingress"]),
        "proxy-main": sorted([main, "gf-proxy"]),
        "proxy-companion": sorted([companion, "gf-proxy"]),
        "game": sorted([main, companion]),
    }


def _observed_instances(agent: FakeAgent) -> list[ObservedInstance]:
    return agent.query_observed_state(
        QueryObservedStateRequest(instance_ids=None, image_refs=[])
    ).instances


def test_a_failure_scripted_after_its_effect_leaves_the_effect_in_place(agent: FakeAgent) -> None:
    # Contract §1: a 504 means the outcome is unknown — the runtime call is not cancelled and may
    # complete. The caller reads the observed state to learn which it was.
    deadline = AgentError(504, "deadline_exceeded", None, transient=True)

    agent.fail_next("deploy_instance", deadline, after_effect=True)
    with pytest.raises(AgentError) as raised:
        agent.deploy_instance(deploy())
    assert raised.value is deadline
    assert [i.instance_id for i in _observed_instances(agent)] == [INSTANCE_ID]

    agent.fail_next("remove_instance", deadline, after_effect=True)
    with pytest.raises(AgentError):
        agent.remove_instance(InstanceRequest(instance_id=INSTANCE_ID))
    assert _observed_instances(agent) == []


def test_a_state_scripted_before_the_deploy_takes_effect_after_its_answer(agent: FakeAgent) -> None:
    # A container that came up and then went down: the deploy answers `running` (§5.1 step 8
    # passed), and the observed state shows what became of it.
    agent.script_container_state(INSTANCE_ID, "companion", "exited", exit_code=1)

    response = agent.deploy_instance(deploy(two=True))

    assert [(c.role, c.state) for c in response.containers] == [
        ("main", "running"),
        ("companion", "running"),
    ]
    [instance] = _observed_instances(agent)
    assert [(c.role, c.state, c.exit_code) for c in instance.containers] == [
        ("main", "running", None),
        ("companion", "exited", 1),
    ]


def test_the_proxy_report_is_scriptable(agent: FakeAgent) -> None:
    agent.script_proxy(healthy=False, configured=[9000])

    response = agent.apply_proxy_entrypoints(
        ApplyProxyEntrypointsRequest(run_id=RUN_ID, ports=[9001])
    )

    assert (response.proxy.healthy, response.configured) == (False, [9000])


# ---------------------------------------------------------------- the command hook


def test_a_command_hook_runs_for_every_command_after_it_is_recorded(agent: FakeAgent) -> None:
    seen: list[tuple[str, int]] = []
    agent.on_command(lambda command: seen.append((command, len(agent.calls))))

    agent.deploy_instance(deploy())
    agent.query_observed_state(QueryObservedStateRequest(instance_ids=None, image_refs=[]))

    assert seen == [("deploy_instance", 1), ("query_observed_state", 2)]


def test_a_command_hook_runs_before_a_scripted_failure_is_raised(agent: FakeAgent) -> None:
    seen: list[str] = []
    agent.on_command(seen.append)
    agent.fail_next("remove_instance", AgentError(503, "runtime_unavailable", None, transient=True))

    with pytest.raises(AgentError):
        agent.remove_instance(InstanceRequest(instance_id=INSTANCE_ID))

    assert seen == ["remove_instance"]
