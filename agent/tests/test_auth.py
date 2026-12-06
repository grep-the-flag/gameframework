import hmac
import logging
from typing import Any

import pytest
from fastapi.testclient import TestClient

from .conftest import (
    AUTH,
    BODIES,
    CONTRACT_COMMANDS,
    SECRET,
    WRONG_SECRET,
    ListAuditSink,
    MakeClient,
    RecordingDriver,
)

# The body of every unauthenticated answer: no `detail`, so nothing says which part was wrong.
UNAUTHENTICATED = {
    "type": "about:blank",
    "title": "Unauthorized",
    "status": 401,
    "code": "unauthenticated",
}


def test_health_needs_no_secret(client: TestClient) -> None:
    assert client.get("/v1/health").json() == {"status": "ok"}
    garbage = {"Authorization": "Bearer not-the-secret"}
    assert client.get("/v1/health", headers=garbage).status_code == 200


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": f"Bearer {WRONG_SECRET}"},
        {"Authorization": f"Bearer {SECRET}x"},
        {"Authorization": f"Bearer {SECRET[:-1]}"},
        {"Authorization": f"Bearer {SECRET.upper()}"},
        {"Authorization": f"Bearer  {SECRET}"},
        {"Authorization": "Bearer "},
        {"Authorization": "Bearer"},
        {"Authorization": SECRET},
        {"Authorization": f"Basic {SECRET}"},
        {"X-Api-Key": SECRET},
        {"Authorization": b"Bearer caf\xe9" + b"x" * 30},
    ],
    ids=[
        "absent",
        "wrong",
        "secret-plus-suffix",
        "secret-minus-last-char",
        "secret-uppercased",
        "two-spaces",
        "empty-token",
        "scheme-only",
        "no-scheme",
        "wrong-scheme",
        "other-header",
        "non-ascii-token",
    ],
)
def test_a_wrong_or_absent_secret_is_answered_401_with_no_detail(
    client: TestClient, driver: RecordingDriver, headers: dict[str, str | bytes]
) -> None:
    response = client.post(
        "/v1/commands/deploy_instance", headers=headers, json=BODIES["deploy_instance"]
    )
    assert response.status_code == 401
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json() == UNAUTHENTICATED
    # RFC 9110: the challenge, bare. No realm and no parameter: nothing is said about why.
    assert response.headers["www-authenticate"] == "Bearer"
    assert driver.calls == []


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/v1/commands/remove_instance"),
        ("POST", "/v1/commands/not_a_command"),
        ("GET", "/v1/commands/remove_instance"),
        ("GET", "/v1/nothing"),
        ("HEAD", "/v1/health"),
        ("POST", "/v1/health"),
    ],
)
def test_every_request_but_get_health_needs_the_secret(
    client: TestClient, method: str, path: str
) -> None:
    # Contract §2.1: every request except GET /v1/health, whether or not a route serves it.
    response = client.request(method, path)
    assert response.status_code == 401


def test_the_right_secret_passes_authentication(client: TestClient) -> None:
    assert client.get("/v1/nothing").status_code == 401
    assert client.get("/v1/nothing", headers=AUTH).status_code == 404


def test_the_scheme_is_matched_case_insensitively_and_only_bearer_passes(
    client: TestClient,
) -> None:
    assert (
        client.get("/v1/nothing", headers={"Authorization": f"bearer {SECRET}"}).status_code == 404
    )
    assert (
        client.get("/v1/nothing", headers={"Authorization": f"Basic {SECRET}"}).status_code == 401
    )


@pytest.mark.parametrize("presented", [SECRET, WRONG_SECRET])
def test_the_secret_is_compared_in_constant_time(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, presented: str
) -> None:
    # Timing cannot be asserted from here; what is bound is that the comparison goes through
    # hmac.compare_digest, on bytes, with the configured secret on one side.
    calls: list[tuple[Any, Any]] = []
    real = hmac.compare_digest

    def spy(a: Any, b: Any) -> bool:
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(hmac, "compare_digest", spy)
    client.get("/v1/nothing", headers={"Authorization": f"Bearer {presented}"})
    assert calls == [(presented.encode(), SECRET.encode())]


def test_the_secret_never_appears_in_any_log_record(
    make_client: MakeClient,
    audit: ListAuditSink,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    caplog.set_level(logging.DEBUG)
    client = make_client()
    client.post("/v1/commands/deploy_instance", json=BODIES["deploy_instance"])
    client.post(
        "/v1/commands/deploy_instance",
        headers={"Authorization": f"Bearer {WRONG_SECRET}"},
        json=BODIES["deploy_instance"],
    )
    for command in CONTRACT_COMMANDS:
        client.post(f"/v1/commands/{command}", headers=AUTH, json=BODIES[command])
    client.post("/v1/commands/unlisted", headers=AUTH, json={})
    assert len(audit.records) > 10  # the requests above did write records
    everything = audit.dumped() + caplog.text + "".join(capsys.readouterr())
    assert SECRET not in everything
    assert WRONG_SECRET not in everything


def test_only_a_401_carries_the_challenge(client: TestClient) -> None:
    for response in (
        client.get("/v1/health"),
        client.get("/v1/nothing", headers=AUTH),
        client.post("/v1/commands/not_a_command", headers=AUTH),
    ):
        assert response.status_code != 401
        assert "www-authenticate" not in response.headers
