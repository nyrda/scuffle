"""Keeping the client catalog current in the window: asking the version service and showing what it said."""
from __future__ import annotations

import threading

from PySide6.QtCore import Signal

from .. import battlenet, catalog, discovery
from ..settings import cache_dir
from .bus import Part, post


class CatalogRefresh(Part):
    checked = Signal(str, object)       # region, what discovery found or None

    def __init__(self, window):
        super().__init__(window)
        self._region = window.settings.region
        self._discovering: set[str] = set()     # regions being checked
        # The last lists from the version service and Battle.net, so the window starts without waiting.
        self.state = self.restore()             # checking, offline, stale (an earlier answer) or ready
        self.checked.connect(self.on_checked)

    def restore(self) -> str:
        discovery.restore(cache_dir(), self._region)
        return 'ready' if catalog.checked() else 'checking'

    def discover(self, force: bool = False):
        """Ask the version service for the current clients, when the cached answer is old."""
        region = self.window.settings.region
        snapshot = discovery.load(cache_dir(), region)
        if region in self._discovering or (discovery.fresh(snapshot) and not force):
            return
        if force:
            self.state = 'checking'
            self.window.settings_page.show_catalog_state('checking')
        self._discovering.add(region)
        cache = cache_dir()

        def work():
            try:
                result = discovery.refresh(region, cache, snapshot)
                discovery.save(cache, result)
            except Exception:       # offline, or the service changed. The last list stays.
                result = None
            post(self.checked, region, result)

        threading.Thread(target=work, name='scuffle-catalog', daemon=True).start()

    def on_checked(self, region: str, snapshot):
        self._discovering.discard(region)
        if region != self.window.settings.region:
            self.discover()         # the region changed while this one was checked
            return
        if snapshot:
            table = battlenet.current(cache_dir())
            catalog.apply(snapshot['products'], table['installs'], table.get('dropped'))
        # A failed check with an earlier answer shows that answer, and says it is old.
        self.state = ('ready' if snapshot else 'stale') if catalog.checked() else 'offline'
        self.show()

    def checked_at(self) -> int:
        snapshot = discovery.load(cache_dir(), self.window.settings.region)
        return snapshot['checked_at'] if snapshot else 0

    def follow_region(self):
        """The settings were saved. Versions differ by region, so another region has another list."""
        if self.window.settings.region != self._region:
            # The cached list for it shows until it is checked.
            self._region = self.window.settings.region
            self.state = self.restore()
            self.discover()
        self.show()

    def show(self):
        window = self.window
        window.settings_page.set_clients(window.offered())
        window.settings_page.show_catalog_state(self.state, self.checked_at())
        window.populate()
        window.refresh()
