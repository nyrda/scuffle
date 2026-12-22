"""The container that starts during the sign-in, and the one bridge process a sign-in keeps.

umu-run and Wine are programs of their own here, which use the prefix's lock and the bridge's
pipes as the real ones do. Both write what they did to one list of events.
"""
import fcntl
from pathlib import Path
import sys
import time

import pytest

if sys.platform == 'win32':
    pytest.skip('Linux launch through umu-run', allow_module_level=True)

from scuffle import events, launch
from scuffle.auth.bgs import CredentialRejected
from scuffle.auth.vault import Vault
from scuffle.runtime import game
from scuffle.runtime.bridge import BridgeError, WineBridge
from scuffle.runtime.proton import Proton
from scuffle.settings import Settings

OWNER = 412345678
MAIN, SECOND = ({'id': 1, 'name': 'WANDERER', 'region': 'EU'}, {'id': 2, 'name': 'WoW1', 'region': 'EU'})

# Protects a value by reversing it. The value "eid" ends it, as a crash would.
WINE = """#!PYTHON
import os, struct, sys
def event(text):
    with open(os.environ['EVENTS'], 'a') as out:
        out.write(text + '\\n')
event('bridge starts')
while kind := sys.stdin.buffer.read(1):
    value = sys.stdin.buffer.read(struct.unpack('<I', sys.stdin.buffer.read(4))[0])
    if value == b'eid':
        break
    sys.stdout.buffer.write(b'WBC1' + struct.pack('<I', len(value)) + value[::-1])
    sys.stdout.buffer.flush()
event('bridge ends')
"""

# umu-run holds pfx.lock for a moment, looks for a container and starts Proton, which takes the
# lock before anything else. The bridge in the container needs the ticket to start the game.
UMU = """#!PYTHON
import fcntl, json, os, sys, time
def event(text):
    with open(os.environ['EVENTS'], 'a') as out:
        out.write(text + '\\n')
lock = open(os.environ['WINEPREFIX'] + '/pfx.lock', 'a')
fcntl.flock(lock, fcntl.LOCK_EX)
fcntl.flock(lock, fcntl.LOCK_UN)
event(f'umu-run {os.getpid()}')
print('INFO: Failed to find bus name com.steampowered.App0 (retry 1)', flush=True)
time.sleep(0.5)
if 'NO_PREFIX_LOCK' not in os.environ:
    event('Proton waits')
    fcntl.flock(lock, fcntl.LOCK_EX)
token, ack = (path[2:].replace('\\\\', '/') for path in sys.argv[3:5])
if not os.path.exists(token):
    event('no ticket')
    sys.exit(1)
account = sys.argv[6] if sys.argv[5] == '--game-account' else None
event(f'game as {account}')
with open(ack, 'w') as out:
    json.dump({'game_started': True}, out)
time.sleep(0.5)
"""


class Library:
    def __init__(self, root):
        self.root = root

    def state(self, code):
        return {'version': '1.60.1.71542'}

    def moving(self):
        return False

    def playable(self, code):
        return True

    def running(self, code):
        return False

    def running_games(self):
        return []

    def executable(self, code):
        return self.root / 'Wow.exe'


