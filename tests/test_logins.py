"""Several Battle.net logins: adding, renewing, switching and signing out, and the move from one session."""
import json
import os
import stat
import sys
from types import SimpleNamespace

import pytest

from scuffle import launch
from scuffle.auth import bgs, vault as vault_module
from scuffle.auth.bgs import CredentialRejected
from scuffle.auth.protobuf import blob, fields, integer
from scuffle.auth.vault import Vault
from scuffle.runtime.game import GameRuntime
from scuffle.settings import Settings

MAIN, ALT, THIRD = 412345678, 523456789, 634567890
EMAIL = 'player@example.com'
VERSION = 70575


class Bridge:
    """DPAPI as a reversible wrapper, so a test can tell a protected ticket from a plain one."""

    def protect(self, value):
        return b'dpapi:' + value

    def unprotect(self, protected):
        assert protected.startswith(b'dpapi:'), 'an unprotected ticket was saved'
        return protected[len(b'dpapi:'):]

    def device_id(self):
        return b'{}'


class Battlenet:
    """Battle.net's side of the logon, without a socket. Every ticket works once, as on the server."""

    def __init__(self, tags=None):
        self.tickets = {}           # unused ticket -> the account it signs in to
        self.redirects = {}         # browser redirect ticket -> the account the browser signed in to
        self.verified = []          # every redirect ticket presented
        self.tags = tags or {}
        self.issued = 0
        self.kept = []              # the browser session each sign-in was handed
        self.login_tickets = {}     # lasting ticket -> account, handed back by a browser sign-in
        self.hands_back_login_ticket = False
        self.echoes = False
        self.sign_in_address = 'https://eu.account.battle.net/login'

    def ticket(self, owner) -> bytes:
        self.issued += 1
        ticket = f'EU-{self.issued}'.encode()
        self.tickets[ticket] = owner
        return ticket

    def browser(self, owner, web_session=None, how='in the browser'):
        """A sign-in to owner, as the sign-in page hands back its redirect ticket.

        web_session is what Scuffle's own sign-in window hands back with it. A browser has none.
        """
        def sign_in(url, kept=None):
            self.kept.append(kept)
            ticket = f'ST-{owner}-{len(self.redirects)}'.encode()
            self.redirects[ticket] = owner
            return launch.SignedIn(ticket, web_session, how)
        return sign_in

    def login_ticket(self, owner, presented):
        if self.echoes:
            return presented
        if not self.hands_back_login_ticket:
            return None
        ticket = f'LT-{owner}'.encode()
        self.login_tickets[ticket] = owner
        return ticket

    def record(self, owner, login_ticket=None):
        # The email is in the record too, and must never become a label or be stored.
        tag = self.tags.get(owner)
        return fields(integer(1, owner) + (blob(3, tag) if tag else b'') + blob(4, EMAIL)
                      + (blob(7, login_ticket) if login_ticket else b''))

    def connection(self, host):
        server = self

        class Connection:
            socket = SimpleNamespace(close=lambda: None)
            owner = None

            def connect(self):
                pass

            def web_challenge(self, device, version):
                return server.sign_in_address

            def verify_web_ticket(self, ticket):
                server.verified.append(ticket)
                if ticket not in server.redirects:
                    raise bgs.TicketRejected('Battle.net did not accept the sign-in ticket')
                self.owner = server.redirects.pop(ticket)
                return server.record(self.owner, server.login_ticket(self.owner, ticket))

            def logon(self, credential, device, version):
                if credential in server.login_tickets:     # lasting, so it is not used up
                    self.owner = server.login_tickets[credential]
                    return server.record(self.owner, credential)
                if credential not in server.tickets:
                    raise CredentialRejected('BGS logon completed with status 3')
                self.owner = server.tickets.pop(credential)
                return server.record(self.owner)

            def generate_auth_token(self, title):
                return server.ticket(self.owner)

            def game_accounts(self, record):
                return [{'id': self.owner % 1000, 'name': f'WOW{self.owner % 1000}', 'region': 'EU'}]

        return Connection()


