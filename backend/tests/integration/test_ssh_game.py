"""M3 Task 17a: an SSH game under the agent's runtime profile, over H4 — the real stack, the real
start and challenge-start routes, the worker, the agent's deploy and the edge proxy's TCP
entrypoint (orchestrator agent contract §3.4; ADR-0018 rules 1 to 3 and 5).

The fixture (`fixtures/minigames/ssh-game/`) runs a real OpenSSH `sshd`. One team is provisioned,
and a throwaway client on the player network logs in with the team's key: the tests read what an
SSH game needs of its container — the account, a login with and without a terminal, what the
session may do, a cron job, and a teardown that leaves nothing of the account behind.

In order: the run's own team is used, then torn down through the worker; the tests after that add
teams of their own by calling the fixture's lifecycle endpoints from inside it, which the sweep
leaves alone, and hold the teardown to what a player could do against it.
"""

import json
import subprocess
import time
import uuid
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from ..stack.compose_cli import REQUIRED
from .harness import (
    FIXTURES,
    Stack,
    await_poll,
    docker,
    in_backend,
    player_network,
    polls,
    prepare_run,
    pushed,
    remove_every_instance,
    sql,
    start_through_route,
    transition_through_route,
)
from .test_provisioning_lifecycle import ENQUEUE, START_AND_WAIT

pytestmark = pytest.mark.integration

FIXTURE = "ssh-game"
GAME = "f-ssh"
TEAM = "team-a"
ACCOUNT = f"svc-{TEAM}"
SSH_PORT = 2222
NO_CAPABILITY = "0000000000000000"
CRON_TIMEOUT_SECONDS = 90.0
JOB_TIMEOUT_SECONDS = 90.0
# The argument vectors of a uid's processes, zombies apart, as JSON: run as root in the game.
PROCESSES_OF = """\
import json, pathlib, sys

found = []
for status in pathlib.Path("/proc").glob("[0-9]*/status"):
    try:
        lines = status.read_bytes().splitlines()
        command = (status.parent / "cmdline").read_bytes()
    except OSError:
        continue
    fields = dict(line.split(b":", 1) for line in lines)
    if fields[b"Uid"].split()[0].decode() == sys.argv[1] and fields[b"State"].split()[0] != b"Z":
        found.append([word.decode(errors="replace") for word in command.split(b"\\0") if word])
print(json.dumps(found))
"""
# One lifecycle call to the fixture, from inside it, under the worker's own bound.
LIFECYCLE = """\
import sys, urllib.error, urllib.request

with open("/run/gameframework/management-token") as file:
    token = file.read().strip()
request = urllib.request.Request(
    "http://127.0.0.1:8080/internal/" + sys.argv[1],
    data=sys.argv[2].encode(),
    headers={"Authorization": "Bearer " + token},
    method="POST",
)
try:
    with urllib.request.urlopen(request, timeout=10) as answer:
        print(answer.status)
except urllib.error.HTTPError as error:
    print(error.code)
except OSError as error:
    print("no answer:", error)
"""
# A process whose name is not text, for as long as the module needs it.
UNREADABLE_NAME = "import time; open('/proc/self/comm', 'wb').write(b'\\xff\\xfe'); time.sleep(600)"
NAME_TAKEN = """\
import pathlib, sys

for comm in pathlib.Path("/proc").glob("[0-9]*/comm"):
    try:
        if comm.read_bytes() == b"\\xff\\xfe\\n":
            sys.exit(0)
    except OSError:
        pass
sys.exit(1)
"""


# The manifest's description of the fixture; its README says the same at length.
DESCRIPTION = (
    "Test fixture: binds the runtime profile's capability set to a real sshd login and measures "
    "the account lifecycle. It holds one team, is not a hardened example and must not be copied. "
    "Known limits: a login in progress can outlive teardown; a crash during account creation "
    "leaves a team that cannot be provisioned or removed; a player's FIFO in place of "
    "authorized_keys blocks every lifecycle call; a process whose main thread exited is not seen; "
    "process inspection ignores read errors; no 077 umask, setuid binaries kept; no per-account "
    "limits, no quota, no reaping; status is lost on restart; incomplete provision bodies are "
    "accepted. A real game follows SDK contract §4.1, 'Account handling under the runtime profile'."
)