class Machine:
    def __init__(self, folder: Path):
        self.log, self.prefix = folder / 'events', folder / 'prefix'
        self.prefix.mkdir()
        (self.prefix / 'system.reg').touch()        # an existing prefix
        wine = self.program(folder / 'proton/files/bin/wine', WINE)
        self.bridge = WineBridge(folder / 'bridge.exe', self.prefix, [str(wine)])
        umu = self.program(folder / 'umu-run', UMU)
        self.runtime = game.LinuxRuntime(folder / 'bridge.exe', self.prefix, Proton('GE', folder / 'proton'), umu)
        self.vault = Vault(folder / 'session', self.runtime.bridge)
        self.launcher = launch.Launcher(Settings(), Library(folder), runtime=self.runtime, vault=self.vault)

    @staticmethod
    def program(path: Path, text: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text.replace('#!PYTHON', '#!' + sys.executable))
        path.chmod(0o755)
        return path

    def events(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def wait_for(self, event: str) -> None:
        deadline = time.monotonic() + 10
        while event not in self.events():
            assert time.monotonic() < deadline, self.events()
            time.sleep(0.02)

    def umu_runs(self) -> list[int]:
        return [int(event.split()[1]) for event in self.events() if event.startswith('umu-run')]

    def prefix_is_free(self) -> bool:
        with open(self.prefix / 'pfx.lock', 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True


@pytest.fixture
def machine(tmp_path, monkeypatch, save_login):
    monkeypatch.setenv('EVENTS', str(tmp_path / 'events'))
    monkeypatch.setattr(game, 'wine_wrapper', lambda: [])
    machine = Machine(tmp_path)
    save_login(machine.vault, OWNER, ticket=b'tekcit').save_accounts(OWNER, [MAIN])
    return machine


def renewal(machine, accounts=(MAIN,), until='Proton waits'):
    """A renewal as Battle.net's side leaves it, which takes until the container is that far."""
    def renew(login, host, version, queue=None, credential=None):
        assert login.load_session() == b'ticket'
        machine.wait_for(until)
        login.save_session(b'next')
        login.save_game_token(b'game')
        login.save_accounts(OWNER, list(accounts))
    return renew


def test_the_container_starts_during_the_sign_in_and_its_wine_waits_for_the_end_of_it(machine, monkeypatch):
    monkeypatch.setattr(launch, 'renew', renewal(machine))
    machine.launcher.play('wowf', sign_in=None)
    [umu] = machine.umu_runs()
    # Wine opens the prefix twice in a launch, for the sign-in and in the container, never at once.
    order = [event for event in machine.events() if event != f'umu-run {umu}']
    assert sorted(order[:2]) == ['Proton waits', 'bridge starts']
    assert order[2:] == ['bridge ends', 'game as WANDERER']


def test_a_failed_sign_in_ends_the_container_without_the_game(machine, monkeypatch):
    def renew(*args):
        machine.wait_for('Proton waits')
        raise ConnectionError('offline')
    monkeypatch.setattr(launch, 'renew', renew)
    with pytest.raises(launch.LaunchError, match='did not answer'):
        machine.launcher.play('wowf', sign_in=None)
    [umu] = machine.umu_runs()
    assert not Path(f'/proc/{umu}').exists() and machine.prefix_is_free()
    assert machine.events()[-1] == 'Proton waits'
    assert not list((events.folder() / events.GAME_LOGS).iterdir())     # the kept logs are those of games


def test_nothing_is_kept_waiting_while_the_user_signs_in(machine, monkeypatch):
    def rejected(login, *args, **kwargs):
        login.load_session()
        machine.wait_for('Proton waits')
        raise CredentialRejected('BGS logon completed with status 3')

    def sign_in(url, web_session):
        [umu] = machine.umu_runs()
        assert not Path(f'/proc/{umu}').exists() and machine.prefix_is_free()
        assert machine.events()[-1] == 'bridge ends'
        raise RuntimeError('the user cancelled')
    monkeypatch.setattr(launch, 'renew', rejected)
    monkeypatch.setattr(launch, 'login', lambda vault, host, version, ask, queue: ask('https://eu.battle.net'))
    with pytest.raises(RuntimeError, match='the user cancelled'):
        machine.launcher.play('wowf', sign_in)


def test_a_container_that_did_not_wait_is_followed_by_an_ordinary_start(machine, monkeypatch):
    # A Proton without the lock, or a container of another game that umu-run joined.
    monkeypatch.setenv('NO_PREFIX_LOCK', '1')
    monkeypatch.setattr(launch, 'renew', renewal(machine, until='no ticket'))
    machine.launcher.play('wowf', sign_in=None)
    assert len(machine.umu_runs()) == 2 and machine.events()[-1] == 'game as WANDERER'


def test_an_account_list_that_changed_in_the_renewal_decides_the_games_account(machine, monkeypatch):
    monkeypatch.setattr(launch, 'renew', renewal(machine, accounts=[SECOND]))
    machine.launcher.play('wowf', sign_in=None)
    games = [event for event in machine.events() if event.startswith('game')]
    assert games == ['game as WoW1']


def test_a_bridge_that_ends_early_fails_its_request_and_the_next_one_gets_a_new_bridge(machine):
    with machine.bridge.session():
        assert machine.bridge.protect(b'abc') == b'cba'
        with pytest.raises(BridgeError, match='protect'):
            machine.bridge.protect(b'eid')
        assert machine.bridge.unprotect(b'cba') == b'abc'
    assert machine.events().count('bridge starts') == 2 == machine.events().count('bridge ends')