class Runtime(GameRuntime):
    bridge = Bridge()

    def __init__(self):
        self.started = []

    def prepare(self):
        pass


@pytest.fixture
def battlenet(monkeypatch):
    server = Battlenet(tags={MAIN: 'Wanderer#7395'})
    monkeypatch.setattr(bgs, 'BGS', server.connection)
    return server


@pytest.fixture
def vault(tmp_path):
    return Vault(tmp_path / 'session', Bridge())


def launcher(vault):
    return launch.Launcher(Settings(), library=None, runtime=Runtime(), vault=vault)


def never(url, web_session=None):
    raise AssertionError('asked to sign in through the browser')


def add(vault, battlenet, owner):
    return launcher(vault).sign_in(VERSION, battlenet.browser(owner))


def saved_ticket(login) -> bytes:
    return Bridge().unprotect(login.session.read_bytes())


def older_session(vault, battlenet, owner, listed=True):
    """The one session an older Scuffle keeps directly in its session folder."""
    vault.directory.mkdir(mode=0o700, parents=True)
    vault.legacy_session.write_bytes(Bridge().protect(battlenet.ticket(owner)))
    if listed:
        vault.legacy_accounts.write_text(json.dumps({'owner': owner, 'game_accounts': [
            {'id': 1, 'name': 'WANDERER', 'region': 'EU'}]}))


def owner_only(path) -> bool:
    return sys.platform == 'win32' or stat.S_IMODE(path.stat().st_mode) & 0o077 == 0


@pytest.mark.parametrize('listed', [True, False])
def test_an_older_session_moves_to_its_account_and_renews_without_a_new_sign_in(vault, battlenet, listed):
    older_session(vault, battlenet, MAIN, listed)
    ticket = Bridge().unprotect(vault.legacy_session.read_bytes())

    # Moved, not used: the ticket is the same one, so the user is still signed in.
    login = vault.active()
    assert saved_ticket(login) == ticket and not vault.legacy_session.exists()
    assert not vault.legacy_accounts.exists()
    assert login.label == 'Account 1'
    if listed:
        assert login.id == MAIN and login.accounts()['game_accounts'][0]['name'] == 'WANDERER'

    renewed = launcher(vault).renew(VERSION, never)
    # The renewal learns the account id of a session that had no WoW account list.
    assert [found.key for found in vault.logins()] == [str(MAIN)] and renewed.id == MAIN
    assert vault.active().label == 'Wanderer#7395'
    assert saved_ticket(vault.active()) in battlenet.tickets
    for path in [vault.directory, vault.logins_folder, renewed.directory, *renewed.directory.iterdir()]:
        assert owner_only(path), path


def test_a_move_cut_short_by_a_crash_leaves_the_older_session_usable(vault, battlenet, monkeypatch):
    older_session(vault, battlenet, MAIN)
    ticket = Bridge().unprotect(vault.legacy_session.read_bytes())

    replace = os.replace

    def crash(source, target):
        # At the commit, after the new folder and its files were written.
        if source == vault.legacy_session:
            raise OSError('power lost')
        replace(source, target)
    with monkeypatch.context() as patch:
        patch.setattr(vault_module.os, 'replace', crash)
        # Still signed in, and listed where it was, while the move cannot finish.
        assert [login.key for login in vault.logins()] == [str(MAIN)] and vault.legacy_session.exists()
        with vault.locked():
            assert vault.active().session == vault.legacy_session
        assert (vault.logins_folder / str(MAIN) / 'accounts.json').exists()

    assert saved_ticket(launcher(vault).renew(VERSION, never)) in battlenet.tickets
    assert ticket not in battlenet.tickets and not vault.legacy_session.exists()


def test_a_move_that_stopped_after_its_commit_only_leaves_the_old_list_to_delete(vault, battlenet):
    older_session(vault, battlenet, MAIN)
    login = vault.active()
    # As a crash between moving the session and deleting the old list leaves it.
    vault.legacy_accounts.write_text(json.dumps({'owner': MAIN, 'game_accounts': []}))
    assert [found.key for found in vault.logins()] == [str(MAIN)]
    launcher(vault).renew(VERSION, never)
    assert not vault.legacy_accounts.exists() and login.accounts()['game_accounts'][0]['name'] == 'WOW678'



