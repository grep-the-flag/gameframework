"""The generated OpenAPI schema is the response contract (ADR-0004).

Every operation's success (2xx) response must carry a schema that references a
component model (`$ref`), either directly or as the `items` of an array — a
list of one model is typed. A route that returns a bare `dict` is documented
as the empty object — `{"type": "object", "additionalProperties": true}` —
which tells a client nothing, and a field dropped from the body tomorrow would
not change the schema, so nothing would notice. A schema with no `$ref` at the
top or as the array's items is an offender.

The route list is read from the application's own schema, not held here: a
route added tomorrow is walked without this file being touched, and an
untyped one fails at write time. The schema comes from a fresh `create_app()`
rather than the module-level `app` the other tests share and mount their own
temporary routes on, so what is walked is the application as shipped and the
result does not depend on which tests ran before this one. A response that
declares no body at all is reported the same way as an untyped one; no route
answers one today, and giving it a different treatment is a decision for
whoever adds the first.
"""

import copy
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from gameframework.api.errors import PROBLEM_CODES, PROBLEM_CONTENT_TYPE
from gameframework.main import create_app

from .problem_schema import PROBLEM_REF, problem_validator

_HTTP_METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}

_BACKEND = Path(__file__).resolve().parents[2]
_COMMITTED_SCHEMA = _BACKEND.parent / "frontend" / "src" / "api" / "openapi.json"
_REWRITE_COMMAND = "cd backend && uv run python -m tests.tools.dump_openapi --write"


def _success_responses(spec: dict[str, Any]) -> list[tuple[str, str, str, dict[str, Any]]]:
    """Every 2xx response of every operation, as (METHOD, path, status, response)."""
    found: list[tuple[str, str, str, dict[str, Any]]] = []
    for path, item in spec["paths"].items():
        for method, operation in item.items():
            if method not in _HTTP_METHODS:
                continue
            for status, response in operation["responses"].items():
                if status.startswith("2"):
                    found.append((method.upper(), path, status, response))
    return found


def _references_a_model(schema: dict[str, Any]) -> bool:
    if "$ref" in schema:
        return True
    return schema.get("type") == "array" and "$ref" in schema.get("items", {})


def test_every_success_response_references_a_component_model() -> None:
    spec = create_app().openapi()
    operations = [
        (method.upper(), path)
        for path, item in spec["paths"].items()
        for method in item
        if method in _HTTP_METHODS
    ]
    # A walk that finds nothing would pass vacuously.
    assert operations, "the application's OpenAPI schema declares no operations"

    successes = _success_responses(spec)
    covered = {(method, path) for method, path, _, _ in successes}
    offenders: list[str] = [
        f"{method} {path}: declares no success response"
        for method, path in operations
        if (method, path) not in covered
    ]
    for method, path, status, response in successes:
        content = response.get("content")
        if not content:
            offenders.append(f"{method} {path} -> {status}: success response has no body")
            continue
        for media_type, body in content.items():
            if not _references_a_model(body.get("schema", {})):
                offenders.append(
                    f"{method} {path} -> {status} ({media_type}): "
                    f"schema is not a component reference: {body.get('schema')}"
                )

    assert not offenders, (
        f"{len(offenders)} of {len(operations)} operations have no response model:\n"
        + "\n".join(offenders)
    )


@pytest.mark.parametrize("path", ["/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"])
def test_no_documentation_or_schema_route_is_served(client: TestClient, path: str) -> None:
    """M3 Task 20, O-a-1: the application serves no interactive documentation and no schema route,
    in any composition. The contract above reads the schema from the application object, which
    stays: nothing reads it over HTTP. Asked of the application every route test is asked of, by
    the shared client."""
    # The control: the schema is still there to be read from the object the client serves.
    assert client.app.openapi()["paths"]  # type: ignore[attr-defined]

    response = client.get(path)

    assert response.status_code == 404, response.text


