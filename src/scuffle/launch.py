"""Sign in, renew the session and start a client."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
import socket
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Callable
import urllib.parse
import webbrowser

from . import catalog, events, system
from .auth import websession
from .auth.bgs import BuildRefused, CredentialRejected, TicketRejected, login, renew
from .auth.vault import Login, Vault
from .launch_options import ClientOptions, OptionError, linux_environment, wrapper_command
from .library import Library, LibraryError
from .runtime.bridge import bridge_executable
from .runtime.game import GameRuntime, LinuxRuntime
from .runtime.proton import Proton, find_protons, find_umu
from .settings import Settings, data_dir

STARTUP_TIMEOUT = 120
# How long a launch waits for its game to log on before the next launch may write its ticket.
# A Retail start from a hard disk logged on after 45 seconds, so this leaves room for slower ones.
LOGON_TIMEOUT = 180
# Every logon passes through the login queue, and most leave it at once. One still in it after this long
# may stay for minutes, so the launch keeps nothing running for it.
QUEUE_PATIENCE = 10
# Battle.net's own port, which games log on through.
BATTLENET_PORT = 1119


@dataclass
class SignedIn:
    """What a sign-in hands back: the ticket of its redirect, and how it came about.

    web_session is the browser session of Scuffle's own sign-in window, as its cookies. With it the
    next sign-in needs no one to type anything. A sign-in in the user's browser has none.
    """
    ticket: bytes
    web_session: bytes | None = None
    how: str = 'in the browser'


WITHOUT_BROWSER = 'with the kept browser session, without a browser'

# Takes Battle.net's sign-in address and the browser session kept for the account, if any.
SignIn = Callable[[str, 'bytes | None'], SignedIn]


class LaunchError(RuntimeError):
    pass


def queue_status(position: int, exit_time: int, now: float) -> str:
    """The launch phase while Battle.net's login queue holds the logon."""
    parts = ['In login queue']
    if position:
        parts.append(f'{position:,} ahead')
    if exit_time > now:
        minutes = round((exit_time - now) / 60)
        parts.append(f'about {minutes} min' if minutes else 'under a minute')
    return ' · '.join(parts)


def parse_ticket(text: str) -> bytes:
    """Accept the address shown after signing in, or its bare ST value."""
    text = text.strip()
    if '?' in text:
        text = (urllib.parse.parse_qs(urllib.parse.urlsplit(text).query).get('ST') or [''])[0]
    ticket = text.encode()
    if not 0 < len(ticket) <= 2048 or any(byte <= 32 or byte >= 127 for byte in ticket):
        raise ValueError('Paste the whole address shown after signing in, including ?ST=')
    return ticket


def ticket_account(ticket: bytes) -> str | None:
    """The account id a sign-in ticket ends in, such as 314159265 in EU-<hex>-314159265.

    Only a hint for the sign-in page. A ticket of another shape is used as before.
    """
    match = re.fullmatch(rb'[A-Z]{2,4}-[0-9A-Fa-f]+-([1-9][0-9]*)', ticket)
    return match.group(1).decode() if match else None


def looks_like_redirect(text: str) -> bool:
    return 'localhost:0' in text and 'ST=' in text


def kept_session_sign_in(url: str, web_session: bytes | None) -> SignedIn | None:
    """Sign in with the kept browser session alone, or None when the sign-in takes the window or a browser.

    Battle.net sends a session it knows straight on to the address with the ticket, so no browser is
    loaded for it. The session to keep comes back with the ticket.
    """
    ended = websession.follow(url, web_session) if web_session else None
    if ended is None:
        return None
    address, session = ended
    try:
        return SignedIn(parse_ticket(address), session, WITHOUT_BROWSER)
    except ValueError:
        return None