def test_an_older_session_that_cannot_take_its_accounts_folder_leaves_the_listed_one_usable(
        vault, battlenet, monkeypatch):
    older_session(vault, battlenet, MAIN, listed=False)
    vault.logins()
    main = add(vault, battlenet, MAIN)          # the same account, added again before the old one renewed
    ticket = saved_ticket(main)
    vault.activate('unknown')
    replace = os.replace

    def fail(source, target):
        if str(source).endswith('unknown'):
            raise OSError('disk full')
        replace(source, target)
    with monkeypatch.context() as patch:
        patch.setattr(vault_module.os, 'replace', fail)
        with pytest.raises(OSError, match='disk full'):
            launcher(vault).renew(VERSION, never)
    assert saved_ticket(main) == ticket and ticket in battlenet.tickets
    assert str(MAIN) in [login.key for login in vault.logins()]

def test_adding_accounts_keys_each_by_its_account_id_and_makes_it_active(vault, battlenet):
    first = add(vault, battlenet, MAIN)
    second = add(vault, battlenet, ALT)
    assert [login.key for login in vault.logins()] == [str(MAIN), str(ALT)]
    assert vault.active().key == str(ALT)
    # Each redirect ticket went to one VerifyAuthToken, for the account being added.
    assert len(battlenet.verified) == 2 and not battlenet.redirects
    assert (first.label, second.label) == ('Wanderer#7395', 'Account 2')
    # Each login keeps its own WoW accounts, and nothing stored names the email or a plain ticket.
    assert first.accounts()['game_accounts'][0]['name'] == 'WOW678'
    assert second.accounts()['game_accounts'][0]['name'] == 'WOW789'
    for path in vault.directory.rglob('*'):
        if path.is_file():
            data = path.read_bytes()
            assert EMAIL.encode() not in data and b'EU-' not in data.replace(b'dpapi:EU-', b''), path

    # Signing in again to a listed account replaces its session and keeps its place.
    old = saved_ticket(first)
    add(vault, battlenet, MAIN)
    assert [login.key for login in vault.logins()] == [str(MAIN), str(ALT)]
    assert saved_ticket(first) != old and vault.active().key == str(MAIN)
    assert first.label == 'Wanderer#7395' and second.label == 'Account 2'


def test_signing_out_of_one_account_keeps_the_others_and_their_numbers(vault, battlenet):
    first, second, third = (add(vault, battlenet, owner) for owner in (THIRD, ALT, MAIN))
    tickets = {login.key: saved_ticket(login) for login in (first, third)}
    vault.activate(second.key)
    vault.forget()
    assert not second.directory.exists()
    assert [login.key for login in vault.logins()] == [first.key, third.key]
    assert {login.key: saved_ticket(login) for login in vault.logins()} == tickets
    # The next by number is active, and no label moves to another account.
    assert vault.active().key == first.key and first.label == 'Account 1' and third.label == 'Wanderer#7395'
    # The saved choice names the account that is active now, never the one that is gone.
    assert vault.active_file.read_text() == first.key
    # A login added later takes the free number.
    assert add(vault, battlenet, ALT).label == 'Account 2'
    for login in vault.logins():
        vault.forget(login)
    assert vault.active() is None and not vault.active_file.exists()


def test_each_account_renews_as_itself(vault, battlenet):
    add(vault, battlenet, MAIN)
    add(vault, battlenet, ALT)
    vault.activate(str(MAIN))
    renewed = launcher(vault).renew(VERSION, never)
    assert renewed.key == str(MAIN) and battlenet.tickets[saved_ticket(renewed)] == MAIN
    vault.activate(str(ALT))
    renewed = launcher(vault).renew(VERSION, never)
    assert renewed.key == str(ALT) and battlenet.tickets[saved_ticket(renewed)] == ALT


