"""Clearing up behind a run that did not come to its end, and telling what happened in it.

A run that failed leaves its games on the daemon: the orchestrator agent made them, so they do not
go with the stack, and the next run could not begin beside them. The order is what makes clearing up
complete. The worker is stopped first, because it may still be deploying. Then the agent removes the
instances, while it is there. Then the stack goes, and only when nobody is left who could create
anything does plain `docker` take what remains.

It takes what the test made and nothing else. Somebody else's stack may have come up beside this one
since the test looked, so plain `docker` removes only what carries the id of a run this test
created: as the route answered it, or as this stack's own database names it. The rest is named and
left, and whoever runs the next test finds it named there again. It takes nothing while the stack is
not confirmed down, because somebody there may still be creating.

What it prints is for whoever reads why the run failed, not for reading keys and flags.

No step is said to be done that was not, and none keeps the next from being tried. No row is
written: the database goes with the stack. A run that came to its end needs none of this, and has
shown before that nothing was left."""

import re
import subprocess
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass

from ..harness import Stack, docker, remove_instances, sql
from .look import objects

# No removal begins after this, counted from the start of the clearing up: as long as a deploy under
# way may hold its instance (orchestrator-agent-contract.md §5.1: 120 s). One that has begun gets
# the time the contract gives its caller, so the clearing up is over within 225 s.
REMOVING_SECONDS = 150
# For each question before the removals, which must not use their time up.
ASKING_SECONDS = 30
# A private key, whole or one line of it, and a flag (SDK contract §5.2: 32 characters of base32).
SECRETS = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
    r"|(?=[A-Za-z0-9+/]*[a-z])(?=[A-Za-z0-9+/]*[A-Z])[A-Za-z0-9+/]{40,}={0,2}"
    r"|(?<![A-Z2-7])[A-Z2-7]{32}(?![A-Z2-7])",
    re.DOTALL,
)
LOG_LINES = "60"
# What asking for a container, or the daemon for anything, may end in.
FAILED = (subprocess.SubprocessError, OSError, KeyError, ValueError)


def last_words(stack: Stack, runs: set[str]) -> list[str]:
    """The end of the log of everybody who may know why: the stack's services and the games of this
    test's runs, nobody else's. A container that is not there, because the run never got so far or
    had already ended, is named and no more. `runs` gets the runs the stack's database names."""
    said: list[str] = []
    containers: dict[str, str | None] = {"worker": None, "backend": None}
    try:
        _runs_named_by(stack, runs)
    except FAILED:
        pass  # the runs the routes answered are known all the same
    try:
        for found in objects():
            if found.kind == "container" and found.run in runs:
                containers[f"{found.game} ({found.id[:12]})"] = found.id
    except FAILED as error:
        said.append(f"--- the games: not known, {error}")
    for name, container in containers.items():
        try:
            target = container or stack.container(name, timeout=ASKING_SECONDS)
            log = docker("logs", "--tail", LOG_LINES, target, timeout=30)
            said.append(f"--- {name}\n{SECRETS.sub('<removed>', log.stdout + log.stderr)}")
        except FAILED:
            said.append(f"--- {name}: no log")
    return said


def clear(stack: Stack, runs: set[str], unconfirmed: dict[str, str] | None = None) -> list[str]:
    """Every instance of this stack, removed through the agent. Answers what was done. `runs` gets
    the runs the stack's database names, while it is there to ask, and `unconfirmed` the instances
    the agent did not confirm, each with its answer."""
    began = time.monotonic()
    said = [_stop_the_worker(stack)]
    try:
        _runs_named_by(stack, runs)
        # From the preflight on there is a row, before there is a container.
        instances = sql(
            stack,
            "select id from minigame_instance order by id",
            read_only=True,
            timeout=ASKING_SECONDS,
        ).split()
    except FAILED:
        return [*said, "the database did not say which instances there were"]
    left = REMOVING_SECONDS - (time.monotonic() - began)
    open_still = remove_instances(stack, instances, seconds=left)
    if unconfirmed is not None:
        unconfirmed.update(open_still)
    for instance in instances:
        if instance in open_still:
            said.append(f"instance {instance}: not confirmed, {open_still[instance]}")
        else:
            said.append(f"instance {instance}: removed by the agent")
    return said