@pytest.mark.parametrize(
    ("schema", "typed"),
    [
        ({"$ref": "#/components/schemas/UserOut"}, True),
        ({"type": "array", "items": {"$ref": "#/components/schemas/UserOut"}}, True),
        ({"type": "array", "items": {"type": "object", "additionalProperties": True}}, False),
        ({"type": "array", "items": {}}, False),
        ({"type": "object", "additionalProperties": True}, False),
        ({}, False),
    ],
)
def test_a_list_of_one_model_is_typed_and_nothing_untyped_is(
    schema: dict[str, Any], typed: bool
) -> None:
    """The rule the walk applies, held apart from the application: no route
    answers a bare array today (lists are `items` envelopes), so the walk
    alone never exercises the array branch."""
    assert _references_a_model(schema) is typed


# --------------------------------------------------------------------------
# The error side of the contract (M4 Task 6, Q8): every operation declares its failure answer
# --------------------------------------------------------------------------


def _operations(spec: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    return [
        (method.upper(), path, operation)
        for path, item in spec["paths"].items()
        for method, operation in item.items()
        if method in _HTTP_METHODS
    ]


def _error_schema_offenders(spec: dict[str, Any]) -> list[str]:
    """Every response that is not a success must carry, as `application/problem+json`, the schema
    that is the reference to `Problem` and nothing else: an empty schema, an inline object or the
    framework's own validation error all tell a client nothing a fresh dump would notice."""
    offenders: list[str] = []
    for method, path, operation in _operations(spec):
        for status, response in operation["responses"].items():
            if status.startswith("2"):
                continue
            schema = response.get("content", {}).get(PROBLEM_CONTENT_TYPE, {}).get("schema")
            if schema != {"$ref": PROBLEM_REF}:
                offenders.append(f"{method} {path} -> {status}: error schema is {schema}")
    return offenders


def test_every_operation_declares_the_problem_response() -> None:
    spec = create_app().openapi()
    operations = _operations(spec)
    assert operations, "the application's OpenAPI schema declares no operations"

    offenders: list[str] = []
    for method, path, operation in operations:
        default = operation["responses"].get("default")
        if default is None:
            offenders.append(f"{method} {path}: declares no `default` error response")
        elif set(default.get("content", {})) != {PROBLEM_CONTENT_TYPE}:
            offenders.append(
                f"{method} {path}: `default` is not exactly {PROBLEM_CONTENT_TYPE}: "
                f"{sorted(default.get('content', {}))}"
            )

    assert not offenders, "\n".join(offenders)


def test_no_operation_references_the_default_validation_error() -> None:
    """FastAPI adds a `422` answering `HTTPValidationError` to every operation that has a body or
    parameters, unless the operation declares an error answer of its own: the answer the contract
    gives the client for a request the framework refuses is `request_invalid`, a Problem."""
    spec = create_app().openapi()

    assert "HTTPValidationError" not in json.dumps(spec)
    assert "ValidationError" not in spec["components"]["schemas"]


def test_an_error_response_with_an_empty_schema_is_refused() -> None:
    """The control first: the check refuses an error answer whose schema is empty, which the
    success-only walk above passes (the Backlog's finding). Then the application is held to it."""
    spec = create_app().openapi()
    mutated = copy.deepcopy(spec)
    method, path, operation = _operations(mutated)[0]
    operation["responses"]["default"] = {
        "description": "x",
        "content": {PROBLEM_CONTENT_TYPE: {"schema": {}}},
    }
    assert [f"{method} {path} -> default: error schema is {{}}"] == _error_schema_offenders(mutated)

    assert _error_schema_offenders(spec) == []


def test_problem_code_enumerates_the_vocabulary() -> None:
    schemas = create_app().openapi()["components"]["schemas"]

    assert schemas["Problem"]["properties"]["code"] == {"$ref": "#/components/schemas/ProblemCode"}
    code = schemas["ProblemCode"]
    assert code["type"] == "string"
    assert len(code["enum"]) == len(set(code["enum"])) == 63
    assert set(code["enum"]) == PROBLEM_CODES


def test_the_problem_component_has_the_shape_the_client_is_generated_from() -> None:
    """Checked in the schema itself, apart from any answer a route gives: an answer that happens to
    carry every member would pass a schema that no longer required them (PLAN-003, PLAN-012)."""
    schemas = create_app().openapi()["components"]["schemas"]
    problem, entry = schemas["Problem"], schemas["ProblemField"]

    assert set(problem["required"]) == {"type", "title", "status", "code", "request_id"}
    assert set(problem["properties"]) == {
        "type",
        "title",
        "status",
        "code",
        "request_id",
        "detail",
        "fields",
    }
    # An extension member is allowed, and an absent optional member is absent, never null.
    assert problem.get("additionalProperties") is not False
    assert problem["properties"]["detail"]["type"] == "string"
    assert "anyOf" not in problem["properties"]["detail"]
    assert problem["properties"]["fields"] == {
        "type": "array",
        "items": {"$ref": "#/components/schemas/ProblemField"},
        "title": problem["properties"]["fields"]["title"],
    }
    assert set(entry["required"]) == {"field", "message"}
    assert {name: entry["properties"][name]["type"] for name in entry["properties"]} == {
        "field": "string",
        "message": "string",
    }


def _valid_problem() -> dict[str, Any]:
    return {
        "type": "about:blank",
        "title": "Conflict",
        "status": 409,
        "code": "roster_frozen",
        "request_id": "5e3c1f0e-1d1b-4c2e-8a52-0d9d6e3a7a11",
    }


def test_the_problem_component_accepts_what_it_describes() -> None:
    validator = problem_validator()

    validator.validate(_valid_problem())  # no `detail`, no `fields`
    validator.validate({**_valid_problem(), "detail": "English prose"})
    validator.validate(
        {**_valid_problem(), "fields": [{"field": "body.name", "message": "Field required"}]}
    )
    validator.validate({**_valid_problem(), "run_status": "paused"})  # an extension member


@pytest.mark.parametrize("member", ["type", "title", "status", "code", "request_id"])
def test_a_problem_without_a_mandatory_member_is_refused(member: str) -> None:
    body = _valid_problem()
    del body[member]

    assert not problem_validator().is_valid(body)


@pytest.mark.parametrize(
    "change",
    [
        {"code": "not_a_listed_code"},
        {"detail": None},
        {"fields": None},
        {"fields": ["body.name"]},
        {"fields": [{"message": "Field required"}]},
        {"fields": [{"field": "body.name"}]},
        {"fields": [{"field": "body.name", "message": 3}]},
        {"fields": [{"field": 3, "message": "Field required"}]},
        {"status": "409"},
    ],
    ids=[
        "code-outside-the-enum",
        "null-detail",
        "null-fields",
        "fields-as-a-string-list",
        "entry-without-field",
        "entry-without-message",
        "message-not-a-string",
        "field-not-a-string",
        "status-as-a-string",
    ],
)
def test_a_malformed_problem_is_refused(change: dict[str, Any]) -> None:
    assert not problem_validator().is_valid({**_valid_problem(), **change})


def test_the_committed_schema_is_current() -> None:
    """`frontend/src/api/openapi.json` is the copy the client's types are generated from. It is
    equal to what the application publishes now, or the types describe a server that is gone."""
    assert _COMMITTED_SCHEMA.is_file(), f"absent: rewrite it with `{_REWRITE_COMMAND}`"

    committed = json.loads(_COMMITTED_SCHEMA.read_text())

    assert committed == create_app().openapi(), f"stale: rewrite it with `{_REWRITE_COMMAND}`"


def test_the_dump_command_runs_without_the_test_configuration() -> None:
    """The command the test above names, run as a person runs it: in a process that holds none of
    the settings `conftest.py` supplies, and which it must not need a deployment's secrets for."""
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("GF_") and name != "PYTHONOPTIMIZE"
    }

    done = subprocess.run(
        [sys.executable, "-m", "tests.tools.dump_openapi"],
        capture_output=True,
        text=True,
        check=False,
        cwd=_BACKEND,
        env=environment,
    )

    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == create_app().openapi()
