"""Battle.net's sign-in page in a view of Scuffle's own.

The view's browser session lives in memory only. Its cookies are handed back with the ticket,
for the vault to keep protected, and are put back for the next sign-in. Battle.net's page then
signs in by itself, as a browser that is still signed in does, and nobody has to type anything.

Scuffle never reads the page or what is typed into it. It reads the address the page is sent to
after the sign-in, which holds the ticket, and the cookies Battle.net sets.
"""
from __future__ import annotations

import functools
import os
import subprocess
import sys
from typing import TYPE_CHECKING, Iterable

from PySide6.QtCore import QDateTime, QLocale, QObject, QTimer, QUrl, Qt, Signal
from PySide6.QtGui import QColor, QDesktopServices, QGuiApplication
from PySide6.QtWidgets import QSizePolicy, QVBoxLayout, QWidget

from ..auth.websession import KEPT_DOMAINS, SESSION_LIMIT
from ..launch import looks_like_redirect, parse_ticket
from .style import BACKGROUND
from .widgets import label

if TYPE_CHECKING:
    # Only where the browser engine is there. A Qt without it imports this module too.
    from PySide6.QtNetwork import QNetworkCookie

# After the page loaded and before it is shown: a page that knows the account redirects by then.
SETTLE = 1500
# A page that neither loads nor redirects is shown after this long, so the user sees why.
PATIENCE = 20000
# Cookies the redirect's own answer sets can be reported after the redirect, and late on a busy computer.
# They are reported in the order they were set. So a cookie of Scuffle's own is set then, for a name
# that cannot exist, and once it is reported all are there. This is the wait if it never is.
LAST_COOKIE, LAST_DOMAIN = b'scuffle-last', 'scuffle.invalid'
COOKIE_WAIT = 5000
MINIMUM_HEIGHT = 240
# What Chromium's sandbox needs on Linux: a process that makes a user namespace, and in it the
# PID and network namespaces it shuts the page's process into. os.unshare came with Python 3.12,
# so 3.11 calls libc. The numbers are CLONE_NEWUSER, CLONE_NEWPID and CLONE_NEWNET.
SANDBOX_PROBE = """
import os
unshare = getattr(os, 'unshare', None)
if unshare is None:
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    def unshare(flags):
        if libc.unshare(flags):
            raise OSError(ctypes.get_errno(), 'unshare')
unshare(0x10000000)
unshare(0x20000000 | 0x40000000)
"""

_engine = None


def available() -> bool:
    """Whether this build has Qt's browser engine. A package without it signs in through the user's browser."""
    try:
        engine()
    except ImportError:
        return False
    return True


def engine():
    """Qt's browser engine, loaded on first use, since most starts never sign in."""
    global _engine
    if _engine is None:
        from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile
        from PySide6.QtWebEngineWidgets import QWebEngineView

        class Page(QWebEnginePage):
            redirected = Signal(str)

            def acceptNavigationRequest(self, url, kind, main_frame):
                # The sign-in ends at http://localhost:0, which nothing can open. The address is all that is read.
                if (main_frame and url.scheme() == 'http' and url.host() == 'localhost' and url.port() == 0
                        and looks_like_redirect(url.toString())):
                    self.redirected.emit(url.toString())
                    return False
                return True

        class Engine:
            pass
        Engine.Page, Engine.Profile, Engine.View = Page, QWebEngineProfile, QWebEngineView
        _engine = Engine
    return _engine


def prepare() -> None:
    """Settings the engine reads once, when it starts at the first page.

    That can be long after it was loaded, as by the diagnostics before there is a window.
    """
    flags = os.environ.get('QTWEBENGINE_CHROMIUM_FLAGS', '').split()
    wanted = []
    if QGuiApplication.platformName() == 'offscreen':
        wanted.append('--disable-gpu')      # no display means no GPU, and the engine stops the process over that
    if '--no-sandbox' not in flags and not sandbox_works():
        # Without it the engine stops the process. The page then runs unsandboxed, as Scuffle does.
        wanted.append('--no-sandbox')
    added = [flag for flag in wanted if flag not in flags]
    if added:
        given = os.environ.get('QTWEBENGINE_CHROMIUM_FLAGS', '')
        os.environ['QTWEBENGINE_CHROMIUM_FLAGS'] = ' '.join([given, *added]).strip()


