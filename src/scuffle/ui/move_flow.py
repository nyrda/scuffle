"""Moving the installation folder from the window: the offer, the check of the new place and the outcome."""
from __future__ import annotations

import threading

from PySide6.QtCore import Signal

from .. import catalog, move
from ..downloads import DONE, FAILED, MoveTask
from ..library import Library, LibraryError
from ..settings import Settings
from .bus import Part, post


def recover(settings: Settings) -> tuple | None:
    """Settle a move a crash interrupted, and say so in a notice. The worker deletes what is left of the other folder."""
    try:
        result = move.recover(settings, delete=False)
    except (LibraryError, OSError, ValueError) as error:
        return (f'An interrupted move of the installation folder could not be settled. {error}', 'error')
    if not result:
        return None
    if result['recovered'] == 'nothing':
        return (move.kept_words(result['kept'], result['destination']), 'info') if result['kept'] else None
    if result['recovered'] == 'finished':
        return (f'The interrupted move of the installation folder was finished. It is now '
                f'{result["destination"]}.', 'info')
    return (f'The interrupted move of the installation folder was undone. It stays at {result["source"]}.', 'info')


class MoveFlow(Part):
    changed = Signal(object)            # the MoveTask of the installation folder
    previewed = Signal(str, dict)       # the folder asked about, what moving there takes

    def __init__(self, window):
        super().__init__(window)
        self.changed.connect(self.on_changed)
        self.previewed.connect(self.on_preview)

    def reason(self) -> str:
        """Why the installation folder cannot move now, or nothing."""
        window = self.window
        if window.moving():
            return 'The installation folder is being moved.'
        if window.phases or window.games.running_now():
            return 'Close the game before moving the installation folder.'
        if window.downloads and any(j.status != DONE for j in window.downloads.jobs):
            return 'Finish or remove every download before moving the installation folder.'
        if window.library and window.library.uninstall_damage():
            return 'The record of an unfinished uninstall is damaged. A client\'s page says what to do.'
        for code in window.library.damaged() if window.library else []:
            return f'Repair {catalog.get(code).label} before moving the installation folder.'
        return ''

    def update_button(self) -> None:
        library = self.window.library
        self.window.settings_page.lock_move(self.reason(), bool(library and library.exists()))

    def open_picker(self):
        window = self.window
        if self.reason() or not window.library:
            return
        window.folder_page.start(str(window.library.root.parent), purpose='move')
        window.stack.setCurrentWidget(window.folder_page)
        window.update_tab_order()
        window.folder_page.path.setFocus()

    def open_page(self, folder: str):
        window = self.window
        window.move_page.load(str(window.library.root), folder)
        window.stack.setCurrentWidget(window.move_page)
        window.update_tab_order()
        library = window.library

        def work():
            # Walking a large installation and reading free space can take a moment.
            post(self.previewed, folder, move.preview(library, folder))

        threading.Thread(target=work, name='scuffle-move-check', daemon=True).start()

    def on_preview(self, folder: str, preview: dict):
        page = self.window.move_page
        if folder == page.destination:
            page.show_preview(preview)
            reason = self.reason()
            if reason and not preview.get('problem'):
                page.set_reason(reason)

    def confirm(self):
        window, page = self.window, self.window.move_page
        reason = self.reason()
        if reason:
            page.set_reason(reason)
            return
        try:
            window.downloads.start_move(page.destination)
        except LibraryError as error:
            page.set_reason(str(error))
            return
        window.stack.setCurrentWidget(window.settings_page)
        window.update_tab_order()
        window.refresh()

    def on_changed(self, task: MoveTask):
        window = self.window
        if task.switched and window.library and not move.same_place(window.library.root, task.destination) \
                and not task.settle:
            # The setting names the new folder now. The page and the list read from it while
            # the old one is deleted, and the queue follows once the move is done.
            window.library = Library(task.destination)
            window.settings_page.show_root(window.settings.root)
        if not task.active:
            self.finish(task)
        window.settings_page.lock_folder(window.folder_lock())
        self.update_button()
        window.refresh()

    def finish(self, task: MoveTask):
        window = self.window
        result, leftover = task.result, task.result.get('leftover')
        rest = f' {move.kept_words(result["kept"], task.destination)}' if result.get('kept') else ''
        if leftover:
            rest = f' The folder {leftover} could not be removed completely. Scuffle tries again on the next start.'
        elif result.get('pending'):
            rest = ' Another program holds a file open. Scuffle finishes the move on the next start.'
        if task.settle:
            if task.status == FAILED:
                window.notify(f'An interrupted move of the installation folder could not be finished. {task.error}',
                              'error', client='')
            elif rest:
                window.notify(rest.strip(), 'info', client='')
            return
        if task.status == FAILED:
            window.notify(f'The installation folder was not moved.{rest} {task.error}', 'error', client='')
        elif result.get('cancelled'):
            window.notify(f'The move was cancelled. The installation folder stays at {task.source}.{rest}', 'info',
                          client='')
        elif result.get('moved'):
            window.settings_page.show_root(window.settings.root)
            window.open_library()
            window.measure_storage()
            window.updates.check()
            window.notify(f'The installation folder is now {task.destination}.{rest}', 'info', client='')
