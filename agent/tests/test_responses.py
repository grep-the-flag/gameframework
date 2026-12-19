"""The response models of contract §5 and §6, and what the route does with a driver's answer."""

import copy
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, ValidationError

from gfagent.commands import COMMANDS

from .conftest import (
    AUTH,
    BODIES,
    CONTRACT_COMMANDS,
    INSTANCE_ID,
    RESPONSES,
    ListAuditSink,
    RecordingDriver,
)


def _with(command: str, path: str, value: Any) -> dict[str, Any]:
    body = copy.deepcopy(RESPONSES[command])
    *parents, leaf = path.split(".")
    node: Any = body
    for key in parents:
        node = node[int(key)] if isinstance(node, list) else node[key]
    if value is ...:
        del node[leaf]
    else:
        node[leaf] = value
    return body


@pytest.mark.parametrize("command", CONTRACT_COMMANDS)
def test_the_contracts_example_is_a_valid_response(command: str) -> None:
    model = COMMANDS[command].response_model.model_validate(RESPONSES[command])
    # and serializes back to exactly what the contract shows
    assert model.model_dump(mode="json") == RESPONSES[command]


INVALID = [
    ("deploy_instance", "instance_id", ...),
    ("deploy_instance", "already_deployed", ...),
    ("deploy_instance", "already_deployed", "no"),
    ("deploy_instance", "containers", ...),
    ("deploy_instance", "extra", 1),
    ("deploy_instance", "containers.0.role", "sidecar"),
    ("deploy_instance", "containers.0.state", "starting"),
    ("deploy_instance", "containers.0.state", "missing-ish"),
    ("deploy_instance", "containers.0.image_digest", "abc"),
    ("deploy_instance", "containers.0.handle", ...),
    ("deploy_instance", "networks.0.kind", "bridge"),
    ("remove_instance", "already_absent", ...),
    ("remove_instance", "removed.containers", ...),
    ("remove_instance", "removed.extra", 1),
    ("stop_instance", "containers.0.state", "stopping"),
    ("stop_instance", "containers.0.image_digest", "sha256:" + "a" * 64),
    ("start_instance", "containers.0.role", ...),
    ("apply_proxy_entrypoints", "recreated", ...),
    ("apply_proxy_entrypoints", "proxy.healthy", "yes"),
    ("apply_proxy_entrypoints", "proxy.state", "up"),
    ("apply_proxy_entrypoints", "configured", ...),
    ("apply_proxy_entrypoints", "bound", [70000]),
    ("apply_proxy_entrypoints", "missing", ...),
    ("preload_image", "pulled", ...),
    ("preload_image", "digest", "not-a-digest"),
    ("preload_image", "size_bytes", -1),
    ("preload_image", "size_bytes", "1234"),
    ("query_observed_state", "contract_version", 2),
    ("query_observed_state", "contract_version", ...),
    ("query_observed_state", "observed_at", "yesterday"),
    ("query_observed_state", "runtime.driver", "kubernetes"),
    ("query_observed_state", "runtime.security_options", ...),
    ("query_observed_state", "runtime.container_disk_limit", ...),
    ("query_observed_state", "runtime.container_disk_limit", "1g"),
    ("query_observed_state", "runtime.container_disk_limit.bytes", 0),
    ("query_observed_state", "runtime.container_disk_limit.bytes", "1073741824"),
    ("query_observed_state", "runtime.container_disk_limit.bytes", ...),
    ("query_observed_state", "runtime.container_disk_limit.enforced", "yes"),
    ("query_observed_state", "runtime.container_disk_limit.enforced", ...),
    ("query_observed_state", "runtime.container_disk_limit.extra", 1),
    ("query_observed_state", "instances.0.containers.0.state", "stopping"),
    ("query_observed_state", "instances.0.containers.0.health", "ok"),
    ("query_observed_state", "instances.0.containers.0.role", "sidecar"),
    ("query_observed_state", "instances.0.containers.0.oom_killed", ...),
    ("query_observed_state", "instances.0.containers.0.restart_count", -1),
    ("query_observed_state", "instances.0.containers.0.exit_code", "0"),
    ("query_observed_state", "instances.0.containers.0.image_digest", "abc"),
    ("query_observed_state", "instances.0.instance_id", "not-a-uuid"),
    ("query_observed_state", "instances.0.networks.0.kind", "bridge"),
    ("query_observed_state", "instances.0.networks.0.members", ...),
    ("query_observed_state", "images.0.present", ...),
    ("query_observed_state", "images.0.digest", "abc"),
    ("query_observed_state", "services.proxy.state", "up"),
    ("query_observed_state", "services.proxy.health", "ok"),
    ("query_observed_state", "services.proxy.configured_entrypoints", ...),
    ("query_observed_state", "services.proxy.configured_entrypoints", [0]),
    ("query_observed_state", "services.callback_ingress.configured_entrypoints", [80]),
    ("query_observed_state", "services.callback_ingress", ...),
    ("query_observed_state", "extra", 1),
]


