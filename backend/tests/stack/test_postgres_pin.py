"""CI's tests and the stack run one PostgreSQL image (M5-Task-Plan.md Task 1, Q24).

`compose.yaml`'s `db` and the service container of CI's `backend-test-shard` each pin the image by
digest. Dependabot watches the compose file alone, so its bump left the tests on an older release
than the one the stack ships. This module reads both references and asserts that they are one: the
next such bump stays red until the workflow's line moves in the same pull request.

The module reads files only: it needs no daemon, and runs in backend-test.
"""

from pathlib import Path

import pytest
import yaml

from .compose_cli import COMPOSE_FILE, REPO

CI = REPO / ".github" / "workflows" / "ci.yml"


def assert_one_postgres(compose: Path, workflow: Path) -> None:
    """The stack's database and CI's service name one image reference, tag and digest."""
    services = yaml.safe_load(compose.read_text())["services"]
    jobs = yaml.safe_load(workflow.read_text())["jobs"]
    named = {
        "compose.yaml db": services["db"]["image"],
        "ci.yml backend-test-shard": jobs["backend-test-shard"]["services"]["postgres"]["image"],
    }
    assert len(set(named.values())) == 1, f"CI and the stack name two PostgreSQL images: {named}"


def test_ci_and_stack_run_one_postgres() -> None:
    assert_one_postgres(COMPOSE_FILE, CI)


def test_two_other_references_fail_the_same_way(tmp_path: Path) -> None:
    """The verdict comes from the files it is given, not from the two this repository holds."""
    stack, ci = (f"postgres:17-alpine@sha256:{digit * 64}" for digit in "ab")
    compose = tmp_path / "compose.yaml"
    compose.write_text(yaml.safe_dump({"services": {"db": {"image": stack}}}))
    workflow = tmp_path / "ci.yml"
    job = {"services": {"postgres": {"image": ci}}}
    workflow.write_text(yaml.safe_dump({"jobs": {"backend-test-shard": job}}))

    with pytest.raises(AssertionError, match="two PostgreSQL images") as refusal:
        assert_one_postgres(compose, workflow)

    assert stack in str(refusal.value) and ci in str(refusal.value)
