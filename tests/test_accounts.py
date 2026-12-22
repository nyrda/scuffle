"""Choosing the WoW account the game starts with, from the Battle.net login's game accounts."""
from pathlib import Path
from types import SimpleNamespace
import os
import socket
import subprocess
import sys
import threading
import time

import pytest

from scuffle import launch, system
from scuffle.auth import bgs
from scuffle.auth.protobuf import blob, fields, integer
from scuffle.auth.vault import Vault
from scuffle.runtime.game import GameRuntime, _launch_arguments
from scuffle.settings import Settings

OWNER = 412345678
MAIN = {'id': 2886143, 'name': 'WANDERER', 'region': 'EU'}
SECOND = {'id': 905897642, 'name': 'WoW1', 'region': 'EU'}


def handle(account_id, title=bgs.WOW_TITLE, region=2):
    return integer(1, account_id) + integer(2, title) + integer(3, region)


class Server(bgs.BGS):
    """The AccountService side of a BGS connection, without a socket."""

    def __init__(self, names, fail=None):
        self.names, self.fail, self.asked = names, fail, []

    def call(self, service, method, body):
        assert (service, method) == (bgs.ACCOUNT_SERVICE, bgs.GET_GAME_ACCOUNT_INFO)
        asked = fields(fields(body)[0][2])
        self.asked.append(asked[0][2])
        if self.fail:
            raise self.fail
        return fields(blob(1, integer(1, OWNER) + blob(2, self.names[asked[0][2]])))


def record(*handles):
    return fields(integer(1, OWNER) + b''.join(blob(2, h) for h in handles) + blob(3, 'Player#1234'))


def test_the_login_names_its_wow_accounts_and_skips_other_games():
    server = Server({MAIN['id']: 'WANDERER', SECOND['id']: 'WoW1'})
    found = server.game_accounts(record(handle(MAIN['id']), handle(77, title=0x4f5357), handle(SECOND['id'])))
    assert found == [MAIN, SECOND]
    assert server.asked == [MAIN['id'], SECOND['id']]


@pytest.mark.parametrize('fail, names, region', [
    (RuntimeError('BGS RPC rejected with status 3'), {}, 2),
    (TimeoutError(), {}, 2),
    (None, {MAIN['id']: ''}, 2),
    (None, {MAIN['id']: 'WANDERER'}, 99),
])
def test_names_that_cannot_be_read_are_unknown_rather_than_no_accounts(fail, names, region):
    assert Server(names, fail).game_accounts(record(handle(MAIN['id'], region=region))) is None


def test_a_failed_lookup_keeps_the_list_of_the_same_login_only(tmp_path, save_login):
    vault = Vault(tmp_path / 'session', bridge=None)
    login = save_login(vault)           # an older Scuffle's session, whose account id is not known yet
    login.save_accounts(OWNER, [MAIN, SECOND])
    login.save_accounts(OWNER, None)
    assert login.accounts() == {'owner': OWNER, 'game_accounts': [MAIN, SECOND]}
    login.save_accounts(OWNER + 1, None)
    assert login.accounts() is None
    login.save_accounts(OWNER, [MAIN])
    vault.forget()
    assert login.accounts() is None


@pytest.mark.parametrize('saved, listed, expected', [
    ({}, [MAIN], MAIN),                                  # a sole account needs no choice
    ({}, [MAIN, SECOND], None),                          # several and no choice: the game asks
    ({str(OWNER): SECOND['id']}, [MAIN, SECOND], SECOND),
    ({str(OWNER): 1}, [MAIN, SECOND], None),             # the chosen account is gone
    ({str(OWNER): SECOND['id']}, [MAIN], None),          # and not replaced by the one left
    ({str(OWNER): MAIN['id']}, [MAIN], MAIN),
    ({str(OWNER + 1): SECOND['id']}, [MAIN, SECOND], None),   # another login's choice
])
def test_the_game_starts_with_the_saved_or_sole_account(saved, listed, expected):
    assert launch.chosen_account(saved, {'owner': OWNER, 'game_accounts': listed}) == expected


def test_the_bridge_gets_the_account_before_the_game_and_its_arguments():
    command = _launch_arguments(Path('/b/bridge.exe'), Path('/g/Wow.exe'), ['-launcherlogin'],
                                Path('/s/token'), Path('/s/ack'), ('WANDERER', 'EU'))
    game = str(Path('/g/Wow.exe').resolve()) if sys.platform == 'win32' else 'Z:\\g\\Wow.exe'
    assert command[4:] == ['--game-account', 'WANDERER', 'EU', game, '-launcherlogin']
    assert '--game-account' not in _launch_arguments(Path('/b'), Path('/g/Wow.exe'), [], Path('/t'), Path('/a'))


