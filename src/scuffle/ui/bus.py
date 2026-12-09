"""Signals that carry a worker thread's result to the window's thread."""
from __future__ import annotations

from PySide6.QtCore import QObject, Signal


def post(signal, *args) -> None:
    """Emit a signal from a worker thread. Once the window is gone there is no one left to tell.

    A thread can finish after the window closed, such as the running-games scan while the app quits.
    """
    try:
        signal.emit(*args)
    except RuntimeError as error:
        if 'deleted' not in str(error):
            raise


class Bus(QObject):
    """Signals from worker threads to the window. A part of the window with workers of its own has its own."""
    job_changed = Signal(object)
    updates_checked = Signal(dict)
    game_started = Signal(str, object)   # client, Unix time started (keeps settings mutation on the UI thread)
    launch_phase = Signal(str, str)      # client, phase text
    task_finished = Signal(str, str)     # client or '' for sign-in, error text or ''
    update_needed = Signal(str, object)     # the client and the mode its start asked for
    storage_ready = Signal(dict)
    catalog_checked = Signal(str, object)   # region, what discovery found or None
    game_closed = Signal(str, str, bool)    # client, what closing did or an error, forced
    running_scanned = Signal(object, object)   # library, clients whose game runs
    diagnostics_ready = Signal(str)            # the report, or '' when it could not be built
    download_finished = Signal(object, str)    # a job that ran to its end, DONE or FAILED
    # Client, exit code, whether it left a crash report. Windows codes such as 0xC0000005 pass int32.
    game_exited = Signal(str, object, bool)


class Part(QObject):
    """A part of what the window does that keeps its own state, and reaches the rest through the window."""

    def __init__(self, window):
        super().__init__(window)
        self.window = window
