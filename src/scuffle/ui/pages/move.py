"""The page that confirms moving the installation folder."""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QPushButton

from ..style import SPACING, size_text
from ..widgets import ElidedLabel, label
from .base import PRIMARY_HEIGHT, Page, column, scrolling


class MovePage(Page):
    """Confirms moving the installation folder, with what the move takes."""

    confirmed = Signal()
    cancelled = Signal()

    def __init__(self):
        super().__init__()
        self.on_escape(self.cancelled.emit)
        self.source = self.destination = ''
        outer = scrolling(self)
        self.balance(outer)
        content = self.centre(column(outer))
        content.addWidget(label('Move the installation folder?', 'pagetitle'))
        content.addSpacing(6)
        content.addWidget(label('Every client, the shared content and Scuffle\'s records move together. '
                                'Games and downloads wait until the move is done.', 'muted', wrap=True))
        content.addSpacing(18)
        card = QFrame()
        card.setObjectName('card')
        grid = QGridLayout(card)
        grid.setContentsMargins(18, 14, 18, 14)
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(8)
        # Long paths keep both ends, where the drive and the folder's own name are.
        self.from_path, self.to_path = ElidedLabel('', mode=Qt.ElideMiddle), ElidedLabel('', mode=Qt.ElideMiddle)
        for row, (name, value) in enumerate([('From', self.from_path), ('To', self.to_path)]):
            key = label(name, 'key')
            key.setFixedWidth(48)
            grid.addWidget(key, row, 0)
            grid.addWidget(value, row, 1)
        grid.setColumnStretch(1, 1)
        content.addWidget(card)
        content.addSpacing(14)
        self.details = label('', wrap=True)
        content.addWidget(self.details)
        content.addSpacing(4)
        self.space = label('', 'small', wrap=True)
        content.addWidget(self.space)
        self.problem = label('', 'caution', wrap=True)
        self.problem.hide()
        content.addSpacing(6)
        content.addWidget(self.problem)
        content.addSpacing(20)
        buttons = QHBoxLayout()
        buttons.setSpacing(SPACING)
        buttons.addStretch()
        self.cancel = QPushButton('Cancel')
        self.cancel.setFixedSize(96, PRIMARY_HEIGHT)          # level with Move
        self.cancel.clicked.connect(self.cancelled.emit)
        self.confirm = QPushButton('Move')
        self.confirm.setObjectName('primary')
        self.confirm.setFixedSize(132, PRIMARY_HEIGHT)
        self.confirm.clicked.connect(self.confirmed.emit)
        buttons.addWidget(self.cancel)
        buttons.addWidget(self.confirm)
        content.addLayout(buttons)
        outer.addStretch(1)

    def load(self, source: str, destination: str) -> None:
        self.source, self.destination = source, destination
        self.from_path.setText(source)
        self.to_path.setText(destination)
        self.details.setText('Checking the new folder…')
        self.space.hide()
        self.set_reason('')
        self.confirm.setEnabled(False)          # until the check below has answered
        self.cancel.setFocus()

    def show_preview(self, preview: dict) -> None:
        """What move.preview found: the drive, the size and the free space, or a refusal."""
        if preview.get('problem') and 'size' not in preview:
            self.details.setText('Scuffle cannot move the installation folder there.')
            self.set_reason(preview['problem'])
            return
        self.to_path.setText(preview['destination'])
        if preview['same_drive']:
            self.details.setText('Both folders are on the same drive, so the folder moves at once.')
            self.space.hide()
        else:
            self.details.setText(f'The new folder is on another drive. Scuffle copies {size_text(preview["size"])}, '
                                 'checks the copy and then deletes the old folder. This can take a while. '
                                 'Until the copy is checked, Cancel leaves everything as it was.')
            self.space.setText(f'{size_text(preview["free"])} free on the new drive.')
            self.space.show()
        self.set_reason(preview['problem'])

    def set_reason(self, reason: str) -> None:
        self.problem.setText(reason)
        self.problem.setVisible(bool(reason))
        self.confirm.setEnabled(not reason)
        self.confirm.setToolTip(reason)

    def focus_chain(self):
        return [self.cancel, self.confirm]
