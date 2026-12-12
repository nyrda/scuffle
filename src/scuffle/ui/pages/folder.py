"""The folder picker, a page of the window instead of a dialog."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QDir, QEvent, QTimer, Signal
from PySide6.QtWidgets import (QAbstractItemView, QFileSystemModel, QHBoxLayout, QLineEdit, QPushButton, QTreeView,
                               QVBoxLayout)

from ...library import Library
from ..style import SPACING
from ..widgets import fixed, label
from .base import GUTTER, PAGE_MARGINS, PRIMARY_HEIGHT, Page, column


def unused_folder(parent: Path) -> Path:
    path, number = parent / 'Scuffle', 1
    while path.exists() or path.is_symlink():
        number += 1
        path = parent / f'Scuffle {number}'
    return path


def suggested_folder(*, reuse: bool = True) -> Path:
    home = Path.home()
    games = home / 'Games'
    if reuse:
        # A reinstall can lose the settings while leaving a complete library behind.
        for parent in (games, home):
            for path in sorted(parent.glob('Scuffle*')):
                if path.name != 'Scuffle' and not path.name.removeprefix('Scuffle ').isdecimal():
                    continue
                if not path.is_symlink() and (path / '.scuffle').is_dir() and Library(path).exists():
                    return path
    return unused_folder(games if games.is_dir() else home)


class FolderPage(Page):
    """Choose a folder inside the window. Tiling compositors place dialogs unpredictably.

    By default it chooses the installation folder. With existing_only it picks any existing
    folder and offers no New folder, as for an installation to import, which is never written to.
    """

    chosen = Signal(str)
    cancelled = Signal()

    def __init__(self, title: str = 'Choose the installation folder',
                 note: str = 'Pick an empty folder for a new installation, or the folder Scuffle already uses.',
                 *, existing_only: bool = False):
        super().__init__()
        self.existing_only = existing_only
        self.on_escape(self.cancelled.emit)
        page = QVBoxLayout(self)
        left, top, right, bottom = PAGE_MARGINS
        page.setContentsMargins(left, top, right + GUTTER, bottom)
        outer = self.centre(column(page))
        page.setStretch(0, 1)
        self.fixed_top(page)
        outer.setSpacing(10)
        self._target = ''
        self.purpose = 'choose'
        self.choose_texts = (title, note)       # what start() shows when not moving
        self.title_label = label(title, 'pagetitle')
        self.note = label(note, 'muted', wrap=True)
        outer.addWidget(self.title_label)
        outer.addWidget(self.note)
        self.path = fixed(QLineEdit())
        self.path.setPlaceholderText('Type a path and press Enter, or pick a folder below')
        self.path.returnPressed.connect(self.go_to_typed)
        self.path.textEdited.connect(self._release)     # a path being typed is never replaced
        self.path.textChanged.connect(lambda _: self.say(''))   # an old complaint no longer applies
        outer.addWidget(self.path)
        outer.addWidget(self.build_tree(), 1)
        self.problem = label('', 'small', wrap=True)
        self.problem.hide()             # shown with a message, so no gap is reserved for it
        outer.addWidget(self.problem)
        outer.addLayout(self.build_buttons())

    def build_tree(self) -> QTreeView:
        self.model = QFileSystemModel(self)
        self.model.setFilter(QDir.AllDirs | QDir.NoDotAndDotDot | QDir.Drives)
        self.model.setRootPath('')
        # Folders load and sort in the background, so the current folder is revealed again
        # whenever rows arrive, until the user takes over.
        self._reveal_timer = QTimer(self)
        self._reveal_timer.setSingleShot(True)
        self._reveal_timer.setInterval(40)
        self._reveal_timer.timeout.connect(self._reveal)
        for signal in (self.model.directoryLoaded, self.model.rowsInserted, self.model.layoutChanged):
            signal.connect(lambda *_: self._target and self._reveal_timer.start())
        self.tree = QTreeView()
        self.tree.setModel(self.model)
        for index in range(1, self.model.columnCount()):
            self.tree.hideColumn(index)
        self.tree.setHeaderHidden(True)
        self.tree.setObjectName('folders')
        self.tree.pressed.connect(self._release)
        # A proposed new folder highlights its parent. Clicking that same row chooses the parent.
        self.tree.clicked.connect(lambda index: self.path.setText(self.model.filePath(index)))
        self.tree.verticalScrollBar().sliderPressed.connect(self._release)
        self.tree.viewport().installEventFilter(self)
        self.tree.installEventFilter(self)
        self.tree.selectionModel().currentChanged.connect(
            lambda index, _: self.path.setText(self.model.filePath(index)))
        return self.tree

    def build_buttons(self) -> QHBoxLayout:
        buttons = QHBoxLayout()
        buttons.setSpacing(SPACING)
        self.create = create = QPushButton('New folder')
        create.setFixedHeight(PRIMARY_HEIGHT)
        create.clicked.connect(self.new_folder)
        create.setVisible(not self.existing_only)
        self.cancel = cancel = QPushButton('Cancel')
        cancel.setFixedSize(96, PRIMARY_HEIGHT)          # level with Use this folder
        cancel.clicked.connect(self.cancelled.emit)
        self.choose_button = choose = QPushButton('Use this folder')
        choose.setObjectName('primary')
        choose.clicked.connect(self.choose)
        buttons.addWidget(create)
        buttons.addStretch()
        buttons.addWidget(cancel)
        buttons.addWidget(choose)
        return buttons

    def focus_chain(self):
        return [self.path, self.tree, self.create, self.cancel, self.choose_button]

    def start(self, folder: str, purpose: str = 'choose'):
        self.purpose = purpose
        title, note = self.choose_texts
        if purpose == 'move':
            title = 'Choose where to move the installation'
            note = ('Pick an empty folder, or create one with New folder. Everything in the installation '
                    'folder moves there.')
        elif purpose == 'import':
            title = 'Where should Scuffle store its copy?'
            note = 'Choose an empty folder or a Scuffle library. You’ll select the original installation next.'
        elif purpose == 'install':
            note = ('All clients share this folder. Choose an empty folder or one Scuffle already uses. '
                    'You’ll confirm the download next.')
        self.title_label.setText(title)
        self.note.setText(note)
        self.choose_button.setText('Move here' if purpose == 'move' else 'Use this folder')
        self.say('')
        self.show_path(Path(folder).expanduser())

    def show_path(self, path: Path):
        existing = next((p for p in [path, *path.parents] if p.is_dir()), Path.home())
        self._target, self._typed = str(existing), str(path)
        self._reveal()
        QTimer.singleShot(5000, self._release)

    def _reveal(self):
        if not self._target:
            return
        index = self.model.index(self._target)
        self.tree.setCurrentIndex(index)
        self.tree.scrollTo(index, QAbstractItemView.PositionAtCenter)
        self.tree.expand(index)
        self.path.setText(self._typed)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # After the tree has its new height, so the selected folder stays in view.
        QTimer.singleShot(0, lambda: self.tree.currentIndex().isValid() and
                          self.tree.scrollTo(self.tree.currentIndex(), QAbstractItemView.EnsureVisible))

    def _release(self, *_):
        self._target = ''            # the user's own scrolling, clicks and typing are left alone
        self._reveal_timer.stop()

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Wheel, QEvent.MouseButtonPress, QEvent.KeyPress):
            self._release()
        return super().eventFilter(watched, event)

    def say(self, text: str) -> None:
        self.problem.setText(text)
        self.problem.setVisible(bool(text))

    def go_to_typed(self):
        self.say('')
        self.show_path(Path(self.path.text()).expanduser())

    def new_folder(self):
        if self.existing_only:
            return
        parent = Path(self.path.text()).expanduser()
        if parent.is_dir():
            path = unused_folder(parent)
        elif parent.is_absolute() and not parent.exists() and parent.parent.is_dir():
            path = parent       # create the proposed folder itself
        else:
            self.say('Choose an existing folder to create the new one in.')
            return
        try:
            path.mkdir()
        except OSError as error:
            self.say(f'Could not create the folder: {error.strerror}')
            return
        self.say('')
        self.show_path(path)

    def choose(self):
        path = Path(self.path.text()).expanduser()
        if not path.is_absolute():
            self.say('Enter a full path, such as /games/Scuffle.')
        elif self.existing_only:
            # A source can sit on a drive that stalls, so a worker checks it, not the window.
            self.chosen.emit(str(path))
        elif path.exists() and not path.is_dir():
            self.say('This is a file, not a folder.')
        elif self.purpose == 'move' and path.is_dir() and any(path.iterdir()):
            self.say('This folder is not empty. Choose an empty folder, or create one with New folder.')
        elif self.purpose == 'move' and not path.exists() and not path.parent.is_dir():
            self.say('Choose a folder in a place that exists, or create one with New folder.')
        elif path.is_dir() and any(path.iterdir()) and not (path / '.scuffle').is_dir():
            self.say('This folder is not empty. Choose an empty folder, '
                                 'create one with New folder, or pick the folder Scuffle already uses.')
        else:
            self.chosen.emit(str(path))