@functools.cache
def sandbox_works() -> bool:
    """Whether Chromium's sandbox can start here.

    Ubuntu 24.04 lets a program without an AppArmor profile of its own make a user namespace,
    but without the rights to do anything in it, and some systems turn user namespaces off.
    Other systems than Linux sandbox differently.
    """
    if not sys.platform.startswith('linux'):
        return True
    if os.geteuid() == 0:
        return False        # Chromium refuses its sandbox to root
    try:
        result = subprocess.run([sys.executable, '-I', '-S', '-c', SANDBOX_PROBE], stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def kept(cookie: QNetworkCookie) -> bool:
    domain = cookie.domain().lstrip('.').lower()
    return any(domain == name or domain.endswith('.' + name) for name in KEPT_DOMAINS)


def expired(cookie: QNetworkCookie) -> bool:
    return not cookie.isSessionCookie() and cookie.expirationDate() < QDateTime.currentDateTimeUtc()


def pack(cookies: Iterable[QNetworkCookie]) -> bytes:
    """A browser session as bytes: Battle.net's cookies, one to a line. Empty when there is none to keep."""
    lines = sorted(bytes(cookie.toRawForm()) for cookie in cookies if kept(cookie) and not expired(cookie))
    data = b'\n'.join(line for line in lines if b'\n' not in line)
    return data if len(data) <= SESSION_LIMIT else b''


def unpack(data: bytes) -> list[QNetworkCookie]:
    from PySide6.QtNetwork import QNetworkCookie
    cookies = [cookie for line in data.split(b'\n') for cookie in QNetworkCookie.parseCookies(line)]
    return [cookie for cookie in cookies if kept(cookie) and not expired(cookie)]


class WebSignIn(QWidget):
    """Shows Battle.net's sign-in page and hands back the ticket and the browser session."""

    finished = Signal(bytes, bytes)      # the ticket, and the session's cookies
    asks = Signal()                      # the page has something for the user to do

    def __init__(self):
        super().__init__()
        self.view = self.page = self.profile = None
        self.asked = False
        self._ticket = None
        self._jar: dict[tuple, QNetworkCookie] = {}
        self._waiting: set[tuple] = set()
        self._url = QUrl()
        self._heard = []        # the connections to the browser session's signals
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        # Which site the view shows, as a browser's address bar says it.
        self.place = label('', 'small')
        layout.addWidget(self.place)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self._settle = self._timer(SETTLE, self._ask)
        self._patience = self._timer(PATIENCE, self._ask)
        self._cookies_set = self._timer(1000, self._load)
        self._cookies_in = self._timer(COOKIE_WAIT, self._finish)

    def _timer(self, interval: int, handler) -> QTimer:
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.setInterval(interval)
        timer.timeout.connect(handler)
        return timer

    def start(self, url: str, web_session: bytes | None = None) -> None:
        """Open the sign-in page, signed in already when web_session is a session Battle.net still knows."""
        self.stop()
        parts = engine()
        prepare()
        self.asked, self._ticket, self._url = False, None, QUrl(url)
        self.profile = parts.Profile()          # without a name it keeps nothing on disk
        self.profile.setHttpAcceptLanguage(','.join(QLocale.system().uiLanguages()))
        store = self.profile.cookieStore()
        self.page = parts.Page(self.profile)
        self.page.setBackgroundColor(QColor(BACKGROUND))     # not a white flash before the page is there
        self._heard = [signal.connect(handler) for signal, handler in (
            (store.cookieAdded, self._added), (store.cookieRemoved, self._removed),
            (self.page.redirected, self._redirected), (self.page.loadStarted, self._settle.stop),
            (self.page.loadFinished, self._loaded), (self.page.urlChanged, self._show_place),
            (self.page.newWindowRequested, self._open_outside))]
        self.view = parts.View()
        self.view.setPage(self.page)
        self.view.setContextMenuPolicy(Qt.NoContextMenu)
        # As tall as the window has room for. The engine's own wish of 600 pixels would make the page scroll.
        self.view.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        self.view.setMinimumHeight(MINIMUM_HEIGHT)
        self.layout().addWidget(self.view, 1)
        self.setFocusProxy(self.view)
        self._show_place(self._url)
        cookies = unpack(web_session) if web_session else []
        self._waiting = {self._key(cookie) for cookie in cookies}
        for cookie in cookies:
            store.setCookie(cookie, QUrl(f'https://{cookie.domain().lstrip(".")}{cookie.path() or "/"}'))
        # The page is asked for once the cookies are in, or after a second if one never is.
        if cookies:
            self._cookies_set.start()
        else:
            self._load()

    def stop(self) -> None:
        """End the browser session. Nothing of it stays in memory or on disk."""
        for timer in (self._settle, self._patience, self._cookies_set, self._cookies_in):
            timer.stop()
        view, page, profile = self.view, self.page, self.profile
        self.view = self.page = self.profile = None
        # Qt deletes the browser a little later. What it still reports is not the next sign-in's.
        for connection in self._heard:
            QObject.disconnect(connection)
        self._heard = []
        self._ticket = None
        self._jar.clear()
        self._waiting.clear()
        if view is None:
            return
        self.setFocusProxy(None)
        self.layout().removeWidget(view)
        view.hide()
        # In this order: a profile must outlive its page, and a page its view.
        for part in (view, page, profile):
            part.deleteLater()

    @staticmethod
    def _key(cookie: QNetworkCookie) -> tuple:
        return cookie.name().data(), cookie.domain().lstrip('.'), cookie.path()

    def _added(self, cookie: QNetworkCookie) -> None:
        from PySide6.QtNetwork import QNetworkCookie
        if cookie.name().data() == LAST_COOKIE and cookie.domain().lstrip('.') == LAST_DOMAIN:
            if self._ticket is not None:
                self._finish()
            return
        self._jar[self._key(cookie)] = QNetworkCookie(cookie)
        if self._waiting:
            self._waiting.discard(self._key(cookie))
            if not self._waiting and self._cookies_set.isActive():
                self._cookies_set.stop()
                self._load()

    def _removed(self, cookie: QNetworkCookie) -> None:
        self._jar.pop(self._key(cookie), None)

    def _load(self) -> None:
        if self.page is not None:
            self._patience.start()
            self.page.load(self._url)

    def _loaded(self, _ok: bool) -> None:
        # A page that knows the account goes on to the redirect. One that stays wants the user.
        if self.page is not None and self._ticket is None:
            self._settle.start()

    def _ask(self) -> None:
        self._patience.stop()
        if self.page is not None and self._ticket is None and not self.asked:
            self.asked = True
            self.asks.emit()

    def _redirected(self, address: str) -> None:
        if self._ticket is not None:
            return
        try:
            self._ticket = parse_ticket(address)
        except ValueError:
            self._ask()
            return
        self._settle.stop()
        self._patience.stop()
        self._cookies_in.start()
        self._set_last_cookie()

    def _set_last_cookie(self) -> None:
        from PySide6.QtNetwork import QNetworkCookie
        cookie = QNetworkCookie(LAST_COOKIE, b'1')
        cookie.setDomain(LAST_DOMAIN)
        cookie.setPath('/')
        self.profile.cookieStore().setCookie(cookie, QUrl(f'https://{LAST_DOMAIN}/'))

    def _finish(self) -> None:
        ticket, session = self._ticket, pack(self._jar.values())
        self.stop()
        self.finished.emit(ticket, session)

    def _show_place(self, url: QUrl) -> None:
        self.place.setText(f'{url.scheme()}://{url.host()}' if url.host() else '')

    def _open_outside(self, request) -> None:
        # A link that asks for a window of its own, such as the privacy policy, goes to the user's browser.
        if request.requestedUrl().scheme() == 'https':
            QDesktopServices.openUrl(request.requestedUrl())
