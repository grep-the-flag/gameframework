"""Clearing up behind a run that did not come to its end, and telling what happened in it.

A run that failed leaves its games on the daemon: the orchestrator agent made them, so they do not
go with the stack, and the next run could not begin beside them. The order is what makes clearing up
complete. The worker is stopped first, because it may still be deploying. Then the agent removes the
instances, while it is there. Then the stack goes, and only when nobody is left who could create
anything does plain `docker` take what remains.

It takes what the test made and nothing else. Somebody else's stack may have come up beside this one
since the test looked, so plain `docker` removes only what carries the id of a run this test
created: as the route answered it, or as this stack's own database names it. The rest is named and
left, and whoever runs the next test finds it named there again.

No step is said to be done that was not, and none keeps the next from being tried. No row is
written: the database goes with the stack. A run that came to its end needs none of this, and has
shown before that nothing was left."""

import subprocess
from collections.abc import Generator
from contextlib import contextmanager

from ..harness import Stack, docker, remove_instances, sql
from .look import objects

# As long as a deploy under way may hold its instance (orchestrator-agent-contract.md §5.1: 120 s).
REMOVING_SECONDS = 150
LOG_LINES = "60"
# What asking for a container, or the daemon for anything, may end in.
FAILED = (subprocess.SubprocessError, OSError, KeyError, ValueError)


def last_words(stack: Stack) -> list[str]:
    """The end of the log of everybody who may know why. A container that is not there, because the
    run never got so far or had already ended, is named and no more."""
    said: list[str] = []
    containers: dict[str, str | None] = {"worker": None, "backend": None}
    try:
        for found in objects():
            if found.kind == "container":
                containers[f"{found.game} ({found.id[:12]})"] = found.id
    except FAILED as error:
        said.append(f"--- the games: not known, {error}")
    for name, container in containers.items():
        try:
            target = container or stack.container(name)
            log = docker("logs", "--tail", LOG_LINES, target, timeout=30)
            said.append(f"--- {name}\n{log.stdout}{log.stderr}")
        except FAILED:
            said.append(f"--- {name}: no log")
    return said


def clear(stack: Stack, runs: set[str]) -> list[str]:
    """Every instance of this stack, removed through the agent. Answers what was done. `runs` gets
    the runs the stack's database names, while it is there to ask."""
    said = [_stop_the_worker(stack)]
    try:
        runs.update(sql(stack, "select id from event_run", read_only=True).split())
        # From the preflight on there is a row, before there is a container.
        instances = sql(
            stack, "select id from minigame_instance order by id", read_only=True
        ).split()
    except FAILED:
        return [*said, "the database did not say which instances there were"]
    unconfirmed = remove_instances(stack, instances, seconds=REMOVING_SECONDS)
    for instance in instances:
        if instance in unconfirmed:
            said.append(f"instance {instance}: not confirmed, {unconfirmed[instance]}")
        else:
            said.append(f"instance {instance}: removed by the agent")
    return said


def _stop_the_worker(stack: Stack) -> str:
    try:
        docker("stop", stack.container("worker"))
    except subprocess.CalledProcessError as error:
        return f"the worker was not stopped and may still deploy: {error.stderr}"
    except FAILED as error:
        return f"the worker was not stopped and may still deploy: {error!r}"
    return "the worker was stopped"


def sweep(project: str | None, runs: set[str]) -> list[str]:
    """What is left of these runs once the stack is down, removed with plain `docker`. Answers what
    it was, and what else is there and was left. `project` is the stack's, if it ever came up."""
    said = [_whether_it_is_down(project)]
    ours = [found for found in objects() if found.run in runs]
    ours.sort(key=lambda found: found.kind != "container")
    for found in ours:
        if found.kind == "container":
            docker("rm", "--force", "--volumes", found.id, check=False)
        else:
            docker("network", "rm", found.id, check=False)
    left = objects()
    said += [
        f"{found.kind} {found.id} of {found.game}: removed with docker"
        for found in ours
        if found not in left
    ]
    said += [
        f"{found.kind} {found.id} of {found.game or 'no game'}, run {found.run or 'unknown'}: "
        "not this test's, left as it is"
        for found in left
        if found.run not in runs
    ]
    stubborn = [found for found in left if found.run in runs]
    assert stubborn == [], "\n".join([*said, f"still there after everything: {stubborn}"])
    return said


def _whether_it_is_down(project: str | None) -> str:
    if project is None:
        return "the stack never came up"
    of_it = f"label=com.docker.compose.project={project}"
    try:
        left = docker("ps", "--all", "--filter", of_it, "--format", "{{.Names}}").stdout.split()
    except FAILED as error:
        return f"whether the stack is down is not known: {error}"
    return f"the stack is not down: {', '.join(left)}" if left else "the stack is down"


@contextmanager
def images_as_they_were(references: list[str]) -> Generator[None]:
    """Those that were not here before are taken away again, however it ends in between."""
    here = {
        reference
        for reference in references
        if docker("image", "inspect", reference, check=False).returncode == 0
    }
    try:
        yield
    finally:
        for reference in references:
            if reference not in here:
                docker("image", "rm", reference, check=False)
