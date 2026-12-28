"""Game updates in the window: the check for newer builds, what waits for the user and what installs by itself."""
from __future__ import annotations

import threading

from PySide6.QtCore import Signal

from .. import catalog, events
from ..downloads import DONE, FAILED, PAUSED, QUEUED, RUNNING
from ..library import Library, update_available
from ..ngdp.cdn import CDNClient
from ..settings import cache_dir
from .bus import Part, post


class Updates(Part):
    checked = Signal(dict)      # client -> the newer version, or False when it is current

    def __init__(self, window):
        super().__init__(window)
        # client -> the newer version, False when it is current, or True when a start found a newer one
        self.behind: dict[str, bool | str] = {}
        self.checking = False       # a check is under way
        self._key = None            # the folder, region and language the last check was for
        self.checked.connect(self.on_checked)

    # Checking

    def check(self):
        window = self.window
        self._key = self.key()
        if not window.library:
            return
        library = window.library
        installed = library.installed()     # raises for a folder that cannot be read, so before the check counts as begun
        self.checking = True

        def work():
            found, current = {}, []
            for code in installed:
                try:
                    cdn = CDNClient(cache_dir(), library.state(code)['region'], code)
                    if update_available(library, code, cdn):
                        found[code] = cdn.version['VersionsName']
                    else:
                        found[code] = False
                        current.append((code, cdn))
                except Exception:
                    continue
            post(self.checked, found)
            # After the answer, so its network requests never hold it back.
            for code, cdn in current:
                self.refresh_published(library, code, cdn)

        threading.Thread(target=work, name='scuffle-updates', daemon=True).start()

    def key(self) -> tuple:
        settings = self.window.settings
        return (settings.root, settings.region, settings.locale)

    def check_if_changed(self):
        """Check again when the folder, region or language is another one. Every typing pause in the
        settings saves, and only those change what is current."""
        if self.key() != self._key:
            self.check()

    def refresh_published(self, library: Library, code: str, cdn: CDNClient) -> None:
        """Record a new CDN configuration of the installed build, which is no update. On a worker thread.

        It never stands in the way: a failure or a busy queue leaves it to the next check. A check
        of a folder the window has left since records nothing.
        """
        downloads = self.window.downloads
        if not downloads or downloads.library is not library or self.window.library is not library:
            return
        try:
            if downloads.refresh_published(code, cdn):
                events.log.info('%s: recorded the CDN configuration now published for its build', code)
        except Exception as error:     # a network or folder problem, which the next check meets again
            events.log.info('%s: the CDN configuration was not recorded: %s', code, type(error).__name__)

    def on_checked(self, found: dict):
        self.checking = False
        self.behind.update(found)
        # First, so a client that updates by itself is not announced as waiting for the user.
        self.start_automatic()
        self.announce(found)
        self.window.refresh()

    def announce(self, found: dict):
        """One notification per new version of a client, also across restarts."""
        window, settings = self.window, self.window.settings
        announced = settings.announced_updates
        new = {code: version for code, version in found.items()
               if isinstance(version, str) and announced.get(code) != version}
        for code, version in new.items():
            job = window.downloads.job(code) if window.downloads else None
            # An update on its way says it already, and so does one the user lets run by itself.
            if not (job and job.status != DONE) and not settings.updates_automatically(code):
                # The consent asked for where it matters. The body still opens the client.
                actions = (('update', 'Update now'),) + \
                    ((('always', 'Always update automatically'),) if self.offers_automatic(code) else ())
                window.tell(code, f'Update for {catalog.get(code).label}', f'Version {version} is available.',
                            actions=actions)
            announced[code] = version
        if new:
            settings.save()

    # Updating

    def update_now(self, code: str):
        """Update one client once, as its Update button does."""
        window = self.window
        job = window.downloads.job(code) if window.downloads else None
        if window.library and window.library.state(code) and not window.moving() and not (job and job.status != DONE):
            window.downloads.enqueue(code, 'update')
            window.refresh()

    def update_always(self, code: str):
        """Update this client by itself from now on, the live ones all together, and start with this update."""
        window = self.window
        window.settings.set_updates_automatically(code, True)
        window.settings.save()
        if window.stack.currentWidget() is window.settings_page:
            window.settings_page.load(window.settings, *window.kept_split())
        self.start_automatic()
        window.refresh()

    def start_automatic(self):
        """Queue an update for each client that is behind. The queue checks the user's consent,
        any job the client has and a recent failure of the same update."""
        window = self.window
        if not window.downloads:
            return
        for code, behind in list(self.behind.items()):
            if not behind or not window.library.state(code):
                continue
            # True is a start's own check, which names no version.
            version = behind if isinstance(behind, str) else ''
            previous = window.downloads.job(code)
            if window.downloads.enqueue_automatic(code, version) and previous and previous.status == FAILED:
                window.messages.pop(code, None)     # the failure's message, now that it is tried again

    def stop_automatic(self):
        """Updates queued by consent the user has withdrawn wait for the user, paused."""
        window = self.window
        for job in list(window.downloads.jobs if window.downloads else []):
            if job.automatic and job.status in {QUEUED, RUNNING, PAUSED} and \
                    not window.settings.updates_automatically(job.client):
                window.downloads.pause(job.client)

    def follow_settings(self):
        """The switch for automatic updates may have changed either way."""
        self.stop_automatic()
        self.start_automatic()

    # The user's consent

    def offers_automatic(self, code: str) -> bool:
        """Whether asking to always update automatically means something new for this client.

        A live client the user excepted while the switch is on is not asked again.
        """
        settings = self.window.settings
        if catalog.get(code).optional:
            return code not in settings.auto_update_extra
        return not settings.auto_update

    def show_menu_action(self) -> None:
        """The client's own choice about automatic updates, as the menu opens.

        A live client follows the switch in Settings, so it offers only its exception while the
        switch is on. A test or other client is turned on by itself.
        """
        window, settings = self.window, self.window.settings
        code = window.selected()
        action = window.client_page.auto_action
        installed = bool(code and window.library and window.library.state(code))
        action.setVisible(installed and (catalog.get(code).optional or settings.auto_update))
        if installed:
            action.setText("Don't update automatically" if settings.updates_automatically(code)
                           else 'Update automatically')

    def toggle_automatic(self) -> None:
        window, settings = self.window, self.window.settings
        code = window.selected()
        if not code:
            return
        on = not settings.updates_automatically(code)
        settings.set_updates_automatically(code, on)
        settings.save()
        label = catalog.get(code).label
        if on:
            self.start_automatic()
            window.notify(f'{label} updates automatically, once every game in the installation folder has closed.',
                          'info', client=code)
        else:
            self.stop_automatic()
            window.notify(f'{label} no longer updates automatically. Its updates wait for you.', 'info', client=code)
        window.refresh()
