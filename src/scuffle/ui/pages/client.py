"""A client's own page: what it is, its state and the button that plays, installs or updates it."""
from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QLinearGradient, QPainter, QPen, QRadialGradient, QTransform
from PySide6.QtWidgets import (QGridLayout, QHBoxLayout, QLabel, QMenu, QProgressBar, QPushButton, QSizePolicy,
                               QToolButton, QVBoxLayout, QWidget)

from ... import catalog
from ..style import (BACKGROUND, FAMILY_NAMES, SPACING, accent_shade, client_color, glyph_name, glyph_path, mix,
                     tile)
from ..widgets import Banner, ElidedLabel, FactsCard, Segmented, StorageCard, fixed, label, tone
from .base import COLUMN_WIDTH, PRIMARY_HEIGHT, Page, column, scrolling

WIDE_COLUMN = 1080   # the client page's column when its folder card sits beside it


class Tinted(QWidget):
    """A page body with a faint band of the client's color and its glyph behind the header."""

    def __init__(self):
        super().__init__()
        self.client = None

    def set_client(self, client: catalog.Client | None):
        if client != self.client:
            self.client = client
            self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(BACKGROUND))
        if self.client:
            painter.setRenderHint(QPainter.Antialiasing)
            color = client_color(self.client)
            # A header band that grows with the window, so tall windows look planned.
            height = min(280, max(160, int(self.height() * 0.28)))
            band = QLinearGradient(0, 0, 0, height)
            band.setColorAt(0, faded(color, 34))
            band.setColorAt(1, faded(color, 0))
            painter.fillRect(0, 0, self.width(), height, band)
            # A brighter wash from the top left corner, behind the client's tile and name.
            # Stretched sideways, so it is gone by the band's bottom edge on every window.
            wash = QRadialGradient(QPointF(0, 0), height)
            wash.setColorAt(0, faded(color, 52))
            wash.setColorAt(1, faded(color, 0))
            stretch = max(320, self.width() * 0.55) / height
            painter.save()
            painter.scale(stretch, 1)
            painter.fillRect(QRectF(0, 0, self.width() / stretch, height), wash)
            painter.restore()
            # The glyph, large and faint at the top right, with rings that fade out downwards.
            size = height * 1.15
            centre = QPointF(self.width() - size * 0.36, height * 0.32)
            fade = QLinearGradient(0, 0, 0, height)
            fade.setColorAt(0, faded(color, 60, lighter=True))
            fade.setColorAt(1, faded(color, 0, lighter=True))
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(QBrush(fade), 1))
            for ring in range(1, 10):
                painter.drawEllipse(centre, ring * 15.0, ring * 15.0)
            # Outlined at this size, even a glyph the tiles fill, so it stays in the background.
            place = QTransform()
            place.translate(centre.x() - size / 2, centre.y() - size / 2)
            place.scale(size / 24, size / 24)
            painter.setClipRect(QRectF(0, 0, self.width(), height))
            painter.setPen(QPen(QBrush(fade), 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            painter.drawPath(place.map(glyph_path(glyph_name(self.client))))
        painter.end()


def faded(color: str, alpha: int, lighter: bool = False) -> QColor:
    value = mix(color, '#ffffff', 0.45) if lighter else QColor(color)
    value.setAlpha(alpha)
    return value


class ClientPage(Page):
    PRIMARY_LABELS = ['Play', 'Sign in and play', 'Choose folder…', 'Install', 'Update', 'Repair', 'Try again', 'Pause',
                      'Resume', 'Queued', 'Checking…', 'Connecting…', 'In login queue…', 'Starting…',
                      'Logging in…', 'Waiting…', 'Updating…', 'Running']
    SIDE_BY_SIDE = 1400      # page width from which the folder card sits beside the client

    primary_clicked = Signal()
    cancel_clicked = Signal()
    verify_clicked = Signal()
    open_folder_clicked = Signal()
    hide_clicked = Signal()
    uninstall_clicked = Signal()
    import_clicked = Signal()
    show_clients_clicked = Signal()
    launch_options_clicked = Signal()
    launcher_clicked = Signal()
    steam_clicked = Signal()
    auto_update_clicked = Signal()       # the client's own choice in the ⋯ menu
    always_update_clicked = Signal()     # the button beside Update, while updates wait for the user
    mode_changed = Signal(str)

    def __init__(self):
        super().__init__()
        self.body = Tinted()
        self.outer = outer = scrolling(self, self.body)
        content = self.centre(column(outer))
        self.column_holder = content.parentWidget()
        self._side = False
        self._tall = False
        self._primary_width = 0
        self.grid = QGridLayout()
        self.grid.setHorizontalSpacing(16)
        self.grid.setVerticalSpacing(0)
        content.addLayout(self.grid)
        self.main = QWidget()
        self.main_layout = main = QVBoxLayout(self.main)
        main.setContentsMargins(0, 0, 0, 0)
        main.setSpacing(0)
        main.addLayout(self.build_header())
        main.addSpacing(16)
        self.banner = Banner()
        main.addWidget(self.banner)
        main.addWidget(self.build_mode_row())
        main.addLayout(self.build_actions())
        self.facts_gap = QWidget()
        self.facts_gap.setFixedHeight(22)
        main.addWidget(self.facts_gap)
        self.facts = FactsCard()
        main.addWidget(self.facts)
        self.storage = StorageCard()
        self.hint = label('', 'small', wrap=True)
        self.hint.setContentsMargins(2, 10, 0, 0)
        main.addWidget(self.hint)
        self.grid.addWidget(self.main, 0, 0)
        self.grid.addWidget(self.build_empty(), 1, 0)
        self.storage_gap = QWidget()
        self.storage_gap.setFixedHeight(14)
        self.main_layout.insertWidget(self.main_layout.indexOf(self.hint), self.storage_gap)
        self.main_layout.insertWidget(self.main_layout.indexOf(self.hint), self.storage)
        # Spare height goes below the content, and on tall windows a little above it too.
        self.balance(outer)
        outer.addStretch(1)

    def build_header(self) -> QHBoxLayout:
        header = QHBoxLayout()
        header.setSpacing(16)
        self.icon = QLabel()
        self.icon.setFixedSize(52, 52)
        heading = QVBoxLayout()
        heading.setSpacing(4)
        self.title = ElidedLabel('', 'title')
        meta = QHBoxLayout()
        meta.setSpacing(10)
        self.family = label('', 'muted')
        self.chip = label('', 'chip')
        meta.addWidget(self.family)
        meta.addWidget(self.chip)
        meta.addStretch()
        heading.addWidget(self.title)
        heading.addLayout(meta)
        self.blurb = label('', 'muted', wrap=True)
        heading.addWidget(self.blurb)
        header.addWidget(self.icon, 0, Qt.AlignTop)
        header.addLayout(heading, 1)
        return header

    def build_mode_row(self) -> QWidget:
        self.mode_row = QWidget()
        mode_layout = QHBoxLayout(self.mode_row)
        mode_layout.setContentsMargins(0, 16, 0, 0)
        mode_layout.setSpacing(12)
        mode_layout.addWidget(label('Game mode', 'muted'))
        self.modes = Segmented()
        self.modes.changed.connect(self.mode_changed.emit)
        mode_layout.addWidget(self.modes)
        mode_layout.addStretch()
        return self.mode_row

    def build_actions(self) -> QHBoxLayout:
        actions = QHBoxLayout()
        actions.setContentsMargins(0, 18, 0, 0)
        actions.setSpacing(SPACING)
        self.build_buttons()
        self.build_menu()
        for button in (self.primary, self.import_button, self.cancel, self.always, self.more):
            actions.addWidget(button)
        # Progress sits beside the buttons that control it, instead of in a row of its own.
        actions.addWidget(self.build_progress(), 1)
        actions.addStretch()
        return actions

    def build_buttons(self) -> None:
        self.primary = QPushButton('')
        self.primary.setObjectName('primary')
        self.primary.setFixedHeight(PRIMARY_HEIGHT)    # the focus ring must not change its height
        self.primary.clicked.connect(self.primary_clicked.emit)
        self.import_button = QPushButton('Import…')
        self.import_button.setFixedHeight(PRIMARY_HEIGHT)
        self.import_button.clicked.connect(self.import_clicked.emit)
        self.cancel = QPushButton('Cancel')
        self.cancel.setFixedSize(96, PRIMARY_HEIGHT)      # level with the main button
        self.cancel.setToolTip('Stop this download. What is already stored stays for later.')
        self.cancel.clicked.connect(self.cancel_clicked.emit)
        # The consent a desktop notification asks for, where the tray's message has no buttons.
        self.always = fixed(QPushButton('Always update automatically'))
        self.always.setFixedHeight(PRIMARY_HEIGHT)
        self.always.setToolTip('Install updates by themselves from now on, once every game in this folder has '
                               'closed. Settings › Downloads turns it off again.')
        self.always.clicked.connect(self.always_update_clicked.emit)
        self.always.hide()

    def build_menu(self) -> None:
        self.more = QToolButton()
        self.more.setObjectName('more')
        self.more.setText('⋯')
        self.more.setToolTip('More actions')
        self.more.setFixedSize(PRIMARY_HEIGHT, PRIMARY_HEIGHT)
        self.more.setPopupMode(QToolButton.InstantPopup)
        menu = QMenu(self.more)
        self.verify_action = menu.addAction('Verify files', self.verify_clicked.emit)
        self.folder_action = menu.addAction('Open folder', self.open_folder_clicked.emit)
        self.import_action = menu.addAction('Import…', self.import_clicked.emit)
        self.import_action.setToolTip('Copy this client from an installation you already have, such as Battle.net\'s')
        self.launch_action = menu.addAction('Launch options…', self.launch_options_clicked.emit)
        # Its text says what choosing it does, which the window sets as the menu opens.
        self.auto_action = menu.addAction('Update automatically', self.auto_update_clicked.emit)
        # Their text says whether the entry exists, which the window checks as the menu opens.
        self.launcher_action = menu.addAction('Add to app launcher', self.launcher_clicked.emit)
        self.steam_action = menu.addAction('Add to Steam', self.steam_clicked.emit)
        self.uninstall_action = menu.addAction('Uninstall…', self.uninstall_clicked.emit)
        menu.setToolTipsVisible(True)
        self.menu_separator = menu.addSeparator()
        self.hide_action = menu.addAction('Hide from list', self.hide_clicked.emit)
        self.more.setMenu(menu)

    def build_progress(self) -> QWidget:
        progress = QVBoxLayout()
        progress.setContentsMargins(10, 0, 0, 0)
        progress.setSpacing(6)
        self.busy = QProgressBar()
        self.busy.setRange(0, 0)
        self.busy.setTextVisible(False)
        self.phase = ElidedLabel('', 'small')
        progress.addStretch()
        progress.addWidget(self.busy)
        progress.addWidget(self.phase)
        progress.addStretch()
        self.progress_row = QWidget()
        self.progress_row.setLayout(progress)
        self.progress_row.setFixedHeight(38)
        self.progress_row.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        return self.progress_row

    def build_empty(self) -> QWidget:
        # In place of a client when every one is hidden. The list beside it offers the way back.
        self.empty = QWidget()
        empty = QVBoxLayout(self.empty)
        empty.setContentsMargins(0, 0, 0, 0)
        empty.setSpacing(6)
        empty.addWidget(label('No clients listed', 'pagetitle'))
        empty.addWidget(label('Every client is hidden from the list. Settings can show them again.', 'muted',
                              wrap=True))
        self.empty_button = fixed(QPushButton('Show clients'))
        self.empty_button.clicked.connect(self.show_clients_clicked.emit)
        empty.addSpacing(8)
        empty.addWidget(self.empty_button, 0, Qt.AlignLeft)
        self.empty.hide()
        return self.empty

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Short windows tighten the gaps and leave the folder path to the settings,
        # so the common states fit without scrolling.
        # By the window, not the page, so a download bar appearing does not rearrange the page.
        height = self.window().height() if self.window() is not self else self.height()
        short, tall = height < 620, height >= 820
        # Wide pages put the folder card beside the client instead of below it.
        side = self.width() >= self.SIDE_BY_SIDE
        if side != self._side:
            self._side = side
            self.main_layout.removeWidget(self.storage)
            self.grid.removeWidget(self.storage)
            if side:
                self.grid.addWidget(self.storage, 0, 1, Qt.AlignTop)
                self.grid.setColumnStretch(0, 3)
                self.grid.setColumnStretch(1, 2)
            else:
                self.main_layout.insertWidget(self.main_layout.indexOf(self.hint), self.storage)
                self.grid.setColumnStretch(1, 0)
            self.storage_gap.setVisible(not side)
            self.column_holder.setMaximumWidth(WIDE_COLUMN if side else COLUMN_WIDTH)
        self.hint.setContentsMargins(2, 4 if short else 10, 0, 0)
        self.facts_gap.setFixedHeight(12 if short else 22)
        self.storage_gap.setFixedHeight(10 if short else 14)
        self.storage.path.setVisible(not short)
        # Tall windows give the header more presence, in step with the tinted band behind it.
        if tall != self._tall:
            self._tall = tall
            size = 64 if tall else 52
            self.icon.setFixedSize(size, size)
            self.title.setObjectName('titlelarge' if tall else 'title')
            self.title.style().unpolish(self.title)
            self.title.style().polish(self.title)
            if getattr(self, '_client', None):
                self.icon.setPixmap(tile(self._client, size))

    def focus_chain(self) -> list[QWidget]:
        """The page's controls in reading order, for the window's tab order."""
        if not self.empty.isHidden():
            return [self.empty_button]
        widgets = [self.banner.action, self.banner.close_button, *self.modes.group.buttons(),
                   self.primary, self.import_button, self.cancel, self.always, self.more]
        return widgets

    def accent(self, color: str) -> None:
        """The main button and the progress bar take the client's color.

        Only the accented state is restyled, so Pause and the other secondary states keep
        the application's look. The shade keeps white text readable.
        """
        if color == getattr(self, '_accent', None):
            return
        self._accent = color
        shade = accent_shade(color)
        self.primary.setStyleSheet(
            f'QPushButton#primary[secondary="false"]:enabled {{ background: {shade}; }}'
            f'QPushButton#primary[secondary="false"]:enabled:hover {{ background: {mix(shade, "#000000", 0.15).name()}; }}'
            f'QPushButton#primary[secondary="false"]:disabled {{ background: {mix(shade, BACKGROUND, 0.6).name()}; }}')
        self.busy.setStyleSheet(f'QProgressBar[tone=""]::chunk {{ background: {color}; }}')

    def show_empty(self) -> None:
        self._client = None
        self.body.set_client(None)
        self.main.hide()
        self.storage.hide()
        self.empty.show()

    def show_client(self, client: catalog.Client, *, status: str, tone_name: str, primary: str,
                    primary_enabled: bool, installed: bool, busy: bool, progress: float | None,
                    primary_tip: str = '', busy_launch: bool = False, paused: bool = False, queued: bool = False,
                    progress_text, cancellable: bool, modes: list, mode: str | None,
                    facts: list, hint: str, hideable: bool = True, offer_always: bool = False) -> None:
        self.main.show()
        self.empty.hide()
        self._client = client
        self.icon.setPixmap(tile(client, self.icon.width()))
        self.body.set_client(client)
        self.accent(client_color(client))
        self.title.setText(client.label)
        self.family.setText(FAMILY_NAMES[client.family] + (' · test client' if client.test else
                                                            ' · other public client' if client.optional else ''))
        other = catalog.other_game(client.code)
        # A PTR can carry another game's build, such as Classic Era PTR testing Burning Crusade.
        self.blurb.setText(f'{client.blurb} It runs a {other} build for now.' if other else client.blurb)
        self.chip.setText(status)
        tone(self.chip, tone_name)
        # The mode does not change what is installed, so it appears once there is something to play.
        self.mode_row.setVisible(bool(modes) and installed)
        self.modes.set_options(modes, mode)
        # The mode is read when Play starts, so it is fixed while a launch is under way.
        self.modes.setEnabled(not busy_launch)
        self.primary.setText(primary)
        if not self._primary_width:
            # One width for every label, so the buttons beside it never move between states.
            self.primary.ensurePolished()
            metrics = self.primary.fontMetrics()
            self._primary_width = max(metrics.horizontalAdvance(text) for text in self.PRIMARY_LABELS) + 48
            self.primary.setFixedWidth(self._primary_width)
        self.primary.setEnabled(primary_enabled)
        self.primary.setToolTip(primary_tip)
        self.cancel.setVisible(cancellable)
        self.cancel.setToolTip('Take it out of the queue' if queued else
                               'Stop this download. What is already stored stays for later.')
        self.always.setVisible(offer_always)
        for action in (self.verify_action, self.folder_action, self.uninstall_action, self.menu_separator):
            action.setVisible(installed)
        self.import_action.setVisible(not installed)
        # Checking files while the game runs or starts would read files it has open.
        self.verify_action.setEnabled(installed and not busy and not busy_launch and progress is None)
        # A client with a download stays listed while the download exists.
        self.hide_action.setEnabled(hideable)
        # A launch shows an indeterminate bar with its phase. A download shows its own progress.
        self.progress_row.setVisible(busy or progress is not None or queued)
        self.busy.setVisible(not queued)
        if progress is None:
            self.busy.setRange(0, 0)
        else:
            self.busy.setRange(0, 1000)
            self.busy.setValue(int(progress * 1000))
        variants = [progress_text] if isinstance(progress_text, str) else list(progress_text)
        self.phase.set_variants(variants)
        # Without text the bar centres on the buttons.
        self.phase.setVisible(any(variants))
        tone(self.busy, 'attention' if paused else '')
        self.facts.set_facts(facts)
        self.hint.setText(hint)
        self.hint.setVisible(bool(hint))
