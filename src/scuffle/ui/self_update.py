"""Scuffle's own updates in the window: the daily check, the download the user asks for and the restart."""
from __future__ import annotations

import threading
import time

from PySide6.QtCore import QUrl, Signal
from PySide6.QtGui import QDesktopServices

from .. import diagnostics, events, selfupdate
from .bus import Part, post


class SelfUpdate(Part):
    found = Signal(object)          # a newer release of Scuffle, or None
    progress = Signal(int, int)
    installed = Signal(str)         # why it failed, or nothing

    def __init__(self, window):
        super().__init__(window)
        self.release = None         # a newer release of Scuffle
        self.state = ''             # '', waiting, downloading or installed, once the user asked
        self.done = (0, 0)
        self.checked = None
        self.restart_after_quit = False
        # Read now, since the Windows package reads it from a file that an update replaces.
        self.running_version = diagnostics.attempt(selfupdate.current, 'unknown')
        self.found.connect(self.on_found)
        self.progress.connect(self.on_progress)
        self.installed.connect(self.on_installed)

    def check(self) -> None:
        """Ask GitHub for a newer Scuffle, at most once a day and only while the user wants that."""
        now = time.monotonic()
        if not self.window.settings.check_self_updates or self.state or (
                self.checked is not None and now - self.checked < selfupdate.CHECK_SECONDS):
            return
        self.checked = now

        def work():
            try:
                post(self.found, selfupdate.latest())
            except Exception:   # offline, or GitHub is busy. The next check tries again
                pass

        threading.Thread(target=work, name='scuffle-self-update-check', daemon=True).start()

    def on_found(self, release) -> None:
        if self.state:
            return
        self.release = release
        self.show()
        if release is None or release.version == self.window.settings.skipped_self_update:
            return
        self.announce(release)

    def announce(self, release) -> None:
        window, settings = self.window, self.window.settings
        text = f'Scuffle {release.version} is out.'
        if release.asset:
            window.notify(text, 'info', 'Update and restart', self.start, client='')
        else:
            how = ' Update it the way you installed it.' if not selfupdate.can_install() else ''
            window.notify(text + how, 'info', 'Release notes', self.open_notes, client='')
        if settings.announced_self_update != release.version and settings.show_notifications:
            settings.announced_self_update = release.version
            settings.save()
            actions = (('self-update', 'Update and restart'),) if release.asset else ()
            window.notifier.show('Scuffle update', f'Scuffle {release.version} is out.', '', 'info', actions)

    def blocker(self) -> str:
        """What Scuffle must not be restarted in the middle of, as a word for the user."""
        window = self.window
        if window.phases or window.games.running_now():
            return 'game'
        if window.downloads and window.downloads.busy():
            return 'download'
        return ''

    def start(self) -> None:
        if self.release is None or not self.release.asset or self.state:
            return
        self.state = 'waiting'
        self.window.clear_notice('')
        self.advance()
        self.show()

    def advance(self) -> None:
        """Download once nothing needs Scuffle to stay as it is, and restart when that is still so."""
        if self.state not in ('waiting', 'installed') or self.blocker():
            return
        if self.state == 'installed':
            self.restart_after_quit = True
            self.state = 'restarting'
            self.window.quit()
            return
        self.state = 'downloading'
        release = self.release

        def work():
            try:
                selfupdate.install(release, lambda done, total: post(self.progress, done, total))
                post(self.installed, '')
            except Exception as error:      # shown in the banner, and Update can be pressed again
                post(self.installed, str(error) or 'The download failed.')

        threading.Thread(target=work, name='scuffle-self-update', daemon=True).start()

    def on_progress(self, done: int, total: int) -> None:
        self.done = (done, total)
        self.show()

    def on_installed(self, problem: str) -> None:
        events.log.info('Scuffle update to %s: %s', self.release.version if self.release else '?',
                        problem or 'installed')
        if problem:
            self.state = ''
            self.window.notify(f'Scuffle could not update itself. {problem}', 'error', 'Release notes',
                               self.open_notes, client='')
        else:
            self.state = 'installed'
            self.advance()
        self.show()

    def skip(self) -> None:
        if self.release is not None:
            self.window.settings.skipped_self_update = self.release.version
            self.window.settings.save()
            self.window.clear_notice('')
            self.show()

    def open_notes(self) -> None:
        if self.release is not None:
            QDesktopServices.openUrl(QUrl(self.release.page))

    def skipped(self) -> bool:
        return bool(self.release and self.release.version == self.window.settings.skipped_self_update)

    def note(self) -> str:
        release, version = self.release, self.running_version
        if release is None:
            return f'You have Scuffle {version}.'
        blocker = self.blocker()
        text = f'You have Scuffle {version}. Scuffle {release.version} is out.'
        if self.state == 'waiting' and blocker:
            return f'{text} It installs when the {blocker} is finished.'
        if self.state == 'downloading':
            done, total = self.done
            return f'{text} Downloading {done * 100 // total}%.' if total else f'{text} Downloading.'
        if self.state == 'installed':
            return f'{text} It is installed and starts when the {blocker or "game"} is finished.'
        if self.skipped():
            return f'{text} You skipped this version.'
        return text

    def show(self) -> None:
        """Say in the settings what is known about a newer Scuffle, and what can be done about it."""
        release = self.release
        self.window.settings_page.show_self_update(
            self.note(), available=release is not None, can_install=bool(release and release.asset),
            busy=bool(self.state), skipped=self.skipped())

    def menu_text(self) -> str:
        """The tray's entry for the update, or nothing when there is none to start."""
        release = self.release
        if release is None or not release.asset or self.state or self.skipped():
            return ''
        return f'Update Scuffle to {release.version}'