def _runs_named_by(stack: Stack, runs: set[str]) -> None:
    named = sql(stack, "select id from event_run", read_only=True, timeout=ASKING_SECONDS)
    runs.update(named.split())


def _stop_the_worker(stack: Stack) -> str:
    try:
        docker("stop", stack.container("worker", timeout=ASKING_SECONDS), timeout=ASKING_SECONDS)
    except subprocess.CalledProcessError as error:
        return f"the worker was not stopped and may still deploy: {error.stderr}"
    except FAILED as error:
        return f"the worker was not stopped and may still deploy: {error!r}"
    return "the worker was stopped"


@dataclass
class Images:
    """The images that were not here before the run, and whether they are to stay after it."""

    brought: list[str]
    kept: bool = False


def sweep(project: str | None, runs: set[str], images: Images) -> list[str]:
    """What is left of these runs once the stack is down, removed with plain `docker`. Answers what
    it was, and what else is there and was left. `project` is the stack's, if it ever came up.
    Beside a stack that is not confirmed down nothing is removed, its images included."""
    down, how = _whether_it_is_down(project)
    said = [how]
    if not down:
        images.kept = True
        said += [f"image {r}: left as the stack is not confirmed down" for r in images.brought]
    try:
        ours = [found for found in objects() if found.run in runs]
        if down:
            ours.sort(key=lambda found: found.kind != "container")
            for found in ours:
                if found.kind == "container":
                    docker("rm", "--force", "--volumes", found.id, check=False)
                else:
                    docker("network", "rm", found.id, check=False)
        left = objects()
    except FAILED as error:
        return [*said, f"what is on the daemon is not known: {error}"]
    said += [
        f"{found.kind} {found.id} of {found.game}: removed with docker"
        for found in ours
        if down and found not in left
    ]
    for found in left:
        whose = f"{found.kind} {found.id} of {found.game or 'no game'}"
        if found.run not in runs:
            said.append(f"{whose}, run {found.run or 'unknown'}: not this test's, left as it is")
        elif not down:
            said.append(f"{whose}: this run's, left as the stack is not confirmed down")
    stubborn = [found for found in left if found.run in runs]
    if down:
        assert stubborn == [], "\n".join([*said, f"still there after everything: {stubborn}"])
    return said


def _whether_it_is_down(project: str | None) -> tuple[bool, str]:
    """Whether nothing of the stack is running any more, as far as the daemon says, and in words."""
    if project is None:
        return True, "the stack never came up"
    of_it = f"label=com.docker.compose.project={project}"
    try:
        left = docker("ps", "--all", "--filter", of_it, "--format", "{{.Names}}").stdout.split()
    except FAILED as error:
        return False, f"whether the stack is down is not known: {error}"
    if left:
        return False, f"the stack is not down: {', '.join(left)}"
    return True, "the stack is down"


@contextmanager
def images_as_they_were(references: list[str]) -> Generator[Images]:
    """Those that were not here before are taken away again, however it ends in between, unless
    they are marked to stay. Only where the daemon has said so: an image it could not be asked about
    may have been here."""
    images = Images([reference for reference in references if _surely_absent(reference)])
    try:
        yield images
    finally:
        if not images.kept:
            for reference in images.brought:
                docker("image", "rm", reference, check=False)


def _surely_absent(reference: str) -> bool:
    try:
        looked = docker("image", "inspect", reference, check=False)
    except FAILED:
        return False
    return looked.returncode != 0 and "No such image" in looked.stderr