def ssh_manifest(reference: str) -> dict[str, Any]:
    """The fixture as a flag game: no web surface, `sshd` behind one TCP port, and the team's SSH
    keypair among what it produces."""
    produces = [{"name": "flag", "type": "token"}, {"name": "player_key", "type": "ssh_keypair"}]
    return {
        "digest": reference.split("@", 1)[1],
        "manifest": {
            "schema_version": 1,
            "contract": ">=0.1,<1.0",
            "id": GAME,
            "version": "1.0.0",
            "name": {"en": "ssh"},
            "description": {"en": DESCRIPTION},
            "image": reference.split("@", 1)[0],
            "http": {"port": 8080, "player_facing": False},
            "tcp_ports": [{"port": SSH_PORT, "protocol": "tcp"}],
            "solve_mode": "flag",
            "rewards": {"produces": produces},
            "resources": {"cpu": "0.5", "memory": "128M", "pids": 64},
        },
        "id": GAME,
        "tcp_port": SSH_PORT,
        "produces": produces,
    }


def wait(done: Callable[[], bool], what: str, timeout: float) -> float:
    began = time.monotonic()
    while not done():
        assert time.monotonic() - began < timeout, f"timed out waiting for {what}"
        time.sleep(0.5)
    return time.monotonic() - began


@contextmanager
def ssh_client(name: str, network: str, image: str) -> Generator[None]:
    """A throwaway container holding the `ssh` client, on the player network. Removed before the
    network is: a network with a container on it is not removed."""
    docker(
        "run", "--detach", "--name", name, "--network", network,
        "--entrypoint", "sleep", image, "1800",
    )  # fmt: skip
    try:
        yield
    finally:
        docker("rm", "--force", name, check=False)


