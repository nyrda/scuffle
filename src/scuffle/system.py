"""Operating-system differences: file locks, directory sync and processes."""
from __future__ import annotations

from contextlib import contextmanager
import errno
import os
from pathlib import Path
import sys
import time
from typing import Callable

WINDOWS = sys.platform == 'win32'


def in_appimage() -> bool:
    """Whether this Python interpreter runs inside the bundle named by APPDIR."""
    appdir = os.environ.get('APPDIR')
    if not appdir:
        return False
    try:
        return Path(sys.executable).resolve().is_relative_to(Path(appdir).resolve())
    except OSError:
        return False

if WINDOWS:
    import msvcrt
else:
    import fcntl

# Optional hardening flags that Windows does not define.
O_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)
O_CLOEXEC = getattr(os, 'O_CLOEXEC', 0)
O_NONBLOCK = getattr(os, 'O_NONBLOCK', 0)
O_BINARY = getattr(os, 'O_BINARY', 0)


class LockBusy(OSError):
    pass


def lock(handle, *, blocking: bool = True) -> None:
    """Take an exclusive lock on an open file, or raise LockBusy."""
    if WINDOWS:
        handle.seek(0)
        mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
        try:
            msvcrt.locking(handle.fileno(), mode, 1)
        except OSError:
            raise LockBusy('locked by another process') from None
        return
    flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
    try:
        fcntl.flock(handle.fileno(), flags)
    except BlockingIOError:
        raise LockBusy('locked by another process') from None