class Library:
    def __init__(self, root):
        self.root = root

    def state(self, code):
        return {'version': '12.1.5.70575'}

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
        return self.root / 'Wow.exe'


def test_a_launch_passes_the_account_chosen_for_this_login(tmp_path, monkeypatch, save_login):
    vault = Vault(tmp_path / 'session', bridge=None)
    save_login(vault, OWNER)
    # The renewal lists the accounts again, so the launch reads the list it wrote.
    monkeypatch.setattr(launch, 'renew', lambda login, *_: login.save_accounts(OWNER, [MAIN, SECOND]))
    started = []

    class Runtime(GameRuntime):
        bridge = None

        def prepare(self):
            pass

        def start(self, *args, account=None, **kwargs):
            started.append(account)
            return SimpleNamespace(poll=lambda: 1)

    settings = Settings(game_accounts={str(OWNER): SECOND['id']})
    launcher = launch.Launcher(settings, Library(tmp_path), runtime=Runtime(), vault=vault)
    with pytest.raises(launch.LaunchError):
        launcher.play('wow', sign_in=None)
    assert started == [('WoW1', 'EU')]


def test_saved_choices_that_are_not_an_account_id_are_dropped(tmp_path, monkeypatch):
    import json
    from scuffle import settings as settings_module
    monkeypatch.setattr(settings_module, 'config_dir', lambda: tmp_path)
    (tmp_path / 'settings.json').write_text(json.dumps({'game_accounts': {
        str(OWNER): SECOND['id'], 'name': 1, '7': 'WoW1', '8': True}}))
    assert Settings.load().game_accounts == {str(OWNER): SECOND['id']}


# A game as the runtime starts it: a process named after the client's executable, in its folder.
# It logs on through a connection to Battle.net's port and closes it once the test lets it.
GAME = """
import os, pathlib, socket, sys, time
battlenet = socket.create_connection((sys.argv[3], int(sys.argv[1])))
logged_on = pathlib.Path(sys.argv[2])
# A Windows venv's python.exe starts the real interpreter as its child, which holds the socket.
pathlib.Path(sys.argv[2] + '.pid.part').write_text(str(os.getpid()))
os.replace(sys.argv[2] + '.pid.part', sys.argv[2] + '.pid')
while not logged_on.exists():
    time.sleep(0.05)
battlenet.close()
time.sleep(60)
"""


class StartedGames(GameRuntime):
    """Starts the game as the bridge does, with the ack that says it started."""
    bridge = None

    def __init__(self, folder, port):
        self.folder, self.port, self.started = folder, port, []

    def prepare(self):
        pass

    def start(self, executable, arguments, token, ack, *, account=None, **kwargs):
        logged_on = self.folder / f'logged-on-{len(self.started)}'
        game = subprocess.Popen([str(executable), '-c', GAME, str(self.port), str(logged_on), '127.0.0.1'],
                                executable=sys.executable, cwd=executable.parent)
        self.started.append((account, game, logged_on))
        ack.write_text('{"game_started": true}')
        return game


@pytest.fixture
def battlenet(monkeypatch):
    """A port that games connect to as they would to Battle.net."""
    server = socket.create_server(('127.0.0.1', 0))
    monkeypatch.setattr(launch, 'BATTLENET_PORT', server.getsockname()[1])
    yield server.getsockname()[1]
    server.close()


def log_on(started, port):
    """Wait until the game is connected to Battle.net, long enough for the launch to see it."""
    game = started[1]
    wait_until(lambda: port in (system.remote_ports(game.pid) or ()))
    time.sleep(0.5)


def wait_until(condition, seconds=10):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.05)


