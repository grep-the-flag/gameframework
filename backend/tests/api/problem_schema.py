"""The generated `Problem` component as a validator, for a test that holds a real answer against
the contract (ADR-0004: the schema is the contract; api-surface.md §1, "Errors").

The schema comes from a fresh `create_app()`, as `test_openapi_contract.py` reads it: what is
checked is the application as shipped, not the module-level `app` the other tests mount routes on.
"""

from functools import cache
from typing import Any

from httpx import Response
from jsonschema import Draft202012Validator

from gameframework.api.errors import PROBLEM_CONTENT_TYPE
from gameframework.main import create_app

PROBLEM_REF = "#/components/schemas/Problem"


@cache
def _components() -> dict[str, Any]:
    return create_app().openapi()["components"]


def problem_validator() -> Draft202012Validator:
    """A validator of the `Problem` component, its references resolved inside the same document."""
    return Draft202012Validator({"$ref": PROBLEM_REF, "components": _components()})


def assert_is_a_problem(response: Response, *, status: int, code: str) -> dict[str, Any]:
    """The answer is `status`, carries `code`, is `application/problem+json`, and validates against
    the schema's `Problem`. Returns the body."""
    assert response.status_code == status, response.text
    assert response.headers["content-type"].startswith(PROBLEM_CONTENT_TYPE), response.headers
    body: dict[str, Any] = response.json()
    assert body["code"] == code, body
    problem_validator().validate(body)
    return body
