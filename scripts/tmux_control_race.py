"""Checks whether a tmux server survives clients in control mode that end while it writes to them.

Each worker has a session of its own, running a shell, and attaches to it in control mode, again
and again: a client writes a burst of `send-keys -H`, which the shell echoes, then ends one way
(`--ending`), and its output is read only then, so that output of the pane is queued for it.
Prints whether the server survived, and exits with 1 if it did not.

Up to tmux 3.8, the end of the input of a client (`eof`) or an empty line can make the server
exit with "fatal: not enough data" (tmux issue 5905, fixed by commit 608f3078), which is why
`TmuxStream` ends its client by `detach-client`; before tmux 3.7, several workers also make it
crash whatever the ending (plausibly tmux issue 4980). Run it with each new release of tmux:
once `eof` survives, that workaround can go.

The server runs on a socket of its own (`-L hephaistos-race-…`), without a config, and only it
is killed at the end, by its socket. tmux needs its socket, which the Claude Code sandbox blocks.

    uv run scripts/tmux_control_race.py --tmux ~/.cache/hephaistos/tmux/3.8_/bin/tmux \
        --ending eof --workers 4 --cycles 200
"""

import argparse
import contextlib
import os
import random
import select
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

ENDINGS = ("eof", "empty-line", "detach-client", "sigterm", "sigkill")
BURST = 60  # at most so many keys sent per client, each of up to 600 bytes
WAIT = 10  # seconds a client may take to end


class Server:
    """A tmux server on a socket of its own, with a session running a shell per worker."""

    def __init__(self, tmux: str, workers: int) -> None:
        """Starts it with a session per worker, `t0`, `t1` and so on."""
        version = self.version_of(tmux)
        self.version = version
        self.base = [tmux, "-L", f"hephaistos-race-{version}-{os.getpid()}", "-f", os.devnull]
        # Not the tmux of this shell, nor its Terminal.
        drop = ("TMUX", "TMUX_PANE", "HEPHAISTOS_TERMINAL")
        self.env = {key: value for key, value in os.environ.items() if key not in drop}
        try:
            for worker in range(workers):
                self.run("new-session", "-d", "-s", f"t{worker}", "-x", "80", "-y", "24",
                         "bash", "--norc", "--noprofile", "-i")  # fmt: skip
            pid = int(self.run("display-message", "-p", "#{pid}"))
            self.socket = Path(self.run("display-message", "-p", "#{socket_path}"))
        except BaseException:
            subprocess.run([*self.base, "kill-server"], env=self.env, check=False)  # noqa: S603
            raise
        self._pidfd = os.pidfd_open(pid)  # readable once the server ended, whatever its PID becomes

    @staticmethod
    def version_of(tmux: str) -> str:
        """The version that `tmux -V` names, e.g. `3.8`."""
        done = subprocess.run([tmux, "-V"], capture_output=True, text=True, check=True)  # noqa: S603
        return done.stdout.split()[-1]

    def run(self, *args: str) -> str:
        """The output of a command of tmux on this server, which must succeed."""
        done = subprocess.run(  # noqa: S603
            [*self.base, *args],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=WAIT,
            check=True,
        )
        return done.stdout.strip()

    def client(self, worker: int) -> subprocess.Popen[bytes]:
        """A client in control mode, attached to the session of `worker`."""
        return subprocess.Popen(  # noqa: S603
            [*self.base, "-C", "attach-session", "-t", f"t{worker}"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=self.env,
        )  # fmt: skip

    @property
    def alive(self) -> bool:
        """Whether the server still runs."""
        return not select.select([self._pidfd], [], [], 0)[0]

    def end(self) -> None:
        """Kills the server, if it still runs, and removes its socket, which a crash leaves."""
        if self.alive:
            subprocess.run([*self.base, "kill-server"], env=self.env, check=False)  # noqa: S603
        self.socket.unlink(missing_ok=True)
        os.close(self._pidfd)


def ending(name: str, client: subprocess.Popen[bytes]) -> Callable[[], None]:
    """What ends `client` the way `name` says."""
    stdin = client.stdin
    assert stdin is not None  # noqa: S101 - as made by Server.client

    def written(line: bytes) -> Callable[[], None]:
        def write() -> None:
            stdin.write(line)
            stdin.flush()

        return write

    return {
        "eof": stdin.close,
        "empty-line": written(b"\n"),
        "detach-client": written(b"detach-client\n"),
        "sigterm": lambda: client.send_signal(signal.SIGTERM),
        "sigkill": lambda: client.send_signal(signal.SIGKILL),
    }[name]


def cycle(server: Server, worker: int, end: str, rng: random.Random) -> str | None:
    """Attaches a client to the session of `worker`, sends keys, ends it; what went wrong, if."""
    lines = [b"refresh-client -C 80x24"]
    for _ in range(rng.randint(1, BURST)):
        keys = b"#" + bytes(rng.choice(b"abcdefgh ") for _ in range(rng.randint(1, 600)))
        lines += [b"send-keys -t t%d -H %s" % (worker, keys[at : at + 256].hex(" ").encode())
                  for at in range(0, len(keys), 256)]  # fmt: skip
    client = server.client(worker)
    assert client.stdin is not None  # noqa: S101 - as made by Server.client
    assert client.stdout is not None  # noqa: S101 - as made by Server.client
    time.sleep(rng.uniform(0, 0.05))
    problem = None
    try:
        client.stdin.write(b"\n".join(lines) + b"\n")
        client.stdin.flush()
        time.sleep(rng.uniform(0, 0.02))
        ending(end, client)()
    except BrokenPipeError:  # the client ended already, e.g. as the server did
        pass
    client.stdout.read()
    try:
        client.wait(WAIT)
    except subprocess.TimeoutExpired:
        problem = f"a client of worker {worker} did not end within {WAIT} s"
        client.kill()
        client.wait()
    with contextlib.suppress(BrokenPipeError):
        client.stdin.close()
    return problem


def main() -> int:
    """Runs the cycles; 0 if the server survived them, else 1."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--tmux", default="tmux", help="the tmux binary (default: tmux)")
    parser.add_argument("--ending", choices=ENDINGS, default="eof", help="how a client ends")
    parser.add_argument("--workers", type=int, default=4, help="sessions with a client each")
    parser.add_argument("--cycles", type=int, default=500, help="clients in all, at most")
    parser.add_argument("--seed", type=int, default=1, help="of the keys and pauses")
    args = parser.parse_args()

    server = Server(args.tmux, args.workers)
    lock, done, problems = threading.Lock(), [0], list[str]()

    def worker(number: int) -> None:
        rng = random.Random(args.seed * 1000 + number)  # noqa: S311 - for keys, not secrets
        while server.alive:
            with lock:
                if done[0] >= args.cycles:
                    return
                done[0] += 1
            if problem := cycle(server, number, args.ending, rng):
                problems.append(problem)

    try:
        time.sleep(0.5)  # for the shells to start
        started = time.monotonic()
        threads = [threading.Thread(target=worker, args=(n,)) for n in range(args.workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        elapsed = time.monotonic() - started
        survived = server.alive
    finally:
        server.end()
    outcome = "survived" if survived else "died within"
    print(f"tmux {server.version}, {args.workers} workers, ending {args.ending}: "
          f"the server {outcome} {done[0]} cycles, in {elapsed:.0f} s")  # fmt: skip
    for problem in problems[:3]:
        print(f"  {problem}", file=sys.stderr)
    return 0 if survived else 1


if __name__ == "__main__":
    sys.exit(main())
