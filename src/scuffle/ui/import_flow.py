"""Importing a client from an installation the user already has: the search, the chosen folder and the installs."""
from __future__ import annotations

from pathlib import Path
import sys
import threading

from PySide6.QtCore import QTimer, Signal

from .. import catalog, imports
from ..downloads import DONE, FAILED
from ..library import LibraryError
from .bus import Part, post


class ImportFlow(Part):
    found = Signal(int, object)         # search number, an installation to import
    searched = Signal(int, bool)        # search number, whether it looked everywhere
    picked = Signal(int, object, str)   # search number, installations in a chosen folder, or why none

    def __init__(self, window):
        super().__init__(window)
        self.search = 0             # the current search. Results of an older one are dropped
        self.searching = False
        self.found.connect(self.on_found)
        self.searched.connect(self.on_searched)
        self.picked.connect(self.on_picked)

    def reason(self, code: str) -> str:
        """Why a client cannot be imported now, in a few words, or nothing."""
        window = self.window
        if not window.library:
            return 'choose an installation folder first'
        if window.library.state(code):
            return 'installed'
        if window.library.damage(code):
            return 'damaged, repair it first'
        job = window.downloads.job(code) if window.downloads else None
        if job and job.status not in {DONE, FAILED}:
            return 'has a download'
        return ''

    def codes(self) -> set[str]:
        return {code for found in self.window.import_page.found for code in found.clients}

    def show_blocked(self) -> None:
        """Say on the open page which of the found clients cannot be imported now."""
        self.window.import_page.set_blocked({c: r for c in self.codes() if (r := self.reason(c))})

    def open(self):
        window = self.window
        code = window.selected()
        if not code or window.stack.currentWidget() is window.sign_in_page:
            return
        if not window.library:
            window.setup_folder('import')
            return
        # A recovered library can already have the selected client. The page blocks
        # that client individually so others can still be imported.
        self.search += 1
        number, exclude = self.search, window.library.root
        places = 'Program Files, Battle.net\'s records and local drives' if sys.platform == 'win32' else \
            'Wine prefixes, Steam, Lutris, ~/Games and mounted drives'
        window.import_page.start(code, f'Looking in {places}…')
        self.searching = True
        window.stack.setCurrentWidget(window.import_page)
        window.client_list.set_active(False)
        window.import_page.choose.setFocus()
        window.refresh()

        def work():
            search = imports.Search(exclude=exclude, cancelled=lambda: number != self.search)
            try:
                for found in search:
                    post(self.found, number, found)
            except Exception:       # an unreadable place ends the search early. Choosing a folder still works
                search.complete = False
            post(self.searched, number, search.complete)
        threading.Thread(target=work, name='scuffle-import-search', daemon=True).start()
        # A folder that hangs in the kernel, such as a stalled drive, cannot be interrupted.
        # The page stops waiting for it.
        QTimer.singleShot(int(imports.SEARCH_SECONDS * 1000) + 3000, self,
                          lambda: self.on_searched(number, False))

    def on_found(self, number: int, found) -> None:
        if number == self.search:
            self.window.import_page.add(found)
            self.window.refresh()

    def on_searched(self, number: int, complete: bool) -> None:
        if number != self.search or not self.searching:
            return
        self.searching = False
        page = self.window.import_page
        if complete:
            page.set_status('' if page.found else 'No installation found. Choose its folder if you have one.')
        else:
            page.set_status(f'The search stopped after {imports.SEARCH_SECONDS} seconds. '
                            'Choose the folder if yours is not listed.')

    def stop(self) -> None:
        """Drop the current search. One that still runs stops at its next folder."""
        self.search += 1
        self.searching = False

    def close(self):
        self.stop()
        self.window.show_client_page()

    def choose_folder(self):
        window = self.window
        # Home, not the found installation's folder, whose drive the window must not wait for.
        window.import_folder_page.start(str(Path.home()))
        window.stack.setCurrentWidget(window.import_folder_page)
        window.update_tab_order()
        window.import_folder_page.tree.setFocus()

    def return_to_import(self):
        window = self.window
        window.stack.setCurrentWidget(window.import_page)
        window.update_tab_order()
        window.import_page.choose.setFocus()

    def on_folder_chosen(self, folder: str):
        window = self.window
        self.return_to_import()
        window.import_page.set_reason('')
        self.stop()
        number, exclude = self.search, window.library.root
        window.import_page.set_status('Reading the chosen folder…')

        def work():
            path = Path(folder)
            if not path.is_dir():
                post(self.picked, number, [], 'This folder does not exist or cannot be read.')
                return
            if imports.overlaps(path, exclude):
                post(self.picked, number, [], 'This folder is part of the Scuffle installation folder. '
                                              'Choose an installation outside it.')
                return
            try:
                post(self.picked, number, [imports.inspect(path, 'Chosen folder')], '')
                return
            except imports.NotImportable as error:
                reason = str(error)
            # A folder above the installation, such as a drive or Program Files.
            search = imports.Search([imports.Place(path, 'Chosen folder', 2)], seconds=5, exclude=exclude,
                                    cancelled=lambda: number != self.search)
            try:
                found = list(search)
            except Exception:
                found = []
            post(self.picked, number, found, '' if found else reason)
        threading.Thread(target=work, name='scuffle-import-folder', daemon=True).start()

    def on_picked(self, number: int, found: list, reason: str) -> None:
        if number != self.search:
            return
        page = self.window.import_page
        page.set_status('')
        page.set_reason(reason)
        for index, item in enumerate(found):
            page.add(item, select=index == 0)
        self.window.refresh()

    def confirm(self):
        window, page = self.window, self.window.import_page
        found, codes = page.selected(), page.chosen_clients()
        if not found or not codes:
            page.set_reason('Choose an installation and at least one client.')
            return
        # The state can change while the page is open, such as a download that started meanwhile.
        blocked = [f'{catalog.get(c).label}: {r}' for c in codes if (r := self.reason(c))]
        if blocked:
            page.set_reason('Cannot import ' + '; '.join(blocked) + '.')
            window.refresh()
            return
        try:
            for code in codes:
                window.downloads.enqueue(code, 'install', seed_from=str(found.path),
                                         copy_settings=page.copy.isChecked())
        except LibraryError as error:
            page.set_reason(str(error))
            return
        self.stop()
        # A hidden client is listed again by its download.
        window.populate()
        if page.code not in codes:
            window.client_list.select(codes[0])
        window.show_client_page()