def test_a_session_that_signs_in_to_another_account_is_never_saved_as_it(vault, battlenet):
    main, alt = add(vault, battlenet, MAIN), add(vault, battlenet, ALT)
    alt_ticket = saved_ticket(alt)
    # MAIN's saved ticket signs in to ALT, as a mixed-up file would.
    main.save_session(battlenet.ticket(ALT))
    with pytest.raises(CredentialRejected, match='another Battle.net account'):
        bgs.renew(main, 'eu.actual.battle.net', VERSION)
    assert saved_ticket(alt) == alt_ticket and alt.accounts()['owner'] == ALT
    assert main.accounts()['owner'] == MAIN and not (vault.directory / 'game-token.dpapi').exists()


def test_a_launch_sign_in_to_another_account_adds_it_and_stops(vault, battlenet):
    third = add(vault, battlenet, THIRD)
    third_ticket = saved_ticket(third)
    main = add(vault, battlenet, MAIN)
    battlenet.tickets.pop(saved_ticket(main))       # Battle.net ended MAIN's session
    # Its number is another than that of the ended account, which the message may have to name by number too.
    with pytest.raises(launch.LaunchError, match='Wanderer#7395.*Account 3'):
        launcher(vault).renew(VERSION, battlenet.browser(ALT))
    # Only the ended session is gone. The account signed in to instead is listed and shown as active.
    assert [login.key for login in vault.logins()] == [str(THIRD), str(ALT)]
    assert vault.active().key == str(ALT) and saved_ticket(third) == third_ticket


def test_switching_during_a_launch_waits_for_it_and_never_changes_its_account(vault, battlenet, monkeypatch):
    add(vault, battlenet, ALT)
    add(vault, battlenet, MAIN)
    attempts = []

    class Library:
        def state(self, code):
            return {'version': f'12.1.5.{VERSION}'}

        def moving(self):
            return False

        def running_games(self):
            return []

        def pending(self, code):
            return None

        def playable(self, code):
            return True

        def running(self, code):
            return False

        def executable(self, code):
            return vault.directory / 'Wow.exe'

    class Starting(Runtime):
        def start(self, executable, arguments, token, ack, *, account=None, **kwargs):
            # Another window switches while this launch holds its session.
            try:
                Vault(vault.directory, None).activate(str(ALT))
            except RuntimeError as error:
                attempts.append(str(error))
            self.started.append((account, Bridge().unprotect(token.read_bytes())))
            return SimpleNamespace(poll=lambda: 1)

    runtime = Starting()
    with pytest.raises(launch.LaunchError, match='did not start'):
        launch.Launcher(Settings(), Library(), runtime=runtime, vault=vault).play('wow', never)
    [(account, token)] = runtime.started
    assert attempts and account == ('WOW678', 'EU') and battlenet.tickets[token] == MAIN
    assert vault.active().key == str(MAIN)
    Vault(vault.directory, None).activate(str(ALT))
    assert vault.active().key == str(ALT)


def test_a_refused_build_explains_itself_and_keeps_the_session_without_a_browser(vault, battlenet, monkeypatch):
    added = add(vault, battlenet, MAIN)
    ticket = saved_ticket(added)

    class Library:
        def state(self, code):
            return {'version': '1.60.1.70790'}

        def moving(self):
            return False

        def running_games(self):
            return []

        def pending(self, code):
            return False

        def playable(self, code):
            return True

        def running(self, code):
            return False

        def executable(self, code):
            return vault.directory / 'Wow.exe'

    def refused(host):
        connection = battlenet.connection(host)

        def logon(credential, device, version):
            raise bgs.BuildRefused(version)
        connection.logon = logon
        return connection

    monkeypatch.setattr(bgs, 'BGS', refused)
    runtime = Runtime()
    with pytest.raises(launch.LaunchError, match=r'refusing logons from .* 1\.60\.1\.70790.*Try again later'):
        launch.Launcher(Settings(), Library(), runtime=runtime, vault=vault).play('wow', never)
    assert saved_ticket(vault.active()) == ticket
    assert not runtime.started


