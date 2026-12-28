"""Starts asked for from outside the window: the shortcut that started this process, and later starts of Scuffle."""
from __future__ import annotations

from PySide6.QtCore import QTimer, Signal

from .. import catalog, instance
from ..downloads import DONE, FAILED
from .bus import Part, post


class StartRequests(Part):
    received = Signal(object, object)       # a later start's request, the way to answer it

    def __init__(self, window):
        super().__init__(window)
        self.waiters: list[tuple] = []          # (client, wait for its exit, called when done)
        self.from_shortcut: set[str] = set()    # clients a shortcut is starting
        self.leaving = False        # the shortcut that started this process is done with it
        self.received.connect(self.on_request)

    def serve(self, window: instance.Window) -> None:
        """Answer later starts of Scuffle, such as a shortcut's, from this window."""
        window.serve(lambda request, reply: post(self.received, request, reply))

    def on_request(self, request: dict, reply) -> None:
        if 'play' not in request:
            # Scuffle was started again, so its window comes to the front. A start at sign-in
            # finds it running already and leaves it where it is.
            if not request.get('tray'):
                self.window.present()
            reply.send(ok=True)
            reply.close()
            return
        code, mode, wait = request['play'], request.get('mode'), request.get('wait') is True
        problem = self.shortcut_problem(code, mode)
        if problem:
            reply.send(error=problem)
            reply.close()
            return
        # Kept by a waiting start, which watches the game itself if this window closes first.
        library = self.window.library
        executable = library.executable(code) if library else None
        reply.send(ok=True, executable=str(executable) if executable else None)
        if not wait:
            reply.close()
        finished = (lambda: (reply.send(finished=True), reply.close())) if wait else None
        self.play_shortcut(code, mode, wait=wait, finished=finished)

    def start_shortcut(self, request: dict) -> None:
        """This process was started by a shortcut. It quits when done, unless the window was shown."""
        code, mode = request['play'], request.get('mode')
        problem = self.shortcut_problem(code, mode)
        if problem:
            self.window.notify(problem, 'error', client='')
            return
        self.play_shortcut(code, mode, wait=request.get('wait') is True, finished=self.leave)

    @staticmethod
    def shortcut_problem(code, mode) -> str:
        if not isinstance(code, str) or not catalog.is_product(code):
            return f'{code!r} is not a World of Warcraft client.'
        client = catalog.get(code)
        if mode is not None and mode not in [m.id for m in client.modes]:
            return f'{client.label} has no game mode {mode!r}.'
        return ''

    def play_shortcut(self, code: str, mode: str | None, *, wait: bool = False, finished=None) -> None:
        """Start a client as its Play button does. Anything the client needs first, such as an
        update or a sign-in, opens the window on it instead of starting the game.

        finished is called once there is nothing left to wait for: when the game has exited,
        or without wait, once it runs or could not start.
        """
        window = self.window
        if finished:
            self.waiters.append((code, wait, finished))
        label = catalog.get(code).label
        job = window.downloads.job(code) if window.downloads else None
        if not window.library:
            window.present()                # the notice asks for a folder
        elif code in window.phases:
            pass                            # already starting, and its waiter waits for it
        elif window.library.running(code):
            window.games.saw(code)          # before the scan sees it, so a waiter waits
        elif window.library.damage(code):
            window.present(code)            # its page says what is wrong and repairs it
        elif not window.library.state(code):
            window.notify(f'{label} is not installed. Install it to start it from a shortcut.', 'info', client=code)
        elif job and job.status == FAILED:
            window.present(code)            # its page shows the failure and the way to retry
        elif window.plays_past_update(code):
            self.from_shortcut.add(code)
            window.play(code, mode)
        elif job and job.status != DONE:
            work = {'install': 'download', 'update': 'update', 'verify': 'file check', 'repair': 'repair'}
            window.notify(f'{label} can start once its {work.get(job.kind, "current job")} is done.', 'info', client=code)
        elif not window.library.playable(code):
            window.notify(f'{label} has an unfinished update. Resume it before playing.', 'info', client=code)
        elif window.updates.behind.get(code):
            self.from_shortcut.add(code)
            window.on_update_needed(code)
        else:
            self.from_shortcut.add(code)
            window.play(code, mode)
        window.refresh()

    def settle(self) -> None:
        """Tell each waiting start that its game runs, or has ended, once that is so."""
        window = self.window
        for waiter in list(self.waiters):
            code, wait, finished = waiter
            started = window.phases.get(code) == 'Running'
            if (started and not wait) or (code not in window.phases and not window.games.is_running(code)):
                self.waiters.remove(waiter)
                finished()
        if self.leaving and window.unseen:
            QTimer.singleShot(0, self.quit_unseen)

    def leave(self) -> None:
        self.leaving = True

    def quit_unseen(self) -> None:
        """End a shortcut's process that never showed its window, once nothing else is starting."""
        window = self.window
        launching = any(phase != 'Running' for phase in window.phases.values())
        if window.unseen and not window.closing_down and not self.waiters and not launching:
            window.quit()       # the full close, which with the tray setting on would only hide
