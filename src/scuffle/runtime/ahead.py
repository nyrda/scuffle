"""Start a game's container while the sign-in still runs, and hold its Wine back until it is done. Linux only.

umu-run needs about six seconds before it starts Proton, most of them asleep while it looks for a
container to join. Proton takes the prefix's pfx.lock before it touches the prefix or starts Wine.
Scuffle holds that lock until the game's ticket is saved, so the two never use the prefix at once.
"""
from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import threading

from .. import system

# What umu-run prints for each look at the running containers. By then it has let go of pfx.lock,
# which it takes itself for a moment, and Proton is still seconds away.
SEARCHING = b'Failed to find bus name'


class AheadStart:
    """A started umu-run whose Proton waits for go()."""

    def __init__(self, process: subprocess.Popen, log: Path, prefix: Path):
        self.process, self.log = process, log
        self.over = threading.Event()
        self.handle = open(prefix / 'pfx.lock', 'ab')       # noqa: SIM115, go() closes it
        self.holder = threading.Thread(target=self._hold, name='scuffle-ahead', daemon=True)
        self.holder.start()

    def _hold(self) -> None:
        """Take the lock once umu-run is past its own use of it. Taken sooner, umu-run would wait too."""
        while not self.over.wait(0.05) and self.process.poll() is None:
            try:
                if SEARCHING in self.log.read_bytes():
                    system.lock(self.handle, blocking=False)
                    return
            except OSError:         # LockBusy too
                continue

    def go(self) -> bool:
        """Let Proton start Wine and the game. False when umu-run has already ended.

        It has when Proton did not wait, since the bridge then found no ticket to start the game with.
        """
        self.over.set()
        self.holder.join()
        self.handle.close()         # and with it the lock
        return self.process.poll() is None

    def cancel(self) -> None:
        """End umu-run and its container before Wine starts in it."""
        if self.over.is_set():
            return
        for pid in process_tree(self.process.pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.process.wait()
        self.go()


def process_tree(root: int) -> list[int]:
    """root and every process started below it."""
    children: dict[int, list[int]] = {}
    for entry in Path('/proc').glob('[0-9]*'):
        try:
            parent = int((entry / 'stat').read_text().rsplit(')', 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        children.setdefault(parent, []).append(int(entry.name))
    found = [root]
    for pid in found:
        found += children.get(pid, [])
    return found