def test_an_expired_session_comes_back_through_the_sign_ins_login_ticket_without_the_browser(vault, battlenet):
    battlenet.hands_back_login_ticket = True
    added = add(vault, battlenet, MAIN)
    assert added.load_login_ticket() == f'LT-{MAIN}'.encode() and owner_only(added.login_ticket_file)
    battlenet.tickets.clear()       # the saved one-time tickets expire within a day
    renewed = launcher(vault).renew(VERSION, never)
    assert renewed.id == MAIN and saved_ticket(renewed) in battlenet.tickets
    assert vault.last('renewed_with_login_ticket') is not None
    # It lasts, so it works again the next day.
    battlenet.tickets.clear()
    assert launcher(vault).renew(VERSION, never).id == MAIN


def test_a_sign_in_that_only_echoes_the_pages_ticket_keeps_no_login_ticket(vault, battlenet):
    battlenet.echoes = True
    assert not add(vault, battlenet, MAIN).has_login_ticket()


@pytest.mark.parametrize('keeps_login_ticket', [True, False])
def test_with_no_ticket_left_that_works_the_browser_opens(vault, battlenet, keeps_login_ticket):
    battlenet.hands_back_login_ticket = keeps_login_ticket
    add(vault, battlenet, MAIN)
    battlenet.tickets.clear()
    battlenet.login_tickets.clear()
    opened = []

    def browser(url, web_session=None):
        opened.append(url)
        return battlenet.browser(MAIN)(url)
    assert launcher(vault).renew(VERSION, browser).id == MAIN and len(opened) == 1
    assert (vault.last('login_ticket_rejected') is not None) == keeps_login_ticket


COOKIES = b'login=abc; secure; HttpOnly; domain=.battle.net; path=/'


def test_a_sign_in_in_scuffles_window_keeps_its_browser_session_protected(vault, battlenet):
    added = launcher(vault).sign_in(VERSION, battlenet.browser(MAIN, COOKIES, 'in the sign-in window'))
    assert added.load_web_session() == COOKIES and owner_only(added.web_session_file)
    assert COOKIES not in added.web_session_file.read_bytes().replace(b'dpapi:' + COOKIES, b'')
    assert 'in the sign-in window' in vault.history.read_text()
    # A sign-in in the user's browser has no session to keep, and none is made up.
    assert not launcher(vault).sign_in(VERSION, battlenet.browser(ALT)).has_web_session()


def test_an_ended_session_signs_in_again_with_the_kept_browser_session(vault, battlenet):
    launcher(vault).sign_in(VERSION, battlenet.browser(MAIN, COOKIES))
    battlenet.tickets.clear()       # the saved tickets expire within hours
    battlenet.kept.clear()
    newer = COOKIES + b'\nseen=2; domain=.battle.net; path=/'
    renewed = launcher(vault).renew(VERSION, battlenet.browser(MAIN, newer, 'with the kept browser session'))
    # The sign-in was handed the session kept for this account, and what it hands back is kept for the next.
    assert battlenet.kept == [COOKIES]
    assert renewed.id == MAIN and renewed.load_web_session() == newer
    assert renewed.label == 'Wanderer#7395' and battlenet.tickets[saved_ticket(renewed)] == MAIN
    assert 'with the kept browser session' in vault.history.read_text()


def cancelled(url, web_session=None):
    raise launch.LaunchError('Sign-in was cancelled')


def test_a_cancelled_sign_in_costs_neither_the_account_nor_its_browser_session(vault, battlenet):
    battlenet.hands_back_login_ticket = True
    add(vault, battlenet, ALT)
    launcher(vault).sign_in(VERSION, battlenet.browser(MAIN, COOKIES))
    battlenet.tickets.clear()       # Battle.net ended the sessions
    battlenet.login_tickets.clear()
    battlenet.kept.clear()
    with pytest.raises(launch.LaunchError, match='cancelled'):
        launcher(vault).renew(VERSION, cancelled)
    # The next Play is for the same account, and Battle.net can still sign in by itself.
    assert [login.id for login in vault.logins()] == [ALT, MAIN] and vault.active().id == MAIN
    assert not vault.active().has_login_ticket()        # it was rejected, so it is not tried again
    renewed = launcher(vault).renew(VERSION, battlenet.browser(MAIN, COOKIES))
    assert renewed.id == MAIN and battlenet.kept == [COOKIES]
    assert renewed.number == 2 and battlenet.tickets[saved_ticket(renewed)] == MAIN


