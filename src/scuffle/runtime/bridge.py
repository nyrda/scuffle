"""Run the Windows bridge for DPAPI, the device fingerprint and game start.

On Linux it runs inside Scuffle's Wine prefix with Proton's Wine binary. On
Windows Scuffle does the same work itself, in runtime.windows.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import select
import struct
import subprocess
import sys
import time

from .. import system
from ..library import atomic_bytes
from ..settings import data_dir

FRAME_MAGIC = b'WBC1'
# The largest value the bridge protects, and the largest it hands back protected. A ticket is far
# smaller. The cookies of a browser session are what needs the room.
PLAIN_LIMIT = 32768
PROTECTED_LIMIT = 65536
DEVICE_LIMIT = 4096
# Seconds until an answer counts as missing. The first one includes the start of Wine.
REQUEST_TIMEOUT = 120


class BridgeError(RuntimeError):
    pass


def read_frame(output: bytes, limit: int) -> bytes | None:
    """Return the payload of a bridge frame, or None if it is malformed."""
    if len(output) < 8 or output[:4] != FRAME_MAGIC:
        return None
    size = struct.unpack_from('<I', output, 4)[0]
    if not 0 < size <= limit or len(output) != size + 8:
        return None
    return output[8:]


def windows_path(path: Path) -> str:
    """The path as Windows programs see it: unchanged on Windows, Z: under Wine."""
    path = Path(path).resolve()
    return str(path) if system.WINDOWS else 'Z:' + str(path).replace('/', '\\')


def bridge_executable() -> Path:
    """The bridge a package points to, a lasting copy of the packaged one, or the source tree's."""
    override = os.environ.get('SCUFFLE_BRIDGE')
    if override:
        bridge = Path(override)
        # The AppImage points into its own mount, which goes away when Scuffle exits.
        # The Nix store stays, so the Nix package's bridge runs where it is.
        appdir = os.environ.get('APPDIR')
        if appdir and bridge.is_relative_to(appdir) and bridge.is_file():
            return installed_copy(bridge, data_dir() / 'bin')
        return bridge
    bundle = getattr(sys, '_MEIPASS', None)
    if bundle is None:
        return Path(__file__).parents[1] / 'bridge' / 'wow_auth_bridge.exe'
    packaged = Path(bundle) / 'bridge' / 'wow_auth_bridge.exe'
    return installed_copy(packaged, data_dir() / 'bin') if packaged.is_file() else packaged


def installed_copy(packaged: Path, folder: Path) -> Path:
    """A copy of the packaged bridge that outlives this Scuffle.

    A packaged build's folder can be replaced by an update, and an AppImage unmounts. The bridge waits for the game, so it runs
    from here. The name carries the content hash, so a newer Scuffle never replaces a
    bridge that a running game still uses.
    """
    data = packaged.read_bytes()
    digest = hashlib.sha256(data).hexdigest()[:16]
    target = folder / f'{packaged.stem}-{digest}{packaged.suffix}'
    try:
        if target.read_bytes() == data:
            return target
    except FileNotFoundError:
        pass
    atomic_bytes(target, data)
    for old in folder.glob(f'{packaged.stem}-*{packaged.suffix}'):
        if old != target:
            try:
                old.unlink()
            except OSError:
                pass        # Windows keeps a running bridge. The next start removes it.
    return target


class Bridge:
    """The requests. Subclasses decide how the executable runs."""

    def __init__(self, executable: Path):
        self.executable = Path(executable)

    def request(self, kind: bytes, value: bytes, limit: int) -> bytes | None:
        """The bridge's answer to one request, or None when it could not give one."""
        raise NotImplementedError

    def protect(self, value: bytes) -> bytes:
        protected = self.request(b'p', value, PROTECTED_LIMIT)
        if protected is None:
            raise BridgeError('Could not protect a new credential')
        return protected

    def unprotect(self, protected: bytes) -> bytes:
        value = self.request(b'u', protected, PLAIN_LIMIT)
        if value is None:
            raise BridgeError('Could not decrypt the saved credential')
        return value

    def device_id(self) -> bytes:
        data = self.request(b'd', b'', DEVICE_LIMIT)
        if data is None:
            raise BridgeError('Could not initialize or read the device fingerprint')
        parsed = json.loads(data)
        if len(parsed) != 23 or any(not isinstance(v, int) for v in parsed.values()):
            raise BridgeError('Unexpected device fingerprint fields')
        return data


