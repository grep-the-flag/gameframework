import pytest
from fastapi.testclient import TestClient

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
