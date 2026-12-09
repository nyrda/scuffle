"""The games that run, whoever started them: finding them, closing one, and Shift for a force quit."""
from __future__ import annotations

import threading
import time

from PySide6.QtCore import QTimer, Qt, Signal
from PySide6.QtWidgets import QApplication

from .. import catalog, events
from .bus import Part, post

CLOSE_GRACE = 20      # seconds a game gets to quit before Force quit is suggested


class Games(Part):
    scanned = Signal(object, object)    # library, clients whose game runs
    closed = Signal(str, str, bool)     # client, what closing did or an error, forced

    def __init__(self, window):
        super().__init__(window)
        self.seen: set[str] = set()           # clients whose game ran at the last scan, whoever started it
        self._scanned_at = float('-inf')
        self._scanning = False
        self.closing: dict[str, float] = {}   # client -> when it was asked to close
        self.forced: set[str] = set()         # clients force quit since they started
        self._shift_held = False              # Shift turns Close game into Force quit while it is held
        self.shift_timer = QTimer(self)
        self.shift_timer.timeout.connect(self.watch_shift)
        self.scanned.connect(self.on_scanned)
        self.closed.connect(self.on_closed)

    # Which games run

    def running_now(self) -> set[str]:
        """Clients whose game runs, including one Scuffle did not start.

        Reading every process takes tens of milliseconds, so a worker refreshes this at most
        every 2 s and the window shows the last result. Actions that need certainty check again.
        """
        library = self.window.library
        if library and not self._scanning and time.monotonic() - self._scanned_at >= 2:
            self._scanning = True

            def work():
                try:
                    found = self.scan(library)
                except Exception:   # a vanished folder or process; the next scan tries again
                    found = None
                post(self.scanned, library, found)
            threading.Thread(target=work, name='scuffle-running', daemon=True).start()
        return self.seen if library else set()

    @staticmethod
    def scan(library) -> set[str]:
        return set(library.running_games())

    def saw(self, code: str) -> None:
        """A game known to run before the next scan finds it."""
        self.seen = self.seen | {code}

    def scan_soon(self) -> None:
        """A game started or ended, so the next look does not wait for the last scan to grow old."""
        self._scanned_at = float('-inf')

    def on_scanned(self, library, found) -> None:
        window = self.window
        self._scanning = False
        self._scanned_at = time.monotonic()
        if library is window.library and found is not None and found != self.seen:
            self.seen = found
            window.refresh()
        if library is window.library and found is not None:
            # Every scan, so an update that found a game itself is released once the scan finds none.
            window.sync_game_downloads()

    def is_running(self, code: str) -> bool:
        """Running and past its start, so it can be closed."""
        phases = self.window.phases
        return phases.get(code) == 'Running' or (code not in phases and code in self.running_now())

    def ended(self, code: str) -> None:
        """A start of this client is over, whether its game ran or not."""
        self.closing.pop(code, None)
        self.forced.discard(code)
        self.scan_soon()        # the game is gone, so the list should not wait to say so

    # Closing a game

    def close(self, code: str, *, force: bool = False) -> None:
        window = self.window
        events.log.info('closing %s%s, as the user asked', code, ' by force' if force else '')
        executable, processes = window.library.executable(code), window.library.game_processes(code)
        if force:
            self.forced.add(code)       # its exit is not a crash
        else:
            # The grace time counts from the click, however long the request itself takes.
            asked = self.closing[code] = time.monotonic()
            QTimer.singleShot(CLOSE_GRACE * 1000, self, lambda: self.close_overdue(code, asked))
        window.refresh()

        def work():
            try:
                result = window.launcher().runtime.close(executable, processes, force=force)
            except Exception as error:  # shown in the banner
                result = str(error) or 'The game could not be closed.'
            post(self.closed, code, result, force)

        threading.Thread(target=work, name='scuffle-close', daemon=True).start()

    def on_closed(self, code: str, result: str, force: bool) -> None:
        from ..runtime.game import ASKED, NO_WINDOW, NOT_RUNNING
        label = catalog.get(code).label
        if result != ASKED or force:
            self.closing.pop(code, None)   # an asked game quits in its own time, watched by close_overdue
        if result == NO_WINDOW and not force:
            # Nothing is left to ask. A game hangs like this after it quit and saved its settings,
            # so ending it is the close the user asked for.
            events.log.info('%s has no window to close', code)
            self.close(code, force=True)
            return
        if result == NO_WINDOW:
            self.window.notify(f'{label} could not be ended.', 'error', client=code)
        elif result not in (ASKED, NOT_RUNNING):
            self.window.notify(result, 'error', client=code)
        self.scan_soon()
        self.window.refresh()

    def close_overdue(self, code: str, asked: float) -> None:
        if self.closing.get(code) != asked:
            return
        self.closing.pop(code, None)
        self.scan_soon()
        if self.is_running(code):
            self.window.notify(f'{catalog.get(code).label} has not closed. Hold Shift and press Force quit to end it.',
                               'error', client=code)
        self.window.refresh()

    def watch_shift(self):
        """Shift turns Close game into Force quit at once, wherever the focus is.

        Asked a few times a second while the window shows. A filter on every event of the
        application would also see the sign-in window's browser engine, whose objects Python
        cannot hold, and that ends the process.
        """
        held = bool(QApplication.queryKeyboardModifiers() & Qt.ShiftModifier)
        if held != self._shift_held:
            self._shift_held = held
            code = self.window.selected()
            if code and self.is_running(code):
                self.window.refresh_client(code)