@pytest.mark.parametrize('left', [b'', None], ids=['cookies cleared', 'in the browser'])
def test_a_browser_session_the_new_sign_in_ended_without_is_not_kept(vault, battlenet, left):
    launcher(vault).sign_in(VERSION, battlenet.browser(MAIN, COOKIES))
    battlenet.tickets.clear()
    renewed = launcher(vault).renew(VERSION, battlenet.browser(MAIN, left))
    assert battlenet.kept[-1] == COOKIES and not renewed.has_web_session()


def test_signing_in_to_another_account_keeps_that_accounts_browser_session(vault, battlenet):
    other = b'alt=1; domain=.battle.net; path=/'
    launcher(vault).sign_in(VERSION, battlenet.browser(ALT, other))
    main = launcher(vault).sign_in(VERSION, battlenet.browser(MAIN, COOKIES))
    battlenet.tickets.clear()
    with pytest.raises(launch.LaunchError, match='Wanderer#7395'):
        launcher(vault).renew(VERSION, battlenet.browser(ALT))      # in the user's browser, which hands back none
    assert vault.active().id == ALT and vault.active().load_web_session() == other
    assert not main.directory.exists()


def test_an_older_session_that_could_not_move_gives_way_to_the_new_sign_in(vault, battlenet, monkeypatch):
    older_session(vault, battlenet, MAIN)
    battlenet.tickets.clear()
    replace = os.replace

    def fail(source, target):
        if source == vault.legacy_session:
            raise OSError('disk full')
        replace(source, target)
    with monkeypatch.context() as patch:
        patch.setattr(vault_module.os, 'replace', fail)
        launcher(vault).renew(VERSION, battlenet.browser(MAIN))
    # The old session would take the place of the new one with the next lock.
    assert battlenet.tickets[saved_ticket(vault.active())] == MAIN and not vault.legacy_session.exists()


KNOWN = b'login=known; HttpOnly; domain=.battle.net; path=/'


def test_a_browser_session_battlenet_knows_signs_in_again_without_a_browser(vault, battlenet, sign_in_site):
    launcher(vault).sign_in(VERSION, battlenet.browser(MAIN, KNOWN, 'in the sign-in window'))
    battlenet.tickets.clear()       # the saved tickets expire within hours
    battlenet.sign_in_address = sign_in_site.address
    battlenet.redirects[sign_in_site.TICKET] = MAIN
    # Neither the sign-in window nor a browser is asked, so no browser engine is loaded for it.
    renewed = launcher(vault).renew(VERSION, never)
    assert renewed.id == MAIN and battlenet.verified[-1] == sign_in_site.TICKET
    assert battlenet.tickets[saved_ticket(renewed)] == MAIN
    # The session is kept with what Battle.net's answer set, for the next time.
    kept = renewed.load_web_session().split(b'\n')
    assert KNOWN in kept and any(line.startswith(b'seen=again') for line in kept)
    assert json.loads(vault.history.read_text().splitlines()[-2]) | {'time': ''} == {
        'time': '', 'event': 'signed_in', 'detail': 'with the kept browser session, without a browser'}


def test_a_browser_session_battlenet_no_longer_knows_is_handed_to_the_sign_in_window(vault, battlenet, sign_in_site):
    ended = b'login=ended; domain=.battle.net; path=/'
    launcher(vault).sign_in(VERSION, battlenet.browser(MAIN, ended))
    battlenet.tickets.clear()
    battlenet.kept.clear()
    battlenet.sign_in_address = sign_in_site.address
    renewed = launcher(vault).renew(VERSION, battlenet.browser(MAIN, KNOWN, 'in the sign-in window'))
    # Battle.net was asked once and showed its page, which is the user's. The window got the session as it was kept.
    assert len(sign_in_site.asked) == 1 and battlenet.kept == [ended]
    assert renewed.id == MAIN and renewed.load_web_session() == KNOWN
    assert 'in the sign-in window' in vault.history.read_text().splitlines()[-2]


