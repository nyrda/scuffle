"""What every page shares: its margins and widths, the scrolling body and the centred column."""
from __future__ import annotations

from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (QApplication, QFrame, QGridLayout, QHBoxLayout, QScrollArea, QSizePolicy, QSpacerItem,
                               QSpinBox, QVBoxLayout, QWidget)

from ..widgets import fixed, label

PAGE_MARGINS = (32, 28, 32, 24)
COLUMN_WIDTH = 780
FIELD_WIDTH = 480
ROW_WIDTH = 96 + 16 + FIELD_WIDTH      # a settings row: its name, the spacing and the capped field
GUTTER = 10          # the vertical scroll bar's width in the stylesheet
PRIMARY_HEIGHT = 40  # a primary button's height, for the buttons in a row beside one
TOP_INSET = 140      # the most spare height that goes above a page's content


def scrolling(page: QWidget, body: QWidget | None = None, margins=PAGE_MARGINS) -> QVBoxLayout:
    """Give a page a scrolling body, so a short window never squeezes its rows."""
    outer = QVBoxLayout(page)
    outer.setContentsMargins(0, 0, 0, 0)
    outer.setSpacing(0)
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    # The scroll area itself is not a keyboard stop.
    scroll.setFocusPolicy(Qt.NoFocus)
    # Scrolls sideways only below the window's minimum width, instead of clipping.
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
    body = body or QWidget()
    body.setObjectName('content')
    scroll.setWidget(body)
    outer.addWidget(scroll, 1)
    layout = QVBoxLayout(body)
    left, top, right, bottom = margins

    def keep_place(_minimum, maximum):
        # Without a scroll bar the right margin takes its width, so content never shifts
        # sideways, and every page has the same right edge.
        layout.setContentsMargins(left, top, right + (0 if maximum > 0 else GUTTER), bottom)
    scroll.verticalScrollBar().rangeChanged.connect(keep_place)
    keep_place(0, 0)

    def keep_focus_visible(*_):
        # After a resize the focused control can end up outside the view. Keys still reach it.
        focused = QApplication.focusWidget()
        if focused is not None and body.isAncestorOf(focused):
            scroll.ensureWidgetVisible(focused, 0, 24)
    scroll.verticalScrollBar().rangeChanged.connect(lambda *_: QTimer.singleShot(0, keep_focus_visible))
    return layout


