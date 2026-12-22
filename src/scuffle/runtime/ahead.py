"""Start a game's container while the sign-in still runs, and hold its Wine back until it is done. Linux only.

umu-run needs about six seconds before it starts Proton, most of them asleep while it looks for a
container to join. Proton takes the prefix's pfx.lock before it touches the prefix or starts Wine.
Scuffle holds that lock until the sign-in is done, so the two never use the prefix at once.

A Proton that does not wait does no harm either. The game's ticket gets to where its bridge looks
only once the sign-in is done, and a bridge without a ticket ends without starting the game.
"""
from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import threading
import time
from typing import Callable

from .. import system

# What umu-run prints for each look at the running containers. By then it has let go of pfx.lock,
# which it takes itself for a moment, and Proton is still seconds away.
SEARCHING = b'Failed to find bus name'


class AheadStart:
    """A started umu-run whose Proton waits for go()."""

    def __init__(self, start: Callable[[], subprocess.Popen], log: Path, prefix: Path):
        self.log = log
        self.over = threading.Event()
        self.handle = open(prefix / 'pfx.lock', 'ab')       # noqa: SIM115, go() closes it
        self.process = start()
        self.holder = threading.Thread(target=self._hold, name='scuffle-ahead', daemon=True)
        self.holder.start()

    def _hold(self) -> None:
        """Take the lock once umu-run is past its own use of it. Taken sooner, umu-run would wait too."""
        while not self.over.wait(0.05) and self.process.poll() is None:
            try:
                searching = SEARCHING in self.log.read_bytes()
            except OSError:
                continue
            if searching:
                try:
                    system.lock(self.handle, blocking=False)
                except system.LockBusy:
                    pass            # Proton has it already, so it cannot be held back any more
                return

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
        if self.handle.closed:
            return
        self.over.set()
        self.holder.join()
        try:
            # The deepest first and umu-run last. Its children in sessions of their own would outlive it.
            deadline = time.monotonic() + 5
            while (below := process_tree(self.process.pid)[1:]) and time.monotonic() < deadline:
                for pid in reversed(below):
                    end(pid)
                time.sleep(0.02)
            end(self.process.pid)
            self.process.wait()
        finally:
            self.handle.close()


def end(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def process_tree(root: int) -> list[int]:
    """root and every process still running below it, each after the one that started it."""
    children: dict[int, list[int]] = {}
    for entry in Path('/proc').glob('[0-9]*'):
        try:
            state, parent = (entry / 'stat').read_text().rsplit(')', 1)[1].split()[:2]
        except (OSError, ValueError, IndexError):
            continue
        if state != 'Z':        # one that ended and waits for its parent to notice
            children.setdefault(int(parent), []).append(int(entry.name))
    found = [root]
    for pid in found:
        found += children.get(pid, [])
    return found
