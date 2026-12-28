"""The Downloads page: every job in the queue, with its controls."""
from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QProgressBar, QPushButton, QSizePolicy, QVBoxLayout, QWidget

from ... import catalog
from ...downloads import FAILED, PAUSED, QUEUED, RUNNING
from ..style import size_text
from ..widgets import ElidedLabel, duration_text, fixed, label, progress_variants, tone
from .base import Page, column, scrolling, speed_limit_box


class QueuePage(Page):
    """Every queued, running and paused job, with its controls."""

    closed = Signal()
    pause = Signal(str)
    resume = Signal(str)
    cancel = Signal(str)
    limit_changed = Signal(int)
    move = Signal(str, int)
    pause_all = Signal()
    resume_all = Signal()

    def set_limit(self, megabytes: int) -> None:
        self.limit.blockSignals(True)
        self.limit.setValue(megabytes)
        self.limit.blockSignals(False)

    def __init__(self):
        super().__init__()
        self.on_escape(self.closed.emit)
        outer = scrolling(self)
        self.balance(outer)
        content = self.centre(column(outer))
        title_row = QHBoxLayout()
        title_row.setSpacing(12)
        self.title_label = label('Downloads', 'pagetitle')
        title_row.addWidget(self.title_label)
        title_row.addStretch()
        self.close_button = close = fixed(QPushButton('Close'), 96)
        close.setToolTip('Close the downloads (Esc)')
        close.clicked.connect(self.closed.emit)
        title_row.addWidget(close)
        content.addLayout(title_row)
        controls = QHBoxLayout()
        controls.setSpacing(8)
        self.pause_all_button = fixed(QPushButton('Pause all'))
        self.resume_all_button = fixed(QPushButton('Resume all'))
        self.pause_all_button.clicked.connect(self.pause_all.emit)
        self.resume_all_button.clicked.connect(self.resume_all.emit)
        controls.addWidget(self.pause_all_button)
        controls.addWidget(self.resume_all_button)
        controls.addStretch()
        controls.addWidget(label('Speed limit', 'key'))
        self.limit = speed_limit_box()          # the same control as in Settings
        self.limit.valueChanged.connect(self.limit_changed.emit)
        controls.addWidget(self.limit)
        content.addSpacing(10)
        content.addLayout(controls)
        content.addSpacing(10)
        self.rows = QVBoxLayout()
        self.rows.setSpacing(10)
        content.addLayout(self.rows)
        self.empty = label('Nothing is queued.', 'muted')
        content.addWidget(self.empty)
        content.addSpacing(6)
        self.summary = label('', 'small', wrap=True)
        content.addWidget(self.summary)
        outer.addStretch(1)
        self.cards: dict[str, dict] = {}
        self.order: list[str] = []

    def focus_chain(self) -> list[QWidget]:
        """The page's controls in reading order, for the window's tab order."""
        buttons = [self.cards[code][key] for code in self.order for key in ('up', 'down', 'toggle', 'cancel')]
        return [self.close_button, self.pause_all_button, self.resume_all_button, self.limit, *buttons]

    def show_jobs(self, jobs: list, labels: dict, repairs: frozenset | set = frozenset()) -> None:
        """repairs are the clients whose failed job is followed by a repair, not by another try."""
        self.arrange([job.client for job in jobs])
        place = 0
        movable = [j for j in jobs if j.status in {QUEUED, PAUSED}]
        for job in jobs:
            place += job.status not in {RUNNING, PAUSED, FAILED} and not job.reconnecting
            self.show_job(job, labels[job.client], place, movable, 'Repair' if job.client in repairs else 'Try again')
        # Each only when it would change something.
        self.pause_all_button.setEnabled(any(j.status in {QUEUED, RUNNING} for j in jobs))
        self.resume_all_button.setEnabled(any(j.status == PAUSED for j in jobs))
        self.empty.setVisible(not jobs)
        self.show_summary(jobs)

    def arrange(self, codes: list[str]) -> None:
        """A card for each job, in the order of the queue."""
        if codes != self.order:
            # Cards of jobs that remain are kept and only reordered, so keyboard focus on
            # them survives another job finishing.
            focused = QApplication.focusWidget()
            lost_focus = False
            for code in [c for c in self.cards if c not in codes]:
                frame = self.cards.pop(code)['frame']
                lost_focus = lost_focus or (focused is not None and frame.isAncestorOf(focused))
                self.rows.removeWidget(frame)
                frame.hide()
                frame.setParent(None)
                frame.deleteLater()
            for code in codes:
                if code not in self.cards:
                    self.cards[code] = self._card(code)
            for index, code in enumerate(codes):
                self.rows.removeWidget(self.cards[code]['frame'])
                self.rows.insertWidget(index, self.cards[code]['frame'])
            self.order = codes
            if lost_focus:
                self.close_button.setFocus()

    def show_job(self, job, label: str, place: int, movable: list, retry: str) -> None:
        """Fill a job's card. place is its number in line while it waits. movable are the jobs
        that can change places."""
        card = self.cards[job.client]
        verb = {'install': 'Install', 'update': 'Update', 'verify': 'Verify', 'repair': 'Repair', 'uninstall': 'Uninstall'}[job.kind]
        verb = 'Import' if job.seed_from else verb
        card['title'].setText(f'{verb} {label}')
        if job.status == RUNNING:
            state = 'Running'
        elif job.status == PAUSED:
            state = f'Paused at {job.fraction:.0%}' if job.total_bytes else 'Paused'
        elif job.status == FAILED:
            state = f'Failed · {job.error}'
        elif job.reconnecting:
            state = 'Waiting for the connection'
        else:
            state = f'Waiting, number {place} in line'
        details = [d for d in progress_variants(job) if d] if job.status in {RUNNING, PAUSED} else []
        if job.status == PAUSED and job.total_bytes:
            details = [d.split(' · ', 1)[1] for d in details if ' · ' in d]
        # The fullest line that fits: the state, then shorter and shorter details.
        card['detail'].set_variants([f'{state} · {d}' for d in details] +
                                    ([] if job.status == PAUSED else details) + [state])
        # A running job without a known size gets the moving bar, as on the client page.
        card['bar'].setVisible(job.status == RUNNING or (bool(job.total_bytes) and job.status != FAILED))
        card['bar'].setRange(0, 0 if job.status == RUNNING and not job.total_bytes else 1000)
        card['bar'].setValue(int(job.fraction * 1000))
        tone(card['bar'], 'attention' if job.status == PAUSED else '')
        # Paused and failed jobs both continue through resume. The manager picks the right kind.
        card['paused'] = job.status in {PAUSED, FAILED}
        card['toggle'].setText(retry if job.status == FAILED else 'Resume' if card['paused'] else 'Pause')
        card['cancel'].setText('Remove' if job.status == FAILED else 'Cancel')
        # A waiting job has nothing to pause. Cancel takes it out of the queue.
        card['toggle'].setVisible(job.status != QUEUED)
        removing = job.kind == 'uninstall' and job.status == RUNNING
        card['toggle'].setEnabled(not removing)
        card['cancel'].setEnabled(not removing)
        for key, step in [('up', -1), ('down', 1)]:
            card[key].setVisible(job in movable)
            card[key].setEnabled(job in movable and 0 <= movable.index(job) + step < len(movable))

    def show_summary(self, jobs: list) -> None:
        """The line under the cards: how many downloads, how much is left and how long that takes."""
        active = [j for j in jobs if j.status != FAILED]
        left = sum(j.total_bytes - j.done_bytes for j in active if j.total_bytes)
        speed = sum(j.speed for j in active if j.status == RUNNING)
        unsized = sum(1 for j in active if not j.total_bytes)
        parts = [f"{len(active)} {'download' if len(active) == 1 else 'downloads'}"] if active else []
        if left:
            parts.append(f'{size_text(left)} to download')
            # A time only when every size is known, worked out like the card's own.
            if speed > 0 and not unsized:
                parts.append(f'{duration_text(left / speed)} total' + (' if resumed' if any(j.status == PAUSED for j in active) else ''))
        if active and (unsized or speed <= 0):
            parts.append('Total time estimating…' if speed > 0 else 'Total time unknown')
        if unsized:
            parts.append(f'{unsized} not sized yet')
        failed = len(jobs) - len(active)
        if failed:
            parts.append(f'{failed} failed')
        self.summary.setText(' · '.join(parts))
        self.summary.setVisible(bool(parts))

    def _card(self, code: str) -> dict:
        frame = QFrame()
        frame.setObjectName('card')
        layout = QHBoxLayout(frame)
        layout.setContentsMargins(18, 12, 12, 12)
        layout.setSpacing(12)
        text = QVBoxLayout()
        text.setSpacing(4)
        # Shortened to fit, so a long error never pushes the buttons out of the card.
        title, detail = ElidedLabel('', 'cardtitle'), ElidedLabel('', 'small')
        bar = QProgressBar()
        bar.setTextVisible(False)
        bar.setRange(0, 1000)
        bar.setMinimumWidth(40)
        bar.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        text.addWidget(title)
        text.addWidget(bar)
        text.addWidget(detail)
        layout.addLayout(text, 1)
        up, down = fixed(QPushButton('↑')), fixed(QPushButton('↓'))
        for button, step, name in [(up, -1, 'up'), (down, 1, 'down')]:
            button.setFixedWidth(32)
            button.setObjectName('reorder')
            button.setToolTip(f'Move {catalog.get(code).label} {name}')
            button.setAccessibleName(button.toolTip())
            button.clicked.connect(lambda checked=False, offset=step: self.move.emit(code, offset))
            layout.addWidget(button)
        toggle = fixed(QPushButton('Pause'), 84)
        cancel = fixed(QPushButton('Cancel'), 84)
        card = {'frame': frame, 'title': title, 'detail': detail, 'bar': bar, 'toggle': toggle, 'cancel': cancel,
                'paused': False, 'up': up, 'down': down}
        toggle.clicked.connect(lambda: (self.resume if card['paused'] else self.pause).emit(code))
        cancel.clicked.connect(lambda: self.cancel.emit(code))
        layout.addWidget(toggle)
        layout.addWidget(cancel)
        return card