class Page(QWidget):
    """A page beside the client list. Its column is centred on wide windows."""

    WIDE = 1000

    def __init__(self):
        super().__init__()
        self.setObjectName('page')
        self._rows = []

    def centre(self, inner: QVBoxLayout) -> QVBoxLayout:
        self._rows.append(inner.row)
        if not hasattr(self, 'column_holder'):
            self.column_holder = inner.parentWidget()     # the download bar lines up with it
        return inner

    def fixed_top(self, layout: QVBoxLayout) -> None:
        """Pages without a scrolling body take the same top gap as the others on tall windows."""
        self._fixed_top = QWidget()
        self._fixed_top.setFixedHeight(0)
        layout.insertWidget(0, self._fixed_top)

    def balance(self, outer: QVBoxLayout) -> None:
        """On tall windows, a gap above the content, the same on every page so switching never jumps."""
        self._top = top_inset(outer)
        self._balanced = outer

    def on_escape(self, handler) -> None:
        shortcut = QShortcut(QKeySequence(Qt.Key_Escape), self)
        # Escape still goes back when Tab has moved from this page to the sidebar.
        shortcut.setContext(Qt.WindowShortcut)
        shortcut.activated.connect(handler)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        height = self.window().height() if self.window() is not self else self.height()
        tall = height >= 820
        # One gap for every page on the same window, so the titles line up page to page.
        gap = min(TOP_INSET, max(0, 40 + (height - 820) // 3)) if tall else 0
        fixed = getattr(self, '_fixed_top', None)
        if fixed is not None:
            fixed.setFixedHeight(gap)
        if getattr(self, '_balanced', None) is not None:
            # The layout adds its spacing below the gap, which a fixed top does not have.
            self._top.setFixedHeight(max(0, gap - self._balanced.spacing()))
            self._top.setVisible(tall)
        wide = self.width() >= self.WIDE
        for row in self._rows:
            row.setStretch(0, 1 if wide else 0)
            row.setStretch(2, 1 if wide else 0)


def speed_limit_box() -> QSpinBox:
    """Any whole MB/s, with 0 as no limit. Settings and the Downloads page share it."""
    box = fixed(QSpinBox())
    box.setRange(0, 10_000)
    box.setSuffix(' MB/s')
    box.setSpecialValueText('No limit')
    box.setKeyboardTracking(False)        # typing 25 is one change, not 2 then 25
    box.setFixedWidth(160)
    number_margins(box)
    return box


def number_margins(box: QSpinBox) -> None:
    # The stylesheet's padding does not reach a spin box's text, so it starts where a dropdown's does.
    box.lineEdit().setTextMargins(8, 0, 0, 0)


def top_inset(outer: QVBoxLayout) -> QWidget:
    """A gap above the content on tall windows, up to TOP_INSET. Page.resizeEvent sizes it."""
    gap = QWidget()
    gap.hide()
    outer.insertWidget(0, gap)
    return gap


def column(parent_layout, *, width: int = COLUMN_WIDTH) -> QVBoxLayout:
    """A left-aligned column that grows up to width and shrinks with the window."""
    holder = QWidget()
    holder.setMaximumWidth(width)
    inner = QVBoxLayout(holder)
    inner.setContentsMargins(0, 0, 0, 0)
    inner.setSpacing(0)
    row = QHBoxLayout()
    row.setContentsMargins(0, 0, 0, 0)
    # Stretches instead of an alignment flag, so wrapped text keeps its height.
    row.addStretch(0)
    row.addWidget(holder, 20)
    row.addStretch(0)
    parent_layout.addLayout(row)
    inner.row = row            # lets a page centre the column on wide windows
    return inner


def card(parent: QVBoxLayout, title: str | QWidget, note: str = '', *, width: int = 0) -> QGridLayout:
    frame = QFrame()
    frame.setObjectName('card')
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(18, 12, 18, 14)
    layout.setSpacing(4)
    layout.addWidget(title if isinstance(title, QWidget) else label(title, 'cardtitle'))
    if note:
        layout.addWidget(label(note, 'small', wrap=True))
    layout.addSpacing(4)
    grid = QGridLayout()
    grid.setHorizontalSpacing(16)
    grid.setVerticalSpacing(8)
    if width:
        # Rows end at this width in a wide window, so a version stays near its name.
        holder = QWidget()
        holder.setMaximumWidth(width)
        holder.setLayout(grid)
        grid.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(holder)
    else:
        layout.addLayout(grid)
    parent.addWidget(frame)
    parent.addSpacing(8)
    return grid


def row(grid: QGridLayout, name: str, field) -> None:
    index = grid.rowCount()
    key = label(name, 'key')
    key.setFixedWidth(96)
    grid.addWidget(key, index, 0, Qt.AlignVCenter)
    # Fields stop at a readable width instead of spanning a wide window.
    holder = QWidget()
    holder.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
    holder.setMaximumWidth(FIELD_WIDTH)
    inner = QHBoxLayout(holder)
    inner.setContentsMargins(0, 0, 0, 0)
    if isinstance(field, QWidget):
        inner.addWidget(field)
    else:
        inner.addLayout(field)
    grid.addWidget(holder, index, 1)
    grid.setColumnStretch(1, 1)
    # Room past the capped fields goes to an empty last column, not to the labels.
    grid.addItem(QSpacerItem(0, 0, QSizePolicy.Expanding, QSizePolicy.Minimum), index, 2)