@pytest.mark.parametrize(("command", "path", "value"), INVALID)
def test_a_response_that_is_not_the_contracts_is_refused(
    command: str, path: str, value: Any
) -> None:
    with pytest.raises(ValidationError):
        COMMANDS[command].response_model.model_validate(_with(command, path, value))


def test_a_container_that_does_not_exist_is_reported_missing_with_nulls() -> None:
    # Contract §6: a role whose container is absent appears with state "missing".
    model = COMMANDS["query_observed_state"].response_model.model_validate(
        RESPONSES["query_observed_state"]
    )
    companion = model.model_dump(mode="json")["instances"][0]["containers"][1]
    assert (companion["state"], companion["image_digest"], companion["started_at"]) == (
        "missing",
        None,
        None,
    )


def test_a_disk_bound_switched_off_is_reported_as_null() -> None:
    # Contract §6 (M3 Task 20, item (h)): no bound is a null, which the preflight warns of; a
    # bound is its size and whether the agent's start probe saw it enforced.
    body = _with("query_observed_state", "runtime.container_disk_limit", None)
    model = COMMANDS["query_observed_state"].response_model.model_validate(body)
    assert model.model_dump(mode="json")["runtime"]["container_disk_limit"] is None


def test_the_callback_ingress_has_no_entrypoint_field_at_all() -> None:
    # "array of integers or absent": absent, not null, for a service that is not the proxy.
    dumped = (
        COMMANDS["query_observed_state"]
        .response_model.model_validate(RESPONSES["query_observed_state"])
        .model_dump(mode="json")
    )
    assert "configured_entrypoints" not in dumped["services"]["callback_ingress"]
    assert dumped["services"]["proxy"]["configured_entrypoints"] == [20001, 20002]


def test_the_images_of_the_answer_are_the_images_asked_in_the_order_asked() -> None:
    # A shape test only: one entry per image_refs item is the driver's to honour (§6).
    model = COMMANDS["query_observed_state"].response_model.model_validate(
        RESPONSES["query_observed_state"]
    )
    assert [i["present"] for i in model.model_dump(mode="json")["images"]] == [True]


@pytest.mark.parametrize("command", CONTRACT_COMMANDS)
def test_a_driver_that_answers_with_another_commands_model_is_an_internal_error(
    client: TestClient, driver: RecordingDriver, audit: ListAuditSink, command: str
) -> None:
    # What a driver returns is checked against the command's own response model: an answer of
    # the wrong shape is the agent's bug, never served as though it were the contract's.
    wrong: BaseModel = COMMANDS[
        "preload_image" if command != "preload_image" else "remove_instance"
    ].response_model.model_validate(
        RESPONSES["preload_image" if command != "preload_image" else "remove_instance"]
    )

    async def execute(name: str, request: Any) -> BaseModel:
        return wrong

    driver.execute = execute  # type: ignore[method-assign]
    response = client.post(f"/v1/commands/{command}", headers=AUTH, json=BODIES[command])
    assert response.status_code == 500
    assert response.json()["code"] == "internal_error"
    assert INSTANCE_ID not in response.text
    finished = audit.records[-1]
    assert (finished.phase, finished.outcome, finished.status, finished.code) == (
        "finished",
        "error",
        500,
        "internal_error",
    )