def open_browser(url: str) -> None:
    """Open a battle.net URL without sharing the browser's output with ours."""
    if system.WINDOWS:
        os.startfile(url)  # noqa: S606, the URL was checked to be on battle.net
        return
    opener = 'open' if sys.platform == 'darwin' else 'xdg-open'
    try:
        subprocess.Popen([opener, url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except FileNotFoundError:
        webbrowser.open(url)


def select_proton(settings: Settings) -> Proton:
    from .runtime.proton import is_proton
    found = find_protons()
    if settings.proton:
        chosen = Path(settings.proton)
        match = next((p for p in found if p.path == chosen), None)
        if match is not None:
            return match
        if not is_proton(chosen):
            raise LaunchError(f'The chosen Proton build was not found at {chosen}. '
                              'Choose another in Settings, Launch.')
        return Proton(chosen.name, chosen)
    if not found:
        raise LaunchError('No Proton build was found. Install one with Steam, ProtonUp or your launcher of choice.')
    return max(found, key=lambda p: p.built)


def make_runtime(settings: Settings) -> GameRuntime:
    if system.WINDOWS:
        from .runtime.windows import WindowsRuntime
        return WindowsRuntime()
    try:
        bridge = bridge_executable()
    except OSError as error:
        raise LaunchError(f'The Scuffle bridge could not be copied to its folder: {error}') from None
    if not bridge.is_file():
        raise LaunchError(f'The Scuffle bridge is missing at {bridge}')
    umu = find_umu()
    if umu is None:
        raise LaunchError('umu-run was not found. Install umu-launcher or a launcher that ships it.')
    return LinuxRuntime(bridge, data_dir() / 'prefix', select_proton(settings), umu)


def log_dir() -> Path:
    """Where Proton writes steam-battlenet.log when its log is on."""
    return data_dir() / 'logs'


@dataclass
class LaunchPlan:
    """What the user's launch options add to a client's start."""
    arguments: list[str]
    environment: dict[str, str]
    wrapper: list[str]


def launch_plan(settings: Settings, code: str, *, windows: bool = system.WINDOWS) -> LaunchPlan:
    """The user's arguments, variables and wrappers for one client, checked before signing in."""
    label = catalog.get(code).label
    options = settings.client_launch.get(code) or ClientOptions()
    try:
        arguments = options.game_arguments()
    except OptionError as error:
        raise LaunchError(f'The launch options of {label} need a fix. {error}') from None
    if windows:
        return LaunchPlan(arguments, {}, [])
    try:
        wrapper = wrapper_command(settings.linux_launch)
    except OptionError as error:
        raise LaunchError(f'{error} Change it in Settings.') from None
    environment = linux_environment(settings.linux_launch, options, log_dir=log_dir())
    return LaunchPlan(arguments, environment, wrapper)


def chosen_account(choices: dict[str, int], known: dict | None) -> dict | None:
    """The WoW account the game starts with, or None to let the game ask.

    choices are the settings' game_accounts. A sole account needs no choice. Of several, only the
    saved choice counts, so an account that is gone or a different Battle.net login falls back to
    the game's own question.
    """
    if not known:
        return None
    accounts = known['game_accounts']
    saved = choices.get(str(known['owner']))
    if saved is None and len(accounts) == 1:
        return accounts[0]
    # A chosen account that is gone never turns into the one left.
    return next((account for account in accounts if account['id'] == saved), None)


def wait_for_logon(executable: Path, earlier: set[int], process: subprocess.Popen) -> str:
    """Wait until the game has used its ticket and WoW account, which it reads from the registry.

    Every game reads them from the same key, so the next launch's ticket would replace them. The game
    reads them as it logs on to Battle.net, over a connection to port 1119. It closes that connection
    once it is logged in to its WoW account, or when the logon failed. earlier are the game processes
    that ran before this launch.
    """
    deadline = time.monotonic() + LOGON_TIMEOUT
    connected = False
    while time.monotonic() < deadline:
        if process.poll() is not None:
            return 'exited'
        ports = [system.remote_ports(pid) for pid in set(system.game_processes(executable)) - earlier]
        if ports and None not in ports:
            if any(BATTLENET_PORT in found for found in ports):
                connected = True
            elif connected:
                return 'logged on'
        time.sleep(0.25)
    return 'still logging on' if connected else 'no logon seen'


def game_started(ack: Path) -> bool:
    """Whether the bridge says it started the game. A file it is still writing says nothing yet."""
    try:
        return json.loads(ack.read_text()).get('game_started') is True
    except (OSError, ValueError):
        return False


def delete(file: Path) -> None:
    """Delete a spent credential. One that cannot be deleted is refused again next time, so that costs nothing."""
    try:
        file.unlink(missing_ok=True)
    except OSError as error:
        events.log.warning('a spent credential could not be deleted: %s', type(error).__name__)


class Launcher:
    def __init__(self, settings: Settings, library: Library, runtime: GameRuntime | None = None,
                 vault: Vault | None = None):
        self.settings, self.library = settings, library
        self.runtime = runtime or make_runtime(settings)
        self.vault = vault or Vault(data_dir() / 'session', self.runtime.bridge)

    def signed_in(self) -> bool:
        return self.vault.has_session()

    def sign_in(self, version: int, sign_in: SignIn, queue=None, web_session: bytes | None = None) -> Login:
        """Add the account the sign-in is for, or renew its session if it is listed. It becomes active.

        web_session is the browser session kept for the account whose session ended. Battle.net then
        signs in by itself, as it does for a browser that is still signed in. That is tried without a
        browser first, and sign_in is asked only when it did not end in a ticket.
        """
        self.runtime.prepare()
        answer = SignedIn(b'')
        alone = True

        def ask(url: str) -> bytes:
            nonlocal answer
            answer = (kept_session_sign_in(url, web_session) if alone else None) or sign_in(url, web_session)
            return answer.ticket
        try:
            added = login(self.vault, self.settings.auth_host, version, ask, queue)
        except TicketRejected:
            if answer.how != WITHOUT_BROWSER:
                raise
            # The ticket of the plain request did not work, so the sign-in is asked as if there had been none.
            alone = False
            added = login(self.vault, self.settings.auth_host, version, ask, queue)
        if answer.web_session:
            try:
                added.save_web_session(answer.web_session)
            except (RuntimeError, OSError) as error:
                # The sign-in itself is done. Without the browser session the next one asks again.
                events.log.warning('the browser session could not be kept: %s', type(error).__name__)
        elif web_session and self.web_session(added) == web_session:
            # It was tried, and the sign-in ended without one. That of another account was not tried.
            delete(added.web_session_file)
        self.vault.record('signed_in', answer.how)
        return added

    def web_session(self, account: Login) -> bytes | None:
        """The browser session kept for a login, or None when there is none that can be read."""
        if not account.has_web_session():
            return None
        try:
            return account.load_web_session()
        except (RuntimeError, OSError) as error:
            events.log.warning('the kept browser session could not be read: %s', type(error).__name__)
            return None

    def renew(self, version: int, sign_in: SignIn, account: Login | None = None, queue=None) -> Login:
        """Renew a login's session, the active one's by default, signing in through the browser when needed.

        Returns the login renewed. A browser sign-in to another account adds that account and stops,
        so a launch never starts an account other than the one it was for.
        """
        self.runtime.prepare()
        account = account or self.vault.active()
        wanted = account.label if account is not None else ''     # read before a rejection deletes it
        kept = ended = None
        if account is not None and account.has_session():
            try:
                renew(account, self.settings.auth_host, version, queue)
                self.vault.record('renewed')
                return account
            except CredentialRejected as error:
                self.vault.record('rejected', str(error))
                if self.renew_with_login_ticket(account, version, queue):
                    return account
                # The login stays until the new sign-in is saved, which can be cancelled or cut off. Its
                # browser session and its place in the list would be gone, and another login active.
                kept, ended = self.web_session(account), account
                if not account.is_settled():
                    self.vault.remove(account)      # the new sign-in would not replace it
        added = self.sign_in(version, sign_in, queue, kept)
        if ended is not None and ended.key != added.key:
            self.vault.remove(ended)        # its tickets are spent, and the sign-in was for another account
        if account is not None and account.id is not None and added.id != account.id:
            raise LaunchError(f'Battle.net ended the session of {wanted}, and the browser signed in to '
                              f'{added.label} instead. {added.label} was added and is now the active account. '
                              'Press Play to play with it.')
        renew(added, self.settings.auth_host, version, queue)
        self.vault.record('renewed')
        return added

    def renew_with_login_ticket(self, account: Login, version: int, queue) -> bool:
        """Try the ticket the last browser sign-in handed back, so an expired session needs no browser."""
        if not account.has_login_ticket():
            return False
        try:
            renew(account, self.settings.auth_host, version, queue, credential=account.load_login_ticket())
        except CredentialRejected as error:
            self.vault.record('login_ticket_rejected', str(error))
            delete(account.login_ticket_file)       # or every later renewal tries it again
            return False
        self.vault.record('renewed_with_login_ticket')
        return True

    def play(self, code: str, sign_in: SignIn, *, mode: str | None = None,
             status: Callable[[str], None] | None = None) -> subprocess.Popen:
        entry = catalog.get(code)
        state = self.library.state(code)
        if state is None:
            raise LaunchError(self.library.absence(code))
        if self.library.moving():
            raise LaunchError('The installation folder is being moved. Play once the move is done.')
        if not self.library.playable(code):
            # An update that only prepared or downloaded has not touched the installed build yet.
            raise LaunchError(f'{entry.label} has an unfinished update')
        if self.library.running(code):
            raise LaunchError(f'{entry.label} is already running')
        executable = self.library.executable(code)
        plan = launch_plan(self.settings, code)
        # The product config's own launch_arguments are not passed. Several clients publish -launch,
        # which current games reject with a command line error before their window opens.
        arguments = entry.launch_arguments(mode, plan.arguments)
        version = int(state['version'].rsplit('.', 1)[-1])
        status = status or (lambda text: None)
        # The choice as Play was pressed. The sidebar may change it while this launch waits.
        choices = dict(self.settings.game_accounts)
        # Another launch holds the lock until its game has logged on, which takes seconds. This one waits.
        with self.vault.locked(waiting=lambda: status('Waiting for another launch')):
            began = time.monotonic()
            # Read once under the lock, so switching accounts meanwhile never changes the session used.
            login = self.vault.active()
            ack = self.vault.directory / f'.launch-{os.getpid()}-{time.time_ns()}.ack'
            # Where this launch's bridge looks for the game's ticket. It gets there only when the sign-in
            # is done, so a game started ahead of it never runs early, or after this launch failed.
            ticket = ack.with_suffix('.ticket')
            for left in self.vault.directory.glob('.launch-*.ticket'):
                left.unlink(missing_ok=True)        # by a launch that was cut short
            log = None if system.WINDOWS else events.game_log(code)
            if log and 'PROTON_LOG_DIR' in plan.environment:
                # Proton's log has one name for every run. A folder of its own keeps each run's.
                events.proton_dir(log).mkdir(exist_ok=True)
                plan.environment['PROTON_LOG_DIR'] = str(events.proton_dir(log))

            def begin(start, account: dict | None):
                return start(executable, arguments, ticket, ack, environment=plan.environment,
                             wrapper=plan.wrapper, log=log,
                             account=(account['name'], account['region']) if account else None)
            earlier = set(system.game_processes(executable))
            expected = chosen_account(choices, login.accounts()) if login else None
            ahead = None
            try:
                if login and login.has_session() and not self.library.running_games():
                    ahead = begin(self.runtime.start_ahead, expected)
                status('Connecting')        # renews the saved session, or signs in if it has none
                try:
                    login = self.renew_beside(ahead, version, sign_in, login, status)
                except BaseException as error:
                    if ahead:
                        ahead.cancel()
                    if log:
                        events.discard_run(log)     # no game ran, and a kept one would push out a run that did
                    if isinstance(error, (TimeoutError, ConnectionError, socket.gaierror)):
                        raise LaunchError('Battle.net did not answer. Check your connection and try again.') from error
                    if isinstance(error, BuildRefused):
                        raise LaunchError(f'Battle.net is refusing logons from {entry.label} {state["version"]} '
                                          'right now, which can happen while Blizzard rolls out a patch. '
                                          'Try again later.') from error
                    raise
                signed_in = time.monotonic()
                status('Starting')
                account = chosen_account(choices, login.accounts())
                events.log.info('starting %s %s with %s, arguments %s, variables %s, wrapper %s, output %s', code,
                                state['version'], getattr(getattr(self.runtime, 'proton', None), 'name', 'Windows'),
                                ' '.join(arguments) or 'none', ' '.join(sorted(plan.environment)) or 'none',
                                ' '.join(Path(part).name for part in plan.wrapper) or 'none',
                                log.name if log else 'none')
                if ahead and account != expected:
                    ahead.cancel()          # its arguments name the account the list had before this renewal
                os.replace(self.vault.token, ticket)
                started = time.time()
                if ahead and not ahead.go():
                    ahead = None
                process = ahead.process if ahead else begin(self.runtime.start, account)
                deadline = time.monotonic() + STARTUP_TIMEOUT
                while time.monotonic() < deadline:
                    ended = process.poll() is not None      # before the ack is read, which it may just have written
                    if game_started(ack):
                        ticket.unlink(missing_ok=True)      # the game's registry holds it now
                        running = time.monotonic()
                        status('Logging in')
                        process.game_log = log      # where the play thread finds how the game ended
                        process.started = started   # so a crash report written while logging on counts
                        process.exit_file = ack.with_name(ack.name + '.exit')     # what the bridge writes when it does
                        # Under the session lock, so no other launch replaces the ticket meanwhile.
                        logon = wait_for_logon(executable, earlier, process)
                        events.log.info('%s started: %s. Signed in after %.1f s, game process after %.1f s%s, '
                                        'logon wait over after %.1f s', code, logon, signed_in - began,
                                        running - began, ', started ahead' if ahead else '',
                                        time.monotonic() - began)
                        return process
                    if ended:
                        if ahead is None or ack.is_file():
                            break
                        ahead = None        # it ended without the game, so the game starts as without it
                        process = begin(self.runtime.start, account)
                        deadline = time.monotonic() + STARTUP_TIMEOUT
                    time.sleep(0.1)
                # A wrapper's or variable's failure is otherwise silent, since its output is not kept.
                hint = ' Your launch options may be the cause.' if plan.arguments or plan.environment \
                    or plan.wrapper else ''
                raise LaunchError(f'{entry.label} did not start. Check its runtime and try again.{hint}')
            finally:
                if ahead:
                    ahead.cancel()          # nothing once the game was let go
                for file in (ack, ticket, self.vault.token):
                    file.unlink(missing_ok=True)

    def renew_beside(self, ahead, version: int, sign_in: SignIn, login: Login | None,
                     status: Callable[[str], None]) -> Login:
        """Renew the session while the game's container starts, unless the sign-in takes longer than that."""
        began = time.monotonic()

        def wait_alone() -> None:
            """Keep neither the container nor Wine for a wait that may take minutes."""
            if ahead:
                ahead.cancel()
            self.runtime.pause_session()

        def ask(url: str, web_session: bytes | None) -> SignedIn:
            wait_alone()
            return sign_in(url, web_session)

        def queued(position: int, exit_time: int) -> None:
            if time.monotonic() - began > QUEUE_PATIENCE:
                wait_alone()
            status(queue_status(position, exit_time, time.time()))
        with self.runtime.session():
            return self.renew(version, ask, login, queued)
