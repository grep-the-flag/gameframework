"""The frontend's Node major, held in one place (M4-Task-Plan.md Task 1, Q22).

A Node major is named in the image the frontend builds and develops in, in every `setup-node`
step of CI, in the README's instruction to a developer, in the major of `@types/node` and in the
`engines` the manifest declares. Dependabot proposed the Dockerfile's bump alone once, which would
build the image on one major and test it on another; this module reads each of those places and
asserts that they name one.

The module reads files only: it needs no daemon and no Node, and runs in backend-test.

Each reader fails with a message that names the place when the place is missing or unreadable, so
a place cannot drop out of the comparison by being deleted, and a failure shows which place
disagrees.
"""

import json
import re
from pathlib import Path
from typing import Any

import yaml

from .compose_cli import REPO

FRONTEND = REPO / "frontend"
DOCKERFILE = FRONTEND / "Dockerfile"
MANIFEST = FRONTEND / "package.json"
LOCK_FILE = FRONTEND / "package-lock.json"
WORKFLOWS = REPO / ".github" / "workflows"
READMES = (REPO / "README.md", FRONTEND / "README.md")

# The three jobs of M1 Task 6 Step 9. Each must install Node through the setup action: a job
# removed or renamed would otherwise leave the comparison with fewer places and still agree.
CI_FRONTEND_JOBS = (
    "ci.yml::frontend-lint",
    "ci.yml::frontend-test",
    "ci.yml::frontend-typecheck",
)

DOCKERFILE_NODE = re.compile(
    r"^FROM node:(?P<major>\d+)(?:[.\w-]*)@sha256:[0-9a-f]{64}(?: AS \w+)?$"
)
README_NODE = re.compile(r"\bNode (?P<major>\d+)\b")
# `engines.node` names the one major and nothing wider: a caret range admits every release of it.
ENGINES_NODE = re.compile(r"^\^(?P<major>\d+)$")
TYPES_NODE_RANGE = re.compile(r"^\^(?P<major>\d+)\.\d+\.\d+$")
SETUP_NODE_VERSION = re.compile(r"^(?P<major>\d+)(?:\.[\dx]+)*$")


def _json(path: Path) -> dict[str, Any]:
    document: dict[str, Any] = json.loads(path.read_text())
    return document


def dockerfile_major() -> int:
    """The major of the one `FROM node:` line, which must be pinned by digest."""
    lines = [line for line in DOCKERFILE.read_text().splitlines() if line.startswith("FROM node:")]
    assert len(lines) == 1, f"{DOCKERFILE} must have exactly one FROM node: line, has {lines!r}"
    match = DOCKERFILE_NODE.match(lines[0])
    assert match, f"{DOCKERFILE}: the node image is not '<major>...@sha256:<digest>': {lines[0]!r}"
    return int(match["major"])


def workflow_majors() -> dict[str, int]:
    """Every `actions/setup-node` step of every workflow: `file::job` -> the major it installs."""
    majors: dict[str, int] = {}
    for workflow in sorted(WORKFLOWS.glob("*.yml")):
        document = yaml.safe_load(workflow.read_text())
        for job_name, job in (document.get("jobs") or {}).items():
            for step in job.get("steps") or []:
                if not str(step.get("uses", "")).startswith("actions/setup-node@"):
                    continue
                key = f"{workflow.name}::{job_name}"
                version = (step.get("with") or {}).get("node-version")
                assert version is not None, f"{key}: setup-node names no node-version"
                match = SETUP_NODE_VERSION.match(str(version))
                assert match, f"{key}: node-version {version!r} does not start with a major"
                assert key not in majors, f"{key}: more than one setup-node step"
                majors[key] = int(match["major"])
    return majors


def readme_majors(readmes: tuple[Path, ...] = READMES) -> dict[str, int]:
    """Every 'Node <major>' a README states, as `file:line` -> major."""
    majors: dict[str, int] = {}
    for readme in readmes:
        place = readme.relative_to(REPO) if readme.is_relative_to(REPO) else readme.name
        for number, line in enumerate(readme.read_text().splitlines(), start=1):
            for index, match in enumerate(README_NODE.finditer(line), start=1):
                majors[f"{place}:{number}#{index}"] = int(match["major"])
    return majors


def types_node_major() -> int:
    """The major of the `@types/node` range the manifest asks for."""
    spec = _json(MANIFEST).get("devDependencies", {}).get("@types/node")
    assert spec is not None, f"{MANIFEST}: no @types/node in devDependencies"
    match = TYPES_NODE_RANGE.match(spec)
    assert match, f"{MANIFEST}: @types/node range {spec!r} is not '^<major>.<minor>.<patch>'"
    return int(match["major"])


def engines_major() -> int:
    """The major the manifest's `engines.node` names."""
    spec = _json(MANIFEST).get("engines", {}).get("node")
    assert spec is not None, f"{MANIFEST}: no engines.node"
    match = ENGINES_NODE.match(spec)
    assert match, f"{MANIFEST}: engines.node {spec!r} is not '^<major>'"
    return int(match["major"])


def test_one_node_major_everywhere() -> None:
    """The image, the three CI jobs, the README and `@types/node` name one major (Q22)."""
    workflows = workflow_majors()
    missing = [job for job in CI_FRONTEND_JOBS if job not in workflows]
    assert not missing, f"no setup-node step in {missing}"
    readmes = readme_majors()
    assert any(place.startswith("README.md:") for place in readmes), (
        "the root README names no Node major"
    )

    named: dict[str, int] = {
        "frontend/Dockerfile": dockerfile_major(),
        **{f".github/workflows/{job}": major for job, major in workflows.items()},
        **readmes,
        "frontend/package.json @types/node": types_node_major(),
    }
    assert len(set(named.values())) == 1, f"the places disagree on the Node major: {named}"


def test_engines_name_the_image_major() -> None:
    """The manifest declares the major the image runs, so `npm` refuses another."""
    assert engines_major() == dockerfile_major()


def test_lock_file_carries_the_manifest_declarations() -> None:
    """The lock file's root entry repeats `engines`, and it resolves `@types/node` at the major."""
    manifest, lock = _json(MANIFEST), _json(LOCK_FILE)
    root = lock["packages"][""]
    assert root.get("engines") == manifest.get("engines"), (
        "package-lock.json's root entry does not repeat the manifest's engines; "
        "it was not rewritten by npm after the manifest changed"
    )
    resolved = lock["packages"]["node_modules/@types/node"]["version"]
    assert int(resolved.split(".")[0]) == types_node_major(), (
        f"package-lock.json resolves @types/node {resolved}, "
        f"the manifest asks for major {types_node_major()}"
    )


def test_readme_majors_keeps_every_major_of_a_line(tmp_path: Path) -> None:
    """Two majors on one line are two places, so a disagreement within a line is seen."""
    readme = tmp_path / "README.md"
    readme.write_text("Runs on Node 22, or on Node 26.\n")
    assert sorted(readme_majors((readme,)).values()) == [22, 26]
