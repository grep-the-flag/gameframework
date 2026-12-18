"""What the disk bound's start probe found, read (M3 Task 20, item (h); ruled Q7, and in PR 5: the
probe container has a quota of 16 MiB of its own and writes 32 MiB).

The quota is enforced where the write was refused for want of space once it had come near the
quota and not past it. Everything else is a quota not enforced: a write that went through, a write
refused for another reason, a probe that did not run to its end, and a write refused far short of
the quota, which is a full disk and not a quota."""

import json

import pytest

from gfagent.driver_docker import PROBE_QUOTA_BYTES, PROBE_WRITE_BYTES, disk_probe_verdict


def _said(written: object, error: str | None) -> str:
    """The probe's one line, as the script inside the probe container prints it."""
    return json.dumps({"written": written, "errno": error}) + "\n"


@pytest.mark.parametrize(
    ("written", "error"),
    [
        (PROBE_QUOTA_BYTES - 4096, "ENOSPC"),
        (PROBE_QUOTA_BYTES, "EDQUOT"),
        (PROBE_QUOTA_BYTES // 2 + 4096, "ENOSPC"),
    ],
)
def test_a_write_refused_for_want_of_space_at_the_quota_is_a_quota_enforced(
    written: int, error: str
) -> None:
    probe = disk_probe_verdict(0, _said(written, error))
    assert probe.enforced is True
    assert error in probe.reason and str(written) in probe.reason


def test_a_write_past_the_quota_that_went_through_is_a_quota_not_enforced() -> None:
    # What Docker Desktop's containerd store does: the option accepted, and nothing enforced.
    probe = disk_probe_verdict(0, _said(PROBE_WRITE_BYTES, None))
    assert probe.enforced is False
    assert str(PROBE_WRITE_BYTES) in probe.reason


@pytest.mark.parametrize(
    ("exit_code", "output"),
    [
        (0, _said(PROBE_QUOTA_BYTES + 1024**2, "ENOSPC")),
        (0, _said(PROBE_QUOTA_BYTES // 2, "ENOSPC")),
        (0, _said(0, "ENOSPC")),
        (0, _said(4096, "EIO")),
        (0, _said(PROBE_QUOTA_BYTES - 4096, "EACCES")),
        (0, _said(PROBE_WRITE_BYTES - 1, None)),
        (1, _said(PROBE_QUOTA_BYTES - 4096, "ENOSPC")),
        (137, ""),
        (127, "exec: python: not found\n"),
        (0, ""),
        (0, "not json\n"),
        (0, json.dumps({"written": "much", "errno": "ENOSPC"})),
        (0, json.dumps({"errno": "ENOSPC"})),
    ],
    ids=[
        "refused-past-the-quota",
        "refused-at-half-the-quota",
        "refused-at-once",
        "another-error",
        "refused-for-permission",
        "short-and-no-error",
        "the-probe-failed",
        "killed",
        "no-python",
        "said-nothing",
        "not-json",
        "not-a-count",
        "no-count",
    ],
)
def test_anything_else_is_a_quota_not_enforced(exit_code: int, output: str) -> None:
    assert disk_probe_verdict(exit_code, output).enforced is False
