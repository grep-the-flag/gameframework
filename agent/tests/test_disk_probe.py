"""What the disk bound's start probe found, read (M3 Task 20, item (h); ruled Q7, and in PR 5: the
probe container has a quota of 16 MiB of its own and writes 32 MiB).

The quota is enforced where the write was refused for want of space once it had come near the
quota and not past it, and the file system inside the probe container reports a size of the
probe's own quota, to the precision it reports (one fragment). Everything else is a quota not
enforced: a write that went through, a write refused for another reason, a probe that did not run
to its end, a write refused far short of the quota, which is a full disk and not a quota, and a
write refused inside the window on a file system that reports a size of its own, which is a disk
that happened to be nearly full."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from gfagent.driver_docker import (
    _DISK_PROBE,  # pyright: ignore[reportPrivateUsage]
    PROBE_QUOTA_BYTES,
    PROBE_WRITE_BYTES,
    disk_probe_verdict,
)

FRAGMENT = 4096


def _said(
    written: object,
    error: str | None,
    *,
    size: object = PROBE_QUOTA_BYTES,
    unit: object = FRAGMENT,
) -> str:
    """The probe's one line, as the script inside the probe container prints it: what it wrote
    and why it stopped, and the size the file system under it reports, with its fragment size."""
    return json.dumps({"written": written, "errno": error, "size": size, "unit": unit}) + "\n"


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


@pytest.mark.parametrize("off", [-FRAGMENT, 0, FRAGMENT])
def test_a_file_system_size_within_one_fragment_of_the_quota_is_the_quota(off: int) -> None:
    # The precision the file system reports: its size is a count of fragments.
    said = _said(PROBE_QUOTA_BYTES - FRAGMENT, "ENOSPC", size=PROBE_QUOTA_BYTES + off)
    assert disk_probe_verdict(0, said).enforced is True


def test_a_refusal_inside_the_window_on_a_disk_of_its_own_size_is_not_a_quota() -> None:
    # CODE-033: a daemon that took the option and enforced nothing, on a host disk with just room
    # for 12 MiB more. The write is refused inside the window, and the file system under it is the
    # host's, which is how it differs from a quota.
    said = _said(12 * 1024**2, "ENOSPC", size=50 * 1024**3)
    probe = disk_probe_verdict(0, said)
    assert probe.enforced is False
    assert str(50 * 1024**3) in probe.reason and str(PROBE_QUOTA_BYTES) in probe.reason


@pytest.mark.parametrize("off", [-2 * FRAGMENT, 2 * FRAGMENT, -(1024**2), 1024**2])
def test_a_file_system_size_further_than_a_fragment_from_the_quota_is_not_the_quota(
    off: int,
) -> None:
    said = _said(PROBE_QUOTA_BYTES - FRAGMENT, "ENOSPC", size=PROBE_QUOTA_BYTES + off)
    assert disk_probe_verdict(0, said).enforced is False


def test_the_probe_script_reports_the_size_and_the_fragment_of_the_file_system_it_writes_on(
    tmp_path: Path,
) -> None:
    # CODE-033: the verdict reads two numbers the script has to print. It writes into the
    # temporary directory, which here is a directory of this test's own.
    ran = subprocess.run(
        [sys.executable, "-c", _DISK_PROBE],
        env={**os.environ, "TMPDIR": str(tmp_path)},
        capture_output=True,
        text=True,
        check=True,
    )
    said = json.loads(ran.stdout.strip().splitlines()[-1])
    stat = os.statvfs(tmp_path)
    assert (said["size"], said["unit"]) == (stat.f_blocks * stat.f_frsize, stat.f_frsize)
    assert (said["written"], said["errno"]) == (PROBE_WRITE_BYTES, None)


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
        (0, json.dumps({"written": PROBE_QUOTA_BYTES - 4096, "errno": "ENOSPC", "unit": 4096})),
        (
            0,
            json.dumps(
                {"written": PROBE_QUOTA_BYTES - 4096, "errno": "ENOSPC", "size": PROBE_QUOTA_BYTES}
            ),
        ),
        (0, _said(PROBE_QUOTA_BYTES - 4096, "ENOSPC", size="16m")),
        (0, _said(PROBE_QUOTA_BYTES - 4096, "ENOSPC", unit="4k")),
        (0, _said(PROBE_QUOTA_BYTES - 4096, "ENOSPC", unit=0)),
        (0, _said(PROBE_QUOTA_BYTES - 4096, "ENOSPC", size=None)),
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
        "no-size",
        "no-fragment",
        "size-not-a-count",
        "fragment-not-a-count",
        "fragment-of-nothing",
        "size-null",
    ],
)
def test_anything_else_is_a_quota_not_enforced(exit_code: int, output: str) -> None:
    assert disk_probe_verdict(exit_code, output).enforced is False
