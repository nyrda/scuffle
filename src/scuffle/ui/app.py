"""The Scuffle window."""
from __future__ import annotations

import copy
from dataclasses import dataclass, replace
from datetime import datetime
import os
from pathlib import Path
import shutil
import signal
import sys
import threading
import time

from PySide6.QtCore import QPoint, QTimer, QUrl, Qt
from PySide6.QtGui import QDesktopServices, QIcon
from PySide6.QtWidgets import (QApplication, QFrame, QGraphicsOpacityEffect, QHBoxLayout, QMainWindow, QPushButton,
                               QStackedWidget, QStyleFactory, QVBoxLayout, QWidget)

from .. import battlenet, catalog, diagnostics, discovery, events, instance, selfupdate, shortcuts, steam, system
from ..downloads import DONE, FAILED, PAUSED, QUEUED, RUNNING, DownloadManager, Job, MoveTask
from ..launch import Launcher
from ..library import Library, LibraryError, update_available
from ..ngdp.cdn import CDNClient
from ..settings import LOCALE_NAMES, MEGABYTE, REGIONS, Settings, cache_dir
from .accounts import Accounts
from .background import Background
from .bus import Bus, post
from .client_options import ClientOptionsPage, summary as options_summary
from .import_flow import ImportFlow
from .move_flow import MoveFlow, recover as recover_move
from .notifications import Notifier
from .pages import ClientPage, FolderPage, ImportPage, MovePage, QueuePage, SettingsPage, SignInPage, UninstallPage
from .self_update import SelfUpdate
from .start_requests import StartRequests
from .style import SPACING, capsule_image, dark_palette, make_images, png, size_text, stylesheet, tile_image
from .widgets import ClientList, DownloadBar, fixed, label, progress_variants


CLOSE_GRACE = 20      # seconds a game gets to quit before Force quit is suggested
CHECK_INTERVAL = 30 * 60      # seconds between update checks


@dataclass
class Situation:
    """What one client is doing right now, read once for a refresh of its page."""
    code: str
    state: dict | None      # its record in the library, when it is installed
    job: Job | None
    playable: bool          # Play starts the installed build ahead of its automatic update
    launching: bool         # Scuffle is starting it, or started it and it runs
    running: bool           # its game runs and can be closed
    force: bool             # Shift is held, so the main button force quits
    moving: bool            # the installation folder is being moved

    @property
    def downloading(self) -> bool:
        return bool(self.job and self.job.status in {QUEUED, RUNNING, PAUSED})

    @property
    def failed(self) -> bool:
        return bool(self.job and self.job.status == FAILED)

    @property
    def removing(self) -> bool:
        return bool(self.job and self.job.kind == 'uninstall' and self.job.status == RUNNING)

    @property
    def showing(self) -> bool:
        """Whether the page shows the download's progress. A start ahead of an automatic update
        shows the start, and the update's progress returns after it."""
        return self.downloading and not self.launching

    @property
    def preparing(self) -> bool:
        return bool(self.showing and self.job.status == RUNNING and not self.job.total_bytes)

    @property
    def waiting(self) -> bool:
        """An automatic update that waits for every game to close."""
        return bool(self.showing and self.job.status == PAUSED and self.job.held and self.job.automatic)


