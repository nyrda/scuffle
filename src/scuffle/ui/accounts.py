"""The Battle.net accounts in the sidebar, and the sign-in that adds one or renews one for a launch."""
from __future__ import annotations

import threading

from PySide6.QtCore import QPoint, Signal
from PySide6.QtWidgets import QHBoxLayout, QMenu, QPushButton, QVBoxLayout, QWidget

from ..launch import LaunchError, SignedIn, chosen_account
from ..settings import data_dir
from .bus import Part, post
from .style import SPACING
from .widgets import label


class Accounts(Part):
    menu_opening = Signal(object)
    sign_in_requested = Signal(str, object)     # the address, and the browser session kept for the account

    def __init__(self, window):
        super().__init__(window)
        self.signing_in = False                 # a sign-in from the sidebar is under way
        self._sign_in_result: list = []
        self._sign_in_done = threading.Event()
        self.sign_in_requested.connect(self.on_sign_in_requested)

    def build(self, side: QVBoxLayout) -> None:
        """The sidebar's footer: the WoW account of the login, then the login itself."""
        # Shown with several WoW accounts under the login. The choice saves the game's own question.
        self.game_account_row = QWidget()
        game_account = QHBoxLayout(self.game_account_row)
        game_account.setContentsMargins(SPACING + 2, 0, 0, 0)
        game_account.addWidget(label('WoW account', 'small'), 1)
        self.game_account_button = QPushButton('')
        self.game_account_button.setObjectName('flat')
        self.game_account_button.setToolTip('The WoW account the game starts with. With Ask in the game, '
                                            'the game shows its own choice.')
        self.game_account_button.clicked.connect(self.choose_game_account)
        game_account.addWidget(self.game_account_button)
        self.game_account_row.hide()
        side.addWidget(self.game_account_row)
        account = QHBoxLayout()
        account.setContentsMargins(SPACING + 2, 0, 0, 0)
        self.status = label('', 'small')
        # Signed in, it opens the account switcher. Signed out, it signs in.
        self.button = QPushButton('')
        self.button.setObjectName('flat')
        self.button.clicked.connect(self.open_menu)
        account.addWidget(self.status, 1)
        account.addWidget(self.button)
        side.addLayout(account)

    def refresh(self) -> None:
        window = self.window
        active = self.active_login()
        signed = active is not None
        on_page = window.stack.currentWidget() is window.sign_in_page
        self.status.setText('Signing in…' if on_page else
                            '<span style="color:#7fcf8f">●</span> Signed in' if signed else 'Not signed in')
        # The active account by its BattleTag or number, never by anything secret.
        self.button.setText(f'{active.label} ▾' if signed else 'Sign in')
        self.show_game_account(signed and not on_page)
        can_sign_in = self.can_sign_in()
        # A second sign-in, or a sign-out, during a sign-in would race for the one ticket.
        # A launch uses the saved session, so it cannot be signed out of or switched mid-launch either.
        launching_any = any(phase != 'Running' for phase in window.phases.values())
        self.button.setEnabled((signed or can_sign_in) and not on_page and not self.signing_in
                               and not launching_any)
        self.button.setToolTip(
            'Available once the game has started' if launching_any
            else 'Available after the sign-in' if on_page or self.signing_in
            else 'The Battle.net account Play uses. Switch, add or sign out here.' if signed
            else 'Install a client first. Signing in needs its version.' if not can_sign_in else '')

    # The saved logins

    @staticmethod
    def vault():
        """The saved Battle.net logins. Reading them needs no bridge, since nothing is decrypted."""
        from ..auth.vault import Vault
        return Vault(data_dir() / 'session', None)

    def signed_in(self) -> bool:
        return self.vault().has_session()

    def active_login(self):
        return self.vault().active()

    def can_sign_in(self) -> bool:
        library = self.window.library
        return bool(library and library.installed())

    def open_menu(self) -> None:
        menu = self.menu()
        if menu is None:
            self.sign_in()
        else:
            self.menu_opening.emit(menu)
            menu.exec(self.button.mapToGlobal(QPoint(0, self.button.height())))

    def menu(self) -> QMenu | None:
        """The Battle.net accounts with the active one checked, then adding one and signing out of it."""
        vault = self.vault()
        logins, active = vault.logins(), vault.active()
        if active is None:
            return None
        menu = QMenu(self.button)
        menu.setToolTipsVisible(True)
        for login in logins:
            action = menu.addAction(login.label)
            action.setCheckable(True)
            action.setChecked(login.key == active.key)
            action.triggered.connect(lambda _=False, key=login.key: self.switch(key))
        menu.addSeparator()
        add = menu.addAction('Add account…')
        if not self.can_sign_in():
            add.setEnabled(False)
            add.setToolTip('Install a client first. Signing in needs its version.')
        add.triggered.connect(self.sign_in)
        # The account checked when the menu opened, even if another window switched meanwhile.
        menu.addAction('Sign out of this account').triggered.connect(lambda: self.sign_out(active))
        return menu

    def switch(self, key: str) -> None:
        try:
            self.vault().activate(key)
        except RuntimeError as error:
            self.window.notify(str(error), client='')
        self.window.refresh()

    def sign_out(self, login) -> None:
        try:
            self.vault().forget(login)
        except RuntimeError as error:
            self.window.notify(str(error), client='')
        self.window.refresh()

    # The WoW accounts of a login

    def game_accounts(self) -> dict | None:
        """The WoW accounts of the active login, as its last sign-in or launch listed them."""
        login = self.active_login()
        return login.accounts() if login else None

    def show_game_account(self, signed: bool) -> None:
        known = self.game_accounts() if signed else None
        several = bool(known and len(known['game_accounts']) > 1)
        self.game_account_row.setVisible(several)
        if several:
            chosen = chosen_account(self.window.settings.game_accounts, known)
            self.game_account_button.setText(f"{chosen['name'] if chosen else 'Ask in the game'} ▾")

    def choose_game_account(self) -> None:
        menu = self.game_account_menu()
        if menu is not None:
            self.menu_opening.emit(menu)
            menu.exec(self.game_account_button.mapToGlobal(QPoint(0, self.game_account_button.height())))

    def game_account_menu(self) -> QMenu | None:
        known = self.game_accounts()
        if not known:
            return None
        chosen = chosen_account(self.window.settings.game_accounts, known)
        menu = QMenu(self.game_account_button)
        ask = menu.addAction('Ask in the game')
        ask.setCheckable(True)
        ask.setChecked(chosen is None)
        ask.triggered.connect(lambda: self.pick_game_account(known['owner'], None))
        menu.addSeparator()
        for account in known['game_accounts']:
            action = menu.addAction(f"{account['name']} · {account['region']}")
            action.setCheckable(True)
            action.setChecked(chosen is not None and account['id'] == chosen['id'])
            action.triggered.connect(lambda _=False, chosen=account['id']: self.pick_game_account(known['owner'], chosen))
        return menu

    def pick_game_account(self, owner: int, account: int | None) -> None:
        """Save the WoW account for this Battle.net login. None lets the game ask again."""
        settings = self.window.settings
        if account is None:
            settings.game_accounts.pop(str(owner), None)
        else:
            settings.game_accounts[str(owner)] = account
        settings.save()
        self.window.refresh()

    # Signing in

    def sign_in(self):
        """Sign in to a Battle.net account through the browser. A second one is added and becomes active."""
        window = self.window
        if not self.can_sign_in():
            return
        state = window.library.state(window.library.installed()[0])
        version = int(state['version'].rsplit('.', 1)[-1])
        self.signing_in = True
        window.refresh()

        def work():
            try:
                launcher = window.launcher()
                launcher.sign_in(version, self.request_sign_in)
                post(window.bus.task_finished, '', '')
            except Exception as error:
                post(window.bus.task_finished, '', str(error))

        threading.Thread(target=work, name='scuffle-sign-in', daemon=True).start()

    def request_sign_in(self, url: str, web_session: bytes | None = None) -> SignedIn:
        """Runs on a worker thread. Starts the sign-in on the window's thread and waits for it.

        web_session is the browser session kept for the account. While Battle.net still knows it,
        the sign-in finishes without the page ever being shown.
        """
        self._sign_in_done.clear()
        post(self.sign_in_requested, url, web_session)
        self._sign_in_done.wait()
        if not self._sign_in_result or self._sign_in_result[0] is None:
            raise LaunchError('Sign-in was cancelled')
        return self._sign_in_result[0]

    def on_sign_in_requested(self, url: str, web_session: bytes | None = None):
        # Adding an account must not sign one in again. A sign-in for Play renews the same account.
        taken = {str(login.id): login.label for login in self.vault().logins()
                 if login.id is not None} if self.signing_in else {}
        # The page says when it has something to ask. With a kept browser session it may never.
        self.window.sign_in_page.start(url, taken, web_session, self.window.settings.sign_in_with_browser)

    def show_sign_in_page(self):
        window = self.window
        if not window.sign_in_page.active:
            return
        window.present()        # also when a shortcut or the tray started the launch
        window.settings_button.setChecked(False)
        window.stack.setCurrentWidget(window.sign_in_page)
        window.client_list.set_active(False)
        # The sign-in page finishes or is cancelled. Other pages wait until then.
        window.lock_navigation(True)
        window.sign_in_page.focus()
        window.refresh()

    def set_sign_in_browser(self, own: bool):
        """Keep the user's choice between their own browser and Scuffle's sign-in window."""
        self.window.settings.sign_in_with_browser = own
        self.window.settings.save()

    def on_sign_in_finished(self, result):
        window = self.window
        self._sign_in_result = [result]
        self._sign_in_done.set()
        # A sign-in the kept browser session answered never showed its page.
        if window.stack.currentWidget() is window.sign_in_page:
            window.stack.setCurrentWidget(window.client_page)
            window.lock_navigation(False)
            window.client_list.set_active(True)
        window.refresh()