def test_a_ticket_of_the_plain_request_that_battlenet_rejects_goes_on_to_the_sign_in_window(vault, battlenet,
                                                                                          sign_in_site):
    launcher(vault).sign_in(VERSION, battlenet.browser(MAIN, KNOWN))
    battlenet.tickets.clear()
    battlenet.kept.clear()
    battlenet.sign_in_address = sign_in_site.address        # its ticket is one the logon does not know
    renewed = launcher(vault).renew(VERSION, battlenet.browser(MAIN, KNOWN, 'in the sign-in window'))
    # The window was asked once, with the session as it was kept, and its sign-in is the one that counts.
    assert battlenet.verified[-2] == sign_in_site.TICKET and battlenet.kept == [KNOWN]
    assert renewed.id == MAIN and len(sign_in_site.asked) == 1
    assert 'in the sign-in window' in vault.history.read_text().splitlines()[-2]
    # A ticket of the window or a browser that is rejected is still the failure it was.
    battlenet.tickets.clear()
    battlenet.sign_in_address = 'https://eu.account.battle.net/login'
    with pytest.raises(RuntimeError, match='did not accept the sign-in ticket'):
        launcher(vault).renew(VERSION, lambda url, kept=None: launch.SignedIn(b'ST-unknown'))


def test_a_sign_in_with_no_browser_session_kept_asks_battlenet_nothing_by_itself(vault, battlenet, sign_in_site):
    battlenet.sign_in_address = sign_in_site.address
    launcher(vault).sign_in(VERSION, battlenet.browser(MAIN))
    assert sign_in_site.asked == []


def test_each_account_signs_in_again_with_its_own_browser_session(vault, battlenet):
    launcher(vault).sign_in(VERSION, battlenet.browser(MAIN, b'main=1; domain=.battle.net; path=/'))
    launcher(vault).sign_in(VERSION, battlenet.browser(ALT, b'alt=1; domain=.battle.net; path=/'))
    battlenet.tickets.clear()
    battlenet.kept.clear()
    vault.activate(str(MAIN))
    launcher(vault).renew(VERSION, battlenet.browser(MAIN))
    # Adding an account, or signing in with none kept, starts from an empty browser.
    launcher(vault).sign_in(VERSION, battlenet.browser(THIRD))
    assert battlenet.kept == [b'main=1; domain=.battle.net; path=/', None]
    assert vault.logins()[1].load_web_session() == b'alt=1; domain=.battle.net; path=/'


def test_a_browser_session_that_cannot_be_kept_does_not_cost_the_sign_in(vault, battlenet, monkeypatch):
    def full(self, cookies):
        raise OSError('disk full')
    monkeypatch.setattr(vault_module.Login, 'save_web_session', full)
    added = launcher(vault).sign_in(VERSION, battlenet.browser(MAIN, COOKIES))
    assert added.id == MAIN and not added.has_web_session() and vault.active().id == MAIN


def test_signing_out_deletes_the_kept_browser_session(vault, battlenet):
    added = launcher(vault).sign_in(VERSION, battlenet.browser(MAIN, COOKIES))
    vault.forget(added)
    assert not added.web_session_file.exists() and not added.directory.exists()


@pytest.mark.parametrize('position, exit_time, text', [
    (746, 1000 + 200, 'In login queue · 746 ahead · about 3 min'),
    (1234, 1000 + 20, 'In login queue · 1,234 ahead · under a minute'),
    (7, 900, 'In login queue · 7 ahead'),
    (0, 0, 'In login queue'),
])
def test_the_login_queue_phase_says_what_battlenet_reported(position, exit_time, text):
    assert launch.queue_status(position, exit_time, 1000) == text


@pytest.mark.parametrize('text, tag', [
    ('Wanderer#7395', 'Wanderer#7395'), ('Ärger#12345', 'Ärger#12345'),
    (EMAIL, None), ('player#7395@example.com', None), ('EU-0123abcd-314159265', None), ('#7395', None),
])
def test_only_a_battle_tag_becomes_a_label(text, tag):
    assert bgs.logon_battle_tag(fields(integer(1, MAIN) + blob(4, text))) == tag
