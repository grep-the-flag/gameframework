import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from gfagent.api.errors import ProblemError, problem_response

from .conftest import AUTH, BODIES, ListAuditSink, RecordingDriver


def test_an_unknown_path_is_a_problem_and_is_audited(
    client: TestClient, audit: ListAuditSink
) -> None:
    response = client.get("/v1/nothing", headers=AUTH)
    assert response.status_code == 404
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json() == {
        "type": "about:blank",
        "title": "Not Found",
        "status": 404,
        "code": "route_not_found",
    }
    [record] = audit.records
    assert (record.phase, record.outcome, record.status, record.code) == (
        "refused",
        "refused",
        404,
        "route_not_found",
    )
    assert (record.command, record.authenticated) == (None, True)


def test_a_wrong_method_is_a_problem_with_the_allow_header_and_is_audited(
    client: TestClient, audit: ListAuditSink
) -> None:
    response = client.get("/v1/commands/deploy_instance", headers=AUTH)
    assert response.status_code == 405
    assert response.headers["content-type"] == "application/problem+json"
    assert response.headers["allow"] == "POST"
    assert response.json()["code"] == "method_not_allowed"
    [record] = audit.records
    assert (record.phase, record.status, record.code) == ("refused", 405, "method_not_allowed")


def test_an_unhandled_failure_is_internal_error_with_its_text_logged_and_never_served(
    client: TestClient, driver: RecordingDriver, caplog: pytest.LogCaptureFixture
) -> None:
    driver.raises = RuntimeError("boom-detail")
    response = client.post(
        "/v1/commands/remove_instance",
        headers={**AUTH, "X-Request-ID": "req-500"},
        json=BODIES["remove_instance"],
    )
    assert response.status_code == 500
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json() == {
        "type": "about:blank",
        "title": "Internal Server Error",
        "status": 500,
        "code": "internal_error",
    }
    assert "boom-detail" not in response.text
    assert response.headers["X-Request-ID"] == "req-500"
    assert "boom-detail" in caplog.text
    assert "req-500" in caplog.text


def test_a_problem_the_driver_raises_keeps_its_status_code_and_detail(
    client: TestClient, driver: RecordingDriver
) -> None:
    from gfagent.api.errors import ProblemError

    driver.raises = ProblemError(503, "instance_busy", "instance 3f1a is busy")
    response = client.post(
        "/v1/commands/remove_instance", headers=AUTH, json=BODIES["remove_instance"]
    )
    assert response.status_code == 503
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json() == {
        "type": "about:blank",
        "title": "Service Unavailable",
        "status": 503,
        "code": "instance_busy",
        "detail": "instance 3f1a is busy",
    }


@pytest.mark.parametrize(
    ("status", "code", "phase", "outcome"),
    [
        (400, "invalid_request", "refused", "refused"),
        (401, "invalid_request", "refused", "refused"),
        (413, "invalid_request", "refused", "refused"),
        (418, "invalid_request", "refused", "refused"),
        (500, "internal_error", "finished", "error"),
        (502, "internal_error", "finished", "error"),
        (503, "internal_error", "finished", "error"),
    ],
)
def test_every_http_exception_answers_problem_details_and_is_audited(
    client: TestClient, audit: ListAuditSink, status: int, code: str, phase: str, outcome: str
) -> None:
    # No route of the agent raises one; the framework can, and its default body is not Problem
    # Details. The route is added here to stand in for whatever raises it.
    def raiser() -> None:
        raise HTTPException(status_code=status, detail="framework-detail", headers={"X-Kept": "1"})

    client.app.add_api_route("/v1/raises", raiser)  # type: ignore[attr-defined]
    response = client.get("/v1/raises", headers=AUTH)
    assert response.status_code == status
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["code"] == code
    assert response.json()["status"] == status
    assert "framework-detail" not in response.text
    assert response.headers["x-kept"] == "1"
    [record] = audit.records
    assert (record.phase, record.outcome, record.status, record.code) == (
        phase,
        outcome,
        status,
        code,
    )
    assert (record.command, record.authenticated) == (None, True)


def test_a_problem_carries_its_extension_members_beside_the_standard_ones(
    client: TestClient, driver: RecordingDriver
) -> None:
    driver.raises = ProblemError(
        503,
        "cleanup_incomplete",
        "a rollback could not finish",
        extensions={"leftovers": ["gf-mgmt-a", "gf-game-a"]},
    )
    response = client.post(
        "/v1/commands/remove_instance", headers=AUTH, json=BODIES["remove_instance"]
    )
    assert response.status_code == 503
    assert response.json() == {
        "type": "about:blank",
        "title": "Service Unavailable",
        "status": 503,
        "code": "cleanup_incomplete",
        "detail": "a rollback could not finish",
        "leftovers": ["gf-mgmt-a", "gf-game-a"],
    }


@pytest.mark.parametrize("reserved", ["type", "title", "status", "code", "detail"])
def test_an_extension_member_may_not_take_the_name_of_a_standard_one(reserved: str) -> None:
    # The reserved names are defended where the members merge, with a raise: a caller's key that
    # replaced `status` would serve 409 as "paused" with no error anywhere.
    with pytest.raises(ValueError, match=reserved):
        problem_response(status=503, code="x", detail="d", extensions={reserved: "other"})


def test_a_problem_carries_the_headers_it_names(
    client: TestClient, driver: RecordingDriver
) -> None:
    driver.raises = ProblemError(503, "instance_busy", headers={"Retry-After": "1"})
    response = client.post(
        "/v1/commands/remove_instance", headers=AUTH, json=BODIES["remove_instance"]
    )
    assert (response.status_code, response.json()["code"]) == (503, "instance_busy")
    assert response.headers["retry-after"] == "1"
