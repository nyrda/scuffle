"""The settings page."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
import shutil
import sys

from PySide6.QtCore import QTimer, QUrl, Qt, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QCheckBox, QComboBox, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton,
                               QScrollArea, QSpinBox, QVBoxLayout, QWidget)

from ... import catalog
from ...events import newest_proton_log
from ...launch import log_dir
from ...settings import LOCALE_NAMES, MEGABYTE, REGIONS, Settings
from ..launch_options import LaunchSettings
from ..style import SPACING, size_text
from ..widgets import Segmented, fixed, label
from .base import GUTTER, PAGE_MARGINS, ROW_WIDTH, Page, card, column, number_margins, row, scrolling, speed_limit_box
from .folder import suggested_folder


class FolderField(QLineEdit):
    """A read-only path that opens the folder picker when clicked."""

    clicked = Signal()

    def mousePressEvent(self, event):
        super().mousePressEvent(event)
        if event.button() == Qt.LeftButton:
            self.clicked.emit()


class SettingsPage(Page):
    """The settings, in sections chosen at the top. Every choice saves at once."""

    SECTIONS = [('general', 'General'), ('clients', 'Clients'), ('downloads', 'Downloads'), ('launch', 'Launch'),
                ('diagnostics', 'Diagnostics')]
    CATEGORIES = [(catalog.LIVE, 'Live clients', 'Untick a client to leave it out of the list. '
                   'Hiding a client keeps it installed.'),
                  (catalog.TEST, 'Test clients', 'PTRs and betas. Showing one does not install it. '
                   'They connect to test realms, which need account access.'),
                  (catalog.OTHER, '', 'Other builds Blizzard publishes openly, such as event and submission '
                   'builds. Many are old and may not connect.')]

    # Every note a client row can show, for the width of their column.
    NOTES = ['Installed', 'Downloading', 'Queued', 'Paused', 'Install failed', 'Update failed', 'Needs repair',
             'Repair failed', 'Not in this region', 'Older than live', 'Old build', 'Runs 12.12.12']

    self_update_clicked = Signal()
    self_update_notes_clicked = Signal()
    self_update_skipped = Signal()
    saved = Signal()
    recheck_catalog = Signal()
    closed = Signal()
    choose_folder = Signal(str)
    copy_diagnostics = Signal()
    move_folder = Signal()
    start_at_sign_in = Signal(bool)      # an entry outside the settings file, which the window writes

    def __init__(self):
        super().__init__()
        self.settings: Settings | None = None
        self.installed: set[str] = set()
        self.downloading: dict[str, str] = {}
        body_layout = scrolling(self, margins=(PAGE_MARGINS[0], 4, PAGE_MARGINS[2], PAGE_MARGINS[3]))
        self.scroll = self.findChild(QScrollArea)
        # The title, the autosave note, Close and the sections stay above the scrolling cards.
        header = QWidget()
        header_layout = QVBoxLayout(header)
        header_layout.setContentsMargins(PAGE_MARGINS[0], PAGE_MARGINS[1], PAGE_MARGINS[2] + GUTTER, 10)
        self.layout().insertWidget(0, header)
        self.fixed_top(self.layout())
        content = self.centre(column(body_layout))
        self.build_header(header_layout)
        self.on_escape(self.closed.emit)
        self.section_layouts: dict[str, QVBoxLayout] = {}
        self.section_widgets: dict[str, QWidget] = {}
        for name, _ in self.SECTIONS:
            widget = QWidget()
            layout = QVBoxLayout(widget)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(0)
            content.addWidget(widget)
            self.section_widgets[name], self.section_layouts[name] = widget, layout
        self.build_general()
        self.build_clients()
        self.build_downloads()
        self.build_launch()
        self.build_diagnostics()
        for layout in self.section_layouts.values():
            layout.addStretch()
        body_layout.addStretch()
        self.section = ''
        self.show_section('general')

        self._loading = False
        for widget in [self.region, self.locale]:
            # Long entries such as Proton build names must not widen the page past a small window.
            widget.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            widget.setMinimumContentsLength(5)
            widget.currentIndexChanged.connect(self.apply)
        self.root.textChanged.connect(self.update_free)
        self.set_clients(catalog.clients())

    # Building the page

    def build_header(self, header_layout: QVBoxLayout) -> None:
        title_row = QHBoxLayout()
        title_row.setSpacing(12)
        title_block = QVBoxLayout()
        title_block.setSpacing(2)
        self.title_label = label('Settings', 'pagetitle')
        title_block.addWidget(self.title_label)
        self.saved_note = label('Changes save automatically.', 'small')
        title_block.addWidget(self.saved_note)
        self._note_timer = QTimer(self)
        self._note_timer.setSingleShot(True)
        self._note_timer.setInterval(1600)
        self._note_timer.timeout.connect(self.update_saved_note)
        title_row.addLayout(title_block)
        title_row.addStretch()
        self.close_button = close = fixed(QPushButton('Close'), 96)
        close.setToolTip('Close the settings (Esc)')
        close.clicked.connect(self.closed.emit)
        title_row.addWidget(close)
        header_column = self.centre(column(header_layout))
        header_column.addLayout(title_row)
        header_column.addSpacing(14)
        self.sections = Segmented()
        self.sections.set_options(self.SECTIONS, 'general')
        self.sections.changed.connect(self.show_section)
        header_column.addWidget(self.sections, 0, Qt.AlignLeft)

    def build_general(self) -> None:
        general = self.section_layouts['general']
        self.build_folder_card(general)
        self.build_region_card(general)
        self.build_notifications_card(general)
        self.build_self_update_card(general)

    def build_folder_card(self, general: QVBoxLayout) -> None:
        self.root = fixed(FolderField())
        # Changed only through Choose…, so a half-typed path never becomes the folder.
        self.root.setReadOnly(True)
        self.root.setFocusPolicy(Qt.NoFocus)
        self.root.setPlaceholderText('No folder chosen')
        self.root.setCursor(Qt.PointingHandCursor)
        self.root.setToolTip('Click to choose another folder')
        self.root.clicked.connect(lambda: self.browse.isEnabled() and self.choose_root())
        self.browse = fixed(QPushButton('Choose…'))
        self.browse.clicked.connect(self.choose_root)
        # Choose… only points Scuffle at another folder. Move… takes everything along.
        self.move_button = fixed(QPushButton('Move…'))
        self.move_button.clicked.connect(self.move_folder.emit)
        self.move_button.hide()             # shown once there is an installation to move
        self.folder_locked = ''
        folder = QHBoxLayout()
        folder.setSpacing(SPACING)
        folder.addWidget(self.root, 1)
        folder.addWidget(self.browse)
        folder.addWidget(self.move_button)
        self.free = label('', 'small', wrap=True)
        grid = card(general, 'Installation folder',
                         'All clients share this folder. Battle.net must not manage it.')
        row(grid, 'Folder', folder)
        grid.addWidget(self.free, grid.rowCount(), 1)

    def build_region_card(self, general: QVBoxLayout) -> None:
        self.region = fixed(QComboBox())
        for code, name in REGIONS.items():
            self.region.addItem(name, code)
        self.locale = fixed(QComboBox())
        for code, name in LOCALE_NAMES.items():
            self.locale.addItem(name, code)
        grid = card(general, 'Region and language',
                         'They apply to new installs. Installed clients keep their own.')
        row(grid, 'Region', self.region)
        row(grid, 'Language', self.locale)

    def build_notifications_card(self, general: QVBoxLayout) -> None:
        grid = card(general, 'Notifications and tray',
                         'Notifications say when a download finishes or fails, when a client has a new '
                         'version, and when a game quits unexpectedly.')
        self.show_notifications = QCheckBox('Show notifications')
        self.keep_in_tray = QCheckBox('Keep running in the tray when the window is closed')
        self.keep_in_tray.setToolTip('Downloads keep running. Quit Scuffle from the tray icon\'s menu.')
        # Without a tray, a hidden window could not come back, so closing it always quits.
        self.tray_note = label('This desktop has no system tray, so closing the window quits Scuffle.',
                               'small', wrap=True)
        self.tray_note.hide()
        for box in [self.show_notifications, self.keep_in_tray]:
            grid.addWidget(box, grid.rowCount(), 0, 1, 3)
            box.toggled.connect(self.apply)
        grid.addWidget(self.tray_note, grid.rowCount(), 0, 1, 3)
        self.sign_in_start = QCheckBox('Start Scuffle when I sign in, in the tray')
        self.sign_in_start.setToolTip('Scuffle then checks for updates in the background. Without a tray '
                                      'its window opens instead.')
        self.sign_in_start.toggled.connect(lambda on: self._loading or self.start_at_sign_in.emit(on))
        grid.addWidget(self.sign_in_start, grid.rowCount(), 0, 1, 3)
        # Why the entry could not be changed, such as a file of the same name that Scuffle did not make.
        self.sign_in_note = label('', 'caution', wrap=True)
        self.sign_in_note.hide()
        grid.addWidget(self.sign_in_note, grid.rowCount(), 0, 1, 3)

    def build_self_update_card(self, general: QVBoxLayout) -> None:
        grid = card(general, 'Scuffle updates', 'Scuffle asks GitHub once a day whether a newer Scuffle is out, '
                         'and installs one only when you say so.')
        self.check_self_updates = QCheckBox('Check for Scuffle updates')
        self.check_self_updates.toggled.connect(self.apply)
        grid.addWidget(self.check_self_updates, grid.rowCount(), 0, 1, 3)
        self.self_update_note = label('', 'small', wrap=True)
        grid.addWidget(self.self_update_note, grid.rowCount(), 0, 1, 3)
        self.self_update_row = QWidget()
        buttons = QHBoxLayout(self.self_update_row)
        buttons.setContentsMargins(0, 0, 0, 0)
        self.self_update_now = fixed(QPushButton('Update and restart'), 160)
        self.self_update_notes = fixed(QPushButton('Release notes'), 120)
        self.self_update_skip = fixed(QPushButton('Skip this version'), 140)
        self.self_update_now.clicked.connect(self.self_update_clicked.emit)
        self.self_update_notes.clicked.connect(self.self_update_notes_clicked.emit)
        self.self_update_skip.clicked.connect(self.self_update_skipped.emit)
        for button in [self.self_update_now, self.self_update_notes, self.self_update_skip]:
            buttons.addWidget(button)
        buttons.addStretch(1)
        self.self_update_row.hide()
        grid.addWidget(self.self_update_row, grid.rowCount(), 0, 1, 3)

    def build_clients(self) -> None:
        clients = self.section_layouts['clients']
        # Only when the last check failed. The rows then show what an earlier check found.
        self.catalog_row = QWidget()
        line = QHBoxLayout(self.catalog_row)
        line.setContentsMargins(0, 0, 0, 0)
        self.catalog_note = label('', 'caution', wrap=True)
        self.catalog_retry = fixed(QPushButton('Check again'), 120)
        self.catalog_retry.clicked.connect(self.recheck_catalog.emit)
        line.addWidget(self.catalog_note, 1)
        line.addWidget(self.catalog_retry)
        self.catalog_row.hide()
        clients.addWidget(self.catalog_row)
        self.choices: dict[str, dict] = {}
        self.category_grids: dict[str, QGridLayout] = {}
        for category, title, note in self.CATEGORIES:
            if category == catalog.OTHER:
                # Off by default. The card is only its switch until it is turned on.
                self.show_other = QCheckBox('Show other public clients')
                self.show_other.setObjectName('cardtitle')
                self.show_other.toggled.connect(self.apply)
                self.show_other.toggled.connect(lambda _: self.update_other())
                grid = card(clients, self.show_other, width=ROW_WIDTH)
                card_layout = self.show_other.parentWidget().layout()
                self.other_note = label(note, 'small', wrap=True)
                card_layout.insertWidget(1, self.other_note)
                self.other_status = label('', 'small', wrap=True)
                card_layout.addWidget(self.other_status)
            else:
                grid = card(clients, title, note, width=ROW_WIDTH)
            grid.setVerticalSpacing(6)
            grid.setColumnStretch(0, 1)
            self.category_grids[category] = grid

    def build_downloads(self) -> None:
        self.limit = speed_limit_box()
        self.downloads_grid = card(self.section_layouts['downloads'], 'Downloads',
                                        'Downloads run one at a time. A paused one keeps what it stored.')
        row(self.downloads_grid, 'Speed limit', self.limit)
        self.download_fields: list[QWidget] = []
        self.workers = fixed(QSpinBox())
        self.workers.setRange(1, 64)
        number_margins(self.workers)
        self.workers.setKeyboardTracking(False)
        self.add_download_row('Connections', self.workers)
        self.downloads_grid.addWidget(label('Applies from the next download.', 'small', wrap=True),
                                      self.downloads_grid.rowCount(), 1, 1, 2)
        self.pause_while_playing = QCheckBox('Pause downloads while a game is running')
        self.resume_downloads = QCheckBox('Resume unfinished downloads when Scuffle starts')
        self.auto_update = QCheckBox('Install updates automatically')
        for box in [self.pause_while_playing, self.resume_downloads, self.auto_update]:
            self.downloads_grid.addWidget(box, self.downloads_grid.rowCount(), 0, 1, 3)
            self.download_fields.append(box)
            box.toggled.connect(self.apply)
        self.downloads_grid.addWidget(label(
            'Live clients update by themselves once every game in the installation folder has closed. '
            'A test client\'s own ⋯ menu turns it on for that client.', 'small', wrap=True),
            self.downloads_grid.rowCount(), 0, 1, 3)
        self.limit.valueChanged.connect(self.apply)
        self.workers.valueChanged.connect(self.apply)
        for box in (self.limit, self.workers):
            box.setFixedWidth(160)          # a number, not a line of text
            box.parentWidget().layout().addStretch(1)

    def build_launch(self) -> None:
        launch = self.section_layouts['launch']
        self.launch_widgets: list[QWidget] = []
        # On Linux the game runs in Proton, with the options around it.
        self.launch = self.proton = None
        if sys.platform != 'win32':
            self.launch = LaunchSettings()
            self.launch.changed.connect(self.apply)
            self.launch.edited.connect(self.update_saved_note)
            self.proton = self.launch.proton
            grid = card(launch, 'Linux', 'How the game runs on Linux, for every client. '
                             'Each client adds its own under ⋯ and Launch options.')
            grid.addWidget(self.launch, 0, 0)
            grid.setColumnStretch(0, 1)
        self.launch_empty = label('The game starts directly on Windows. Each client has its own '
                                  'launch options under ⋯.', 'muted', wrap=True)
        self.launch_empty.setVisible(self.launch is None)
        launch.addWidget(self.launch_empty)

    def build_diagnostics(self) -> None:
        diagnostics_intro = (
            'For a bug report: versions, the system, these settings, the installed clients and the downloads. '
            'Your sign-in, account names and ids, home folder and user name are left out.'
            if sys.platform == 'win32' else
            'For a bug report: versions, the system, Proton and umu-run, these settings, the installed '
            'clients, the downloads and the end of the Proton log. Your sign-in, account names and '
            'ids, home folder and user name are left out.'
        )
        grid = card(self.section_layouts['diagnostics'], 'Diagnostics', diagnostics_intro)
        self.copy_button = fixed(QPushButton('Copy diagnostics'))
        self.copy_button.setToolTip('Copies the report to the clipboard, ready to paste into an issue')
        self.copy_button.clicked.connect(self.request_diagnostics)
        self.collecting = False
        copy_row = QHBoxLayout()
        copy_row.addWidget(self.copy_button)
        copy_row.addStretch()
        row(grid, 'Report', copy_row)
        self.log_buttons: list[QPushButton] = []
        self.open_log: QPushButton | None = None
        self.log_note: QLabel | None = None
        if sys.platform != 'win32':
            self.open_log = fixed(QPushButton('Open Proton log'))
            self.open_log.clicked.connect(lambda: (log := newest_proton_log()) and self.reveal(log))
            self.log_buttons.append(self.open_log)
        self.open_logs = fixed(QPushButton('Open logs folder'))
        self.open_logs.clicked.connect(lambda: self.reveal(log_dir()))
        self.log_buttons.append(self.open_logs)
        logs = QHBoxLayout()
        logs.setSpacing(SPACING)
        for button in self.log_buttons:
            logs.addWidget(button)
        logs.addStretch()
        row(grid, 'Logs', logs)
        if self.open_log is not None:
            # A disabled button takes no focus, so its reason is written out and not only a tooltip.
            self.log_note = label('', 'small', wrap=True)
            grid.addWidget(self.log_note, grid.rowCount(), 1)

    # Sections

    def show_section(self, name: str) -> None:
        if name == self.section:
            return
        self.section = name
        self.sections.set_options(self.SECTIONS, name)
        for key, widget in self.section_widgets.items():
            widget.setVisible(key == name)
        self.scroll.verticalScrollBar().setValue(0)
        if name == 'diagnostics':
            self.update_logs()          # a game may have written the log since
        window = self.window()
        if hasattr(window, 'update_tab_order'):
            window.update_tab_order()

    def add_launch_widget(self, widget: QWidget) -> None:
        """The hook for launch options built elsewhere. They appear below the Proton card."""
        layout = self.section_layouts['launch']
        layout.insertWidget(layout.count() - 1, widget)
        self.launch_widgets.append(widget)
        self.launch_empty.hide()

    def add_download_row(self, name: str, field: QWidget) -> None:
        """A further download setting, such as the number of connections."""
        row(self.downloads_grid, name, field)
        self.download_fields.append(field)

    def focus_chain(self) -> list[QWidget]:
        """The page's controls in reading order, for the window's tab order."""
        chain = [self.close_button, *self.sections.group.buttons()]
        if self.section == 'general':
            chain += [self.browse, self.move_button, self.region, self.locale, self.show_notifications, self.keep_in_tray,
                      self.sign_in_start, self.check_self_updates,
                      *(button for button in (self.self_update_now, self.self_update_notes, self.self_update_skip)
                        if button.isVisibleTo(self))]
        elif self.section == 'clients':
            for category, _, _ in self.CATEGORIES:
                if category == catalog.OTHER:
                    chain.append(self.show_other)
                    if not self.show_other.isChecked():
                        break
                chain += [c['box'] for c in self.choices.values() if c['category'] == category]
        elif self.section == 'downloads':
            chain += [self.limit, *self.download_fields]
        elif self.section == 'diagnostics':
            chain += [self.copy_button, *self.log_buttons]
        else:
            chain += self.launch.focus_chain() if self.launch else []
            for widget in self.launch_widgets:
                chain += widget.focus_chain() if hasattr(widget, 'focus_chain') else [widget]
        return chain

    # Clients

    def set_clients(self, clients: list[catalog.Client]) -> None:
        """Rows for these clients, one per client. Rows of clients still offered are kept."""
        codes = [c.code for c in clients]
        if codes == list(self.choices):
            # The same rows, with versions and notes that can still have changed.
            self.lock_clients(self.installed, self.downloading)
            return
        for code in [c for c in self.choices if c not in codes]:
            for widget in self.choices.pop(code)['widgets']:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
        for client in clients:
            if client.code not in self.choices:
                box = QCheckBox(client.label)
                box.toggled.connect(self.apply)
                version, note = label('', 'small'), label('', 'small')
                # Fixed columns, so versions and notes line up from card to card.
                version.ensurePolished()
                metrics = version.fontMetrics()
                version.setFixedWidth(metrics.horizontalAdvance('12.12.12.888888'))
                note.setFixedWidth(max(metrics.horizontalAdvance(text) for text in self.NOTES))
                self.choices[client.code] = {'box': box, 'version': version, 'note': note,
                                             'category': client.category, 'widgets': [box, version, note]}
        # Laid out again in catalog order, so a new row lands where it belongs.
        for category, grid in self.category_grids.items():
            rows = [self.choices[c] for c in codes if self.choices[c]['category'] == category]
            for index, choice in enumerate(rows):
                for position, widget in enumerate(choice['widgets']):
                    grid.removeWidget(widget)
                    grid.addWidget(widget, index, position)
        self.choices = {code: self.choices[code] for code in codes}
        self.lock_clients(self.installed, self.downloading)
        self.update_other()

    def update_other(self) -> None:
        others = [c for c in self.choices.values() if c['category'] == catalog.OTHER]
        shown = self.show_other.isChecked()
        # Collapsed while off. Its choices stay for when it is turned on again.
        for choice in others:
            for widget in choice['widgets']:
                widget.setVisible(shown)
        self.other_note.setVisible(shown)
        self.other_status.setVisible(shown and bool(self.other_status.text()))
        window = self.window()
        if hasattr(window, 'update_tab_order'):
            window.update_tab_order()

    def show_catalog_state(self, state: str, checked_at: int = 0) -> None:
        """What the version service said: checking, offline, stale (an earlier answer) or ready."""
        others = any(c['category'] == catalog.OTHER for c in self.choices.values())
        when = datetime.fromtimestamp(checked_at).strftime('%Y-%m-%d %H:%M') if checked_at else ''
        self.catalog_note.setText(
            f'Blizzard\'s version service could not be reached. Versions and clients are from the check on {when}.'
            if state == 'stale' else
            'Blizzard\'s version service could not be reached, so only the built-in clients are offered.'
            if state == 'offline' else '')
        self.catalog_row.setVisible(state in ('stale', 'offline'))
        self.other_status.setText('' if others else {
            'checking': 'Looking for other public clients…',
            'offline': 'Blizzard\'s version service could not be reached, so only the built-in clients are offered.',
        }.get(state, 'Blizzard publishes no other public client right now.'))
        self.update_other()

    def listed(self, code: str) -> bool:
        """Whether a client is in the list by the user's own choice."""
        s = self.settings
        if s is None or code in s.hidden_clients:
            return False
        return not catalog.get(code).optional or code in s.extra_clients or code in self.installed

    def lock_clients(self, installed, downloading=None) -> None:
        """A client with a download stays in the list, so its box is locked on."""
        self.installed, self.downloading = set(installed), dict(downloading or {})
        self._loading, was_loading = True, self._loading
        for code, choice in self.choices.items():
            box, kept = choice['box'], code in self.downloading
            box.setChecked(kept or self.listed(code))
            box.setEnabled(not kept)
            box.setToolTip(f'{self.downloading[code]}, so it stays in the list.' if kept else '')
            release = catalog.release(code)
            choice['version'].setText(release.version if release else '')
            client = catalog.get(code)
            note = (('Installed' if code in self.installed else '') or self.downloading.get(code, '')
                    or ('Not in this region' if catalog.checked() and not release else '')
                    or (('Older than live' if client.test else 'Old build') if catalog.stale(code) else '')
                    or (f'Runs {catalog.other_game(code)}' if catalog.other_game(code) else ''))
            choice['note'].setText(note)
        self._loading = was_loading

    # Values

    def values(self) -> dict:
        return {'root': self.root.text().strip(), 'region': self.region.currentData(),
                'locale': self.locale.currentData(), 'limit': self.limit.value(),
                'show_other': self.show_other.isChecked()}

    def load(self, settings: Settings, installed: list[str], downloading=None) -> None:
        self._loading = True
        self.settings = settings
        self.root.setText(settings.root)
        self.root.end(False)
        self.region.setCurrentIndex(max(0, self.region.findData(settings.region)))
        self.locale.setCurrentIndex(max(0, self.locale.findData(settings.locale)))
        self.show_other.setChecked(settings.show_other_clients)
        self.lock_clients(installed, downloading)
        self.limit.setValue(settings.bandwidth_limit // MEGABYTE)
        self.workers.setValue(settings.workers)
        self.pause_while_playing.setChecked(settings.pause_while_playing)
        self.resume_downloads.setChecked(settings.resume_downloads)
        self.auto_update.setChecked(settings.auto_update)
        self.show_notifications.setChecked(settings.show_notifications)
        self.check_self_updates.setChecked(settings.check_self_updates)
        self.keep_in_tray.setChecked(settings.keep_in_tray and self.keep_in_tray.isEnabled())
        if self.launch is not None:
            self.launch.load(settings)
        self._loading = False
        self.update_free()
        self.update_other()
        self.update_logs()

    def set_tray_available(self, available: bool) -> None:
        """Without a system tray the setting is greyed out and shown off. Its saved choice stays."""
        self.keep_in_tray.setEnabled(available)
        self.tray_note.setVisible(not available)
        if self.settings is not None:
            self._loading, was_loading = True, self._loading
            self.keep_in_tray.setChecked(available and self.settings.keep_in_tray)
            self._loading = was_loading

    def show_self_update(self, note: str, *, available: bool, can_install: bool, busy: bool, skipped: bool) -> None:
        """This version and a newer one, what is happening to it, and what can be done about it."""
        self.self_update_note.setText(note)
        self.self_update_row.setVisible(available)
        self.self_update_now.setVisible(can_install)
        self.self_update_now.setEnabled(not busy)
        self.self_update_skip.setVisible(not skipped)
        self.self_update_skip.setEnabled(not busy)

    def show_start_at_sign_in(self, on: bool, problem: str = '') -> None:
        """Whether Scuffle's own entry starts it at sign-in, and why a change did not apply."""
        self._loading, was_loading = True, self._loading
        self.sign_in_start.setChecked(on)
        self._loading = was_loading
        self.sign_in_note.setText(problem)
        self.sign_in_note.setVisible(bool(problem))

    def lock_folder(self, reason: str) -> None:
        """Downloads write into the current folder, so it stays until they are done."""
        self.folder_locked = reason
        self.browse.setEnabled(not reason)
        self.browse.setToolTip(reason or 'Choosing another folder does not move installed clients.')
        self.root.setCursor(Qt.ArrowCursor if reason else Qt.PointingHandCursor)
        self.root.setToolTip(reason or 'Click to choose another folder')
        self.root.setProperty('locked', bool(reason))
        self.root.style().unpolish(self.root)
        self.root.style().polish(self.root)
        self.update_free()

    def lock_move(self, reason: str, available: bool) -> None:
        """Move… needs an installation, and no game, download or other move under way."""
        self.move_button.setVisible(available)
        self.move_button.setEnabled(available and not reason)
        self.move_button.setToolTip(reason or 'Move the installation folder and everything in it to another place.')

    def show_root(self, folder: str) -> None:
        """Show a folder that is already saved, such as where a move put the installation."""
        self.root.setText(folder)
        self.root.end(False)
        self.update_free()

    def update_free(self, *_):
        text = self.root.text().strip()
        root = Path(text) if text else None
        probe = next((p for p in [root, *(root.parents if root else [])] if p and p.exists()), None)
        parts = [f'{size_text(shutil.disk_usage(probe).free)} free on this drive'] if probe else []
        if self.folder_locked:
            parts.append(self.folder_locked)
        self.free.setText(' · '.join(parts))
        self.free.setVisible(bool(parts))

    def choose_root(self):
        self.choose_folder.emit(self.root.text() or str(suggested_folder()))

    def set_root(self, folder: str):
        self.root.setText(folder)
        self.root.end(False)
        if self.settings is not None and not self._loading:
            self.settings.root = folder
        self.apply()

    def apply(self, *_):
        if self._loading or self.settings is None:
            return
        values, s = self.values(), self.settings
        # The folder changes only through set_root. Taking it from the field here could put back
        # the old folder over the one a move just saved on the download worker.
        s.region, s.locale = values['region'], values['locale']
        s.bandwidth_limit = int(values['limit']) * MEGABYTE
        s.workers = self.workers.value()
        s.pause_while_playing = self.pause_while_playing.isChecked()
        s.resume_downloads = self.resume_downloads.isChecked()
        s.auto_update = self.auto_update.isChecked()
        s.show_notifications = self.show_notifications.isChecked()
        s.check_self_updates = self.check_self_updates.isChecked()
        if self.keep_in_tray.isEnabled():
            s.keep_in_tray = self.keep_in_tray.isChecked()
        if self.launch is not None:
            self.launch.apply(s)      # the Proton build and the Linux launch options
        s.show_other_clients = values['show_other']
        # Only a box the user changed counts. A locked box shows the client for its download,
        # and the user's own choice for it stays.
        for code, choice in self.choices.items():
            wanted = choice['box'].isChecked()
            if choice['box'].isEnabled() and wanted != self.listed(code):
                (s.listed if wanted else s.unlisted)(code)
        s.save()
        self.saved_note.setText('Saved.')
        self._note_timer.start(1600)        # restarted by each save, so the note never flips mid-typing
        self.saved.emit()

    # Diagnostics

    def update_logs(self) -> None:
        """Each log button works only once there is something to open."""
        if not self.log_buttons:
            return
        folder = log_dir()
        try:
            has_log = newest_proton_log() is not None if self.open_log is not None else False
            has_folder = folder.is_dir()
        except OSError:         # an unreadable folder before Python 3.13 raises instead of saying no
            has_log = has_folder = False
        if self.open_log is not None and self.log_note is not None:
            reason = '' if has_log else 'No Proton log yet. Turn on Proton log under Launch, then start a game.'
            self.open_log.setEnabled(not reason)
            self.open_log.setToolTip(reason or 'Opens the newest run\'s Proton log')
            self.log_note.setText(reason)
            self.log_note.setVisible(bool(reason))
        self.open_logs.setEnabled(has_folder)
        self.open_logs.setToolTip('' if has_folder else 'Scuffle has written no logs yet.')

    def reveal(self, path: Path) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def request_diagnostics(self) -> None:
        # The button stays enabled while the report is collected, so keyboard focus stays on it.
        if not self.collecting:
            self.collecting = True
            self.copy_button.setText('Collecting…')
            self.copy_diagnostics.emit()

    def diagnostics_copied(self, copied: bool) -> None:
        self.collecting = False
        self.copy_button.setText('Copy diagnostics')
        self.saved_note.setText('Diagnostics copied. Paste them into your bug report.' if copied
                                else 'The diagnostics could not be collected.')
        self._note_timer.start(5000)

    def update_saved_note(self, *_) -> None:
        unsaved = self.launch is not None and self.launch.unsaved()
        self.saved_note.setText('A field under Launch is not saved until it is fixed.' if unsaved
                                else 'Changes save automatically.')
