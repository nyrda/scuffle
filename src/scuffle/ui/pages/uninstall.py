"""The page that confirms an uninstall."""
from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QCheckBox, QHBoxLayout, QPushButton, QVBoxLayout

from ... import catalog
from ..style import size_text
from ..widgets import fixed, label
from .base import PAGE_MARGINS, Page


class UninstallPage(Page):
    """An explicit confirmation, kept separate from the client's play controls."""
    confirmed = Signal()
    cancelled = Signal()

    def __init__(self):
        super().__init__()
        self.on_escape(self.cancelled.emit)
        self.code = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(*PAGE_MARGINS)
        layout.setSpacing(18)
        self.title = label('', 'title', wrap=True)
        self.details = label(wrap=True)
        self.keep = QCheckBox('Keep WTF, Interface and Screenshots (recommended)')
        self.explanation = label('Keeps settings, addons and screenshots in a Scuffle-backup folder inside '
                                 'your installation folder. You can copy them back after reinstalling.', wrap=True)
        self.warning = label('If unchecked, they are deleted too. All other files in this client\'s '
                             'game folder are deleted, including files you added.', wrap=True)
        self.problem = label(wrap=True)
        for widget in (self.title, self.details, self.keep, self.explanation, self.warning, self.problem):
            layout.addWidget(widget)
        actions = QHBoxLayout()
        self.cancel = fixed(QPushButton('Cancel'))
        self.confirm = fixed(QPushButton('Uninstall'))
        self.confirm.setObjectName('destructive')     # red, so it never reads as the safe choice
        self.cancel.clicked.connect(self.cancelled.emit)
        self.confirm.clicked.connect(self.confirmed.emit)
        actions.addWidget(self.cancel)
        actions.addWidget(self.confirm)
        actions.addStretch()
        layout.addLayout(actions)
        layout.addStretch()

    def load(self, code: str, size: int):
        self.code = code
        self.title.setText(f'Uninstall {catalog.get(code).label}?')
        self.details.setText(f'Up to {size_text(size)} of client content can be freed. Content shared '
                             'with other clients stays. Kept addons and settings still take up space.')
        self.keep.setChecked(True)
        self.set_reason('')
        self.cancel.setFocus()

    def set_reason(self, reason: str):
        self.problem.setText(reason)
        self.problem.setVisible(bool(reason))
        self.confirm.setEnabled(not reason)
        self.confirm.setToolTip(reason)

    def focus_chain(self):
        return [self.keep, self.cancel, self.confirm]
