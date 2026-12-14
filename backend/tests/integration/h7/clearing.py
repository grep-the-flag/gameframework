"""Clearing up behind a run that did not come to its end, and telling what happened in it.

A run that failed leaves its games on the daemon: the orchestrator agent made them, so they do not
go with the stack, and the next run could not begin beside them. The order is what makes clearing up
complete. The worker is stopped first, because it may still be deploying. Then the agent removes the
instances, while it is there. Then the stack goes, and only when nobody is left who could create
anything does plain `docker` take what remains.

No row is written: the database goes with the stack. A run that came to its end needs none of this,
and has shown before that nothing was left."""

import subprocess

from ..harness import Stack, docker, remove_instances, sql
from .look import objects

# As long as a deploy under way may hold its instance (orchestrator-agent-contract.md §5.1: 120 s).
REMOVING_SECONDS = 150
LOG_LINES = "60"


def last_words(stack: Stack) -> list[str]:
    """The end of the log of everybody who may know why. A container that is not there, because the
    run never got so far or had already ended, is named and no more."""
    said: list[str] = []
    games = {
        f"{found.game} ({found.id[:12]})": found.id
        for found in objects()
        if found.kind == "container"
    }
    for name, container in {"worker": None, "backend": None, **games}.items():
        try:
            target = container or stack.container(name)
            log = docker("logs", "--tail", LOG_LINES, target, timeout=30)
            said.append(f"--- {name}\n{log.stdout}{log.stderr}")
        except (subprocess.SubprocessError, KeyError, ValueError):
            said.append(f"--- {name}: no log")
    return said


def clear(stack: Stack) -> list[str]:
    """Every instance of this stack, removed through the agent. Answers what was done."""
    docker("stop", stack.container("worker"), check=False)
    said = ["the worker was stopped"]
    try:
        # From the preflight on there is a row, before there is a container.
        instances = sql(
            stack, "select id from minigame_instance order by id", read_only=True
        ).split()
    except subprocess.SubprocessError:
        return [*said, "the database did not say which instances there were"]
    unconfirmed = remove_instances(stack, instances, seconds=REMOVING_SECONDS)
    for instance in instances:
        if instance in unconfirmed:
            said.append(f"instance {instance}: not confirmed, {unconfirmed[instance]}")
        else:
            said.append(f"instance {instance}: removed by the agent")
    return said


def sweep() -> list[str]:
    """What is left once the stack is down, removed with plain `docker`. Answers what it was."""
    left = sorted(objects(), key=lambda found: found.kind != "container")
    for found in left:
        if found.kind == "container":
            docker("rm", "--force", "--volumes", found.id, check=False)
        else:
            docker("network", "rm", found.id, check=False)
    stubborn = objects()
    assert stubborn == [], f"still there after everything: {stubborn}"
    return [f"{found.kind} {found.id} of {found.game}: removed with docker" for found in left]
