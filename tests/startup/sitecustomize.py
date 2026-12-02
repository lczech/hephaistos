"""Imported by each Python process that a test run starts, as `site` imports `sitecustomize`
from PYTHONPATH (set by `failures.py`): it dumps the stacks of its threads at DUMP, into a
file of its own in the directory STACKS names, which a failed test reports.

The file is named by the process ID, its start time and the file it executes (`IDENTITY`), so
that the signal reaches neither another process taking that ID nor this one once it executes
another program, which resets what it does at a signal; a forked child makes its own, as it would
write into its parent's.

As `sitecustomize` on PYTHONPATH, it stands in for one the Python installed may have, e.g. that of
Ubuntu installing the hook of apport, which the tests do not need.
"""

import faulthandler
import os
import signal
from pathlib import Path

#: The directory of the files of the stacks, in the environment that the test run sets.
STACKS = "PYTEST_HEPHAISTOS_STACKS"
#: The signal at which the stacks are dumped: one that a process not handling it ignores, as
#: Linux has it by default, so that one that executed another program since it was looked at
#: is not ended by it.
DUMP = signal.SIGURG


def identity(process: Path) -> str:
    """The process at `process`, a directory of /proc, by its ID, start time (clock ticks since
    boot) and the device and inode of the file it executes."""
    # The name before the fields may be any bytes.
    stat = process.joinpath("stat").read_text(encoding="utf-8", errors="replace")
    started = stat.rpartition(")")[2].split()[19]
    executed = process.joinpath("exe").stat()
    return f"{process.resolve().name}-{started}-{executed.st_dev}-{executed.st_ino}"


def _dumping() -> None:
    """Dumps the stacks of all threads at DUMP, appending to the file of this process."""
    if (directory := os.environ.get(STACKS)) and Path("/proc/self/stat").exists():
        name = Path(directory) / identity(Path("/proc/self"))
        kept = name.open(
            "a", encoding="utf-8"
        )  # open while the process runs, for faulthandler to write to
        faulthandler.register(DUMP, file=kept, all_threads=True)


if __name__ == "sitecustomize":  # as `site` imports it, not as `failures.py` does, for STACKS
    _dumping()
    os.register_at_fork(after_in_child=_dumping)
