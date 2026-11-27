# Git timeouts

The step "Git timeouts kill only git, not what git started" of the [roadmap](roadmap.md).

## Problem

`git.run` kills only git on a timeout, not what git started: an alias, a hook, a credential helper.
`run_bounded` and `read_lines` start git in a session of its own and signal its process group, but nobody ends those groups as the Watcher worker or the Daemon stops, and a signal to the group of the worker misses them.
The test guards catch the `sleep` that `test_a_timed_out_git_that_does_not_stop_is_killed` leaves, when that test runs in the last seconds of a run.

## Decisions

- One helper in `core/utils/processes.py` starts a program in a session of its own (`start_new_session=True`), so in a process group of its own, without a terminal: a prompt on `/dev/tty` fails at once rather than stopping git until its timeout.
  A later git that fetches or pushes asks for credentials through `GIT_ASKPASS` and `SSH_ASKPASS`, as git does without a terminal; a CLI command that should prompt in the terminal of the user can then keep it.
- Each process keeps the process groups it started and that still run, in memory, under a lock; nothing is shared between processes or stored.
  The lock is never held while a command starts, which may take long; one that started while the registry closed stops its own group; a group being stopped stays kept from the moment its stop takes it until that stop ends, also once its leader ended.
- Stopping a group: SIGTERM to the group, on which git removes its lock files; up to `STOP_GRACE` (5 s) for the whole group to end, not only its leader; then SIGKILL to the group, and up to `KILL_WAIT` (1 s); then a warning, and the caller goes on.
  A process stuck in a call to a hung filesystem ends only once that call returns, so the wait is bounded rather than the process ended; a later stop does not wait for it again.
  5 s is shorter than common tools give (`docker stop` and supervisord 10 s) and costs nothing unless something ignores SIGTERM; slow filesystems, e.g. of clusters, are met by `git.timeout`, a setting.
  Between the group ending and the SIGKILL, another group could take its number: accepted, as the IDs of the whole Machine would have to wrap around in between.
- A group is stopped on a timeout, on any exception (also Ctrl+C), and when its output is no longer read, also once its leader ended; once its leader ended by itself and its output was read to the end, what is left of it runs on.
- `run_bounded` and `read_lines` read by a selector until their deadline, as `communicate` does, and wait for git only until then: no read nor wait outlasts the timeout; a timer stops git at the deadline also while the caller does not read.
- The worker, on SIGTERM, stops its groups, then exits; more SIGTERMs change nothing, as systemd and the Daemon may each send one; on SIGINT, it kills them and exits at once.
  The Daemon waits `STOP_WAIT` = `STOP_GRACE` + `KILL_WAIT` + 1 s = 7 s before it kills the worker.
- The Daemon, as it stops, stops its own groups (git of the Server and the commit-graph write) while the worker stops its own; at a second signal, it kills its own at once, then sends the worker SIGINT, waiting for neither.
- uvicorn still cuts off requests open 3 s after the stop began, also one waiting for a git that does not stop when asked.
- After a SIGKILL of the worker, systemd ends its gits with the cgroup of the Daemon as it stops; launchd does not, so on macOS they run until they end by themselves.
  Tests run under neither, so a test that kills a worker outright ends the groups of its gits itself; the guards check that.
- `processes.run` (ps, `tmux -V`, systemctl, loginctl) is built on the helper too.
- Left for later, in [ideas/robustness.md](../ideas/robustness.md): the client calls of tmux on the helper, filesystem work in a child process that its caller can give up on, and the start of the Desktop by `start_new_session`.

## Parts

1. core: the helper in `processes.py`, and `processes.run` on it, with tests.
2. core: the runners of git on the helper; the timeout tests check that the group is gone.
3. daemon: the worker and the Daemon stop their groups as they stop, with tests.
4. docs: the ideas for later.
5. core: `list-panes` asked again once a tmux server started meanwhile, a race found by a full run.

Then a review by Codex, and suggestions for more tests by a second Codex, both with their findings fixed; a second review by Codex of the whole branch; `scripts/test_git_versions.sh` once at the end.