class WineBridge(Bridge):
    """Linux: the bridge runs with Proton's Wine against Scuffle's prefix.

    UMU does not forward stdin to Windows programs, so bridge requests use
    Wine directly. On NixOS, Proton's Wine needs an FHS environment such as
    steam-run.

    Starting and stopping Wine takes about a second, and a request a
    millisecond. A sign-in makes four to ten of them, so it keeps one
    bridge process for all of them with session().
    """

    def __init__(self, executable: Path, prefix: Path, wine: list[str]):
        super().__init__(executable)
        self.prefix, self.wine = Path(prefix), wine
        self.sessions = 0
        self.process: subprocess.Popen | None = None
        self.lock = None

    def environment(self) -> dict:
        return os.environ | {'WINEPREFIX': str(self.prefix), 'WINEDEBUG': '-all', 'WOW_BROKER_PIPE': '1'}

    @contextmanager
    def session(self):
        """Keep the bridge's process between the requests made inside."""
        self.sessions += 1
        try:
            yield
        finally:
            self.sessions -= 1
            if not self.sessions:
                self.release()

    def request(self, kind, value, limit):
        kept = self.process is not None
        try:
            if not kept:
                self._start()
            answer = self._exchange(kind + struct.pack('<I', len(value)) + value, limit)
        except BaseException:
            self.release()
            raise
        if answer is None or not self.sessions:
            self.release()
        if answer is None and kept:
            # The kept process may have died since its last answer. A renewed ticket must not be lost to that.
            return self.request(kind, value, limit)
        return answer

    def _start(self) -> None:
        # Separate Wine servers can share a prefix. Serialize the bridges so a
        # first-run identity is created once.
        lock = system.locked_file(self.prefix / '.scuffle-bridge.lock')
        lock.__enter__()
        self.lock = lock
        self.process = subprocess.Popen([*self.wine, str(self.executable), '--serve'], env=self.environment(),
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, bufsize=0)

    def _exchange(self, request: bytes, limit: int) -> bytes | None:
        deadline = time.monotonic() + REQUEST_TIMEOUT
        if not self._write(request, deadline):
            return None
        header = self._read(8, deadline)
        size = struct.unpack_from('<I', header, 4)[0] if len(header) == 8 else 0
        return read_frame(header + self._read(size, deadline), limit) if 0 < size <= limit else None

    def _write(self, data: bytes, deadline: float) -> bool:
        """Write all of data, or return False when the bridge ended or did not read it in time."""
        while data:
            if not select.select([], [self.process.stdin], [], max(0, deadline - time.monotonic()))[1]:
                return False
            try:
                # A pipe that is ready takes this much without blocking, so the deadline holds.
                data = data[self.process.stdin.write(data[:select.PIPE_BUF]):]
            except BrokenPipeError:
                return False
        return True

    def _read(self, size: int, deadline: float) -> bytes:
        """size bytes of the bridge's output, or fewer when it ended or did not answer in time."""
        data = b''
        while len(data) < size:
            if not select.select([self.process.stdout], [], [], max(0, deadline - time.monotonic()))[0]:
                break
            more = self.process.stdout.read(size - len(data))
            if not more:
                break
            data += more
        return data

    def release(self) -> None:
        """End the kept process, if any, and wait until its Wine has let go of the prefix."""
        process, self.process = self.process, None
        lock, self.lock = self.lock, None
        try:
            if process is not None:
                process.stdin.close()       # the bridge exits at the end of its input
                try:
                    process.wait(10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                process.stdout.close()
                self._finish()
        finally:
            if lock is not None:
                lock.__exit__(None, None, None)

    def _finish(self) -> None:
        # Let this Wine server save the registry and exit before another
        # runtime, such as the game's UMU container, opens the prefix.
        wineserver = Path(self.wine[-1]).with_name('wineserver')
        if wineserver.is_file():
            subprocess.run([*self.wine[:-1], str(wineserver), '-w'], env=self.environment(),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
