"""The container that starts during the sign-in, and the one bridge process a sign-in keeps.

umu-run and Wine are programs of their own here, which use the prefix's lock and the bridge's
pipes as the real ones do. Both write what they did to one list of events.
"""
from pathlib import Path
import sys
import time

import pytest

if sys.platform == 'win32':
    pytest.skip('Linux launch through umu-run', allow_module_level=True)

import fcntl

from scuffle import events, launch
from scuffle.auth.bgs import CredentialRejected
from scuffle.auth.vault import Vault
from scuffle.runtime import game
from scuffle.runtime.bridge import BridgeError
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
import fcntl, json, os, subprocess, sys, time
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
    child = subprocess.Popen(['sleep', '60'], start_new_session=True)
    event(f'child {child.pid}')
    event('Proton waits')
    fcntl.flock(lock, fcntl.LOCK_EX)
token, ack = (path[2:].replace('\\\\', '/') for path in sys.argv[3:5])
if not os.path.exists(token):
    event('no ticket')
    sys.exit(1)
if 'NO_PREFIX_LOCK' not in os.environ:
    child.kill()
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


def running(pid: int) -> bool:
    try:
        return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[0] != 'Z'
    except OSError:
        return False


class Machine:
    def __init__(self, folder: Path):
        self.log, self.prefix = folder / 'events', folder / 'prefix'
        self.prefix.mkdir()
        (self.prefix / 'system.reg').touch()        # an existing prefix
        self.program(folder / 'proton/files/bin/wine', WINE)
        umu = self.program(folder / 'umu-run', UMU)
        self.runtime = game.LinuxRuntime(folder / 'bridge.exe', self.prefix, Proton('GE', folder / 'proton'), umu)
        self.bridge = self.runtime.bridge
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

    def container_is_gone(self) -> bool:
        """No umu-run, no child of it in a session of its own, and the prefix's lock is free."""
        started = [int(event.split()[1]) for event in self.events() if event.startswith(('umu-run', 'child'))]
        return bool(started) and not any(map(running, started)) and self.prefix_is_free()

    def prefix_is_free(self) -> bool:
        with open(self.prefix / 'pfx.lock', 'a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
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
    assert len(machine.umu_runs()) == 1
    # Wine opens the prefix twice in a launch, for the sign-in and in the container, never at once.
    order = [event for event in machine.events() if not event.startswith(('umu-run', 'child'))]
    assert sorted(order[:2]) == ['Proton waits', 'bridge starts']
    assert order[2:] == ['bridge ends', 'game as WANDERER']


def test_a_failed_sign_in_ends_the_container_without_the_game(machine, monkeypatch):
    def renew(*args):
        machine.wait_for('Proton waits')
        raise ConnectionError('offline')
    monkeypatch.setattr(launch, 'renew', renew)
    with pytest.raises(launch.LaunchError, match='did not answer'):
        machine.launcher.play('wowf', sign_in=None)
    assert machine.container_is_gone() and machine.events()[-1] == 'Proton waits'
    assert not list((events.folder() / events.GAME_LOGS).iterdir())     # the kept logs are those of games


def test_nothing_is_kept_waiting_while_the_user_signs_in(machine, monkeypatch):
    def rejected(login, *args, **kwargs):
        login.load_session()
        machine.wait_for('Proton waits')
        raise CredentialRejected('BGS logon completed with status 3')

    def sign_in(url, web_session):
        assert machine.container_is_gone() and machine.events()[-1] == 'bridge ends'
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


def test_a_container_that_did_not_wait_never_gets_the_ticket_of_an_unfinished_sign_in(machine, monkeypatch):
    # The game's ticket is saved before the WoW accounts are read, which takes a request to Battle.net.
    monkeypatch.setenv('NO_PREFIX_LOCK', '1')

    def renew(login, *args):
        login.save_game_token(b'game')
        machine.wait_for('no ticket')
        login.save_accounts(OWNER, [SECOND])
    monkeypatch.setattr(launch, 'renew', renew)
    machine.launcher.play('wowf', sign_in=None)
    assert [event for event in machine.events() if event.startswith('game')] == ['game as WoW1']


def test_a_login_queue_ends_the_waiting_container_and_the_game_starts_after_it(machine, monkeypatch):
    def renew(login, host, version, queue):
        queue(1, 0)             # every logon passes through the queue, most of them at once
        machine.wait_for('Proton waits')
        assert not machine.prefix_is_free()
        monkeypatch.setattr(launch, 'QUEUE_PATIENCE', 0)
        queue(5000, 0)
        assert machine.container_is_gone()
        login.save_game_token(b'game')
    monkeypatch.setattr(launch, 'renew', renew)
    play = machine.launcher.play('wowf', sign_in=None)
    play.wait()
    assert len(machine.umu_runs()) == 2 and machine.events()[-1] == 'game as WANDERER'


def test_a_bridge_that_died_while_idle_does_not_cost_the_renewed_ticket(machine):
    [login] = machine.vault.logins()
    with machine.bridge.session():
        assert login.load_session() == b'ticket'
        machine.bridge.process.kill()       # while Battle.net uses up the ticket
        machine.bridge.process.wait()
        login.save_session(b'next')
    assert login.load_session() == b'next'


def test_a_request_larger_than_a_pipe_is_answered(machine):
    value = bytes(range(256)) * 256
    assert machine.bridge.request(b'p', value, len(value)) == value[::-1]


def test_a_request_the_bridge_cannot_answer_fails_and_the_next_one_works(machine):
    with machine.bridge.session():
        assert machine.bridge.protect(b'abc') == b'cba'
        with pytest.raises(BridgeError, match='protect'):
            machine.bridge.protect(b'eid')
        assert machine.bridge.unprotect(b'cba') == b'abc'
    assert machine.events().count('bridge starts') == machine.events().count('bridge ends')


def test_a_start_that_ends_with_an_unreadable_answer_fails_at_once(machine, monkeypatch):
    monkeypatch.setattr(launch, 'renew', renewal(machine))
    umu = machine.runtime.umu
    umu.write_text(umu.read_text().replace("json.dump({'game_started': True}, out)", "out.write('{'); sys.exit(1)"))
    began = time.monotonic()
    with pytest.raises(launch.LaunchError, match='did not start'):
        machine.launcher.play('wowf', sign_in=None)
    assert time.monotonic() - began < 20