@pytest.mark.parametrize('address', ['127.0.0.1', '::1'])
def test_a_process_connection_to_battlenet_is_seen_until_it_closes(tmp_path, address):
    # On Windows the connections come from GetExtendedTcpTable, whose IPv4 and IPv6 rows differ.
    try:
        server = socket.create_server((address, 0), family=socket.AF_INET6 if ':' in address else socket.AF_INET)
    except OSError:
        pytest.skip(f'{address} is not available here')
    port = server.getsockname()[1]
    logged_on = tmp_path / 'logged-on'
    game = subprocess.Popen([sys.executable, '-c', GAME, str(port), str(logged_on), address])
    pid_file = Path(f'{logged_on}.pid')
    try:
        wait_until(pid_file.exists)
        connected = int(pid_file.read_text())
        wait_until(lambda: port in (system.remote_ports(connected) or ()))
        # Only the process that connected holds it, not the one listening.
        assert port not in system.remote_ports(os.getpid())
        logged_on.touch()
        wait_until(lambda: system.remote_ports(connected) == set())
    finally:
        game.kill()
        game.wait()
        server.close()


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows gives up a blocking lock after ten tries')
def test_a_launch_waits_for_the_session_lock_beyond_windows_own_retries(tmp_path):
    held, waited = threading.Event(), []

    def first_launch():
        with Vault(tmp_path / 'session', bridge=None).locked():
            held.set()
            time.sleep(12)

    holder = threading.Thread(target=first_launch, daemon=True)
    holder.start()
    held.wait(10)
    with Vault(tmp_path / 'session', bridge=None).locked(waiting=lambda: waited.append(time.monotonic())):
        assert waited and not holder.is_alive()
    holder.join(5)


@pytest.mark.skipif(sys.platform == 'win32', reason='a Windows game is found by its image, which is Python here')
def test_a_launch_waits_until_the_game_before_it_has_logged_on(tmp_path, monkeypatch, save_login, battlenet):
    # Every game reads its ticket and WoW account from one registry key as it logs on, seconds after
    # it starts. A launch that wrote the key sooner made the first game log on as the second account.
    save_login(Vault(tmp_path / 'session', bridge=None), OWNER)

    def renew(login, *_):
        login.vault.token.write_bytes(b'ticket')        # each renewal saves one for its game
        login.save_accounts(OWNER, [MAIN, SECOND])
    monkeypatch.setattr(launch, 'renew', renew)
    runtime = StartedGames(tmp_path, battlenet)
    phases = {MAIN['name']: [], SECOND['name']: []}
    returned = {}
    settings = Settings()       # one for the window, as the sidebar's choice is

    def play(account):
        settings.game_accounts[str(OWNER)] = account['id']      # picked in the sidebar, then Play
        launcher = launch.Launcher(settings, Library(tmp_path), runtime=runtime,
                                   vault=Vault(tmp_path / 'session', bridge=None))
        returned[account['name']] = launcher.play('wow', sign_in=None, status=phases[account['name']].append)

    first = threading.Thread(target=play, args=(MAIN,), daemon=True)
    second = threading.Thread(target=play, args=(SECOND,), daemon=True)
    try:
        first.start()
        wait_until(lambda: phases[MAIN['name']][-1:] == ['Logging in'])
        second.start()
        wait_until(lambda: 'Waiting for another launch' in phases[SECOND['name']])
        # Another account picked for the next game leaves the waiting launch's account as it was.
        settings.game_accounts[str(OWNER)] = MAIN['id']
        log_on(runtime.started[0], battlenet)
        # The first game is still connected to Battle.net, so its logon goes on.
        assert [account for account, *_ in runtime.started] == [('WANDERER', 'EU')]

        runtime.started[0][2].touch()
        first.join(10)
        assert MAIN['name'] in returned
        wait_until(lambda: len(runtime.started) == 2)
        assert runtime.started[1][0] == ('WoW1', 'EU')
        log_on(runtime.started[1], battlenet)
        runtime.started[1][2].touch()
        second.join(10)
        assert SECOND['name'] in returned
    finally:
        for _, game, _ in runtime.started:
            game.kill()
            game.wait()


def test_a_game_that_never_logs_on_holds_the_next_launch_only_for_a_while(tmp_path, monkeypatch, save_login):
    vault = Vault(tmp_path / 'session', bridge=None)
    save_login(vault, OWNER)
    monkeypatch.setattr(launch, 'renew', lambda *args: None)
    monkeypatch.setattr(launch, 'LOGON_TIMEOUT', 0.5)
    game = SimpleNamespace(poll=lambda: None)

    class Runtime(GameRuntime):
        bridge = None

        def prepare(self):
            pass

        def start(self, executable, arguments, token, ack, **kwargs):
            ack.write_text('{"game_started": true}')
            return game

    started = time.monotonic()
    launcher = launch.Launcher(Settings(), Library(tmp_path), runtime=Runtime(), vault=vault)
    assert launcher.play('wow', sign_in=None) is game
    assert 0.5 <= time.monotonic() - started < 5