class MainWindow(QMainWindow):
    def __init__(self, *, unseen: bool = False):
        super().__init__()
        self.settings = Settings.load()
        # Started by a shortcut, and not shown yet. The window shows once it has something to say.
        self.unseen = unseen
        self.closing_down = False       # closing for good, so a message no longer brings the window up
        self._quitting = False
        # Before the library opens, so an interrupted move opens the folder it left complete.
        self.move_notice = recover_move(self.settings)
        self.init_state()
        self.bus = Bus()
        self.connect_bus()
        self.self_update = SelfUpdate(self)
        self.import_flow = ImportFlow(self)
        self.move_flow = MoveFlow(self)
        self.accounts = Accounts(self)
        self.start_requests = StartRequests(self)
        # The last lists from the version service and Battle.net, so the window starts without waiting.
        discovery.restore(cache_dir(), self.settings.region)
        self.catalog_state = 'ready' if catalog.checked() else 'checking'
        self._catalog_region = self.settings.region
        self.open_library()
        self.build()
        self.background = Background(self)
        self.notifier = Notifier(self.background.tray.icon)
        self.notifier.clicked.connect(self.reveal_client)
        self.notifier.acted.connect(self.on_notification_action)
        self.update_timer = QTimer(self)
        self.update_timer.setTimerType(Qt.PreciseTimer)     # a coarse one runs late, and the tray says when

        self.populate()
        self.refresh()
        self.check_updates()
        self.discover()
        self.measure_storage()
        self.collect_startup_notices()
        self.client_page.banner.dismissed.connect(self.next_startup_notice)
        self.start_timers()
        self.next_startup_notice()

    def init_state(self) -> None:
        self.library = self.downloads = None
        self.updates: dict[str, bool] = {}
        self.checking_updates = False           # an update check is under way
        self._update_key = None
        self._discovering: set[str] = set()     # regions being checked
        self.phases: dict[str, str] = {}      # client -> Checking for updates, Signing in, Starting, Logging in, Running
        self.closing: dict[str, float] = {}   # client -> when it was asked to close
        self.forced: set[str] = set()         # clients force quit since they started
        self._running: set[str] = set()       # clients whose game runs, whoever started it
        self._running_at = float('-inf')
        self._scanning = False
        self._shift_held = False              # Shift turns Close game into Force quit while it is held
        self._runs: dict[str, tuple] = {}     # client -> its job and the status it last reported
        self._runs_lock = threading.Lock()
        self.storage: dict = {}
        self.launch_failed: set[str] = set()     # clients whose last start failed, until dismissed
        self.messages: dict[str, tuple] = {}      # client, or '' for everything, -> banner arguments
        self.startup_notices: list[tuple] = []
        self._listed: list = []
        self._tab_order: tuple = ()
        self._focus_primary = False

    def connect_bus(self) -> None:
        bus = self.bus
        bus.job_changed.connect(self.on_job)
        bus.download_finished.connect(self.on_download_finished, Qt.ConnectionType.QueuedConnection)
        bus.game_exited.connect(self.on_game_exited)
        bus.updates_checked.connect(self.on_updates)
        bus.game_started.connect(self.on_game_started)
        bus.launch_phase.connect(self.on_phase)
        bus.task_finished.connect(self.on_task_finished)
        bus.update_needed.connect(self.on_update_needed)
        bus.storage_ready.connect(self.on_storage)
        bus.catalog_checked.connect(self.on_catalog)
        bus.game_closed.connect(self.on_game_closed)
        bus.running_scanned.connect(self.on_running_scanned)
        bus.diagnostics_ready.connect(self.on_diagnostics)

    def collect_startup_notices(self) -> None:
        """Messages for every page, one at a time. The next shows once the current one is dismissed,
        if it still applies then."""
        if self.move_notice:
            self.startup_notices.append((lambda: True, *self.move_notice))
        if self.settings.problems:
            # First, since the file is rewritten without them on the next save.
            self.startup_notices.append((lambda: True, f'Some saved launch options were invalid and were '
                                         f'removed. {self.settings.problems[0]}', 'info'))
        if not self.library:
            self.startup_notices.append((
                lambda: not self.library, 'Choose an installation folder before installing a client.', 'info',
                'Choose folder', lambda: (self.open_settings(), self.open_folder_picker(str(Path.home())))))
        if not system.WINDOWS and not self.unseen and not self.has_proton():
            self.startup_notices.append((
                lambda: not self.has_proton(),
                'No Proton build was found. Install Proton in Steam or GE-Proton with ProtonUp-Qt or ProtonPlus.',
                'info', 'Launch settings', lambda: self.open_settings('launch')))

    def start_timers(self) -> None:
        self.refresh_timer = QTimer(self)
        self.refresh_timer.timeout.connect(self._tick)
        self.refresh_timer.start(1000)
        self.shift_timer = QTimer(self)
        self.shift_timer.timeout.connect(self.watch_shift)
        self.update_timer.timeout.connect(self.check_updates)
        self.update_timer.timeout.connect(self.discover)
        self.update_timer.timeout.connect(self.self_update.check)
        self.self_update.check()
        self.self_update.show()
        self.update_timer.start(CHECK_INTERVAL * 1000)

    # The library and the timers

    def has_proton(self) -> bool:
        from ..runtime.proton import find_protons, is_proton
        if self.settings.proton and is_proton(Path(self.settings.proton)):
            return True
        return bool(find_protons())

    def _is_idle(self) -> bool:
        """Whether the window is hidden in the tray with nothing active that needs 1-second updates."""
        if not self.background.in_tray:
            return False
        if self.phases or self._running or self.closing or self.start_requests.waiters \
                or self.self_update.state in {'waiting', 'downloading'}:
            return False
        if self.downloads and (bool(self.downloads.moving and self.downloads.moving.active)
                               or any(j.status in {RUNNING, QUEUED} or (j.status == PAUSED and j.held)
                                      for j in self.downloads.jobs)):
            return False
        return True

    def sync_timer(self) -> None:
        if not hasattr(self, 'refresh_timer'):
            return
        wanted = 60_000 if self._is_idle() else 1000
        if self.refresh_timer.interval() != wanted:
            self.refresh_timer.setInterval(wanted)

    def _tick(self) -> None:
        if self._is_idle():
            self.background.refresh()
            self.sync_timer()
            return
        self.refresh()

    def on_game_started(self, code: str, started: int) -> None:
        self.settings.last_played[code] = started

    def open_library(self):
        if not self.settings.root:
            return
        if self.downloads:
            self.downloads.shutdown()
        self.library = Library(self.settings.root)
        self.downloads = DownloadManager(self.settings, self.library)
        self.downloads.listeners.append(lambda *args: post(self.bus.job_changed, *args))
        self.downloads.listeners.append(self.watch_run)
        self.downloads.move_listeners.append(lambda *args: post(self.move_flow.changed, *args))

    def moving(self) -> MoveTask | None:
        task = self.downloads.moving if self.downloads else None
        return task if task and task.active else None

    # Layout

    def build(self) -> None:
        self.setWindowTitle('Scuffle')
        self.resize(980, 620)
        self.setMinimumSize(900, 560)
        central = QWidget()
        self.setCentralWidget(central)
        layout = QHBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.build_sidebar())
        right = QVBoxLayout()
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(0)
        self.stack = QStackedWidget()
        self.build_pages()
        right.addWidget(self.stack, 1)
        right.addWidget(self.build_download_bar())
        layout.addLayout(right, 1)
        self.banner = self.client_page.banner
        self.banner.dismissed.connect(self.dismiss_notice)

    def build_sidebar(self) -> QWidget:
        sidebar = QFrame()
        sidebar.setObjectName('sidebar')
        sidebar.setFixedWidth(280)
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(SPACING, 18, SPACING, 12)
        side.setSpacing(0)
        brand = label('SCUFFLE', 'brand')
        brand.setContentsMargins(SPACING + 2, 0, 0, 6)
        side.addWidget(brand)
        self.client_list = ClientList()
        self.client_list.selected.connect(lambda _: self.show_client_page())
        self.client_list.open_settings.connect(lambda: self.open_settings('clients'))
        side.addWidget(self.client_list, 1)
        separator = QFrame()
        separator.setObjectName('separator')
        side.addWidget(separator)
        side.addSpacing(6)
        self.settings_button = fixed(QPushButton('Settings'))
        self.settings_button.setObjectName('nav')
        self.settings_button.setCheckable(True)
        self.settings_button.clicked.connect(self.toggle_settings)
        side.addWidget(self.settings_button)
        side.addSpacing(6)
        self.accounts.build(side)
        return sidebar

    def build_pages(self) -> None:
        self.build_client_page()
        self.uninstall_page = UninstallPage()
        self.uninstall_page.cancelled.connect(self.show_client_page)
        self.uninstall_page.confirmed.connect(self.confirm_uninstall)
        self.build_import_pages()
        self.options_page = ClientOptionsPage()
        self.options_page.changed.connect(self.save_launch_options)
        self.options_page.closed.connect(self.show_client_page)
        self.build_settings_page()
        self.move_page = MovePage()
        self.move_page.cancelled.connect(lambda: self.stack.setCurrentWidget(self.settings_page))
        self.move_page.confirmed.connect(self.move_flow.confirm)
        self.sign_in_page = SignInPage()
        self.sign_in_page.finished.connect(self.accounts.on_sign_in_finished)
        self.sign_in_page.asks.connect(self.accounts.show_sign_in_page)
        self.sign_in_page.browser_chosen.connect(self.accounts.set_sign_in_browser)
        self.folder_page = FolderPage()
        self.folder_page.chosen.connect(self.on_folder_chosen)
        self.folder_page.cancelled.connect(lambda: self.stack.setCurrentWidget(self.settings_page))
        self.build_queue_page()
        for page in [self.client_page, self.settings_page, self.sign_in_page, self.folder_page, self.queue_page,
                     self.options_page, self.uninstall_page, self.import_page, self.import_folder_page, self.move_page]:
            self.stack.addWidget(page)

    def build_client_page(self) -> None:
        self.client_page = page = ClientPage()
        page.primary_clicked.connect(self.primary_action)
        page.cancel_clicked.connect(lambda: self.downloads.cancel(self.selected()))
        page.verify_clicked.connect(self.verify)
        page.open_folder_clicked.connect(self.open_folder)
        page.mode_changed.connect(self.remember_mode)
        page.hide_clicked.connect(self.hide_client)
        page.uninstall_clicked.connect(self.open_uninstall)
        page.launcher_clicked.connect(self.toggle_launcher)
        page.steam_clicked.connect(self.toggle_steam)
        page.auto_update_clicked.connect(self.toggle_auto_update)
        page.always_update_clicked.connect(lambda: self.selected() and self.always_update(self.selected()))
        page.more.menu().aboutToShow.connect(self.update_shortcut_actions)
        page.more.menu().aboutToShow.connect(self.update_auto_action)
        page.import_clicked.connect(self.import_flow.open)
        page.launch_options_clicked.connect(self.open_launch_options)
        page.show_clients_clicked.connect(lambda: self.open_settings('clients'))

    def build_import_pages(self) -> None:
        self.import_page = ImportPage()
        self.import_page.cancelled.connect(self.import_flow.close)
        self.import_page.confirmed.connect(self.import_flow.confirm)
        self.import_page.choose_folder.connect(self.import_flow.choose_folder)
        self.import_folder_page = FolderPage(
            'Choose the installation to import', 'Pick the World of Warcraft folder, such as the one Battle.net '
            'installed, or a folder above it. Scuffle only reads it.', existing_only=True)
        self.import_folder_page.chosen.connect(self.import_flow.on_folder_chosen)
        self.import_folder_page.cancelled.connect(lambda: self.stack.setCurrentWidget(self.import_page))

    def build_settings_page(self) -> None:
        self.settings_page = page = SettingsPage()
        page.saved.connect(self.on_settings_saved)
        page.self_update_clicked.connect(self.self_update.start)
        page.self_update_notes_clicked.connect(self.self_update.open_notes)
        page.self_update_skipped.connect(self.self_update.skip)
        page.recheck_catalog.connect(lambda: self.discover(force=True))
        page.closed.connect(self.show_client_page)
        page.choose_folder.connect(self.open_folder_picker)
        page.copy_diagnostics.connect(self.collect_diagnostics)
        page.move_folder.connect(self.move_flow.open_picker)
        page.start_at_sign_in.connect(self.set_start_at_sign_in)

    def build_queue_page(self) -> None:
        self.queue_page = page = QueuePage()
        page.closed.connect(self.show_client_page)
        page.pause.connect(lambda code: self.downloads.pause(code))
        page.resume.connect(self.retry_or_resume)
        page.cancel.connect(self.cancel_from_queue)
        page.limit_changed.connect(self.set_limit)
        page.move.connect(lambda code, offset: self.downloads.move(code, offset))
        page.pause_all.connect(lambda: self.downloads.pause_all())
        page.resume_all.connect(lambda: self.downloads.resume_all())

    def build_download_bar(self) -> DownloadBar:
        self.download_bar = bar = DownloadBar()
        bar.pause_clicked.connect(lambda code: self.downloads.pause(code))
        bar.resume_clicked.connect(lambda code: self.downloads.enqueue(code, self.downloads.job(code).kind))
        bar.cancel_clicked.connect(lambda code: self.downloads.cancel(code))
        bar.open_client.connect(self.open_client)
        bar.limit_changed.connect(self.set_limit)
        bar.show_queue.connect(self.open_queue)
        bar.cancel_move.connect(lambda: self.downloads and self.downloads.cancel_move())
        bar.set_limit(self.settings.bandwidth_limit // MEGABYTE)
        return bar

    # The client list

    def kept_split(self) -> tuple[list[str], dict[str, str]]:
        """Installed clients, and clients with a download job by the state shown for it.

        A finished job stays in the download manager until the client's next one, but it
        no longer keeps the client listed.
        """
        installed = self.library.installed() if self.library else []
        names = {RUNNING: 'Downloading', QUEUED: 'Queued', PAUSED: 'Paused'}
        failed = {'install': 'Install failed', 'update': 'Update failed', 'verify': 'Needs repair',
                  'repair': 'Repair failed', 'uninstall': 'Uninstall failed'}
        return installed, {job.client: failed[job.kind] if job.status == FAILED else names.get(job.status, 'Downloading')
                           for job in (self.downloads.jobs if self.downloads else []) if job.status != DONE}

    def offered(self) -> list[catalog.Client]:
        """The clients Settings has a row for. Installed or downloading clients the catalog does not
        offer now, such as a product Blizzard stopped publishing, get one too, so they can be shown again."""
        clients = catalog.clients(self.settings.locale)
        codes = {c.code for c in clients}
        installed, downloading = self.kept_split()
        return clients + [catalog.get(code) for code in sorted(set(installed) | set(downloading))
                          if code not in codes and catalog.is_product(code)]

    def listed(self) -> list[catalog.Client]:
        """The clients the list shows, by the settings and what is installed or downloading."""
        installed, downloading = self.kept_split()
        s = self.settings
        return catalog.visible(catalog.clients(s.locale), extra=s.extra_clients, hidden=s.hidden_clients,
                               installed=installed, downloading=downloading, show_other=s.show_other_clients)

    def populate(self):
        clients = self.listed()
        key = [(c.code, c.label) for c in clients]
        if key == self._listed and len(key) == len(self.client_list.rows):
            return              # the same rows, so the list keeps its scroll position and focus
        self._listed = key
        self.client_list.populate(clients, self.client_list.current() or self.settings.selected)

    # State

    def selected(self) -> str | None:
        return self.client_list.current()

    def launcher(self) -> Launcher:
        return Launcher(self.settings, self.library)

    def running_now(self) -> set[str]:
        """Clients whose game runs, including one Scuffle did not start.

        Reading every process takes tens of milliseconds, so a worker refreshes this at most
        every 2 s and the window shows the last result. Actions that need certainty check again.
        """
        if self.library and not self._scanning and time.monotonic() - self._running_at >= 2:
            self._scanning = True
            library = self.library

            def work():
                try:
                    found = self.scan_running(library)
                except Exception:   # a vanished folder or process; the next scan tries again
                    found = None
                post(self.bus.running_scanned, library, found)
            threading.Thread(target=work, name='scuffle-running', daemon=True).start()
        return self._running if self.library else set()

    @staticmethod
    def scan_running(library) -> set[str]:
        return set(library.running_games())

    def saw_running(self, code: str) -> None:
        """A game known to run before the next scan finds it."""
        self._running = self._running | {code}

    def on_running_scanned(self, library, found) -> None:
        self._scanning = False
        self._running_at = time.monotonic()
        if library is self.library and found is not None and found != self._running:
            self._running = found
            self.refresh()
        if library is self.library and found is not None:
            # Every scan, so an update that found a game itself is released once the scan finds none.
            self.sync_game_downloads()

    def game_running(self, code: str) -> bool:
        """Running and past its start, so it can be closed."""
        return self.phases.get(code) == 'Running' or (code not in self.phases and code in self.running_now())

    def plays_past_update(self, code: str) -> bool:
        """Whether Play starts the installed build ahead of the client's automatic update.

        The update was not the user's request, and until it publishes it has not touched the
        installed build. Starting the game holds it, as any game does, and it carries on
        after the last game closes.
        """
        job = self.downloads.job(code) if self.downloads else None
        return bool(job and job.automatic and job.kind == 'update' and job.status in {QUEUED, RUNNING, PAUSED}
                    and self.library and self.library.playable(code))

    def status(self, code: str) -> tuple[str, str]:
        """The short status of a client and its tone for the chip."""
        job = self.downloads.job(code) if self.downloads else None
        if self.game_running(code):
            # A running game outweighs a file check beside it.
            return ('Closing' if code in self.closing else 'Running'), 'active'
        if code in self.launch_failed and code not in self.phases and code in self.messages:
            return 'Did not start', 'danger'
        if code in self.phases and job and job.automatic:
            return self.phases[code], 'active'      # a start ahead of its update, which it holds
        if job and job.status == RUNNING:
            verb = {'install': 'Installing', 'update': 'Updating', 'verify': 'Verifying',
                    'repair': 'Repairing', 'uninstall': 'Uninstalling'}[job.kind]
            verb = 'Importing' if job.seed_from else verb
            return (f'{verb} {job.fraction:.0%}' if job.total_bytes else verb), 'active'
        if job and job.status == QUEUED:
            return 'Queued', 'active'
        if job and job.status == PAUSED:
            if job.held and job.automatic:
                return 'Waiting for games', 'attention'
            if job.held:
                return 'Paused while playing', 'attention'
            return (f'Paused at {job.fraction:.0%}' if job.total_bytes else 'Paused'), 'attention'
        if job and job.status == FAILED:
            return {'install': 'Install failed', 'update': 'Update failed', 'verify': 'Needs repair',
                    'repair': 'Repair failed', 'uninstall': 'Uninstall failed'}[job.kind], 'danger'
        if code in self.phases:
            return self.phases[code], 'active'
        state = self.library.state(code) if self.library else None
        if not state:
            return 'Not installed', ''
        if self.updates.get(code):
            return 'Update available', 'attention'
        return 'Ready', 'good'

    def free_space(self) -> int | None:
        root = self.library.root
        for candidate in (root, root.parent):
            if candidate.exists():
                try:
                    return shutil.disk_usage(candidate).free
                except OSError:
                    return None
        return None

    def facts(self, code: str) -> list[tuple[str, str]]:
        state = self.library.state(code) if self.library else None
        region = REGIONS.get((state or {}).get('region', self.settings.region), '')
        language = LOCALE_NAMES.get((state or {}).get('locale', self.settings.locale), '')
        if state:
            day = lambda t: datetime.fromtimestamp(t).strftime('%Y-%m-%d') if t else 'Never'
            facts = [('Version', state['version']), ('Size', size_text(state.get('encoded_bytes', 0))),
                     ('Updated', day(state.get('updated_at_unix', 0))),
                     ('Last played', day(self.settings.last_played.get(code, 0)))]
            # Region and language matter only where a client differs from the settings.
            if state.get('region', self.settings.region) != self.settings.region:
                facts.append(('Region', region))
            if state.get('locale', self.settings.locale) != self.settings.locale:
                facts.append(('Language', language))
            if isinstance(self.updates.get(code), str):
                facts.append(('New version', self.updates[code]))
            options = self.settings.client_launch.get(code)
            if options and options.active():
                facts.append(('Launch options', options_summary(options)))
            return facts
        job = self.downloads.job(code) if self.downloads else None
        if job and job.total_bytes:
            size = size_text(job.total_bytes)
        elif job and job.status == RUNNING:
            size = 'Being calculated'
        elif job and job.status == FAILED:
            size = 'Not known yet'
        else:
            size = 'Not known yet'
        published = catalog.release(code)
        version = [('Version', published.version)] if published else []
        return version + [('Region', region), ('Language', language), ('Download size', size)]

    # Refreshing

    def refresh(self):
        self.start_requests.settle()
        self.running_now()          # also with no client listed, since automatic updates wait for any game
        for code, row in self.client_list.rows.items():
            text, _ = self.status(code)
            state = self.library.state(code) if self.library else None
            row.status.setText(f"Ready · {state['version']}" if text == 'Ready' else text)
        self.accounts.refresh()
        self.refresh_downloads()
        self.self_update.advance()
        self.self_update.show()
        self.background.refresh()
        if self.stack.currentWidget() is self.settings_page:
            self.move_flow.update_button()      # a game can start or stop at any time
        code = self.selected()
        if code is None:
            self.client_page.show_empty()
            self.update_tab_order()
            self.sync_timer()
            return
        self.refresh_client(code)
        if self.stack.currentWidget() is self.uninstall_page:
            self.uninstall_page.set_reason(self.uninstall_reason(self.uninstall_page.code))
        if self.stack.currentWidget() is self.import_page:
            self.import_flow.show_blocked()
        self.update_tab_order()
        self.sync_timer()

    def update_tab_order(self):
        """Tab follows the reading order: the list, the page, the sidebar footer, then the bar."""
        page = self.stack.currentWidget()
        chain = [self.client_list, self.client_list.empty_button,
                 *(page.focus_chain() if hasattr(page, 'focus_chain') else []),
                 self.settings_button, self.accounts.game_account_button, self.accounts.button, self.download_bar.title,
                 self.download_bar.toggle, self.download_bar.cancel, self.download_bar.queue]
        key = tuple(id(widget) for widget in chain)
        if key != self._tab_order:
            self._tab_order = key
            for first, second in zip(chain, chain[1:]):
                QWidget.setTabOrder(first, second)

    def situation(self, code: str) -> Situation:
        running = self.game_running(code)
        return Situation(
            code=code, state=self.library.state(code) if self.library else None,
            job=self.downloads.job(code) if self.downloads else None,
            playable=self.plays_past_update(code), launching=code in self.phases,
            moving=self.moving() is not None, running=running,
            force=running and bool(QApplication.queryKeyboardModifiers() & Qt.ShiftModifier))

    def refresh_client(self, code: str):
        self.settings.selected = code
        self.show_notice()
        client, now = catalog.get(code), self.situation(code)
        job, launching = now.job, now.launching
        status, tone_name = self.status(code)
        primary = self.primary_label(now)
        progress, progress_text = self.download_progress(now)
        self.show_storage()
        had_primary = self.client_page.primary.hasFocus()
        self.client_page.show_client(
            client, status=status, tone_name=tone_name, primary=primary,
            primary_enabled=bool(self.library) and not now.removing and primary != 'Queued'
                            and ((now.force or code not in self.closing) if now.running
                                 else not launching and not now.moving),
            primary_tip=self.primary_tip(code),
            installed=bool(now.state),
            busy=(launching and self.phases[code] != 'Running') or now.preparing, progress=progress,
            # An automatic update that waits for a game says so, as a queued one says what it waits for.
            busy_launch=launching,
            queued=bool(now.showing and (job.status == QUEUED or now.waiting and not job.total_bytes)),
            progress_text=progress_text, cancellable=now.downloading and not now.removing,
            paused=bool(now.showing and job.status == PAUSED),
            modes=[(m.id, m.label) for m in client.modes], mode=self.settings.modes.get(code),
            facts=self.facts(code), hint=self.client_hint(now), hideable=code not in self.kept_split()[1],
            # The notification's second choice, for a desktop whose notifications have no buttons.
            offer_always=primary == 'Update' and self.offers_automatic(code))
        self.lock_menu_actions(now)
        # Pause is a secondary action. Only starting something gets the accent color.
        self.mark_secondary(primary in {'Pause', 'Queued'} or launching or now.running)
        self.keep_focus(had_primary)

    def primary_label(self, now: Situation) -> str:
        """What the main button says, which names what pressing it does."""
        code, job = now.code, now.job
        if now.removing:
            return 'Uninstalling…'
        if now.running:
            # Before a failed update's retry, since the running game is what failed it.
            return 'Force quit' if now.force else 'Closing…' if code in self.closing else 'Close game'
        if now.failed and job.kind == 'verify':
            # A failed check is fixed by repairing, not by checking again.
            return 'Repair'
        if now.failed:
            return 'Try again'
        if now.downloading and job.status == QUEUED and not now.playable:
            # Waiting is not something to pause. Cancel takes it out of the queue.
            return 'Queued'
        if now.downloading and not now.playable:
            return 'Resume' if job.status == PAUSED else 'Pause'
        if now.launching:
            # The button names the same phase as the chip and the list.
            phase = self.phases[code]
            return 'Running' if phase == 'Running' else phase.split(' for ')[0].split(' · ')[0] + '…'
        if not now.state:
            return 'Install'
        if self.updates.get(code) and not now.playable:
            return 'Update'
        # Play signs in first when there is no session, so the button says so.
        return 'Play' if self.accounts.signed_in() else 'Sign in and play'

    def download_progress(self, now: Situation) -> tuple[float | None, list[str]]:
        """How far the client's download is, and the lines that say so, the fullest first."""
        job = now.job
        if not now.showing:
            return None, ['']
        # The same details as the download bar, without the percentage the chip already shows.
        texts = [text.split(' · ', 1)[1] if text.startswith(f'{job.fraction:.0%} · ') else text
                 for text in progress_variants(job)]
        # The job that really runs before this one: the current one, then waiting ones.
        # Paused jobs are skipped by the queue, so they are not named.
        line = [j for j in ([self.downloads.current()] + self.downloads.pending())
                if j and (j is self.downloads.current() or j.status == QUEUED)]
        ahead = line[line.index(job) - 1] if job in line and line.index(job) > 0 else None
        if job.status == QUEUED and ahead:
            texts = [f'Starts after {catalog.get(ahead.client).label}', 'Waiting']
        return (job.fraction if job.total_bytes else None), texts

    def client_hint(self, now: Situation) -> str:
        """The small print under the client: what installing it involves and what kind of client it is."""
        code, client, hint = now.code, catalog.get(now.code), ''
        if not now.state and not now.job and self.library and self.library.installed():
            hint = 'Content the installed clients already have is not downloaded again.'
        if not now.state and not now.job:
            hint = (hint + ' Installed with Battle.net already? Import… in the ⋯ menu copies it from there.').strip()
        if client.test:
            hint = (hint + ' Test clients connect to Blizzard\'s test realms, which need account access.').strip()
        elif client.optional:
            hint = (hint + ' Other public clients are builds Blizzard publishes openly. '
                    'Many are old and may not connect.').strip()
        if catalog.stale(code):
            hint = (hint + f' This build is older than the live {catalog.get(client.parent).label} build.').strip()
        return hint

    def show_storage(self) -> None:
        if self.library:
            clients = [(catalog.get(c), size) for c, size in self.storage.get('clients', {}).items()
                       if catalog.is_product(c)]
            self.client_page.storage.show_storage(str(self.library.root), self.storage.get('stored', 0),
                                                  clients, self.free_space(),
                                                  measuring=not self.storage and bool(self.library.installed()))
        self.client_page.storage.setVisible(bool(self.library))

    def lock_menu_actions(self, now: Situation) -> None:
        """Grey out what the ⋯ menu cannot do now, with the reason where there is one to give."""
        page = self.client_page
        if now.moving:
            page.verify_action.setEnabled(False)
        reason = self.uninstall_reason(now.code)
        page.uninstall_action.setEnabled(bool(now.state) and not reason)
        page.uninstall_action.setToolTip(reason)
        page.import_action.setEnabled(not self.import_flow.reason(now.code))

    def mark_secondary(self, secondary: bool) -> None:
        button = self.client_page.primary
        if button.property('secondary') != secondary:
            button.setProperty('secondary', secondary)
            button.style().unpolish(button)
            button.style().polish(button)

    def keep_focus(self, had_primary: bool) -> None:
        """Focus on the main button survives it being disabled for a launch: the list holds it
        meanwhile, so Enter never lands on the ⋯ menu, and it returns afterwards."""
        button = self.client_page.primary
        focused = QApplication.focusWidget()
        if self._focus_primary and button.isEnabled() and focused in (None, self.client_list, self.client_page.more):
            self._focus_primary = False
            button.setFocus()
        elif not button.isEnabled() and (had_primary or focused is button):
            self._focus_primary = True
            self.client_list.setFocus()
        elif focused is not None and self.client_page.isAncestorOf(focused) and \
                not (focused.isVisible() and focused.isEnabled()):
            # A control that just hid itself hands focus to the main button, or the list.
            (button if button.isEnabled() else self.client_list).setFocus()

    def primary_tip(self, code: str) -> str:
        if not self.library:
            return 'Choose an installation folder in Settings first.'
        if self.moving() and not self.game_running(code):
            return 'Scuffle is moving the installation folder. Games and downloads start once it is done.'
        if self.game_running(code):
            return ('Closes the game as its window\'s close button does. Hold Shift to force quit, '
                    'which ends it at once, as when it hangs.')
        job = self.downloads.job(code) if self.downloads else None
        if self.plays_past_update(code) and code not in self.phases:
            return ('Starts the installed version now. The update waits until every game in this folder '
                    'has closed.')
        if job and job.status == PAUSED and job.held and job.automatic:
            return ('It starts by itself once every game in this folder has closed. Resume runs it now, '
                    'while a game runs.')
        options = self.settings.client_launch.get(code)
        if options and options.active() and self.library.state(code):
            return f'Starts with your launch options: {options_summary(options)}'
        return ''

    def align_download_bar(self):
        holder = getattr(self.stack.currentWidget(), 'column_holder', None)
        if holder is None or not holder.isVisible() or not self.download_bar.isVisible():
            return
        left = holder.mapTo(self, QPoint(0, 0)).x() - self.download_bar.mapTo(self, QPoint(0, 0)).x()
        self.download_bar.align_to(left, self.download_bar.width() - left - holder.width())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        QTimer.singleShot(0, self.align_download_bar)     # after the pages have their new widths

    def refresh_downloads(self):
        if not self.downloads:
            self.download_bar.hide()
            return
        if (task := self.moving()) is not None:
            # No job exists during a move, so the bar shows the move instead.
            self.download_bar.show_move(task)
            self.download_bar.setVisible(self.stack.currentWidget() is not self.queue_page)
            self.align_download_bar()
            return
        current = self.downloads.current()
        waiting = self.downloads.pending()
        jobs = ([current] if current else []) + waiting
        # The client page shows its own download, so the bar shows the next one instead.
        on_page = self.stack.currentWidget() is self.client_page
        shown = [j for j in jobs if not (on_page and j.client == self.selected())]
        job = shown[0] if shown else None
        failures = sum(1 for j in self.downloads.jobs if j.status == FAILED)
        if job:
            # The count matches the Downloads page, which also lists failures. With the page's own
            # download on screen, the bar keeps no buttons, so one Cancel never stops another client.
            mine = on_page and any(j.client == self.selected() for j in jobs)
            self.download_bar.show_job(job, catalog.get(job.client).label, len(jobs) - 1 + failures,
                                       controls=not mine)
        elif failures:
            # Failures wait on the Downloads page, so the way there stays.
            self.download_bar.show_summary(f'{failures} download{"s" if failures > 1 else ""} failed',
                                           'Try again or remove it on the Downloads page.', len(jobs) + failures)
        elif jobs:
            self.download_bar.show_summary('Downloads', 'This client\'s download is shown above.', len(jobs))
        listed = bool(jobs) or failures > 0
        self.download_bar.setVisible(listed and self.stack.currentWidget() is not self.queue_page)
        self.align_download_bar()
        failed = [j for j in self.downloads.jobs if j.status == FAILED]
        # A failure stays listed with its reason until it is retried or removed.
        jobs = jobs + failed
        self.queue_page.show_jobs(jobs, {j.client: catalog.get(j.client).label for j in jobs})
        if self.stack.currentWidget() is self.queue_page:
            self.update_tab_order()
        self.sync_timer()

    # Messages

    def notify(self, text: str, kind: str = 'error', action: str = '', callback=None, *, client: str | None = None):
        """Show a message on one client's page, or on every page when client is ''."""
        code = self.selected() if client is None else client
        self.messages[code or ''] = (text, kind, action, callback)
        if (self.unseen or code in self.start_requests.from_shortcut) and not self.closing_down:
            self.present(code)
        self.show_notice()

    def next_startup_notice(self):
        while self.startup_notices and '' not in self.messages:
            applies, *notice = self.startup_notices.pop(0)
            if applies():
                self.notify(*notice, client='')

    def dismiss_notice(self):
        current = self.selected()
        self.messages.pop(current if current in self.messages else '', None)
        self.launch_failed.discard(current)
        # Dismissing a failed download also clears it from the list and brings back the usual
        # action. Damage found by a check stays until it is repaired.
        job = self.downloads.job(current) if self.downloads and current else None
        if job and job.status == FAILED and job.kind != 'verify':
            self.downloads.remove(current)
            # Its job may have been all that kept the client listed.
            self.populate()
            self.settings_page.lock_clients(*self.kept_split())
            self.refresh()

    def clear_notice(self, client: str | None = None):
        self.messages.pop(self.selected() if client is None else client, None)
        self.messages.pop('', None)
        self.show_notice()

    def show_notice(self):
        message = self.messages.get(self.selected()) or self.messages.get('')
        if message:
            self.client_page.banner.show_message(*message)
        else:
            self.client_page.banner.hide()

    # Navigation

    def show_client_page(self):
        self.settings_button.setChecked(False)
        self.client_list.set_active(self.stack.currentWidget() is not self.sign_in_page)
        if self.stack.currentWidget() is not self.sign_in_page:
            # An unsaved settings draft stays until it is saved or discarded.
            self.stack.setCurrentWidget(self.client_page)
        self.refresh()

    def open_client(self, code: str):
        if self.stack.currentWidget() is self.sign_in_page:
            return                  # the selection stays on the client being signed in for
        self.client_list.select(code)
        self.show_client_page()

    def present(self, code: str | None = None) -> None:
        """Bring the window to the front, on code's page when given."""
        self.unseen = False
        if code:
            if code not in self.client_list.rows:
                self.settings.listed(code)      # its shortcut brings a hidden client back
                self.settings.save()
                self.populate()
            self.open_client(code)
        self.show_window()

    def lock_navigation(self, locked: bool):
        """Ignore the sidebar without greying it out, so the selection cannot change underneath."""
        self.client_list.viewport().setAttribute(Qt.WA_TransparentForMouseEvents, locked)
        # Dimmed, so ignored clicks are expected rather than puzzling.
        if locked:
            effect = QGraphicsOpacityEffect(self.client_list)
            effect.setOpacity(0.55)
            self.client_list.setGraphicsEffect(effect)
        else:
            self.client_list.setGraphicsEffect(None)
        self.client_list.setFocusPolicy(Qt.NoFocus if locked else Qt.StrongFocus)
        self.settings_button.setEnabled(not locked)

    def toggle_settings(self):
        if self.stack.currentWidget() is self.settings_page:
            self.show_client_page()
        else:
            self.open_settings()

    def open_settings(self, section: str = ''):
        if self.stack.currentWidget() is self.sign_in_page:
            self.settings_button.setChecked(False)
            return
        self.settings_page.set_clients(self.offered())
        self.settings_page.show_catalog_state(self.catalog_state, self.catalog_checked_at())
        self.settings_page.set_tray_available(self.background.tray.available())
        self.settings_page.load(self.settings, *self.kept_split())
        self.settings_page.show_start_at_sign_in(shortcuts.starts_at_sign_in())
        if section:
            self.settings_page.show_section(section)
        self.settings_page.lock_folder(self.folder_lock())
        self.move_flow.update_button()
        self.stack.setCurrentWidget(self.settings_page)
        self.settings_page.close_button.setFocus()  # so Esc closes it at once
        self.settings_button.setChecked(True)
        self.client_list.set_active(False)

    def open_launch_options(self):
        code = self.selected()
        if not code or self.stack.currentWidget() is self.sign_in_page:
            return
        self.options_page.load(catalog.get(code), self.settings.client_launch.get(code))
        self.stack.setCurrentWidget(self.options_page)
        self.options_page.close_button.setFocus()     # so Esc closes it at once
        self.client_list.set_active(False)
        self.refresh()

    def save_launch_options(self, code: str, options):
        if options.active():
            self.settings.client_launch[code] = options
        else:
            self.settings.client_launch.pop(code, None)
        self.settings.save()

    def open_folder_picker(self, folder: str):
        self.folder_page.start(folder)
        self.stack.setCurrentWidget(self.folder_page)

    def on_folder_chosen(self, folder: str):
        if self.folder_page.purpose == 'move':
            self.move_flow.open_page(folder)
            return
        self.settings_page.set_root(folder)
        self.stack.setCurrentWidget(self.settings_page)

    def open_queue(self):
        if self.stack.currentWidget() is self.sign_in_page:
            return                  # the sign-in finishes or is cancelled first
        self.queue_page.set_limit(self.settings.bandwidth_limit // MEGABYTE)
        self.settings_button.setChecked(False)
        self.client_list.set_active(False)
        self.stack.setCurrentWidget(self.queue_page)
        self.queue_page.close_button.setFocus()     # so Esc closes it at once
        self.refresh_downloads()

    # Actions

    def set_limit(self, megabytes: int):
        self.settings.bandwidth_limit = megabytes * MEGABYTE
        self.settings.save()
        if self.downloads:
            self.downloads.set_bandwidth_limit(self.settings.bandwidth_limit)

    def cancel_from_queue(self, code: str):
        job = self.downloads.job(code)
        if job and job.status == FAILED:
            self.clear_notice(code)         # removing a failure also removes its message
        self.downloads.cancel(code)
        self.refresh()

    def retry_or_resume(self, code: str):
        job = self.downloads.job(code)
        if job:
            self.clear_notice(code)
            self.downloads.enqueue(code, 'repair' if job.status == FAILED and job.kind == 'verify' else job.kind)

    def primary_action(self):
        code = self.selected()
        job = self.downloads.job(code)
        if self.game_running(code):
            # The click's own modifiers. By the time the click is handled, Shift can be up again,
            # as with a quick Shift+click, and asking the keyboard then says no Shift.
            self.close_game(code, force=bool(QApplication.keyboardModifiers() & Qt.ShiftModifier))
            return
        if self.moving():
            return              # the button is disabled meanwhile, but a click can be on its way
        if job and job.status == FAILED:
            self.clear_notice(code)
            self.downloads.enqueue(code, 'repair' if job.kind == 'verify' else job.kind)
        elif self.plays_past_update(code):
            self.play(code)
        elif job and job.status in {QUEUED, RUNNING}:
            self.downloads.pause(code)
        elif job and job.status == PAUSED:
            self.downloads.enqueue(code, job.kind)
        elif not self.library.state(code):
            self.downloads.enqueue(code, 'install')
        else:
            self.start(code)
        self.refresh()

    def start(self, code: str) -> None:
        """What the main button of an installed, idle client does: update it first, or play."""
        if self.plays_past_update(code):
            self.play(code)
        elif self.updates.get(code):
            self.downloads.enqueue(code, 'update')
        else:
            self.play(code)

    # Closing a game

    def close_game(self, code: str, *, force: bool = False) -> None:
        events.log.info('closing %s%s, as the user asked', code, ' by force' if force else '')
        executable, processes = self.library.executable(code), self.library.game_processes(code)
        if force:
            self.forced.add(code)       # its exit is not a crash
        else:
            # The grace time counts from the click, however long the request itself takes.
            asked = self.closing[code] = time.monotonic()
            QTimer.singleShot(CLOSE_GRACE * 1000, self, lambda: self.close_overdue(code, asked))
        self.refresh()

        def work():
            try:
                result = self.launcher().runtime.close(executable, processes, force=force)
            except Exception as error:  # shown in the banner
                result = str(error) or 'The game could not be closed.'
            post(self.bus.game_closed, code, result, force)

        threading.Thread(target=work, name='scuffle-close', daemon=True).start()

    def on_game_closed(self, code: str, result: str, force: bool) -> None:
        from ..runtime.game import ASKED, NO_WINDOW, NOT_RUNNING
        label = catalog.get(code).label
        if result != ASKED or force:
            self.closing.pop(code, None)   # an asked game quits in its own time, watched by close_overdue
        if result == NO_WINDOW and not force:
            # Nothing is left to ask. A game hangs like this after it quit and saved its settings,
            # so ending it is the close the user asked for.
            events.log.info('%s has no window to close', code)
            self.close_game(code, force=True)
            return
        if result == NO_WINDOW:
            self.notify(f'{label} could not be ended.', 'error', client=code)
        elif result not in (ASKED, NOT_RUNNING):
            self.notify(result, 'error', client=code)
        self._running_at = float('-inf')
        self.refresh()

    def close_overdue(self, code: str, asked: float) -> None:
        if self.closing.get(code) != asked:
            return
        self.closing.pop(code, None)
        self._running_at = float('-inf')
        if self.game_running(code):
            self.notify(f'{catalog.get(code).label} has not closed. Hold Shift and press Force quit to end it.',
                        'error', client=code)
        self.refresh()

    def watch_shift(self):
        """Shift turns Close game into Force quit at once, wherever the focus is.

        Asked a few times a second while the window shows. A filter on every event of the
        application would also see the sign-in window's browser engine, whose objects Python
        cannot hold, and that ends the process.
        """
        held = bool(QApplication.queryKeyboardModifiers() & Qt.ShiftModifier)
        if held != self._shift_held:
            self._shift_held = held
            code = self.selected()
            if code and self.game_running(code):
                self.refresh_client(code)

    def showEvent(self, event):
        super().showEvent(event)
        self.shift_timer.start(120)

    def hideEvent(self, event):
        super().hideEvent(event)
        self.shift_timer.stop()

    # Client actions

    def verify(self):
        if self.moving():
            return
        self.downloads.enqueue(self.selected(), 'verify')
        self.refresh()

    def remember_mode(self, mode: str):
        code = self.selected()
        if code and mode:
            self.settings.modes[code] = mode
            self.settings.save()

    def open_folder(self):
        folder = self.library.game_dir(self.selected())
        if folder:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def hide_client(self):
        code = self.selected()
        # A download keeps its client listed, so there is nothing to hide until it is gone.
        if not code or code in self.kept_split()[1]:
            return
        self.settings.unlisted(code)
        self.settings.save()
        self.populate()
        name = catalog.get(code).label

        def undo():
            self.settings.listed(code)
            self.settings.save()
            self.populate()
            self.open_client(code)

        if self.selected():
            self.notify(f'{name} is hidden from the list. Settings can show it again.', 'info', 'Undo', undo,
                        client=self.selected())
        self.refresh()

    # Uninstalling

    def uninstall_reason(self, code: str) -> str:
        if not self.library or not self.library.state(code):
            return 'This client is not installed.'
        if self.moving():
            return 'Wait until the installation folder has moved.'
        if code in self.phases:
            return 'Close the client before uninstalling.'
        job = self.downloads.job(code) if self.downloads else None
        if job and job.status != DONE:
            return 'Finish or remove this client\'s job before uninstalling.'
        if code in self.running_now():
            return 'Close the client before uninstalling.'    # the uninstall checks again before it deletes
        if self.library.pending(code) is not None:
            return 'Finish the unfinished update before uninstalling.'
        return ''

    def open_uninstall(self):
        code = self.selected()
        if not code or self.uninstall_reason(code):
            return
        state = self.library.state(code)
        size = self.storage.get('clients', {}).get(code, state.get('encoded_bytes', 0))
        self.uninstall_page.load(code, size)
        self.stack.setCurrentWidget(self.uninstall_page)
        self.update_tab_order()

    def confirm_uninstall(self):
        page = self.uninstall_page
        reason = self.uninstall_reason(page.code)
        if reason:
            page.set_reason(reason)
            return
        try:
            self.downloads.enqueue(page.code, 'uninstall', keep_settings=page.keep.isChecked())
        except LibraryError as error:
            page.set_reason(str(error))
            return
        self.show_client_page()
        self.refresh()

    # Playing

    def play(self, code: str, mode: str | None = None):
        client = catalog.get(code)
        mode = mode or self.settings.modes.get(code) or (client.modes[0].id if client.modes else None)
        self.clear_notice()
        self.launch_failed.discard(code)
        self.forced.discard(code)       # a Force quit of an earlier game says nothing about this one
        # Play ahead of an automatic update starts the installed build without asking for a newer one.
        past = self.plays_past_update(code)
        self.phases[code] = 'Starting' if past else 'Checking for updates'
        self.sync_game_downloads()      # holds automatic updates before the game reads anything
        # An update past its last stop is replacing the build. The start waits for it, then checks as usual.
        finishing = past and self.downloads.activating(code)
        if finishing:
            past = False
            self.phases[code] = 'Updating'
        self.refresh()

        def work():
            try:
                while finishing and self.downloads.activating(code):
                    time.sleep(0.2)
                if finishing:
                    post(self.bus.launch_phase, code, 'Checking for updates')
                if not past:
                    cdn = CDNClient(cache_dir(), self.library.state(code)['region'], code)
                    if update_available(self.library, code, cdn):
                        post(self.bus.update_needed, code, mode)
                        return
                process = self.launcher().play(code, self.accounts.request_sign_in, mode=mode,
                                               status=lambda text: post(self.bus.launch_phase, code, text))
                started = process.started      # the game's start, before it logged on
                # Before Running, which can end a shortcut's process and save the settings.
                post(self.bus.game_started, code, int(started))
                post(self.bus.launch_phase, code, 'Running')
                events.log.info('%s is running', code)
                process.wait()
                game = events.game_exit_code(getattr(process, 'game_log', None), getattr(process, 'exit_file', None))
                if game is None and system.WINDOWS:
                    game = process.returncode       # Windows starts the game itself
                report = self.crash_report(code, started)
                events.log.info('%s ended after %d s: the game with %s, its launcher with %s, crash report %s',
                                code, time.time() - started, 'an unknown code' if game is None else
                                events.exit_text(game), process.returncode, 'written' if report else 'none')
                post(self.bus.game_exited, code, process.returncode or 0 if game is None else game, report)
                post(self.bus.task_finished, code, '')
            except Exception as error:  # shown in the banner
                post(self.bus.task_finished, code, str(error))

        threading.Thread(target=work, name='scuffle-play', daemon=True).start()

    def on_phase(self, code: str, text: str):
        self.phases[code] = text
        if text == 'Running':
            self.start_requests.from_shortcut.discard(code)
        self.sync_game_downloads()
        self.refresh()

    def sync_game_downloads(self):
        if self.downloads:
            self.downloads.set_game_running(self.settings.pause_while_playing and
                                            'Running' in self.phases.values())
            # A game Scuffle starts holds automatic updates from its first phase, before it runs.
            self.downloads.set_playing(bool(self.phases) or bool(self._running))

    def on_task_finished(self, code: str, message: str):
        self.phases.pop(code, None)
        self.closing.pop(code, None)
        self.forced.discard(code)
        self._running_at = float('-inf')        # the game is gone, so the list should not wait to say so
        self.sync_game_downloads()
        if not code:
            self.accounts.signing_in = False
        self.refresh()
        if not message or 'cancelled' in message.lower():
            self.start_requests.from_shortcut.discard(code)
            return
        if code:
            # Seen in the list too, since another client may be selected by now.
            self.launch_failed.add(code)
            self.tell(code, f'{catalog.get(code).label} did not start', message)
        if code and not self.accounts.signed_in() and ('sign-in' in message.lower() or 'battle.net' in message.lower()):
            # The primary button now reads "Sign in and play", which is the way back.
            self.notify(message, 'error', client=code)
        elif code:
            self.notify(message, 'error', client=code)       # the main button below is the retry
        else:
            self.notify(message, client=code)
        self.start_requests.from_shortcut.discard(code)
        self.refresh()

    def on_update_needed(self, code: str, mode: str | None = None):
        self.phases.pop(code, None)
        if self.plays_past_update(code):
            # The update check queued an automatic update while this start checked. Play goes
            # ahead of it as it would have, and the update stays automatic.
            self.play(code, mode)
            return
        self.sync_game_downloads()
        self.updates[code] = True
        job = self.downloads.enqueue(code, 'update')
        where = 'It starts after the current download.' if job.status == QUEUED and self.downloads.busy() \
            else 'The update is running now.'
        self.notify(f'{catalog.get(code).label} needs an update before it can start. {where}', 'info', client=code)
        # A start from the tray has no window to show this in.
        self.tell(code, f'{catalog.get(code).label} needs an update', f'{where} Play again once it is done.')
        self.start_requests.from_shortcut.discard(code)
        self.refresh()

    # Shortcuts and entries

    def launcher_place(self) -> str:
        return 'Start menu' if system.WINDOWS else 'app launcher'

    def update_shortcut_actions(self) -> None:
        """Say in the menu whether the client has an entry, as the menu opens."""
        code = self.selected()
        page = self.client_page
        installed = bool(code and self.library and self.library.state(code))
        listed = installed and shortcuts.in_launcher(code)
        page.launcher_action.setVisible(installed)
        page.launcher_action.setText(f'{"Remove from" if listed else "Add to"} {self.launcher_place()}')
        found = steam.find() if installed else None
        page.steam_action.setVisible(found is not None)
        page.steam_action.setText('Remove from Steam' if found and found.has(code) else 'Add to Steam')

    def set_start_at_sign_in(self, on: bool) -> None:
        try:
            shortcuts.start_at_sign_in(on)
            problem = ''
        except OSError as error:
            problem = f'Scuffle could not change how it starts. {error}'
        self.settings_page.show_start_at_sign_in(shortcuts.starts_at_sign_in(), problem)

    def toggle_launcher(self) -> None:
        code = self.selected()
        if not code:
            return
        client, place = catalog.get(code), self.launcher_place()
        try:
            if shortcuts.in_launcher(code):
                shortcuts.remove_from_launcher(code)
                self.notify(f'{client.label} was removed from the {place}.', 'info', client=code)
            else:
                shortcuts.add_to_launcher(client, {size: png(tile_image(client, size))
                                                   for size in shortcuts.ICON_SIZES})
                self.notify(f'{client.label} is in the {place} now. It opens Scuffle only when the game '
                            'needs a sign-in or an update first.', 'info', client=code)
        except OSError as error:
            self.notify(f'The {place} entry could not be changed. {error}', 'error', client=code)

    def toggle_steam(self) -> None:
        code = self.selected()
        found = steam.find()
        if not code or found is None:
            return
        client = catalog.get(code)
        try:
            if found.has(code):
                found.remove(code)
                self.notify(f'{client.label} was removed from Steam.', 'info', client=code)
            else:
                images = {'portrait': png(capsule_image(client, 600, 900)),
                          'wide': png(capsule_image(client, 920, 430)), 'icon': png(tile_image(client, 256))}
                found.add(code, client.label, shortcuts.shortcut_command(code, wait=True), images)
                self.notify(f'{client.label} was added to Steam. It appears in your library when Steam starts.',
                            'info', client=code)
        except steam.SteamRunning:
            # Steam writes its own list back while it runs, which would drop the change.
            self.notify('Steam is running and would undo the change. Quit Steam, then try again.', 'info',
                        'Try again', self.toggle_steam, client=code)
        except (OSError, steam.VdfError) as error:
            self.notify(f'Steam\'s shortcuts were left unchanged. {error}', 'error', client=code)

    # Storage and jobs

    def measure_storage(self):
        if not self.library:
            return
        library = self.library

        def work():
            try:
                post(self.bus.storage_ready, library.storage())
            except Exception:
                pass

        threading.Thread(target=work, name='scuffle-storage', daemon=True).start()

    def on_storage(self, storage: dict):
        self.storage = storage
        self.refresh()

    def folder_lock(self) -> str:
        """Why the installation folder cannot change now, or nothing."""
        if self.moving():
            return 'The installation folder is being moved.'
        if self.downloads and (self.downloads.busy() or self.downloads.pending()):
            return 'Finish or cancel the downloads to choose another folder.'
        return ''

    def on_job(self, job: Job):
        self.settings_page.lock_folder(self.folder_lock())
        self.move_flow.update_button()
        self.settings_page.set_clients(self.offered())
        self.settings_page.lock_clients(*self.kept_split())
        if job.status == DONE:
            self.clear_notice(job.client)      # an "update needed" notice is answered now
        # A new job can bring a hidden client into the list. A finished or removed one can
        # take it out again.
        self.populate()
        if job.status == DONE and job.kind in {'install', 'update', 'uninstall'}:
            self.updates[job.client] = False
            self.measure_storage()
        if job.status == DONE and job.kind == 'uninstall':
            message = f'{catalog.get(job.client).label} uninstalled.'
            try:
                # Its entry would only open the window now. Steam is left alone, since it may be running.
                shortcuts.remove_from_launcher(job.client)
            except OSError as error:
                message += f' Its app launcher entry could not be removed: {error}'
            if job.result.get('backup'):
                message += f" Addons and settings saved in {Path(job.result['backup']).name}."
            if job.result.get('cleanup', {}).get('deferred'):
                message += ' Shared content cleanup will finish after other clients close or finish updating.'
            self.notify(message, 'info', client=job.client if job.client in self.client_list.rows else '')
        if job.status == DONE and job.kind == 'install' and 'settings' in job.result:
            self.notify(self.settings_copied(job.result['settings']), 'info', client=job.client)
        if job.status == FAILED:
            # The message shows on that client's own page, so it needs no name.
            # Dismiss also clears a failed download. Found damage stays until it is repaired.
            self.notify(job.error, 'error' if job.kind == 'verify' else 'failure', client=job.client)
        self.refresh()

    @staticmethod
    def settings_copied(result: dict) -> str:
        """What copying an imported client's settings and addons did."""
        if result.get('error') and not result.get('copied'):
            return f"Imported. Settings and addons were not copied: {result['error']}"
        text = 'Imported, with your settings and addons.' if result.get('copied') else \
            'Imported. The installation had no settings or addons to copy.'
        if result.get('kept'):
            count = result['kept']
            text += f" {count} {'file' if count == 1 else 'files'} already here {'was' if count == 1 else 'were'} kept."
        if result.get('failed'):
            text += f" {result['failed']} could not be copied: {result['error']}"
        return text

    # Updates

    def check_updates(self):
        self._update_key = (self.settings.root, self.settings.region, self.settings.locale)
        if not self.library:
            return
        library = self.library
        self.checking_updates = True

        def work():
            found, current = {}, []
            for code in library.installed():
                try:
                    cdn = CDNClient(cache_dir(), library.state(code)['region'], code)
                    if update_available(library, code, cdn):
                        found[code] = cdn.version['VersionsName']
                    else:
                        found[code] = False
                        current.append((code, cdn))
                except Exception:
                    continue
            post(self.bus.updates_checked, found)
            # After the answer, so its network requests never hold it back.
            for code, cdn in current:
                self.refresh_published(library, code, cdn)

        threading.Thread(target=work, name='scuffle-updates', daemon=True).start()

    def refresh_published(self, library: Library, code: str, cdn: CDNClient) -> None:
        """Record a new CDN configuration of the installed build, which is no update. On a worker thread.

        It never stands in the way: a failure or a busy queue leaves it to the next check. A check
        of a folder the window has left since records nothing.
        """
        downloads = self.downloads
        if not downloads or downloads.library is not library or self.library is not library:
            return
        try:
            if downloads.refresh_published(code, cdn):
                events.log.info('%s: recorded the CDN configuration now published for its build', code)
        except Exception as error:     # a network or folder problem, which the next check meets again
            events.log.info('%s: the CDN configuration was not recorded: %s', code, type(error).__name__)

    def on_updates(self, found: dict):
        self.checking_updates = False
        self.updates.update(found)
        # First, so a client that updates by itself is not announced as waiting for the user.
        self.update_automatically()
        self.announce_updates(found)
        self.refresh()

    def check_now(self):
        """Check at once, from the tray. The next regular check is a full interval later."""
        if self.checking_updates:
            return
        self.update_timer.start(CHECK_INTERVAL * 1000)
        self.check_updates()
        self.discover()
        self.refresh()

    def update_auto_action(self) -> None:
        """The client's own choice about automatic updates, as the menu opens.

        A live client follows the switch in Settings, so it offers only its exception while the
        switch is on. A test or other client is turned on by itself.
        """
        code = self.selected()
        action = self.client_page.auto_action
        installed = bool(code and self.library and self.library.state(code))
        action.setVisible(installed and (catalog.get(code).optional or self.settings.auto_update))
        if installed:
            action.setText("Don't update automatically" if self.settings.updates_automatically(code)
                           else 'Update automatically')

    def toggle_auto_update(self) -> None:
        code = self.selected()
        if not code:
            return
        on = not self.settings.updates_automatically(code)
        self.settings.set_updates_automatically(code, on)
        self.settings.save()
        label = catalog.get(code).label
        if on:
            self.update_automatically()
            self.notify(f'{label} updates automatically, once every game in the installation folder has closed.',
                        'info', client=code)
        else:
            self.stop_automatic_updates()
            self.notify(f'{label} no longer updates automatically. Its updates wait for you.', 'info', client=code)
        self.refresh()

    def update_automatically(self):
        """Queue an update for each client that is behind. The queue checks the user's consent,
        any job the client has and a recent failure of the same update."""
        if not self.downloads:
            return
        for code, behind in list(self.updates.items()):
            if not behind or not self.library.state(code):
                continue
            # True is a start's own check, which names no version.
            version = behind if isinstance(behind, str) else ''
            previous = self.downloads.job(code)
            if self.downloads.enqueue_automatic(code, version) and previous and previous.status == FAILED:
                self.messages.pop(code, None)       # the failure's message, now that it is tried again

    def stop_automatic_updates(self):
        """Updates queued by consent the user has withdrawn wait for the user, paused."""
        for job in list(self.downloads.jobs if self.downloads else []):
            if job.automatic and job.status in {QUEUED, RUNNING, PAUSED} and \
                    not self.settings.updates_automatically(job.client):
                self.downloads.pause(job.client)

    def offers_automatic(self, code: str) -> bool:
        """Whether asking to always update automatically means something new for this client.

        A live client the user excepted while the switch is on is not asked again.
        """
        if catalog.get(code).optional:
            return code not in self.settings.auto_update_extra
        return not self.settings.auto_update

    def always_update(self, code: str):
        """Update this client by itself from now on, the live ones all together, and start with this update."""
        self.settings.set_updates_automatically(code, True)
        self.settings.save()
        if self.stack.currentWidget() is self.settings_page:
            self.settings_page.load(self.settings, *self.kept_split())
        self.update_automatically()
        self.refresh()

    def update_now(self, code: str):
        """Update one client once, as its Update button does."""
        job = self.downloads.job(code) if self.downloads else None
        if self.library and self.library.state(code) and not self.moving() and not (job and job.status != DONE):
            self.downloads.enqueue(code, 'update')
            self.refresh()

    def on_notification_action(self, code: str, action: str):
        if action == 'self-update':
            self.self_update.start()
        elif action == 'update':
            self.update_now(code)
        elif action == 'always':
            self.always_update(code)

    # The catalog

    def discover(self, force: bool = False):
        """Ask the version service for the current clients, when the cached answer is old."""
        region = self.settings.region
        snapshot = discovery.load(cache_dir(), region)
        if region in self._discovering or (discovery.fresh(snapshot) and not force):
            return
        if force:
            self.catalog_state = 'checking'
            self.settings_page.show_catalog_state('checking')
        self._discovering.add(region)
        cache = cache_dir()

        def work():
            try:
                result = discovery.refresh(region, cache, snapshot)
                discovery.save(cache, result)
            except Exception:       # offline, or the service changed. The last list stays.
                result = None
            post(self.bus.catalog_checked, region, result)

        threading.Thread(target=work, name='scuffle-catalog', daemon=True).start()

    def on_catalog(self, region: str, snapshot):
        self._discovering.discard(region)
        if region != self.settings.region:
            self.discover()         # the region changed while this one was checked
            return
        if snapshot:
            table = battlenet.current(cache_dir())
            catalog.apply(snapshot['products'], table['installs'], table.get('dropped'))
        # A failed check with an earlier answer shows that answer, and says it is old.
        self.catalog_state = ('ready' if snapshot else 'stale') if catalog.checked() else 'offline'
        self.show_catalog()

    def catalog_checked_at(self) -> int:
        snapshot = discovery.load(cache_dir(), self.settings.region)
        return snapshot['checked_at'] if snapshot else 0

    def show_catalog(self):
        self.settings_page.set_clients(self.offered())
        self.settings_page.show_catalog_state(self.catalog_state, self.catalog_checked_at())
        self.populate()
        self.refresh()

    # Settings and diagnostics

    def on_settings_saved(self):
        self.sync_game_downloads()
        # The switch for automatic updates may have changed either way.
        self.stop_automatic_updates()
        self.update_automatically()
        if self.downloads:
            self.downloads.set_bandwidth_limit(self.settings.bandwidth_limit)
        self.download_bar.set_limit(self.settings.bandwidth_limit // MEGABYTE)
        changed = self.settings.root and (not self.library or Path(self.settings.root).resolve() != self.library.root)
        # The folder is locked while downloads exist, so a change always applies at once.
        if changed and not self.folder_lock():
            self.open_library()
            self.measure_storage()
            current = self.messages.get('')
            if current and current[0] == 'Choose an installation folder before installing a client.':
                self.clear_notice('')
                self.next_startup_notice()
        if self.settings.region != self._catalog_region:
            # Versions differ by region. The cached list for it shows until it is checked.
            self._catalog_region = self.settings.region
            discovery.restore(cache_dir(), self.settings.region)
            self.catalog_state = 'ready' if catalog.checked() else 'checking'
            self.discover()
        self.show_catalog()
        # Every typing pause saves. Only a new folder, region or language changes what is current.
        key = (self.settings.root, self.settings.region, self.settings.locale)
        if key != self._update_key:
            self.check_updates()

    def collect_diagnostics(self):
        """Build the report on a worker, since it asks umu-run for its version and reads the library."""
        # Copies, so the worker reads a fixed picture while the window and the queue carry on.
        settings, updates = copy.deepcopy(self.settings), dict(self.updates)
        jobs = [replace(job) for job in self.downloads.jobs] if self.downloads else []
        library, platform = self.library, QApplication.platformName()

        def work():
            try:
                text = diagnostics.report(settings, library, jobs, updates=updates, qt_platform=platform)
            except Exception:       # report() collects each part on its own. This is the last guard.
                text = ''
            post(self.bus.diagnostics_ready, text)

        threading.Thread(target=work, name='scuffle-diagnostics', daemon=True).start()

    def on_diagnostics(self, text: str):
        if text:
            QApplication.clipboard().setText(text)
        self.settings_page.diagnostics_copied(bool(text))

    # Closing and showing the window

    def closeEvent(self, event):
        if not self._quitting and self.settings.keep_in_tray and self.background.tray.available():
            # Downloads and games carry on. The tray icon brings the window back, or quits.
            event.ignore()
            self.background.hide_to_tray()
            return
        self.closing_down = True
        # A sign-in in progress ends with the window, and its browser session with it.
        self.sign_in_page.finish(None)
        if self.downloads:
            self.downloads.shutdown()
        if self.downloads and self.downloads.busy():
            # Keep stored content and the queue for the next start. A move stops before its switch,
            # or the next start finishes it.
            self.notify('Stopping the move before closing…' if self.moving() else 'Pausing downloads before closing…',
                        'info', client='')
            self.stack.setCurrentWidget(self.client_page)
            QApplication.processEvents()
            deadline = time.monotonic() + 30
            while self.downloads.busy() and time.monotonic() < deadline:
                QApplication.processEvents()
                time.sleep(0.05)
        self.settings.save()
        self.background.close()
        self.notifier.close()
        event.accept()

    def quit(self):
        """Quit for good, as closing the window does without the tray. Also from a hidden window."""
        self._quitting = True
        if self.close():
            QApplication.quit()     # the window may have been hidden already, so no last window closes

    def show_window(self):
        self.background.leave_tray()
        self.showNormal() if self.isMinimized() else self.show()
        self.raise_()
        self.activateWindow()
        self.refresh()

    # Desktop notifications

    def looking_at(self, code: str, *, downloads: bool = False) -> bool:
        """Whether the window shows this client to the user right now, so a notification would repeat it."""
        if not self.isVisible() or self.isMinimized() or not self.isActiveWindow():
            return False
        page = self.stack.currentWidget()
        return (page is self.client_page and self.selected() == code) or (downloads and page is self.queue_page)

    def tell(self, code: str, title: str, body: str, *, downloads: bool = False, category: str = '',
             actions: tuple = ()):
        """A desktop notification about a client, unless they are off or the window shows it already."""
        if self.settings.show_notifications and not self.looking_at(code, downloads=downloads):
            self.notifier.show(title, body, code, category, actions)

    def reveal_client(self, code: str):
        """A click on a notification opens the window on its client."""
        self.show_window()
        if code in self.client_list.rows:
            self.open_client(code)

    def watch_run(self, job: Job):
        """Runs on the thread that changed the job. Only a run's end counts, not a failure removed later."""
        with self._runs_lock:
            before = self._runs.get(job.client)
            status = job.status
            self._runs[job.client] = (job, status)
            finished = status in (DONE, FAILED) and before and before[0] is job and before[1] == RUNNING
        if finished:
            post(self.bus.download_finished, job, status)

    def on_download_finished(self, job: Job, status: str):
        if job.kind not in {'install', 'update', 'repair'}:
            return
        label = catalog.get(job.client).label
        if status == DONE and job.automatic:
            state = self.library.state(job.client) if self.library else None
            version = state['version'] if state else job.version
            self.tell(job.client, f'{label} updated to {version}', 'Updated automatically. Ready to play.',
                      downloads=True, category='transfer.complete')
        elif status == DONE:
            state = self.library.state(job.client) if self.library else None
            title = {'install': f'{label} is installed', 'update': f'{label} is up to date',
                     'repair': f'{label} is repaired'}[job.kind]
            body = f"Version {state['version']} is ready to play." if state else 'Ready to play.'
            self.tell(job.client, title, body, downloads=True, category='transfer.complete')
        else:
            title = {'install': f'{label} did not install', 'update': f'{label} did not update',
                     'repair': f'{label} was not repaired'}[job.kind]
            self.tell(job.client, title, job.error or 'Try again in Scuffle.', downloads=True,
                      category='transfer.error')

    def announce_updates(self, found: dict):
        """One notification per new version of a client, also across restarts."""
        announced = self.settings.announced_updates
        new = {code: version for code, version in found.items()
               if isinstance(version, str) and announced.get(code) != version}
        for code, version in new.items():
            job = self.downloads.job(code) if self.downloads else None
            # An update on its way says it already, and so does one the user lets run by itself.
            if not (job and job.status != DONE) and not self.settings.updates_automatically(code):
                # The consent asked for where it matters. The body still opens the client.
                actions = (('update', 'Update now'),) + \
                    ((('always', 'Always update automatically'),) if self.offers_automatic(code) else ())
                self.tell(code, f'Update for {catalog.get(code).label}', f'Version {version} is available.',
                          actions=actions)
            announced[code] = version
        if new:
            self.settings.save()

    def crash_report(self, code: str, started: float) -> bool:
        """Whether the game wrote a crash report since it started. It runs on the play thread."""
        folder = self.library.game_dir(code)
        try:
            # File times can lag the clock by a tick, so a report written at once still counts.
            return any(entry.is_file() and entry.stat().st_mtime >= started - 2
                       for entry in (folder / 'Errors').iterdir()) if folder else False
        except OSError:
            return False

    def on_game_exited(self, code: str, exit_code: int, crash_report: bool):
        if code in self.forced or not (exit_code or crash_report):
            return              # a force quit is not a crash, and code 0 is a game that quit itself
        detail = ('Its crash report is in the Errors folder of its game folder.' if crash_report else
                  f'It ended with signal {-exit_code}.' if exit_code < 0 else
                  f'It exited with code {events.exit_text(exit_code)}.')
        if not system.WINDOWS:
            detail += ' Its output is in the games folder of the logs, under Settings, Diagnostics.'
        self.tell(code, f'{catalog.get(code).label} quit unexpectedly', detail)


def prepare(application: QApplication) -> None:
    """A fixed style, palette and stylesheet, so desktop themes such as Breeze do not mix in."""
    application.setStyle(QStyleFactory.create('Fusion'))
    application.setPalette(dark_palette())
    application.setStyleSheet(stylesheet(make_images(cache_dir() / 'ui')))


def close_on_signals(window: MainWindow) -> None:
    """Ctrl+C or a terminate request closes the window as its close button would without the tray.

    Qt swallows the KeyboardInterrupt Python raises inside its callbacks, so without this
    the terminal cannot stop the launcher. A second Ctrl+C quits at once.
    """
    def close(number, frame):
        signal.signal(number, signal.SIG_DFL)
        # Quits even when closing would keep Scuffle in the tray. Outside whatever callback the
        # signal interrupted.
        QTimer.singleShot(0, window.quit)
    signal.signal(signal.SIGINT, close)
    signal.signal(signal.SIGTERM, close)


def main(request: dict | None = None, *, tray: bool = False):
    """Show the window, or with request run a shortcut's start, which shows it only when needed.
    With tray the window starts hidden in the tray, as at sign-in.

    When Scuffle already runs, the request goes to its window and this process ends.
    """
    # Qt Wayland reports harmless text-input focus mismatches on every focus change.
    os.environ.setdefault('QT_LOGGING_RULES', 'qt.qpa.wayland.textinput=false')
    # Scuffle sets its own style. A desktop override such as Breeze only prints a warning.
    os.environ.pop('QT_STYLE_OVERRIDE', None)
    owner = instance.claim(request or ({'tray': True} if tray else {'show': True}))
    if owner is None:
        return
    # The sign-in window's browser engine shares its drawing with Qt's, which has to be said first.
    QApplication.setAttribute(Qt.AA_ShareOpenGLContexts)
    application = QApplication(sys.argv)
    application.setApplicationName('Scuffle')
    application.setDesktopFileName('scuffle')       # Wayland matches the window to scuffle.desktop
    application.setWindowIcon(QIcon(str(Path(__file__).with_name('icon.svg'))))
    prepare(application)
    window = MainWindow(unseen=request is not None)
    window.start_requests.serve(owner)
    close_on_signals(window)
    if request:
        window.start_requests.start_shortcut(request)
    elif tray:
        window.background.start_in_tray()
    else:
        window.show()
    selfupdate.finish()
    code = application.exec()
    owner.close()
    if window.self_update.restart_after_quit:
        selfupdate.restart()
    sys.exit(code)
