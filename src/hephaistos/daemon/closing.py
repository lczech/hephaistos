"""What is left of the Terminals that close: looked at each second while any does, else never.

So is what is left of one whose session went with its server, e.g. a program that ignored SIGHUP.

A Terminal whose session closed while processes of it run on, e.g. one that ignores SIGHUP, is
closing until none is left. The Daemon looks each second, so that a program that ends after 3 s or
3 min ends its Terminal within about a second, and a GUI hears of it by its live hints, as of any
write. It starts looking as it starts, after each pass of the Watcher, which observes Terminals,
when its Server closes or kills one, and when a live connection finds the database changed, e.g.
by a Terminal closed by the CLI; idle otherwise. A look that fails, e.g. as the database
is busy, says nothing of what closes, so it looks again each second until one succeeds, with a
new Keeper, which asks systemd again whether it has scopes, e.g. after it did not answer in time.
"""

import asyncio
import logging

from hephaistos.core.observers import terminals as observer
from hephaistos.core.terminals.tmux import TmuxKeeper
from hephaistos.core.utils.errors import HephaistosError
from hephaistos.core.utils.paths import Paths

log = logging.getLogger(__name__)

INTERVAL = 1.0  # seconds between looks while any Terminal closes


class Closing:
    """Looks at the Terminals that close while any does; woken from any thread."""

    def __init__(self, paths: Paths) -> None:
        """Looks at the Terminals in `paths`, once woken."""
        self._paths = paths
        self._woken = asyncio.Event()
        self._woken.set()  # as the Daemon starts, for those closing before it stopped
        self._loop: asyncio.AbstractEventLoop | None = None
        self._failed: type[BaseException] | None = None  # the kind of error last logged

    def wake(self) -> None:
        """Looks now, and on each second while any closes; from any thread, e.g. a request."""
        loop = self._loop
        if loop is not None:
            loop.call_soon_threadsafe(self._woken.set)

    async def run(self) -> None:
        """Looks while woken and any closes, or while looking fails, until cancelled."""
        self._loop = asyncio.get_running_loop()
        while True:
            await self._woken.wait()
            self._woken.clear()
            # One Keeper while they close, as it asks systemd once whether it has scopes; a new
            # one after a failed look, which asks again, as systemd may not have answered then.
            keeper = TmuxKeeper.from_settings(self._paths)
            while (closing := await self._looked(keeper)) is not False:
                await asyncio.sleep(INTERVAL)
                if closing is None:
                    keeper = TmuxKeeper.from_settings(self._paths)

    async def _looked(self, keeper: TmuxKeeper) -> bool | None:
        """Looks once; whether any still closes, None if looking failed.

        A failure is logged once for each kind in a row, not each second it lasts.
        """
        try:
            closing = await asyncio.to_thread(observer.observe_closing, self._paths, keeper)
        except Exception as error:  # logged, and looked at again
            if type(error) is not self._failed:
                if isinstance(error, HephaistosError):
                    log.warning("cannot look at the terminals that close: %s", error)
                else:
                    log.exception("looking at the terminals that close failed")
            self._failed = type(error)
            return None
        if self._failed is not None:
            log.info("looking at the terminals that close again")
            self._failed = None
        return closing
