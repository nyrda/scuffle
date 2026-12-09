"""The page that imports an installation the user already has."""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QFrame, QHBoxLayout, QPushButton, QRadioButton, QVBoxLayout,
                               QWidget)

from ... import catalog
from ...settings import REGIONS
from ..style import SPACING
from ..widgets import ElidedLabel, fixed, label
from .base import PRIMARY_HEIGHT, Page, column, scrolling


class ImportPage(Page):
    """Import an installation the user already has, such as Battle.net's, by seeding installs from it.

    The window finds the candidates on a worker thread and adds them as they arrive.
    """
    confirmed = Signal()
    cancelled = Signal()
    choose_folder = Signal()
    def __init__(self):
        super().__init__()
        self.on_escape(self.cancelled.emit)
        self.code: str | None = None
        self.found: list = []
        self.blocked: dict[str, str] = {}        # client -> why it cannot be imported now
        outer = scrolling(self)
        self.balance(outer)
        content = self.centre(column(outer))
        content.setSpacing(10)
        self.title = label('', 'pagetitle', wrap=True)
        content.addWidget(self.title)
        content.addWidget(label('Scuffle copies the game content from an installation you already have, such as '
                                'Battle.net\'s, and downloads only what it lacks. It only reads that installation '
                                'and never changes, moves or deletes anything in it, so Battle.net can keep using it. '
                                'Importing needs enough free disk space for the copied content until you remove '
                                'the old copy.',
                                'muted', wrap=True))
        content.addSpacing(6)
        content.addWidget(label('FOUND INSTALLATIONS', 'group'))
        self.status = label('', 'small', wrap=True)
        content.addWidget(self.status)
        self.cards = QVBoxLayout()
        self.cards.setSpacing(8)
        content.addLayout(self.cards)
        self.group = QButtonGroup(self)
        self.group.buttonToggled.connect(lambda *_: self.show_clients())
        choose = QHBoxLayout()
        choose.setSpacing(12)
        self.choose = fixed(QPushButton('Choose folder…'))
        self.choose.setToolTip('Pick the installation\'s folder, such as World of Warcraft')
        self.choose.clicked.connect(self.choose_folder.emit)
        choose.addWidget(self.choose)
        choose.addWidget(label('Not listed? Choose the folder that holds .build.info and Data.', 'small', wrap=True), 1)
        content.addLayout(choose)
        content.addSpacing(6)
        content.addWidget(label('CLIENTS TO IMPORT', 'group'))
        self.client_rows = QVBoxLayout()
        self.client_rows.setSpacing(6)
        content.addLayout(self.client_rows)
        self.none = label('Choose an installation first.', 'small')
        content.addWidget(self.none)
        self.boxes: dict[str, QCheckBox] = {}
        content.addSpacing(6)
        self.copy = QCheckBox('Copy settings and addons (recommended)')
        content.addWidget(self.copy)
        self.copy_note = label('Once each install has succeeded, copies the WTF and Interface folders, with your '
                               'settings, keybinds, macros and addons, into the new client folder. Files already '
                               'there are kept.', 'small', wrap=True)
        self.copy_note.setContentsMargins(28, 0, 0, 0)        # under the checkbox's text
        content.addWidget(self.copy_note)
        self.problem = label('', 'problem', wrap=True)
        content.addWidget(self.problem)
        actions = QHBoxLayout()
        actions.setSpacing(SPACING)
        self.cancel = QPushButton('Cancel')
        self.cancel.setFixedSize(96, PRIMARY_HEIGHT)      # level with Import
        self.confirm = QPushButton('Import')
        self.confirm.setObjectName('primary')
        self.cancel.clicked.connect(self.cancelled.emit)
        self.confirm.clicked.connect(self.confirmed.emit)
        actions.addWidget(self.cancel)
        actions.addWidget(self.confirm)
        actions.addStretch()
        content.addSpacing(4)
        content.addLayout(actions)
        outer.addStretch(1)

    def start(self, code: str, searching: str) -> None:
        self.code = code
        self.title.setText(f'Import {catalog.get(code).label}')
        for button in self.group.buttons():
            self.group.removeButton(button)
        while self.cards.count():
            widget = self.cards.takeAt(0).widget()
            widget.hide()
            widget.deleteLater()
        self.found = []
        self.copy.setChecked(True)
        self.set_status(searching)
        self.set_reason('')
        self.show_clients()
        self.cancel.setFocus()

    def set_status(self, text: str) -> None:
        self.status.setText(text)
        self.status.setVisible(bool(text))

    def add(self, found, *, select: bool = False) -> None:
        """Add an installation, or select it again when it is already listed."""
        known = next((i for i, f in enumerate(self.found) if f.path == found.path), None)
        if known is None:
            self.found.append(found)
            self.cards.addWidget(self._card(found))
            known = len(self.found) - 1
        button = self.group.button(known)
        # The first one that holds the client the page is for is chosen for the user.
        if select or (self.group.checkedButton() is None and self.code in found.clients):
            button.setChecked(True)
        self.show_clients()

    def _card(self, found) -> QFrame:
        frame = QFrame()
        frame.setObjectName('card')
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(2)
        # Where it was found tells two folders named World of Warcraft apart.
        button = QRadioButton(found.where or found.path.name or str(found.path))
        button.setObjectName('cardtitle')
        button.setAccessibleDescription(str(found.path))
        self.group.addButton(button, len(self.found) - 1)
        layout.addWidget(button)
        lines = QVBoxLayout()
        lines.setContentsMargins(26, 0, 0, 0)          # lined up with the radio button's text
        lines.setSpacing(2)
        for text in (str(found.path), ', '.join(catalog.get(code).label for code in found.clients)):
            line = ElidedLabel(text, 'small', Qt.ElideMiddle)
            line.setToolTip(text)
            lines.addWidget(line)
        layout.addLayout(lines)
        return frame

    def selected(self):
        index = self.group.checkedId()
        return self.found[index] if 0 <= index < len(self.found) else None

    def set_blocked(self, blocked: dict[str, str]) -> None:
        if blocked != self.blocked:
            self.blocked = dict(blocked)
            self.show_clients()

    def show_clients(self) -> None:
        """One checkbox for each client of the chosen installation. Kept when they stay the same."""
        found = self.selected()
        codes = list(found.clients) if found else []
        if codes != list(self.boxes):
            checked = {code for code, box in self.boxes.items() if box.isChecked()}
            for box in self.boxes.values():
                self.client_rows.removeWidget(box)
                box.hide()
                box.deleteLater()
            self.boxes = {}
            for code in codes:
                box = QCheckBox(catalog.get(code).label)
                box.setChecked(code in checked or code == self.code)
                box.toggled.connect(self.update_confirm)
                self.client_rows.addWidget(box)
                self.boxes[code] = box
            window = self.window()
            if hasattr(window, 'update_tab_order'):
                window.update_tab_order()
        for code, box in self.boxes.items():
            reason = self.blocked.get(code, '')
            region_code = found.regions.get(code) if found else None
            region_name = REGIONS.get(region_code, '') if region_code else ''
            parts = [catalog.get(code).label]
            if region_name:
                parts.append(region_name)
            if reason:
                parts.append(reason)
            box.setText(' · '.join(parts))
            box.setEnabled(not reason)
            if reason:
                box.setChecked(False)
        self.none.setVisible(not codes)
        self.update_confirm()

    def chosen_clients(self) -> list[str]:
        return [code for code, box in self.boxes.items() if box.isChecked() and box.isEnabled()]

    def update_confirm(self, *_) -> None:
        count = len(self.chosen_clients())
        self.confirm.setText('Import' if count < 2 else f'Import {count} clients')
        self.confirm.setEnabled(count > 0)

    def set_reason(self, reason: str) -> None:
        self.problem.setText(reason)
        self.problem.setVisible(bool(reason))

    def focus_chain(self) -> list[QWidget]:
        return [*self.group.buttons(), self.choose, *self.boxes.values(), self.copy, self.cancel, self.confirm]
