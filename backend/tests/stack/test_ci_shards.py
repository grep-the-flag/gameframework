"""CI runs `browser`, `integration` and `backend-test` as shards (.github/workflows/ci.yml). Each
shard names its test modules, so a module added later and named by none would never run there. This
module asks pytest which modules each suite collects and holds the shard lists to exactly those,
each once.

It also holds what makes the job of each suite's name, a required check, a gate over its shards, and
the coverage threshold that moved from one pytest run to the shards' data together.

The module reads files and collects tests: it needs no daemon, and runs in backend-test.
"""

import re
import shlex
import subprocess
import sys
import tomllib
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
import yaml

from .compose_cli import REPO

BACKEND = REPO / "backend"
CI = REPO / ".github" / "workflows" / "ci.yml"
SUITES = ("backend-test", "integration", "browser")
MODULES = "${{ matrix.modules }}"


def _job(name: str) -> dict[str, Any]:
    jobs: dict[str, Any] = yaml.safe_load(CI.read_text())["jobs"]
    assert name in jobs, f"ci.yml has no job {name!r}"
    return jobs[name]


def _listed(suite: str) -> list[str]:
    """Every module the suite's shards name, a module named twice twice."""
    include: list[dict[str, Any]] = _job(f"{suite}-shard")["strategy"]["matrix"]["include"]
    return [module for shard in include for module in str(shard["modules"]).split()]


def _pytest_run(suite: str) -> str:
    """The one command of the suite's shards that runs their modules."""
    steps: list[dict[str, Any]] = _job(f"{suite}-shard")["steps"]
    runs = [str(step["run"]) for step in steps if "uv run pytest" in str(step.get("run", ""))]
    assert len(runs) == 1, f"{suite}-shard must run pytest in one step, has {runs}"
    assert MODULES in runs[0], f"{suite}-shard does not run its modules: {runs[0]!r}"
    return runs[0]


def _collected(suite: str) -> set[str]:
    """The modules the suite collects a test of, by the shards' own `-m`; without one, by what
    `addopts` leaves."""
    words = shlex.split(_pytest_run(suite).replace(MODULES, ""))
    marker = words[words.index("-m") :][:2] if "-m" in words else []
    command = [sys.executable, "-m", "pytest", "--collect-only", "-q", "--no-cov"]
    run = subprocess.run(
        [*command, "-p", "no:cacheprovider", *marker],
        cwd=BACKEND,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    modules = {line.split("::")[0] for line in run.stdout.splitlines() if "::" in line}
    assert modules, f"{suite}: pytest collected nothing:\n{run.stdout}"
    return modules


@pytest.mark.parametrize("suite", SUITES)
def test_every_module_of_a_suite_is_in_exactly_one_shard(suite: str) -> None:
    listed = Counter(_listed(suite))
    in_suite = _collected(suite)
    twice = sorted(module for module, count in listed.items() if count > 1)
    assert not twice, f"{suite}: in more than one shard: {twice}"
    unplaced = sorted(in_suite - set(listed))
    assert not unplaced, f"{suite}: in no shard in ci.yml, so CI would not run it: {unplaced}"
    foreign = sorted(set(listed) - in_suite)
    assert not foreign, f"{suite}: in a shard, but the suite collects no test of it: {foreign}"


@pytest.mark.parametrize("suite", SUITES)
def test_the_suites_name_passes_only_when_every_shard_passed(suite: str) -> None:
    job = _job(suite)
    shard = f"{suite}-shard"
    assert job["needs"] == [shard]
    # Without it a failed shard skips this job, and a skipped required check counts as passed.
    assert job.get("if") == "always()"
    first: dict[str, Any] = job["steps"][0]
    assert first["env"] == {"SHARDS": f"${{{{ needs.{shard}.result }}}}"}
    assert first["run"] == 'test "$SHARDS" = success'
    # A step that a condition skips, or whose failure is let through, checks nothing.
    assert "continue-on-error" not in job
    for step in job["steps"]:
        assert not {"if", "continue-on-error"} & set(step), f"{suite}: may not check: {step}"
    # One failing shard must not cancel the others: their tests would not have run.
    assert _job(shard)["strategy"]["fail-fast"] is False


def test_this_module_also_runs_beside_the_shards() -> None:
    """A shard's list is all that runs this module there, so dropping its entry would drop the
    checks with it. `backend-test` runs it by name as well."""
    runs = [str(step.get("run", "")) for step in _job("backend-test")["steps"]]
    module = Path(__file__).relative_to(BACKEND).as_posix()
    assert f"uv run pytest {module} --no-cov" in runs


def _step(steps: list[dict[str, Any]], action: str) -> tuple[int, dict[str, Any]]:
    found = [(n, s) for n, s in enumerate(steps) if str(s.get("uses", "")).startswith(f"{action}@")]
    assert len(found) == 1, f"expected one {action} step, has {len(found)}"
    return found[0]


@pytest.mark.parametrize(
    ("suite", "artifact", "evidence"),
    [
        ("backend-test", "coverage-backend-", ".coverage.shard-"),
        ("integration", "passed-integration-", "passed/integration-"),
        ("browser", "passed-browser-", "passed/browser-"),
    ],
)
def test_the_suites_name_asks_each_shard_for_what_it_left(
    suite: str, artifact: str, evidence: str
) -> None:
    """`needs.<job>.result` has been reported to read `success` while a leg of the matrix never ran
    (GitHub community discussion 211624), so the gate also asks each shard for what it leaves once
    its tests passed."""
    shard_job = _job(f"{suite}-shard")
    ids = ",".join(str(entry["shard"]) for entry in shard_job["strategy"]["matrix"]["include"])
    steps: list[dict[str, Any]] = shard_job["steps"]
    ran = next(n for n, step in enumerate(steps) if MODULES in str(step.get("run", "")))
    left, upload = _step(steps, "actions/upload-artifact")
    # A step without a condition of its own runs only when those before it succeeded.
    assert left > ran and "if" not in upload and "continue-on-error" not in steps[ran]
    assert upload["with"]["name"] == artifact + "${{ matrix.shard }}"
    gate: list[dict[str, Any]] = _job(suite)["steps"]
    fetched, download = _step(gate, "actions/download-artifact")
    assert download["with"]["pattern"] == f"{artifact}*"
    asked = f"ls {evidence}{{{ids}}}"
    assert any(str(step.get("run", "")) == asked for step in gate[fetched:]), (
        f"{suite} does not ask every shard for its evidence with `{asked}`"
    )


def test_the_coverage_gate_is_over_the_shards_together() -> None:
    """No shard covers the package alone, so the threshold of `addopts` is applied to their data
    combined."""
    project = tomllib.loads((BACKEND / "pyproject.toml").read_text())
    addopts: str = project["tool"]["pytest"]["ini_options"]["addopts"]
    threshold = re.search(r"--cov-fail-under=(\d+)", addopts)
    assert threshold, f"addopts names no coverage threshold: {addopts!r}"
    assert "--cov-fail-under=0" in _pytest_run("backend-test")
    runs = [str(step.get("run", "")) for step in _job("backend-test")["steps"]]
    report = f"coverage report --show-missing --fail-under={threshold[1]}"
    assert any("coverage combine" in run and report in run for run in runs), (
        f"backend-test does not combine the shards' data and run `{report}`: {runs}"
    )
