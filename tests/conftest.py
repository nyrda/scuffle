"""Every test runs with its own configuration, data and cache folders."""
from contextlib import contextmanager
import errno
import ipaddress
import os
import socket
from pathlib import Path

import pytest

FOLDERS = ['XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME', 'APPDATA', 'LOCALAPPDATA', 'HOME']
# The user's session bus would show real notifications and a real tray icon. Tests that need a
# bus start a private one.
NO_BUS = 'unix:path=/nonexistent/scuffle-tests/bus'
# The user's own folders, found before any test changes the environment.
REAL = [Path(os.environ.get(name, Path.home() / default)) / 'scuffle' for name, default in
        [('XDG_CONFIG_HOME', '.config'), ('XDG_DATA_HOME', '.local/share'), ('XDG_CACHE_HOME', '.cache')]]
DATA = Path(os.environ.get('XDG_DATA_HOME', Path.home() / '.local/share'))
CONFIG = Path(os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config'))
# The app launcher entries, icons, sign-in entry and Steam shortcuts Scuffle can write for the user.
SHORTCUTS = [(DATA / 'applications', 'scuffle-*'), (DATA / 'icons/hicolor', '*/apps/scuffle-*'),
             (CONFIG / 'autostart', 'scuffle*'),
             *[(Path.home() / root / 'userdata', '*/config/shortcuts.vdf')
               for root in ['.steam/steam', '.steam/root', '.local/share/Steam']]]


def snapshot() -> dict:
    found = {path: path.stat().st_mtime_ns for folder in REAL if folder.is_dir()
             for path in [folder, *folder.iterdir()]}
    found |= {path: path.stat().st_mtime_ns for folder, pattern in SHORTCUTS if folder.is_dir()
              for path in folder.glob(pattern)}
    return found


BEFORE = snapshot()


def pytest_sessionfinish(session, exitstatus):
    # A leak once overwrote the user's settings. Fail the run loudly if anything touches them.
    changed = sorted(str(path) for path, stamp in snapshot().items() if BEFORE.get(path) != stamp)
    if changed:
        session.exitstatus = 1
        print(f"\nA test wrote into the user's own Scuffle folders: {', '.join(changed)}")


@pytest.fixture(autouse=True, scope='session')
def private_session_folders(tmp_path_factory):
    # Teardown after the last test, such as closing windows a test left open, saves settings
    # too. It must not reach the user's folders either.
    home = tmp_path_factory.mktemp('session')
    with pytest.MonkeyPatch.context() as patch:
        for name in FOLDERS:
            patch.setenv(name, str(home / name.lower()))
        patch.setenv('DBUS_SESSION_BUS_ADDRESS', NO_BUS)
        yield


@pytest.fixture(autouse=True)
def private_folders(tmp_path, monkeypatch):
    # The user's real settings, sign-in, caches, app launcher and Steam are never read or written by a test.
    for name in FOLDERS:
        monkeypatch.setenv(name, str(tmp_path / 'home' / name.lower()))
    monkeypatch.setenv('DBUS_SESSION_BUS_ADDRESS', NO_BUS)
    monkeypatch.setenv('TZ', 'UTC')


LOOPBACK_NAMES = {'localhost', '127.0.0.1', '::1'}
# The sign-in window's browser engine has network code of its own, which no_network below cannot
# see. Every name it looks up is this machine, so a test's stand-in for Battle.net answers under
# Battle.net's name and nothing else can be reached. It runs without its sandbox, which the Nix
# build's own sandbox does not allow. Set before the engine starts, which reads this once.
os.environ['QTWEBENGINE_CHROMIUM_FLAGS'] = '--host-resolver-rules="MAP * 127.0.0.1" --no-sandbox'


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    # Tests read captured answers. Only local servers a test starts itself can be reached.
    resolve, connect = socket.getaddrinfo, socket.socket.connect

    def local_names(host, *args, **kwargs):
        if host not in LOOPBACK_NAMES and not (isinstance(host, str) and host.startswith('127.')):
            raise socket.gaierror(f'Tests never reach the network, not even to look up {host}')
        return resolve(host, *args, **kwargs)

    def local_only(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6) and not ipaddress.ip_address(address[0]).is_loopback:
            raise OSError(f'Tests never reach the network, not even {address[0]}')
        return connect(self, address)
    monkeypatch.setattr(socket, 'getaddrinfo', local_names)
    monkeypatch.setattr(socket.socket, 'connect', local_only)


@pytest.fixture
def save_login():
    """Save a signed-in Battle.net login as a sign-in leaves it, without Battle.net or a bridge."""
    def save(vault, owner=None, ticket=b'protected'):
        with vault.adding(owner) as login:
            login.session.write_bytes(ticket)
        vault.token.write_bytes(ticket)         # and the ticket a renewal saves for the game
        return login
    return save


class SignInSite:
    """A stand-in for Battle.net's sign-in on this machine, under Battle.net's names.

    Like the real one it sends a browser it knows by its cookie straight on to the address that
    holds the ticket, and shows a form to any other. A test can give a path an answer of its own.
    """
    TICKET = b'EU-0123abcd-412345678'
    REDIRECT = f'http://localhost:0/?ST={TICKET.decode()}&flowTrackingId='

    def __init__(self):
        import http.server
        import threading
        site = self
        self.asked = []         # the host, path and cookies of every request
        self.answers = {}       # path -> status and headers, instead of the sign-in's own answer

        class Page(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                path, cookies = self.path.split('?')[0], self.headers.get('Cookie', '')
                site.asked.append((self.headers.get('Host', '').split(':')[0], path, cookies))
                status, headers = site.answers.get(path) or site.sign_in(cookies)
                body = b'<form><input name="accountName"><button>Continue</button></form>' if status == 200 else b''
                self.send_response(status)
                for name, value in [*headers, ('Content-Length', str(len(body)))]:
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Page)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.address = self.at('eu.account.battle.net', '/login/?externalChallenge=login&app=wow')

    def at(self, host: str, path: str) -> str:
        return f'http://{host}:{self.server.server_port}{path}'

    def sign_in(self, cookies: str):
        if 'login=known' not in cookies:
            return 200, [('Content-Type', 'text/html')]
        # The answer that redirects also renews a cookie, which belongs to the session too.
        return 302, [('Location', self.REDIRECT), ('Set-Cookie', 'seen=again; Path=/; Max-Age=86400; HttpOnly')]


@pytest.fixture
def sign_in_site(no_network, monkeypatch):
    """Battle.net's sign-in for requests Scuffle makes itself. Every name is this machine, so nothing else is reached."""
    resolve = socket.getaddrinfo
    monkeypatch.setattr(socket, 'getaddrinfo', lambda host, *args, **kwargs: resolve('127.0.0.1', *args, **kwargs))
    site = SignInSite()
    yield site
    site.server.shutdown()
    site.server.server_close()


@pytest.fixture
def unreadable(monkeypatch):
    """Make looking at a path, and at what lies in it, fail as on a drive that has gone bad."""
    @contextmanager
    def fail(path, failure=lambda name: OSError(errno.EIO, 'Input/output error', name)):
        path = os.path.realpath(path)
        def failing(original):
            def look(name, *args, **kwargs):
                if isinstance(name, (str, os.PathLike)) and (os.fspath(name) + os.sep).startswith(path + os.sep):
                    raise failure(os.fspath(name))
                return original(name, *args, **kwargs)
            return look
        with monkeypatch.context() as patch:
            for name in ('stat', 'lstat'):
                patch.setattr(os, name, failing(getattr(os, name)))
            yield
    return fail
