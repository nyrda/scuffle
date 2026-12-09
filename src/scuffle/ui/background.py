"""Scuffle while its window is hidden: the tray icon, what its menu says, and the way back to the window."""
from __future__ import annotations

import time

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from .. import catalog
from ..downloads import DONE, FAILED, PAUSED, QUEUED, RUNNING
from .bus import Part
from .tray import PLAY_LIMIT, Tray

TRAY_GRACE = 20       # seconds a start in the tray waits for a tray bar that starts after Scuffle


class Background(Part):
    def __init__(self, window):
        super().__init__(window)
        self.in_tray = False                    # the window is hidden, and the tray icon is the way back
        self.grace = float('-inf')              # until then a start in the tray waits for the tray bar
        self.tray = Tray(window)
        self.tray.menu.aboutToShow.connect(self.refresh)
        self.tray.show_window.connect(window.show_window)
        self.tray.pause_all.connect(lambda: window.downloads and window.downloads.pause_all())
        self.tray.resume_all.connect(lambda: window.downloads and window.downloads.resume_all())
        self.tray.play.connect(self.play)
        self.tray.check_now.connect(window.check_now)
        self.tray.self_update.connect(window.self_update.start)
        self.tray.quit.connect(window.quit)
        # While the window is hidden, a tray that went away, such as a panel that quit, brings it back.
        self.tray_check = QTimer(self)
        self.tray_check.timeout.connect(self.check_tray)
        self.tray_check.setInterval(5000)

    # Hiding and coming back

    def hide_to_tray(self):
        self.window.settings.save()
        # The hidden window is no last window to close, and a menu closing must not quit either.
        QApplication.setQuitOnLastWindowClosed(False)
        self.in_tray = True
        self.window.hide()
        self.tray_check.start()
        self.window.sync_timer()

    def leave_tray(self):
        """The window is about to show again."""
        QApplication.setQuitOnLastWindowClosed(True)
        self.in_tray = False
        self.tray_check.stop()

    def check_tray(self):
        # A start at sign-in can come before the tray bar, which gets a moment to appear.
        if self.in_tray and not self.tray.available() and time.monotonic() >= self.grace:
            self.window.show_window()       # never a process the user cannot reach

    def start_in_tray(self):
        """Started at sign-in: hidden in the tray, or shown once it is clear the desktop has none."""
        self.grace = time.monotonic() + TRAY_GRACE
        self.hide_to_tray()

    def close(self):
        self.tray_check.stop()
        self.tray.hide()

    # The tray's menu

    def refresh(self):
        window = self.window
        jobs = window.downloads.jobs if window.downloads else []
        self.tray.show_state(self.downloads_line(),
                             can_pause=any(j.status in {QUEUED, RUNNING} for j in jobs),
                             can_resume=any(j.status == PAUSED for j in jobs),
                             clients=self.clients(), next_check=self.next_check_line(),
                             can_check=not window.updates.checking, self_update=window.self_update.menu_text())

    def next_check_line(self) -> str:
        """When the update check runs next, for the tray. Nothing without an installed client."""
        window = self.window
        if not window.library or not window.library.installed():
            return ''
        if window.updates.checking:
            return 'Checking for updates…'
        minutes = max(1, -(-window.update_timer.remainingTime() // 60_000))
        return f'Next check in {minutes} min'

    def downloads_line(self) -> str:
        """The state of the downloads in a few words, for the tray."""
        downloads = self.window.downloads
        current = downloads.current() if downloads else None
        jobs = downloads.jobs if downloads else []
        if current:
            verb = {'install': 'Installing', 'update': 'Updating', 'verify': 'Verifying',
                    'repair': 'Repairing', 'uninstall': 'Uninstalling'}[current.kind]
            line = f'{verb} {catalog.get(current.client).label}'
            return f'{line} · {current.fraction:.0%}' if current.total_bytes else line
        counts = [(sum(1 for j in jobs if j.status == status), word) for status, word in
                  [(QUEUED, 'waiting'), (PAUSED, 'paused'), (FAILED, 'failed')]]
        parts = [f'{count} {word}' for count, word in counts if count]
        total = sum(count for count, _ in counts)
        return f'Downloads: {", ".join(parts)}' if total else 'No downloads'

    def start_label(self, code: str) -> str:
        """What the main button starts for an installed client that is idle, or '' when it starts nothing."""
        window = self.window
        job = window.downloads.job(code) if window.downloads else None
        past = window.plays_past_update(code)
        if not window.library or not window.library.state(code) or (job and job.status != DONE and not past) \
                or code in window.phases or window.games.is_running(code):
            return ''
        if window.stack.currentWidget() is window.sign_in_page:
            return ''           # the window locks every other client during a sign-in too
        return ('Update' if window.updates.behind.get(code) and not past
                else 'Play' if window.accounts.signed_in() else 'Sign in and play')

    def clients(self) -> list[tuple[str, str, bool]]:
        """The clients the menu can start, most recently played first, each with what choosing it does."""
        window = self.window
        installed = set(window.library.installed()) if window.library else set()
        codes = [c.code for c in window.listed() if c.code in installed]
        codes.sort(key=lambda code: -window.settings.last_played.get(code, 0))
        clients = []
        for code in codes[:PLAY_LIMIT]:
            label, action = catalog.get(code).label, self.start_label(code)
            clients.append((code, f'{action} {label}' if action else f'{label} · {window.status(code)[0]}',
                            bool(action)))
        return clients

    def play(self, code: str):
        """The same as the main button, checked again since the menu was filled."""
        if self.start_label(code):
            self.window.start(code)
        self.window.refresh()
