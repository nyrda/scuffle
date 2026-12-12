"""Translate gamepad presses into local Qt keys while the launcher has focus."""
from __future__ import annotations

import os
from pathlib import Path
import struct
import sys
import time

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QAbstractSpinBox, QApplication, QComboBox, QMenu, QToolButton

from .bus import Part

# Linux input codes. Joystick indices differ even between two Xbox-compatible pads.
BUTTONS = {0x130: Qt.Key_Return, 0x131: Qt.Key_Escape, 0x136: Qt.Key_Backtab, 0x137: Qt.Key_Tab,
           0x220: Qt.Key_Up, 0x221: Qt.Key_Down, 0x222: Qt.Key_Left, 0x223: Qt.Key_Right}
HORIZONTAL = (Qt.Key_Left, Qt.Key_Right)
VERTICAL = (Qt.Key_Up, Qt.Key_Down)
AXES = {0: HORIZONTAL, 1: VERTICAL, 16: HORIZONTAL, 17: VERTICAL}  # left stick and D-pad


def axis_key(value, directions, previous):
    # A little hysteresis keeps a thumb resting near the threshold from repeating.
    if abs(value) >= 18000:
        return directions[value > 0]
    return previous if abs(value) > 10000 else None


class Joystick:
    def __init__(self, path):
        from fcntl import ioctl

        self.fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            self.axes = ioctl(self.fd, 0x80406a32, bytes(64))   # JSIOCGAXMAP
            mapping = ioctl(self.fd, 0x84006a34, bytes(1024))    # JSIOCGBTNMAP
            self.buttons = memoryview(mapping).cast('H')
        except OSError:
            self.close()
            raise
        self.held = {}

    def close(self):
        os.close(self.fd)

    def events(self):
        while True:
            try:
                data = os.read(self.fd, 8 * 64)
            except BlockingIOError:
                return
            if not data:
                return
            yield from struct.iter_unpack('=IhBB', data)

    def presses(self):
        for _, value, kind, index in self.events():
            control = kind & 0x7f, index
            previous = self.held.get(control)
            if control[0] == 1:
                key = BUTTONS.get(self.buttons[index]) if value else None
            elif control[0] == 2 and index < len(self.axes) and self.axes[index] in AXES:
                key = axis_key(value, AXES[self.axes[index]], previous)
            else:
                continue
            self.held[control] = key
            # Initial state, including buttons held while switching windows, is not a press.
            if key and key != previous and not kind & 0x80:
                yield key


class LinuxPads:
    def __init__(self):
        self.pads = {}
        self.scan_at = 0

    def close(self):
        for pad in self.pads.values():
            pad.close()
        self.pads.clear()
        self.scan_at = 0

    def presses(self):
        now = time.monotonic()
        if not self.pads or now >= self.scan_at:
            self.scan_at = now + 2
            for path in Path('/dev/input').glob('js[0-9]*'):
                if path in self.pads:
                    continue
                try:
                    pad = Joystick(path)
                except OSError:
                    continue
                if 0x130 in pad.buttons:
                    self.pads[path] = pad
                else:
                    pad.close()
        for path, pad in list(self.pads.items()):
            try:
                yield from pad.presses()
            except OSError:     # disconnected
                self.pads.pop(path).close()


class WindowsPads:
    """XInput exposes up to four pads as snapshots, including the D-pad as buttons."""
    buttons = {1: Qt.Key_Up, 2: Qt.Key_Down, 4: Qt.Key_Left, 8: Qt.Key_Right,
               0x100: Qt.Key_Backtab, 0x200: Qt.Key_Tab, 0x1000: Qt.Key_Return, 0x2000: Qt.Key_Escape}

    def __init__(self):
        import ctypes
        self.read = ctypes.WinDLL('xinput1_4').XInputGetState
        self.state = ctypes.create_string_buffer(16)
        self.pads = {}
        self.scan_at = 0

    def close(self):
        self.pads.clear()
        self.scan_at = 0

    def presses(self):
        # Looking for disconnected controllers can stall the window on some drivers.
        now = time.monotonic()
        slots = list(self.pads)
        if not self.pads or now >= self.scan_at:
            self.scan_at = now + 2
            slots = range(4)
        for slot in slots:
            if self.read(slot, self.state):
                self.pads.pop(slot, None)
                continue
            _, flags, _, _, x, y, _, _ = struct.unpack('=IHBBhhhh', self.state.raw)
            keys = {key for bit, key in self.buttons.items() if flags & bit}
            previous, old_x, old_y = self.pads.get(slot, (None, None, None))
            horizontal = axis_key(x, HORIZONTAL, old_x)
            vertical = axis_key(-y, VERTICAL, old_y)
            keys.update(key for key in (horizontal, vertical) if key)
            self.pads[slot] = keys, horizontal, vertical
            if previous is not None:
                yield from keys - previous