def unlock(handle) -> None:
    if WINDOWS:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def locked_file(path: Path, *, blocking: bool = True, waiting: Callable[[], None] | None = None):
    """Hold an exclusive lock on path for the duration of the block.

    With waiting, a lock held elsewhere is waited for however long it takes, after one call to
    waiting. Windows gives up a blocking lock after about ten seconds, so the wait polls.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as handle:
        try:
            lock(handle, blocking=blocking and waiting is None)
        except LockBusy:
            if waiting is None:
                raise
            waiting()
            _wait_for_lock(handle)
        try:
            yield handle
        finally:
            unlock(handle)


def _wait_for_lock(handle) -> None:
    while True:
        time.sleep(0.25)
        try:
            lock(handle, blocking=False)
            return
        except LockBusy:
            continue


def present(path: Path, *, follow: bool = False) -> bool:
    """Whether anything is at path, also a broken link. Raises when the system cannot tell.

    Path.exists() answers False for an unreadable drive or folder too. Whoever deletes or
    overwrites because something is absent has to ask here instead. With follow a link counts
    as what it leads to, and a broken one as nothing.
    """
    try:
        os.stat(path, follow_symlinks=follow)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def rename_to_free(source: Path, destination: Path) -> None:
    """Rename a file to a name nothing has. Raises FileExistsError when something has it, which stays as it is."""
    if WINDOWS:
        os.rename(source, destination)      # never replaces there
        return
    try:
        os.link(source, destination)
    except FileExistsError:
        raise
    except OSError:
        # FAT and some network drives give a file no second name. Then a look right before has to do.
        if os.path.lexists(destination):
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(destination)) from None
        os.rename(source, destination)
        return
    os.unlink(source)


def sync_directory(path: Path) -> None:
    """Make a rename or creation inside path durable.

    Windows has no directory handle to flush. NTFS journals the rename itself.
    """
    if WINDOWS:
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def attach_console() -> None:
    """Give the windowed Windows build the console of the terminal that started it.

    The packaged Scuffle.exe is a GUI program, so a double click opens no console
    window, and Python starts it without standard streams. A command started from a
    terminal writes there instead. The terminal does not wait for a GUI program, so
    commands that read input need start /wait in cmd. Streams a parent redirected
    stay as they are.
    """
    if not WINDOWS or None not in (sys.stdin, sys.stdout, sys.stderr):
        return
    import ctypes
    kernel32 = ctypes.windll.kernel32
    # -1 is the parent. A program started through another one, as PyInstaller's one-file
    # build did, finds the terminal one step further up.
    attached = kernel32.AttachConsole(-1) or kernel32.AttachConsole(_parent_id(os.getppid()))
    for name, device, mode in [('stdin', 'CONIN$', 'r'), ('stdout', 'CONOUT$', 'w'), ('stderr', 'CONOUT$', 'w')]:
        if getattr(sys, name) is None:
            setattr(sys, name, open(device if attached else os.devnull, mode, encoding='utf-8', buffering=1))


def _parent_id(pid: int) -> int:
    """The ID of the process that started pid, or 0 if it is gone."""
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):          # PROCESSENTRY32W
        _fields_ = [('size', wintypes.DWORD), ('usage', wintypes.DWORD), ('pid', wintypes.DWORD),
                    ('heap', ctypes.c_size_t), ('module', wintypes.DWORD), ('threads', wintypes.DWORD),
                    ('parent', wintypes.DWORD), ('priority', wintypes.LONG), ('flags', wintypes.DWORD),
                    ('name', wintypes.WCHAR * 260)]

    kernel32 = ctypes.WinDLL('kernel32')
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    snapshot = kernel32.CreateToolhelp32Snapshot(0x2, 0)       # TH32CS_SNAPPROCESS
    if snapshot in (None, wintypes.HANDLE(-1).value):
        return 0
    try:
        entry = Entry(size=ctypes.sizeof(Entry))
        found = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while found:
            if entry.pid == pid:
                return entry.parent
            found = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
        return 0
    finally:
        kernel32.CloseHandle(snapshot)


def running_executables(names: set[str] | None = None) -> list[tuple[int, str, str]]:
    """List running processes as (pid, executable path or command line, cwd).

    With names, only processes whose command line contains one of them, in lower case,
    which saves resolving every other process's folder.
    """
    if WINDOWS:
        return _windows_processes()
    result = []
    for entry in Path('/proc').glob('[0-9]*'):
        try:
            command = (entry / 'cmdline').read_bytes().replace(b'\0', b' ').decode(errors='replace')
            if names is not None and not any(name in command.lower() for name in names):
                continue
            try:
                cwd = str((entry / 'cwd').resolve())
            except OSError:
                cwd = ''
            result.append((int(entry.name), command, cwd))
        except OSError:
            continue
    return result


def game_processes(executable: Path) -> list[int]:
    """The processes running executable itself, not the launchers whose arguments name it.

    Under Wine the process shows its Windows path, under whichever drive letter it was
    started, so its name and folder identify it.
    """
    if WINDOWS:
        return [pid for pid, image, _ in _windows_processes()
                if Path(image).resolve() == Path(executable).resolve()]
    return [int(entry.name) for entry in Path('/proc').glob('[0-9]*') if runs(int(entry.name), executable)]


def runs(pid: int, executable: Path) -> bool:
    """Whether process pid runs executable itself, by its first argument and its folder. Linux only."""
    entry = Path(f'/proc/{pid}')
    try:
        first = (entry / 'cmdline').read_bytes().split(b'\0', 1)[0].decode(errors='replace')
        if first.replace('\\', '/').rsplit('/', 1)[-1].lower() != executable.name.lower():
            return False
        return Path(first) == executable or Path((entry / 'cwd').resolve()) == Path(executable).parent.resolve()
    except OSError:
        return False


def _windows_processes() -> list[tuple[int, str, str]]:
    import ctypes
    from ctypes import wintypes
    psapi, kernel32 = ctypes.WinDLL('psapi'), ctypes.WinDLL('kernel32')
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    ids = (wintypes.DWORD * 4096)()
    needed = wintypes.DWORD()
    if not psapi.EnumProcesses(ids, ctypes.sizeof(ids), ctypes.byref(needed)):
        return []
    result = []
    for pid in ids[:needed.value // ctypes.sizeof(wintypes.DWORD)]:
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            continue
        try:
            buffer = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(buffer))
            if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                result.append((pid, buffer.value, ''))
        finally:
            kernel32.CloseHandle(handle)
    return result


def remote_ports(pid: int) -> set[int] | None:
    """The remote ports of the process's established TCP connections, or None when they cannot be read.

    Under Wine a game's sockets belong to its own Linux process.
    """
    if WINDOWS:
        return _windows_remote_ports(pid)
    try:
        descriptors = os.listdir(f'/proc/{pid}/fd')
    except OSError:
        return None     # gone, or not ours to read
    sockets = set()
    for fd in descriptors:
        try:
            target = os.readlink(f'/proc/{pid}/fd/{fd}')
        except OSError:
            continue    # closed since it was listed
        if target.startswith('socket:['):
            sockets.add(target[8:-1])
    ports = set()
    for table in ('tcp', 'tcp6'):
        try:
            rows = Path(f'/proc/{pid}/net/{table}').read_text().splitlines()[1:]
        except FileNotFoundError:
            if table == 'tcp':
                return None
            continue        # IPv6 is off, so it has no connections
        except OSError:
            return None     # an unread table must not look like a closed connection
        for row in rows:
            fields = row.split()
            if len(fields) > 9 and fields[9] in sockets and fields[3] == '01':      # ESTABLISHED
                ports.add(int(fields[2].rsplit(':', 1)[1], 16))
    return ports


def _windows_remote_ports(pid: int) -> set[int] | None:
    import ctypes
    import socket
    import struct
    from ctypes import wintypes
    iphlpapi = ctypes.WinDLL('iphlpapi')
    function = iphlpapi.GetExtendedTcpTable
    function.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL, wintypes.ULONG,
                         ctypes.c_int, wintypes.ULONG]
    function.restype = wintypes.DWORD
    ports = set()
    # MIB_TCPROW_OWNER_PID: state, local address and port, remote address and port, owner.
    # MIB_TCP6ROW_OWNER_PID: local address, scope and port, remote address, scope and port, state, owner.
    for family, size, port_at, state_at, owner_at in ((socket.AF_INET, 24, 16, 0, 20),
                                                       (socket.AF_INET6, 56, 44, 48, 52)):
        needed = wintypes.DWORD(0)
        for _ in range(5):
            buffer = ctypes.create_string_buffer(needed.value or 4)
            # TCP_TABLE_OWNER_PID_CONNECTIONS lists connections with their owner, without listeners.
            result = function(buffer, ctypes.byref(needed), False, family, 4, 0)
            if result != 122:       # ERROR_INSUFFICIENT_BUFFER, as connections come and go
                break
        if result != 0:
            return None
        count = struct.unpack_from('<I', buffer, 0)[0]
        for index in range(count):
            row = 4 + index * size
            state, owner = struct.unpack_from('<I', buffer, row + state_at)[0], \
                struct.unpack_from('<I', buffer, row + owner_at)[0]
            if owner == pid and state == 5:     # MIB_TCP_STATE_ESTAB
                ports.add(socket.ntohs(struct.unpack_from('<I', buffer, row + port_at)[0] & 0xFFFF))
    return ports
