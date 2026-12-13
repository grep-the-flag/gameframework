"""H4 fixture: a game reached over SSH, under the runtime profile (orchestrator agent contract
§3.4). A test fixture with one team, not a hardened example: `README.md` beside it lists its known
limits, and a real game follows SDK contract §4.1, "Account handling under the runtime profile".

`sshd` and `crond` run beside the four lifecycle endpoints. A team's account is `svc-<team_handle>`
(ADR-0018 rule 1), created at provision with its home, its `authorized_keys`, its flag and a cron
job, and removed at teardown, with the sessions and processes seen running as it.

The profile gives in-container root no `DAC_OVERRIDE`, `FOWNER` or `KILL`: root cannot write into,
empty or change the mode of what another account owns, nor signal its processes. So everything that
touches the account's own files or processes runs *as* the account (`as_account`), which needs only
`SETUID` and `SETGID`.

What a team's removal rests on:

- a record of the team in a `root:root` directory, written before the first thing provisioning
  does and removed after the last thing teardown does, so that a teardown after a restart, or
  after one that failed, still finds the team. It does not see every half-finished provision
  through: after a stop between the account's creation and its home's, the next teardown cannot
  remove the team, nor the next provision complete it. Neither the record nor the uid counter is
  written atomically;
- a uid that is never given again: `userdel` does not mind what still carries the number — a
  process, a file in another team's open directory — and the next account would own it;
- authentication revoked first: the account is locked before anything is taken apart. A login
  authenticated before the lock and not yet running as the account is missed, and can outlive it.

The flag game produces the team's SSH keypair: its public half is what `sshd` accepts, and the
private half is left in a `root:root` `0400` file that stands for the player holding the key.

Every lifecycle call is logged as `lifecycle <endpoint> team=<id> status=<code>`: never a
credential, never a reward value.
"""

import hmac
import json
import os
import pwd
import re
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HANDLE = re.compile(r"^[a-z][a-z0-9-]{1,27}$")
KEYS = Path("/run/ssh-game")
RECORDS = Path("/var/lib/ssh-game")
FIRST_UID = 10000
CRONTABS = Path("/etc/crontabs")
# The job writes who ran it, once a minute.
CRON_JOB = '* * * * * id -un >> "$HOME/cron.log"\n'
# Each command's timeout. It does not bound a helper running as the account that blocks: root
# cannot kill it, and the call waits with it.
STEP_SECONDS = 5
# Provision and teardown one at a time: the uid counter and the records are shared.
LIFECYCLE = threading.Lock()
READY: set[str] = set()


def token() -> bytes:
    with open("/run/gameframework/management-token", "rb") as file:
        return file.read().strip()


def run(*argv: str) -> None:
    subprocess.run(argv, check=True, capture_output=True, text=True, timeout=STEP_SECONDS)


def as_account(uid: int, home: Path, *argv: str, stdin: str = "") -> None:
    """Run `argv` as the account: what stands in for `DAC_OVERRIDE`, `FOWNER` and `KILL` on
    everything it owns. Nothing here may run code from the account's own files — a shell that is
    not interactive reads none, and an interpreter that does (Python's site startup) is not used."""
    subprocess.run(
        argv,
        user=uid,
        group=uid,
        extra_groups=[],
        env={"HOME": str(home), "PATH": os.environ["PATH"]},
        cwd="/",
        input=stdin,
        text=True,
        check=True,
        capture_output=True,
        timeout=STEP_SECONDS,
    )


def find_account(name: str) -> pwd.struct_passwd | None:
    try:
        return pwd.getpwnam(name)
    except KeyError:
        return None


def processes_of(uid: int) -> list[int]:
    """Read as bytes: a process chooses its own name, and it need not be text."""
    found = []
    for status in Path("/proc").glob("[0-9]*/status"):
        try:
            lines = status.read_bytes().splitlines()
        except OSError:  # gone between the listing and the read; any other error is skipped too
            continue
        fields = dict(line.split(b":", 1) for line in lines if b":" in line)
        # A zombie is left out. So is a process whose main thread has exited while others still
        # run, which reads as one.
        if int(fields[b"Uid"].split()[0]) == uid and fields[b"State"].split()[0] != b"Z":
            found.append(int(status.parent.name))
    return found


def end_processes(uid: int, home: Path) -> None:
    """`kill(-1)` as the account: every process it may signal, which is every process of its own.
    Root cannot do it without `KILL`."""
    deadline = time.monotonic() + STEP_SECONDS
    while processes_of(uid):
        if time.monotonic() > deadline:
            raise TimeoutError(f"processes of uid {uid} survived")
        as_account(uid, home, "sh", "-c", "kill -9 -1 || true")
        time.sleep(0.1)


def record_of(team: str) -> tuple[str, int] | None:
    try:
        record = json.loads((RECORDS / team).read_text())
    except FileNotFoundError:
        return None
    return record["handle"], record["uid"]


def record(team: str, handle: str) -> int:
    """The team's uid: the recorded one, or the next that was never given — and recorded before
    anything is made with it."""
    known = record_of(team)
    if known is not None:
        return known[1]
    counter = RECORDS / "next-uid"
    uid = int(counter.read_text()) if counter.exists() else FIRST_UID
    counter.write_text(str(uid + 1))
    (RECORDS / team).write_text(json.dumps({"handle": handle, "uid": uid}))
    return uid


def schedule(name: str, job: str | None) -> None:
    """Install or remove the account's crontab. `/etc/crontabs` is root's, so root writes it;
    `cron.update` is how busybox `crond` learns of the change without a restart."""
    if job is None:
        (CRONTABS / name).unlink(missing_ok=True)
    else:
        (CRONTABS / name).write_text(job)
    with open(CRONTABS / "cron.update", "a") as update:
        update.write(f"{name}\n")