class Gamepads(Part):
    def __init__(self, window):
        super().__init__(window)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        try:
            self.devices = WindowsPads() if sys.platform == 'win32' else LinuxPads()
        except OSError:   # XInput unavailable
            return
        self.confirming = None
        window.accounts.menu_opening.connect(self.account_menu)
        window.installEventFilter(self)
        QApplication.instance().focusWindowChanged.connect(self.focus_changed)
        self.focus_changed()
        QApplication.instance().aboutToQuit.connect(self.devices.close)

    def eventFilter(self, widget, event):
        if widget is self.window:
            if event.type() == QEvent.Hide:
                self.stop()
        elif event.type() == QEvent.Show:
            # Wayland cannot grab a popup without a mouse or keyboard input serial. Use
            # Qt's non-grabbing surface for this press. The widget stays a normal popup.
            if handle := widget.windowHandle():
                handle.setFlags(Qt.ToolTip | Qt.FramelessWindowHint)
        elif event.type() == QEvent.Hide:
            # Qt can reuse the same native window when the mouse opens the list next.
            widget.removeEventFilter(self)
            if handle := widget.windowHandle():
                handle.setFlags(widget.windowFlags())
        return False

    def account_menu(self, menu):
        # The account buttons create their menus inside the click handler.
        if self.confirming is menu.parentWidget():
            menu.installEventFilter(self)

    def end_press(self):
        self.confirming = None

    def stop(self):
        self.timer.stop()
        self.devices.close()

    def focus_changed(self, *_):
        if self.window.isActiveWindow() and self.window.isVisible():
            self.timer.start(25)
        else:
            self.stop()

    def poll(self):
        window = self.window
        if not window.isActiveWindow() or not window.isVisible():
            self.stop()
            return
        presses = dict.fromkeys(self.devices.presses())
        # With no controller connected only the hotplug scan needs to run.
        interval = 25 if self.devices.pads else 2000
        if self.timer.interval() != interval:
            self.timer.setInterval(interval)
        for key in presses:
            popup = QApplication.activePopupWidget()
            target = popup if isinstance(popup, QMenu) else QApplication.focusWidget()
            if target is None or not (window.isAncestorOf(target) or popup and popup.window() == target.window()):
                continue
            # These fields save changes immediately. Navigate past them without editing.
            if not popup and isinstance(target, (QComboBox, QAbstractSpinBox)):
                if key in VERTICAL:
                    key = Qt.Key_Tab if key == Qt.Key_Down else Qt.Key_Backtab
                elif key in HORIZONTAL and isinstance(target, QAbstractSpinBox):
                    key = Qt.Key_Up if key == Qt.Key_Right else Qt.Key_Down
            wayland = key == Qt.Key_Return and QApplication.platformName().startswith('wayland')
            if wayland:
                # A global Python filter can crash on Qt WebEngine's native objects.
                # Watch only the popup this control is about to show.
                if isinstance(target, QComboBox):
                    target.view().window().installEventFilter(self)
                elif isinstance(target, QToolButton) and target.menu():
                    target.menu().installEventFilter(self)
                else:
                    self.confirming = target
            if key == Qt.Key_Return and isinstance(target, QComboBox):
                target.showPopup()
            else:
                # A menu can enter its own event loop. Finish polling before delivering the press.
                for kind in (QEvent.KeyPress, QEvent.KeyRelease):
                    QApplication.postEvent(target, QKeyEvent(kind, key, Qt.NoModifier))
            if wayland:
                QTimer.singleShot(0, self.end_press)
