# ssh-game — a test fixture, not an example to copy

## What it is for

This image exists for one integration test, `backend/tests/integration/test_ssh_game.py`. It

- binds the runtime profile's capability set to a real `sshd` login: without `SYS_CHROOT` every
  session ends at `chroot("/var/empty")`;
- measures the account lifecycle an SSH game needs under that profile: an account and its home at
  provision, a key login with and without a terminal, a cron job run as the account, and teardown.

It holds **one team** and ships nowhere.

## Do not copy it

It is **not a hardened example and must not be copied**. A real game follows the rules of the SDK
contract §4.1, "Account handling under the runtime profile".

## Known limits

With a hostile player, or with more than one team, this fixture is not safe:

- A login that has been authenticated but is not yet running as the account is missed by teardown's
  process checks, so a session can outlive the teardown.
- A crash between creating an account and creating its home leaves a team that can be neither
  provisioned nor torn down. The team record and the uid counter are not written atomically.
- A player who puts a FIFO (named pipe) where `authorized_keys` belongs blocks the next provision
  for good: root cannot end the stuck helper, and every team's provision and teardown wait behind it.
- A process whose main thread has exited looks dead, so teardown can finish with it still running.
- Process inspection ignores read errors, so it can report no processes after failing to look.
- Sessions and cron jobs get no `077` umask, and the image keeps setuid and setgid binaries.
- There is no per-account process limit and no home quota, and nothing reaps orphaned processes.
- Status is kept in memory: after a restart it reports no teams, although their accounts, keys and
  cron jobs remain.
- A provision body is accepted without the roster, the reward types or the reward directions.