def provision(team: str, handle: str, public_key: str, private_key: str, flag: str) -> None:
    uid = record(team, handle)
    name = f"svc-{handle}"
    home = Path("/home") / name
    if find_account(name) is None:
        run("useradd", "--create-home", "--shell", "/bin/sh", "--uid", str(uid), name)
    # `*`, not the `!` it is made with: sshd refuses a locked account before it looks at a key.
    # A teardown that stopped halfway leaves the account locked too.
    run("usermod", "--password", "*", name)
    # The home is the account's own from here on: its mode and its contents are set as the account.
    as_account(uid, home, "chmod", "700", str(home))
    as_account(
        uid,
        home,
        "sh",
        "-c",
        'umask 077 && mkdir -p "$HOME/.ssh" && cat > "$HOME/.ssh/authorized_keys"',
        stdin=public_key + "\n",
    )
    as_account(
        uid,
        home,
        "sh",
        "-c",
        'umask 277 && rm -f "$HOME/flag" && cat > "$HOME/flag"',
        stdin=flag,
    )
    schedule(name, CRON_JOB)
    key = KEYS / f"{name}.key"
    key.unlink(missing_ok=True)
    with open(os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400), "w") as file:
        file.write(private_key)


def teardown(team: str) -> None:
    """Driven by the record, and repeatable after most stops — not after one between the account's
    creation and its home's, where emptying a home that is not there fails every time.
    Authentication goes first, then the processes; then what the account owns, as the account; then
    the account, and the empty home, which `/home` being root's lets root remove."""
    known = record_of(team)
    if known is None:
        return
    handle, uid = known
    name = f"svc-{handle}"
    home = Path("/home") / name
    account = find_account(name)
    if account is not None:
        run("usermod", "--password", "!", name)
    schedule(name, None)
    end_processes(uid, home)
    if account is not None:
        as_account(
            uid,
            home,
            "sh",
            "-c",
            'chmod -R u+rwX "$HOME" && find "$HOME" -mindepth 1 -delete && '
            # The top level only: deeper down lie other teams' directories, closed to this one.
            'find /tmp /var/tmp /dev/shm -mindepth 1 -maxdepth 1 -user "$(id -u)" '
            "-exec rm -rf {} +",
        )
        run("userdel", name)
        # For a login past authentication when the lock landed that runs as the account by now.
        # One that does not yet is missed, and can outlive the teardown.
        end_processes(uid, home)
    if home.is_dir():
        home.rmdir()
    (KEYS / f"{name}.key").unlink(missing_ok=True)
    (RECORDS / team).unlink()


class Game(BaseHTTPRequestHandler):
    def reply(self, status: int, body: dict | None, team: str = "-") -> None:
        payload = json.dumps(body).encode() if body is not None else b""
        self.send_response(status)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
        print(f"lifecycle {urlparse(self.path).path} team={team} status={status}", flush=True)

    def authorized(self) -> bool:
        presented = self.headers.get("Authorization", "").encode()
        return hmac.compare_digest(presented, b"Bearer " + token())

    def do_GET(self) -> None:
        url = urlparse(self.path)
        if url.path == "/internal/health":
            return self.reply(200, {"status": "ok"})
        if url.path != "/internal/status":
            return self.reply(404, None)
        if not self.authorized():
            return self.reply(401, None)
        team = parse_qs(url.query).get("team_id", [None])[0]
        if team is None:
            teams = [{"team_id": t, "state": "ready"} for t in READY]
            return self.reply(200, {"state": "ok", "teams": teams})
        if team not in READY:
            return self.reply(404, None, team)
        self.reply(200, {"team_id": team, "state": "ready"}, team)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path not in ("/internal/provision", "/internal/teardown"):
            return self.reply(404, None)
        if not self.authorized():
            return self.reply(401, None)
        try:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            team = str(uuid.UUID(str(body["team_id"])))  # it names a file
            if path == "/internal/provision":
                handle = str(body["team_handle"])
                keys = body["rewards"]["player_key"]["value"]
                public_key, private_key = keys["public_key"], keys["private_key"]
                flag = body["rewards"]["flag"]["value"]
                if not HANDLE.match(handle):
                    raise ValueError("team_handle")
        except (KeyError, TypeError, ValueError):
            return self.reply(400, None)
        try:
            with LIFECYCLE:
                READY.discard(team)
                if path == "/internal/teardown":
                    teardown(team)
                    return self.reply(200, {"state": "removed"}, team)
                provision(team, handle, public_key, private_key, flag)
                READY.add(team)
        except (subprocess.SubprocessError, OSError) as error:
            # The command and what it said, never what it was fed: that is where the values are.
            detail = getattr(error, "stderr", "") or ""
            print(f"failed: {type(error).__name__}: {error} {detail}", flush=True)
            return self.reply(500, None, team)
        self.reply(202, {"state": "provisioning"}, team)


def main() -> None:
    KEYS.mkdir(mode=0o700, exist_ok=True)
    RECORDS.mkdir(mode=0o700, exist_ok=True)
    subprocess.run(["ssh-keygen", "-A"], check=True, capture_output=True)
    subprocess.Popen(["/usr/sbin/sshd", "-D", "-e"])
    subprocess.Popen(["crond", "-f", "-d", "8"])
    ThreadingHTTPServer(("0.0.0.0", 8080), Game).serve_forever()


if __name__ == "__main__":
    main()
