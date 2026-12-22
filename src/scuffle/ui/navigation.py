"""Keyboard and controller navigation share the window's existing focus order."""
from __future__ import annotations

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QAbstractButton, QRadioButton

from .bus import Part


class Navigation(Part):
    def eventFilter(self, widget, event):
        if event.type() != QEvent.KeyPress or event.modifiers() & ~Qt.KeypadModifier:
            return False
        key = event.key()
        window = self.window
        page = window.stack.currentWidget()
        clients = window.client_list
        confirm = key in (Qt.Key_Return, Qt.Key_Enter)
        if widget is clients:
            if key == Qt.Key_Right or confirm:
                window.show_client_page()
                page = window.client_page
                if not window.selected():
                    page.empty_button.setFocus(Qt.TabFocusReason)
                else:
                    (page.primary if page.primary.isEnabled() else page.more).setFocus(Qt.TabFocusReason)
                return True
            if key == Qt.Key_Down and clients.currentRow() == clients.count() - 1:
                window.settings_button.setFocus(Qt.TabFocusReason)
                return True
            return False
        if key == Qt.Key_Up and widget is window.settings_button:
            clients.setFocus(Qt.BacktabFocusReason)
            return True
        if key == Qt.Key_Escape and page is window.client_page:
            clients.setFocus(Qt.BacktabFocusReason)
            return True
        if confirm and page in (window.folder_page, window.import_folder_page) and widget is page.tree:
            page.choose_button.setFocus(Qt.TabFocusReason)
            return True
        if not isinstance(widget, QAbstractButton):
            return False
        if confirm:
            if not event.isAutoRepeat():
                widget.click()
            return True
        if widget is window.client_page.primary and key == Qt.Key_Left:
            clients.setFocus(Qt.BacktabFocusReason)
            return True
        # Tab skips unchecked radio buttons. Up and Down visit each import source,
        # then leave the group at either end.
        if isinstance(widget, QRadioButton) and widget.group() and key in (Qt.Key_Up, Qt.Key_Down):
            buttons = widget.group().buttons()
            step = 1 if key == Qt.Key_Down else -1
            index = buttons.index(widget) + step
            while 0 <= index < len(buttons):
                button = buttons[index]
                if button.isEnabled() and button.isVisible():
                    button.setFocus(Qt.TabFocusReason)
                    button.setChecked(True)
                    return True
                index += step
        # Left and right already select options in a row of exclusive buttons.
        if key in (Qt.Key_Left, Qt.Key_Right) and widget.group():
            return False
        if key in (Qt.Key_Down, Qt.Key_Right, Qt.Key_Up, Qt.Key_Left):
            return window.focusNextPrevChild(key in (Qt.Key_Down, Qt.Key_Right))
        return False