class World:
    def __init__(self, stack: Stack, client: str, proxy: str) -> None:
        self.stack = stack
        self.client = client
        self.proxy = proxy
        self.container = ""
        self.port = ""
        self.run = ""
        self.team = ""
        self.challenge = ""

    def command(
        self, remote: str, *, tty: bool = False, account: str = ACCOUNT, key: str = "/root/key"
    ) -> list[str]:
        """The player's `ssh`, from the client to the edge proxy's entrypoint."""
        return [
            "ssh", "-i", key, "-p", self.port, *(["-tt"] if tty else []),
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "LogLevel=ERROR",
            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
            f"{account}@{self.proxy}", remote,
        ]  # fmt: skip

    def ssh(self, remote: str, *, tty: bool = False) -> subprocess.CompletedProcess[str]:
        return docker("exec", self.client, *self.command(remote, tty=tty), check=False, timeout=60)

    def game(self, *argv: str) -> subprocess.CompletedProcess[str]:
        """A command in the game's own container, as root."""
        return docker("exec", self.container, *argv, check=False, timeout=60)

    def account(self, name: str, *argv: str) -> subprocess.CompletedProcess[str]:
        """A command in the game's own container, as the account `name`."""
        return docker("exec", "--user", name, self.container, *argv, check=False, timeout=60)

    def processes(self, uid: str) -> list[list[str]]:
        listed = self.game("python", "-c", PROCESSES_OF, uid)
        assert listed.returncode == 0, listed.stderr
        found: list[list[str]] = json.loads(listed.stdout)
        return found

    def lifecycle(self, endpoint: str, body: dict[str, Any]) -> str:
        done = self.game("python", "-c", LIFECYCLE, endpoint, json.dumps(body))
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def add_team(self, handle: str) -> str:
        """A team of its own, provisioned over the fixture's endpoint with a key the client
        holds; its team id."""
        key = f"/root/{handle}"
        docker("exec", self.client, "ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key)
        public = docker("exec", self.client, "cat", f"{key}.pub").stdout.strip()
        team = str(uuid.uuid4())
        rewards = {
            "flag": {"value": "flag"},
            "player_key": {"value": {"public_key": public, "private_key": "held by the client"}},
        }
        body = {"team_id": team, "team_handle": handle, "rewards": rewards}
        assert self.lifecycle("provision", body) == "202", self.log()
        login = docker(
            "exec", self.client,
            *self.command("id -un", account=f"svc-{handle}", key=key), check=False,
        )  # fmt: skip
        assert login.stdout.strip() == f"svc-{handle}", (login.stderr, self.log())
        return team

    def remove_team(self, team: str) -> str:
        return self.lifecycle("teardown", {"team_id": team})

    def exists(self, name: str) -> bool:
        code = self.game("getent", "passwd", name).returncode
        assert code in (0, 2), code
        return code == 0

    def log(self) -> str:
        done = docker("logs", self.container, check=False)
        return (done.stdout + done.stderr)[-4000:]


@pytest.fixture(scope="module")
def world(stack: Stack) -> Iterator[World]:
    reference = pushed(FIXTURE, FIXTURES / FIXTURE)
    status, answer = stack.command("preload_image", {"image_ref": reference})
    assert status == 200, answer
    remove_every_instance(stack)
    prepared = prepare_run(stack, [ssh_manifest(reference)], [TEAM])
    run = prepared["run_id"]
    started = start_through_route(stack, prepared)
    assert started["status"] == 202, started
    wait(
        lambda: sql(stack, f"select status from event_run where id = '{run}'") == "running",
        "the run to be running",
        180,
    )
    client = f"{stack.project}-ssh-client"
    try:
        with player_network(stack) as player, ssh_client(client, player.network, reference):
            await_poll(stack, polls(stack))  # the proxy has fetched the run's TCP router
            built = World(stack, client, player.proxy_address)
            built.run = run
            built.team = prepared["players"][0]["team_id"]
            built.challenge = sql(
                stack,
                "select c.id from challenge c join event_run r on r.event_definition_id = "
                f"c.event_definition_id where r.id = '{run}'",
            )
            config = {
                "origin": REQUIRED["GF_FRONTEND_ORIGIN"],
                "password": prepared["password"],
                "username": prepared["players"][0]["username"],
                "team_id": built.team,
                "challenge_id": built.challenge,
                "until": ["active", "provision_failed"],
                "timeout": 90,
            }
            provisioned = json.loads(in_backend(stack, START_AND_WAIT, json.dumps(config)))
            [built.container] = docker(
                "ps", "--filter", f"label=gf.run={run}", "--format", "{{.Names}}"
            ).stdout.split()
            assert provisioned["state"] == "active", (provisioned, built.log())
            built.port = sql(
                stack,
                "select p.host_port from minigame_port p join minigame_instance i "
                f"on i.id = p.minigame_instance_id where i.event_run_id = '{run}'",
            )
            key = built.game("cat", f"/run/ssh-game/{ACCOUNT}.key")
            assert key.returncode == 0, key.stderr
            subprocess.run(
                ["docker", "exec", "--interactive", client, "sh", "-c",
                 "umask 077 && cat > /root/key"],
                input=key.stdout, text=True, check=True, timeout=60,
            )  # fmt: skip
            yield built
    finally:
        # The stack as the next module expects it: the run finished through its route, so its
        # ports are released and its instance removed, no entrypoint on the proxy, the proxy
        # healthy, and nothing of the fixture left on the daemon.
        finished = transition_through_route(stack, prepared, "finish")
        assert finished["status"] == 200, finished
        job = f"select state from job where job_type = 'finish' and business_key = '{run}'"
        wait(lambda: sql(stack, job) == "succeeded", "the finish job to succeed", 150)
        stack.command("apply_proxy_entrypoints", {"run_id": str(uuid.uuid4()), "ports": []})
        proxy = stack.container("traefik")
        wait(
            lambda: stack.inspect(proxy)["State"].get("Health", {}).get("Status") == "healthy",
            "the recreated proxy to be healthy",
            60,
        )
        docker("image", "rm", reference, check=False)


def test_provision_creates_the_account_its_home_and_its_keys(world: World) -> None:
    listed = world.game(
        "stat", "-c", "%a %U:%G", f"/home/{ACCOUNT}", f"/run/ssh-game/{ACCOUNT}.key"
    )
    assert listed.stdout.splitlines() == [f"700 {ACCOUNT}:{ACCOUNT}", "400 root:root"], (
        listed.stderr,
        world.log(),
    )
    # Root cannot look into the account's own 0700 home: the account lists it.
    inside = docker(
        "exec", "--user", ACCOUNT, world.container, "stat", "-c", "%a %U:%G %n",
        f"/home/{ACCOUNT}/.ssh", f"/home/{ACCOUNT}/.ssh/authorized_keys", f"/home/{ACCOUNT}/flag",
    )  # fmt: skip
    assert inside.stdout.splitlines() == [
        f"700 {ACCOUNT}:{ACCOUNT} /home/{ACCOUNT}/.ssh",
        f"600 {ACCOUNT}:{ACCOUNT} /home/{ACCOUNT}/.ssh/authorized_keys",
        f"400 {ACCOUNT}:{ACCOUNT} /home/{ACCOUNT}/flag",
    ]


def test_a_key_login_through_the_entrypoint_runs_as_the_account(world: World) -> None:
    result = world.ssh("id -un")
    assert (result.returncode, result.stdout.strip()) == (0, ACCOUNT), (result.stderr, world.log())


def test_a_key_login_with_a_terminal_gets_a_pty(world: World) -> None:
    result = world.ssh("tty && id -un", tty=True)
    assert result.returncode == 0, (result.stderr, world.log())
    terminal, user = result.stdout.split()
    assert terminal.startswith("/dev/pts/") and user == ACCOUNT


def test_the_session_holds_no_capability_and_reads_no_credential(world: World) -> None:
    result = world.ssh(
        "id -u; grep -E '^(CapInh|CapPrm|CapEff|CapAmb|NoNewPrivs):' /proc/self/status; "
        f"cat /run/gameframework/management-token /run/ssh-game/{ACCOUNT}.key"
    )
    uid, *status = result.stdout.splitlines()
    assert int(uid) != 0
    assert dict(line.split() for line in status) == {
        "CapInh:": NO_CAPABILITY,
        "CapPrm:": NO_CAPABILITY,
        "CapEff:": NO_CAPABILITY,
        "CapAmb:": NO_CAPABILITY,
        "NoNewPrivs:": "1",
    }
    # Both files are refused: nothing of either reaches the session's output.
    assert result.returncode != 0
    assert result.stderr.count("Permission denied") == 2, result.stderr


def test_a_cron_job_runs_as_the_account(world: World) -> None:
    waited = wait(
        lambda: world.ssh("cat cron.log").stdout.split()[:1] == [ACCOUNT],
        "the account's cron job to have run",
        CRON_TIMEOUT_SECONDS,
    )
    print(f"\ncron ran within {waited:.1f} s of the first look")


def test_teardown_ends_the_sessions_and_processes_and_removes_the_account(world: World) -> None:
    uid = world.game("id", "-u", ACCOUNT).stdout.strip()
    # An open session with a process of its own behind it, a file in /tmp, and a directory the
    # player has locked against everyone, itself included.
    docker(
        "exec", "--detach", world.client,
        *world.command(
            "touch /tmp/left-behind && mkdir -p locked && touch locked/file && chmod 000 locked; "
            "nohup sleep 301 >/dev/null 2>&1 & sleep 302"
        ),
    )  # fmt: skip

    def held() -> list[list[str]]:
        return world.processes(uid)

    wait(
        lambda: ["sleep", "301"] in held() and ["sleep", "302"] in held(),
        "the session's processes",
        30,
    )
    assert world.game("test", "-e", "/tmp/left-behind").returncode == 0

    # What a solve does first: the row leaves `active`, so that the sweep does not bring the team
    # back.
    sql(
        world.stack,
        "update team_challenge set state = 'solved', solved_at = now() "
        f"where team_id = '{world.team}' and challenge_id = '{world.challenge}'",
    )
    payload = {"event_run_id": world.run, "team_id": world.team, "challenge_id": world.challenge}
    in_backend(world.stack, ENQUEUE, "teardown", f"{GAME}:{world.team}", json.dumps(payload))
    job = (
        "select coalesce(max(state::text), 'none') from job where job_type = 'teardown' "
        f"and payload->>'event_run_id' = '{world.run}'"
    )
    wait(
        lambda: sql(world.stack, job) in ("succeeded", "dead"),
        "the teardown job",
        JOB_TIMEOUT_SECONDS,
    )
    assert sql(world.stack, job) == "succeeded", world.log()

    assert held() == []
    wait(
        lambda: docker("exec", world.client, "pgrep", "-x", "ssh", check=False).returncode == 1,
        "the client's session to end",
        15,
    )
    gone = {
        "account": world.game("getent", "passwd", ACCOUNT).returncode,
        "group": world.game("getent", "group", ACCOUNT).returncode,
        "home": world.game("test", "-e", f"/home/{ACCOUNT}").returncode,
        "crontab": world.game("test", "-e", f"/etc/crontabs/{ACCOUNT}").returncode,
        "tmp file": world.game("test", "-e", "/tmp/left-behind").returncode,
    }
    assert gone == {"account": 2, "group": 2, "home": 1, "crontab": 1, "tmp file": 1}, world.log()
    refused = world.ssh("id -un")
    assert (refused.returncode, refused.stdout) == (255, ""), refused.stderr


def test_a_removed_teams_uid_and_gid_are_never_given_again(world: World) -> None:
    # `userdel` does not mind what still carries the number (a process that outlived a teardown, a
    # file in another team's open directory), so the next account must not get it.
    first = world.add_team("team-u1")
    before = world.game("id", "svc-team-u1").stdout
    assert world.remove_team(first) == "200", world.log()
    second = world.add_team("team-u2")
    ids = [world.game("id", flag, "svc-team-u2").stdout.strip() for flag in ("-u", "-g")]
    assert not any(f"={number}(" in before for number in ids), (before, ids)
    assert world.remove_team(second) == "200", world.log()


def test_a_teardown_that_fails_has_already_locked_the_account_and_a_retry_finishes_it(
    world: World,
) -> None:
    team = world.add_team("team-f")
    name = "svc-team-f"
    # The home taken from the account: nothing of it can be emptied as the account.
    assert world.game("chown", "root:root", f"/home/{name}").returncode == 0
    assert world.remove_team(team) == "500", world.log()
    shadow = world.game("getent", "shadow", name).stdout.split(":")[1]
    assert shadow.startswith("!"), "the account still authenticates"
    assert world.game("chown", f"{name}:{name}", f"/home/{name}").returncode == 0
    assert world.remove_team(team) == "200", world.log()
    assert not world.exists(name)
    assert world.game("test", "-e", f"/home/{name}").returncode == 1


def test_a_teardown_after_the_game_restarted_still_removes_the_account(world: World) -> None:
    team = world.add_team("team-r")
    docker("restart", world.container)
    wait(
        lambda: not world.lifecycle("teardown", {}).startswith("no answer"),
        "the game to answer again",
        30,
    )
    assert world.remove_team(team) == "200", world.log()
    assert not world.exists("svc-team-r"), world.log()
    assert world.game("test", "-e", "/home/svc-team-r").returncode == 1


def test_python_startup_files_the_player_planted_do_not_stall_a_teardown(world: World) -> None:
    team = world.add_team("team-p")
    name = "svc-team-p"
    planted = world.account(
        name, "python", "-c",
        "import pathlib, site; d = pathlib.Path(site.getusersitepackages()); "
        "d.mkdir(parents=True); (d / 'usercustomize.py').write_text('import time; time.sleep(60)')",
    )  # fmt: skip
    assert planted.returncode == 0, planted.stderr
    docker("exec", "--detach", "--user", name, world.container, "sleep", "300")
    assert world.remove_team(team) == "200", world.log()
    assert not world.exists(name)


def test_another_processes_name_does_not_stop_a_teardown(world: World) -> None:
    team = world.add_team("team-n")
    docker("exec", "--detach", "--user", "nobody", world.container, "python", "-c", UNREADABLE_NAME)
    wait(
        lambda: world.game("python", "-c", NAME_TAKEN).returncode == 0,
        "the process to take its name",
        30,
    )
    assert world.remove_team(team) == "200", world.log()
    assert not world.exists("svc-team-n")
