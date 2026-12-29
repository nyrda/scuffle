"""Move the installation folder to another place without losing it to a crash.

Everything moves: every client's game folder, the shared CASC store and
Scuffle's state in .scuffle. Nothing inside the folder names its own
location, so no file changes, only the saved setting.

A journal in Scuffle's data folder names the old and the new place. It lives
outside the installation, since a rename takes the installation's folder with
it. The places themselves carry a marker, .scuffle/move.json, with the
journal's token. Library.locked() refuses a folder with a marker, so no job
runs in either place while it moves, and recovery deletes only what carries
its own token. Files the user put there or changed meanwhile stay.

On one file system the folder moves with one rename. Across file systems it is
copied, the copy is checked, the journal and then the setting switch to it, and
only then is the old folder deleted. Startup finishes a switched move and undoes
any other from the journal, so one complete folder always exists and the
setting ends up pointing at it.
"""
from __future__ import annotations

from contextlib import contextmanager, suppress
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import time
import uuid
from typing import Callable

from . import catalog, settings as settings_module, system
from .library import Cancelled, Library, LibraryError, atomic_json, force_delete, mount_points, remove_tree
from .ngdp.store import STATE_DIR, CascStore, StoreError

MARKER = f'{STATE_DIR}/move.json'
# Recreated where they are needed. Locks and SQLite's shared memory index are never copied.
TRANSIENT = {f'{STATE_DIR}/library.lock', f'{STATE_DIR}/store.lock', MARKER}
SPARE = 1 << 30           # room a copy leaves on the new drive, as an install does
CHUNK = 8 << 20
HEAD = 1 << 20            # the part of a large file compared at each end
WHOLE = 4 << 20           # game data files up to this size are compared whole


def journal_path() -> Path:
    return settings_module.data_dir() / 'move.json'


def size_words(value: int) -> str:
    return f'{value / 1e9:.1f} GB' if value >= 1e9 else f'{value / 1e6:.0f} MB'


def same_place(a, b) -> bool:
    """Whether two paths name the same folder, spelled as the file system compares names."""
    if not a or not b:
        return False
    if os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b)):
        return True
    try:
        return os.path.samefile(a, b)       # macOS compares names without case, and normcase does not
    except OSError:
        return False


def inside(path: Path, folder: Path) -> bool:
    """Whether path is folder or lies within it, also through another name for an existing folder."""
    if Path(os.path.normcase(path)).is_relative_to(os.path.normcase(folder)):
        return True
    # A different spelling on a case-insensitive drive, or a bind mount of the folder.
    for parent in [path, *path.parents]:
        try:
            if parent.exists() and os.path.samefile(parent, folder):
                return True
        except OSError:
            continue
    return False


def same_file_system(a: Path, b: Path) -> bool:
    """Whether a rename can carry a to b. Linux bind mounts share a device but not renames."""
    existing = next(p for p in [b, *b.parents] if p.exists())
    if os.stat(a).st_dev != os.stat(existing).st_dev:
        return False
    try:
        points = mount_points()
    except LibraryError:
        return True         # the rename itself will tell
    def mount(path: Path) -> Path:
        real = Path(os.path.realpath(path))
        return max((p for p in points if real.is_relative_to(p)), key=lambda p: len(p.parts), default=Path('/'))
    return mount(a) == mount(existing)


def is_link(path: Path) -> bool:
    return os.path.islink(path) or getattr(os.path, 'isjunction', lambda path: False)(path)


# Checks


def check_destination(library: Library, destination) -> Path:
    """The new place, or a refusal in plain words."""
    raw = Path(destination).expanduser()
    if not raw.is_absolute():
        raise LibraryError('Choose a full path for the new folder, such as /games/Scuffle.')
    target = Path(os.path.abspath(raw))
    if target.is_symlink():
        raise LibraryError('The new folder is a symbolic link. Choose the folder it points to instead.')
    target = target.resolve()
    source = library.root
    if inside(target, source):
        raise LibraryError('The new folder is inside the installation folder. Choose a folder outside it.')
    if inside(source, target):
        raise LibraryError('The installation folder is inside the new folder. Choose an empty folder elsewhere.')
    try:
        if target.exists():
            if not target.is_dir():
                raise LibraryError('The new place is a file, not a folder.')
            if any(target.iterdir()):
                raise LibraryError('The new folder is not empty. Choose an empty folder, or a new one.')
        elif not target.parent.is_dir():
            raise LibraryError(f'{target.parent} does not exist. Choose a folder in a place that exists.')
    except OSError as error:
        raise LibraryError(f'Scuffle cannot read {target}: {error.strerror}') from None
    writable = target if target.exists() else target.parent
    if not os.access(writable, os.W_OK):
        raise LibraryError(f'Scuffle may not write to {writable}.')
    return target


def refuse_busy(library: Library, has_jobs: Callable[[], bool]) -> None:
    if library.uninstalling():
        raise LibraryError('Wait until the uninstall has finished, then move the folder.')
    if has_jobs():
        raise LibraryError('Finish or remove every download before moving the installation folder.')
    for code in library.damaged():
        raise LibraryError(library.damage(code))        # whether its game runs is unknown
    processes = system.running_executables()
    for code in library.installed():
        if library.running(code, processes):
            raise LibraryError(f'Close {catalog.get(code).label} before moving the installation folder.')


def preview(library: Library, destination) -> dict:
    """What moving to destination takes, for the confirmation, or why it cannot happen."""
    try:
        target = check_destination(library, destination)
        same = same_file_system(library.root, target)
        _, files = survey(library.root)
        free = shutil.disk_usage(target if target.exists() else target.parent).free
    except (LibraryError, OSError) as error:
        return {'destination': str(destination), 'problem': str(error)}
    total = sum(files.values())
    problem = '' if same or free >= total + SPARE else (
        f'The new drive has {size_words(free)} free, but the installation needs {size_words(total + SPARE)} there.')
    return {'destination': str(target), 'same_drive': same, 'size': total, 'free': free, 'problem': problem}


def survey(root: Path) -> tuple[list[str], dict[str, int]]:
    """Every folder and file to move, relative to root, with each file's size.

    Links, junctions, other file systems and special files are refused, as uninstall
    refuses them. A move would copy what they point to, or delete it afterwards.
    """
    root = Path(root)
    device = root.lstat().st_dev
    refuse_mounts(root)
    folders, files = [], {}

    def unreadable(error):
        raise LibraryError(f'Scuffle cannot read {error.filename}, so it does not move the folder.') from error
    for directory, names, filenames in os.walk(root, followlinks=False, onerror=unreadable):
        for name in sorted(names) + sorted(filenames):
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            info = path.lstat()
            if is_link(path):
                raise LibraryError(f'The installation folder holds a link at {relative}. '
                                   'Scuffle does not move links. Remove it, then try again.')
            if info.st_dev != device or os.path.ismount(path):
                raise LibraryError(f'Another drive is mounted at {relative}. Unmount it, then move the folder.')
            if stat.S_ISDIR(info.st_mode):
                folders.append(relative)
            elif not stat.S_ISREG(info.st_mode):
                raise LibraryError(f'{relative} is not a regular file, so Scuffle does not move it.')
            elif relative not in TRANSIENT and not (relative.startswith(f'{STATE_DIR}/') and relative.endswith('-shm')):
                files[relative] = info.st_size
    return sorted(folders), files       # sorted, parents first, the same for any listing order


def refuse_mounts(root: Path) -> None:
    """Refuse a folder with a mount inside. A bind mount shows only in Linux's mount table."""
    try:
        mounted = [p for p in mount_points() if p != root and p.is_relative_to(root)]
    except LibraryError:
        raise LibraryError('Linux mount information is unreadable, so Scuffle cannot check the folder '
                           'and does not move it.') from None
    if mounted:
        raise LibraryError(f'Another file system is mounted at {mounted[0]}. Unmount it, then move the folder.')


# Journal and markers


def read_journal() -> dict | None:
    path = journal_path()
    try:
        if path.is_symlink():
            raise ValueError
        record = json.loads(path.read_text())
        valid = (isinstance(record, dict) and isinstance(record.get('token'), str)
                 and re.fullmatch('[0-9a-f]{32}', record['token'])
                 and all(isinstance(record.get(k), str) and Path(record[k]).is_absolute()
                         for k in ('source', 'destination'))
                 and record.get('mode') in ('rename', 'copy')
                 and record.get('phase') in ('moving', 'copying', 'switched', 'deleting')
                 and isinstance(record.get('created'), bool))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        valid = False
    if not valid:
        raise LibraryError(f'The record of an unfinished move is damaged: {path}. Nothing was changed. '
                           'Delete that file to go on with the installation folder in the settings.')
    return record


def write_journal(record: dict) -> None:
    atomic_json(journal_path(), record)


def drop_journal() -> None:
    path = journal_path()
    path.unlink(missing_ok=True)
    _sweep_temporary(path)
    system.sync_directory(path.parent)


def _sweep_temporary(path: Path) -> None:
    """Remove what an atomic write of path left when a crash cut it short."""
    for stray in path.parent.glob(f'.{path.name}?*'):
        if stray.is_file() and not stray.is_symlink():
            stray.unlink(missing_ok=True)


def read_marker(root: Path) -> dict | None:
    """What the marker of a folder says, or None without one or with a damaged one. One that is
    there but cannot be read now raises, since nothing should be settled without knowing."""
    path = Path(root) / MARKER
    try:
        if is_link(path.parent) or not stat.S_ISREG(os.lstat(path).st_mode):
            return None
        record = json.loads(path.read_text())
    except (FileNotFoundError, NotADirectoryError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def carries(root: Path, token: str) -> bool:
    """Whether a folder carries the marker of the move with token. Raises as read_marker does."""
    return (read_marker(root) or {}).get('token') == token


def marker_token(root: Path) -> str | None:
    """The token of the move a folder belongs to, if it carries one that can be read."""
    try:
        return (read_marker(root) or {}).get('token')
    except OSError:
        return None


def put_marker(root: Path, record: dict) -> None:
    """Mark a folder as part of a move, with the place of its journal, which is this account's own."""
    marker = {key: record[key] for key in ('token', 'source', 'destination')}
    atomic_json(Path(root) / MARKER, marker | {'journal': str(journal_path())})


def clear_marker(root: Path) -> None:
    state = Path(root) / STATE_DIR
    if state.is_dir() and not is_link(state):
        (Path(root) / MARKER).unlink(missing_ok=True)
        _sweep_temporary(Path(root) / MARKER)
        system.sync_directory(state)


def release(root: Path, token: str) -> None:
    """Clear the marker, unless it belongs to another move. One that cannot be read raises, since
    it can be that of another account."""
    if (read_marker(root) or {}).get('token', token) == token:
        clear_marker(root)


def save_root(settings, root: Path) -> None:
    """Point the settings at root. When saving fails, they keep naming the folder the file names."""
    previous, settings.root = settings.root, str(root)
    try:
        settings.save()
    except BaseException:
        settings.root = previous
        raise


# Moving


def move(library: Library, destination, settings, *, progress=None, cancelled=None,
         has_jobs: Callable[[], bool] = lambda: False) -> dict:
    """Move the whole installation to destination and point settings at it.

    Runs on the download worker, with no job in the queue. Cancelling stops a copy
    before the switch and removes what it made. The old folder stays untouched then.
    """
    emit = progress or (lambda event: None)
    cancelled = cancelled or (lambda: False)
    with exclusive():
        record = read_journal()
        if record is not None:
            # An earlier move is settled first. One that cannot be blocks a new one.
            _resolve(record, settings, emit=emit)
            if journal_path().exists():
                raise LibraryError('An earlier move of the installation folder is unfinished. '
                                   'Restart Scuffle to finish it.')
        emit({'stage': 'checking'})
        made = {}
        try:
            with library.locked():
                source = library.root
                target = check_destination(library, destination)
                refuse_busy(library, has_jobs)
                folders, files = survey(source)
                if cancelled():
                    raise Cancelled('Cancelled')
                # A mount point cannot be renamed, or be renamed onto. Its content is copied.
                copy = os.path.ismount(source) or (target.exists() and os.path.ismount(target))
                record = {'token': uuid.uuid4().hex, 'source': str(source), 'destination': str(target),
                          'mode': 'copy' if copy else 'rename', 'phase': 'copying' if copy else 'moving',
                          'created': not target.exists()}
                write_journal(record)
                put_marker(source, record)
            # From here the marker keeps every other operation out. The lock is released, since
            # Windows renames or deletes no folder while a file inside it is open.
            if record['mode'] == 'rename':
                if _rename(source, target):
                    return _finish_rename(record, settings, emit)
                record.update(mode='copy', phase='copying')
                write_journal(record)
            return _copy(record, folders, files, made, settings, emit, cancelled)
        except BaseException as error:
            # Before the switch the move is undone, after it finished. The journal on disk
            # decides, not this copy of it, which a failed write can leave ahead. A refusal
            # wrote none. The next start does the same if this fails too.
            try:
                persisted = read_journal()
                if persisted is not None:
                    # The window tells where files stayed.
                    error.kept = _resolve(persisted, settings, emit=emit, made=made)['kept']
            except (LibraryError, OSError, ValueError):
                pass
            raise


@contextmanager
def exclusive():
    """One move or recovery at a time, also across several Scuffle processes."""
    path = journal_path().with_suffix('.lock')
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as handle:
        try:
            system.lock(handle, blocking=False)
        except system.LockBusy:
            raise LibraryError('Another Scuffle is moving the installation folder.') from None
        try:
            yield
        finally:
            system.unlock(handle)


def _cross_device(error: OSError) -> bool:
    # Windows reports another drive as ERROR_NOT_SAME_DEVICE.
    return error.errno == errno.EXDEV or getattr(error, 'winerror', None) == 17


def _rename(source: Path, target: Path) -> bool:
    """Rename the folder in one step. False when the new place is on another file system."""
    existed = target.exists()
    for attempt in range(5):
        try:
            if existed and system.WINDOWS:
                target.rmdir()      # Windows renames only onto a free name. The folder is empty.
            os.rename(source, target)
        except OSError as error:
            if existed and system.WINDOWS and not target.exists():
                target.mkdir()
            if _cross_device(error):
                return False
            if isinstance(error, PermissionError) and system.WINDOWS and attempt < 4:
                time.sleep(0.25)    # a file Scuffle itself just read can still be open
                continue
            if isinstance(error, PermissionError):
                raise LibraryError('A file in the installation folder is open in another program. '
                                   'Close it, then try again.') from None
            raise
        system.sync_directory(target.parent)
        system.sync_directory(source.parent)
        return True
    return False    # not reached: the last attempt returns or raises


def _finish_rename(record: dict, settings, emit) -> dict:
    source, target = Path(record['source']), Path(record['destination'])
    emit({'stage': 'switching'})
    try:
        save_root(settings, target)
    except OSError as error:
        # The setting still names the old place, so the folder goes back there.
        os.rename(target, source)
        system.sync_directory(source.parent)
        system.sync_directory(target.parent)
        raise LibraryError(f'The settings could not be saved, so the folder stays where it was. '
                           f'{error.strerror or error}') from None
    result = {'moved': True, 'copied': False, 'source': str(source), 'destination': str(target),
              'leftover': '', 'kept': ''}
    return result if _settle_rename(target, record['token']) else result | {'pending': True}


def _settle_rename(target: Path, token: str) -> bool:
    """Open the renamed folder. False when its marker or the journal stays, such as one a virus
    scanner holds open. The folder has moved all the same, and the next start settles the rest."""
    try:
        release(target, token)
        drop_journal()
    except OSError:
        return False
    return True


def _copy(record: dict, folders: list[str], files: dict[str, int], made: dict, settings, emit, cancelled) -> dict:
    """Copy, check and switch. made remembers each folder and file copied, with a hash of
    what was written, so a deletion can tell them from what the user puts there."""
    source, target = Path(record['source']), Path(record['destination'])
    total = sum(files.values())
    free = shutil.disk_usage(target if target.exists() else target.parent).free
    if free < total + SPARE:
        raise LibraryError(f'The new drive has {size_words(free)} free, but the installation needs '
                           f'{size_words(total + SPARE)} there.')
    if record['created']:
        target.mkdir()
        system.sync_directory(target.parent)
    put_marker(target, record)          # first, so recovery knows the copy as its own
    # Again, since another account's start clears a marker whose other folder has none.
    put_marker(source, record)
    done, last = 0, 0.0

    def advance(amount: int) -> None:
        nonlocal done, last
        done += amount
        now = time.monotonic()
        if now - last >= 0.25 or done == total:
            last = now
            emit({'stage': 'copying', 'bytes': done, 'total_bytes': total})
        if cancelled():
            raise Cancelled('Cancelled')

    emit({'stage': 'copying', 'bytes': 0, 'total_bytes': total})
    for folder in folders:
        (target / folder).mkdir(exist_ok=True)
        made[folder] = None
    # The identity last, so an unfinished copy is never taken for an installation.
    identity = f'{STATE_DIR}/identity.json'
    for relative in sorted(files, key=lambda name: name == identity):
        _copy_file(source, target, relative, made, advance)
        if cancelled():
            raise Cancelled('Cancelled')
    for folder in sorted(folders, key=lambda name: -name.count('/')):
        system.sync_directory(target / folder)
    system.sync_directory(target)
    emit({'stage': 'verifying'})
    _verify(source, target, folders, files, cancelled)
    refuse_busy(Library(source), lambda: False)
    if cancelled():
        raise Cancelled('Cancelled')
    # The switch: the journal first, then the setting. From here the copy is the installation.
    emit({'stage': 'switching'})
    record['phase'] = 'switched'
    write_journal(record)
    try:
        save_root(settings, target)
    except OSError as error:
        record['phase'] = 'copying'
        write_journal(record)
        raise LibraryError(f'The settings could not be saved, so the installation stays where it was. '
                           f'{error.strerror or error}') from None
    emit({'stage': 'removing_old'})
    leftover, kept = _delete_old(record, made)
    leftover = _open_new(record, leftover)
    return {'moved': True, 'copied': True, 'source': str(source), 'destination': str(target),
            'leftover': leftover, 'kept': kept}


def _copy_file(source: Path, target: Path, name: str, made: dict, advance) -> None:
    """Copy one file and remember in made what was written, also when it is cut short."""
    # Data is too large to read again for a deletion, so its times have to do.
    written = None if name.startswith('Data/') else hashlib.blake2b()
    with (source / name).open('rb') as reader:
        writer = (target / name).open('xb')         # never over an existing file
        opened = os.fstat(writer.fileno())
        try:
            with writer:
                while chunk := reader.read(CHUNK):
                    writer.write(chunk)
                    if written:
                        written.update(chunk)
                    advance(len(chunk))
                writer.flush()
                os.fsync(writer.fileno())
            shutil.copystat(source / name, target / name, follow_symlinks=False)    # times and permissions, as before
        except OSError:
            with suppress(OSError):         # a full drive can have taken a part of the last chunk
                if written and _holds(source / name, target / name, cut_short=True):
                    made[name] = _digest(target / name)
            raise
        finally:
            if written:
                made.setdefault(name, written.digest())
            else:
                with suppress(OSError):
                    copied = os.lstat(target / name)
                    if os.path.samestat(opened, copied):    # not a file the user put in its place
                        made[name] = _stamp(copied)


def _verify(source: Path, target: Path, folders: list[str], files: dict[str, int], cancelled) -> None:
    """Sizes everywhere, every file whole, but only both ends of a large one in Data. The store
    checks its content itself."""
    if survey(source) != (folders, files):
        raise LibraryError('The installation folder changed while it was copied. Try again.')
    if survey(target) != (folders, files):
        raise LibraryError('The copy is incomplete. Check the new drive, then try again.')
    for relative, size in files.items():
        if cancelled():
            raise Cancelled('Cancelled')
        whole = size <= WHOLE or not relative.startswith('Data/') or relative.endswith('.idx')
        if not _same_bytes(source / relative, target / relative, size, whole):
            raise LibraryError(f'The copy of {relative} differs from the original. Check the new drive, then try again.')
    if (target / STATE_DIR / 'store.sqlite').is_file():
        # The store's own check: it opens, recovers its tails, and the newest object of every
        # segment reads back intact. A copy cut short shows there first.
        try:
            with CascStore(target) as store:
                newest = {}
                for ekey, location in store.iter_entries():
                    if location.offset >= newest.get(location.archive, (b'', -1))[1]:
                        newest[location.archive] = (ekey, location.offset)
                for ekey, _ in newest.values():
                    store.verify(ekey)
        except (StoreError, OSError, KeyError) as error:
            raise LibraryError(f'The copied content failed its check: {error}') from None


def _same_bytes(a: Path, b: Path, size: int, whole: bool) -> bool:
    with a.open('rb') as left, b.open('rb') as right:
        if whole:
            while True:
                chunk = left.read(CHUNK)
                if chunk != right.read(CHUNK):
                    return False
                if not chunk:
                    return True
        for offset in (0, max(0, size - HEAD)):
            left.seek(offset)
            right.seek(offset)
            if left.read(HEAD) != right.read(HEAD):
                return False
        return True


# Recovery


def kept_words(folder: str, destination: str) -> str:
    words = f'Files or folders that may be yours were kept in {folder}.'
    if same_place(folder, destination):
        words += ' Empty that folder or choose another one before you move the installation again.'
    return words


def recover(settings, *, delete: bool = True, progress=None) -> dict | None:
    """Finish or undo an interrupted move from its journal, before the library opens.

    With delete False, only the setting and the markers are settled, which is quick, so the
    window can open the right folder at once. The worker deletes the rest afterwards.
    """
    with exclusive():
        record = read_journal()
        if record is None:
            _clear_stale_marker(settings.root)
            return None
        return _resolve(record, settings, delete=delete, emit=progress or (lambda event: None))


def _clear_stale_marker(root: str) -> None:
    """Open an installation whose marker has no journal, such as one whose drive was away while
    an earlier Scuffle settled its move, or whose journal the user deleted. That deletes nothing,
    since a deletion needs the marker."""
    if root and Library(root).moving() and Library(root).exists() and not _moved_by_another(Path(root)):
        clear_marker(Path(root))


def _moved_by_another(root: Path) -> bool:
    """Whether the marker here belongs to a move of another account, which has its own journal.

    A marker names its journal. One of an earlier Scuffle does not, and then the other folder
    tells: both carry the marker while such a move copies or waits for its recovery. One this
    account may not look into can be the other of them. A missing one does not count: its drive
    can be away, but it is missing just the same after an earlier Scuffle left the marker behind.
    """
    try:
        record = read_marker(root) or {}
    except OSError:
        return True             # a marker is private to the account that wrote it
    if record.get('journal') == str(journal_path()):
        return False            # the journal is gone, so no move goes on with it
    try:
        token, places = record['token'], [Path(record[key]) for key in ('source', 'destination')]
    except (KeyError, TypeError):
        return False            # damaged, so no move goes on with it
    for place in places:
        try:
            if carries(place, token) and not os.path.samestat(os.stat(place / MARKER), os.stat(root / MARKER)):
                return True
        except PermissionError:
            return True
        except OSError:
            pass
    return False


def _resolve(record: dict, settings, *, delete: bool = True, emit=lambda event: None, made: dict | None = None) -> dict:
    source, target, token = Path(record['source']), Path(record['destination']), record['token']
    problem = ''
    if record['mode'] == 'rename':
        # One rename, so the marker shows on which side the folder is.
        if marker_token(target) == token:
            switched = True
        elif marker_token(source) == token:
            switched = False
        elif Library(source).exists():
            drop_journal()          # the marker was never written, or already removed
            return {'recovered': 'nothing', 'source': str(source), 'destination': str(target),
                    'leftover': '', 'kept': ''}
        else:
            # Renamed, and the marker cleared since, such as by the start of another account that
            # uses the new folder. Or nothing is there to tell, see below.
            switched = Library(target).exists()
    else:
        switched = record['phase'] in ('switched', 'deleting') and Library(target).exists()
        if record['phase'] == 'deleting' and not switched:
            # The checked copy is gone. The old folder is no longer whole, so nothing more is deleted.
            problem = (f'The new installation folder {target} is gone, and the old one '
                       f'at {source} is partly removed. Scuffle deletes nothing more. Connect the drive of the '
                       f'new folder, then start Scuffle again. If it is gone for good, delete {journal_path()}.')
        elif switched and record['phase'] == 'switched' and not carries(target, token):
            # Not the copy, which carries the marker until deleting began, but an installation made
            # there since. The old folder is still whole, so the move is undone if it is there.
            switched = not Library(source).exists()
    if not switched and not problem and not Library(source).exists():
        # Its drive is away, perhaps with an empty mount point left. The journal stays, since
        # the marker on that drive locks the installation until this move is settled.
        problem = (f'Neither {source} nor {target} holds the whole installation now. Connect its drive, '
                   f'then start Scuffle again. If it is gone for good, delete {journal_path()}.')
    if problem:
        if not settings.root or not Library(settings.root).exists() or carries(Path(settings.root), token):
            raise LibraryError(problem)
        # The user has another installation by now, perhaps made at one of these places, where
        # this move's would carry its marker. So nothing waits for these two any more. What is
        # left of them may be all there is, so it stays, without a marker that locks it.
        left = [place for place in (source, target) if marker_token(place) == token]
        for place in left:
            clear_marker(place)
        drop_journal()
        return {'recovered': 'nothing', 'source': str(source), 'destination': str(target),
                'leftover': '', 'kept': str(left[0]) if left else ''}
    result = {'recovered': 'finished' if switched else 'undone', 'source': str(source),
              'destination': str(target), 'leftover': '', 'kept': ''}
    if switched:
        # A setting the user pointed elsewhere since is theirs. Only the old place is replaced.
        if not same_place(settings.root, target) and (not settings.root or same_place(settings.root, source)):
            save_root(settings, target)
        if record['mode'] == 'rename':
            return result if _settle_rename(target, token) else result | {'pending': True}
        if not delete:
            return result | {'pending': True}
        emit({'stage': 'removing_old'})
        result['leftover'], result['kept'] = _delete_old(record, made)
        result['leftover'] = _open_new(record, result['leftover'])
        return result
    else:
        # A save that failed late, such as at the sync, can have replaced the file all the same.
        if same_place(settings.root, target) or same_place(settings_module.Settings.load().root, target):
            save_root(settings, source)
        release(source, token)
        try:
            partial = record['mode'] == 'copy' and carries(target, token)
        except OSError:
            partial = True      # it cannot be told now, so _delete_marked leaves it for the next start
        if partial and not delete:
            return result | {'pending': True}
        if partial:
            emit({'stage': 'removing_copy'})
            result['leftover'], result['kept'] = _delete_marked(record, old=False, made=made)
        elif record['mode'] == 'copy' and _marker_debris(target):
            # Interrupted while its marker was written: only that folder and its temporary file.
            for path in _marker_debris(target):
                path.unlink() if path.is_file() else path.rmdir()
            if record['created']:
                _remove_folder(target)
        elif record['created'] and target.is_dir() and not is_link(target) and not any(target.iterdir()):
            target.rmdir()      # made, then interrupted before its marker
        elif not record['created'] and not target.exists() and target.parent.is_dir():
            target.mkdir()      # the user's empty folder, moved out of a Windows rename's way
    if not result['leftover']:
        drop_journal()
    return result


def _marker_debris(target: Path) -> list[Path]:
    """What writing the marker into a new folder leaves when it is cut short, deepest first, or []."""
    state = target / STATE_DIR
    try:
        if is_link(target) or is_link(state) or [p.name for p in target.iterdir()] != [STATE_DIR]:
            return []
        inside = list(state.iterdir())
    except OSError:
        return []
    # atomic_bytes writes '.move.json' plus a random suffix next to the marker, then renames it.
    if not all(p.is_file() and not p.is_symlink() and p.name.startswith('.move.json') for p in inside):
        return []
    return inside + [state]


def _delete_old(record: dict, made: dict | None) -> tuple[str, str]:
    """Delete the old folder after the switch. Returns what _delete_marked does."""
    source, target = Path(record['source']), Path(record['destination'])
    try:
        if os.path.samefile(source, target):
            return '', ''       # linked or mounted to each other since, so this is the only copy
    except OSError:
        pass                    # already deleted. Anything else stops _delete_marked too
    if record['phase'] != 'deleting':
        try:
            # The old folder is still whole, so without the copy, which carries the marker, the
            # next start undoes the move.
            if not Library(target).exists() or Library(source).exists() and not carries(target, record['token']):
                return str(source), ''
            write_journal(record | {'phase': 'deleting'})       # from here the old folder may be partly gone
        except OSError:
            return str(source), ''
        record['phase'] = 'deleting'
    return _delete_marked(record, old=True, made=made)


def _open_new(record: dict, leftover: str) -> str:
    """Open the new folder, which stays closed to other processes while the old one is deleted.
    Returns leftover, or the old folder when this fails.

    What could not be deleted waits for the next start and does not keep the new folder closed.
    Only while the journal still says switched, the marker has to stay, since it alone tells the
    copy from an installation made there later. And one reached through a link the user made
    meanwhile is that of the old folder, which still needs it.
    """
    source, target = Path(record['source']), Path(record['destination'])
    try:
        if not leftover or record['phase'] == 'deleting' and not same_place(source / STATE_DIR, target / STATE_DIR):
            release(target, record['token'])
        if not leftover:
            drop_journal()
    except OSError:
        # Such as its marker held open by a virus scanner. The folder has moved all the same, and
        # the next start settles the rest.
        return leftover or str(source)
    return leftover


def _delete_marked(record: dict, *, old: bool, made: dict | None) -> tuple[str, str]:
    """Delete the old folder, or else the unfinished copy, if it carries this move's marker.

    The marker goes last, and what may be the user's stays, see _Deletion. Returns the folder if
    something could not be deleted, which waits for the next start, or '', and the folder if
    anything stays in it for good, or ''. Whatever fails ends as the first, since the setting
    already names the right folder.
    """
    root, other = Path(record['source']), Path(record['destination'])
    if not old:
        root, other = other, root
    if is_link(root):
        # The user moved the folder away and linked it back, so it is not this move's any more.
        return '', str(root) if os.path.isdir(root) else ''
    try:
        if carries(root, record['token']):
            if not _Deletion(root, other, old=old, made=made).run():
                return str(root), ''
            clear_marker(root)
    except (LibraryError, OSError):
        return str(root), ''
    _remove_folder(root / STATE_DIR)
    if old or record['created']:
        _remove_folder(root)
    return '', str(root) if _holds_anything(root) else ''


def _in_use(root: Path, old: bool) -> bool:
    """Whether a game runs from a folder that is about to be deleted."""
    library = Library(root)
    if old and library.damaged():
        return True         # its game may run. The copy was never an installation, so there it says nothing
    return any(library.running(code) for code in library.installed())


class _Deletion:
    """Deleting the old folder, or else the unfinished copy, but for its marker and what may be the user's.

    A user, a game or an addon manager can use either folder while a copy runs and after a crash.
    So a file goes only if other, the folder that stays, holds its content, or if it still holds
    what this running move copied. made remembers a hash of that and is None after a crash. No
    rule asks which of two files is newer, or trusts a time to show a change, since a restored
    backup or another clock makes times lie. A folder goes when it is empty and other has it too, or
    this move made it.

    Data is too large to compare. The old folder's goes whole, since the game writes there and the
    user does not, but only while other has game data of its own. After a crash the copy's goes
    where the old folder has that name.
    """

    def __init__(self, root: Path, other: Path, *, old: bool, made: dict | None):
        self.root, self.other, self.old, self.made = root, other, old, made
        self.installation = other / STATE_DIR / 'identity.json'
        # While the move runs, the copy carries its marker. After a crash it may be open already.
        self.marked = old and made is not None or _is_kind(other / MARKER, stat.S_IFREG)
        names, files = survey(root)             # no links or mounts crept in since
        self.folders = ['', *(name for name in names if name.split('/')[0] != STATE_DIR)]     # parents first
        self.files: dict[str, list[str]] = {}
        for name in files:
            if not name.startswith(f'{STATE_DIR}/'):
                self.files.setdefault(name.rpartition('/')[0], []).append(name)
        self.data = {name: _stamp(os.lstat(root / name)) for name in files if name.startswith('Data/')}
        self.device = os.lstat(root).st_dev
        self.own = {_identity(root / name) for name in ['', *names]}

    def run(self) -> bool:
        """False when something that should go is still there."""
        if _in_use(self.root, self.old):
            return False                # started from it after all. The next start tries again
        done = True
        for folder in reversed(self.folders):
            self.check(folder)
            try:
                done = self.empty(folder) and done
            except (FileNotFoundError, NotADirectoryError):
                pass                    # the user removed it
            except OSError:
                done = False
        if not done:
            return False
        self.check(STATE_DIR)
        return _empty_state(self.root / STATE_DIR)

    def check(self, folder: str) -> None:
        """Stop everything once the installation that stays is gone, or folder leads elsewhere."""
        self.check_other()
        refuse_mounts(self.root)
        self.check_path(folder)

    def check_path(self, folder: str) -> None:
        path = Path(folder)
        for part in [path, *path.parents]:
            try:
                device = os.lstat(self.root / part).st_dev
            except (FileNotFoundError, NotADirectoryError):
                continue                # the user removed it
            if device != self.device or is_link(self.root / part):
                raise LibraryError(f'{self.root / part} leads to another folder now.')

    def check_other(self) -> None:
        """The user can delete the folder that stays, or replace it by a link to this one or by a
        new installation, which has no marker."""
        if not _is_kind(self.installation, stat.S_IFREG) \
                or self.marked and not _is_kind(self.other / MARKER, stat.S_IFREG) \
                or self.own & {_identity(self.other), _identity(self.installation.parent)}:
            raise LibraryError(f'{self.other} is no installation of its own any more.')

    def empty(self, folder: str) -> bool:
        """Delete what may go in folder, and then folder itself. False when that fails."""
        if self.leads_back(folder):
            return True
        path = self.root / folder
        # Not in one all(), which would stop at the first file that cannot be deleted.
        done = [self.delete_file(name) for name in self.files.get(folder, ())]
        if folder and not os.listdir(path) and self.folder_goes(folder) and not self.leads_back(folder):
            self.check_path(folder)
            done.append(_remove(os.rmdir, path))
        else:
            system.sync_directory(path)     # what arrived meanwhile stays, and its folder with it
        return all(done)

    def leads_back(self, folder: str) -> bool:
        """Whether other has folder only as a link or mount of the user into this one."""
        try:
            return _identity(self.other / folder) in self.own
        except OSError:
            return False

    def replaced(self, name: str) -> bool:
        """Whether name is old game data and other has its own. Asked for each file, since the
        user can delete that meanwhile."""
        return self.old and name.split('/')[0] == 'Data' and self.other_has_game_data()

    def other_has_game_data(self) -> bool:
        for folder in ('Data', 'Data/data'):
            if is_link(self.other / folder) or self.leads_back(folder):
                return False
        try:
            return any(re.fullmatch(r'data\.\d+', name) and _is_kind(self.other / 'Data/data' / name, stat.S_IFREG)
                       for name in os.listdir(self.other / 'Data/data'))
        except (FileNotFoundError, NotADirectoryError):
            return False

    def delete_file(self, name: str) -> bool:
        path, folder = self.root / name, name.rpartition('/')[0]
        try:
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode):
                return True             # the user's, such as a link in the place of the file
            stamp = _stamp(info)
            if self.file_goes(name, stamp):
                # For each file too, since one folder can take long.
                self.check_other()
                self.check_path(folder)
                # The second look comes last, for a change while the contents were compared and until here.
                return self.leads_back(folder) or _stamp(os.lstat(path)) != stamp or _remove(os.unlink, path)
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError:
            return False                # unreadable, so nothing tells whether it may go
        return True

    def file_goes(self, name: str, stamp: tuple) -> bool:
        crashed = self.made is None
        if _is_kind(self.other / name, stat.S_IFLNK):
            return False        # the user's, and it can lead to this very file
        if name in self.data and (self.old or crashed):
            # A file that changed since this deletion began is compared like any other.
            if stamp == self.data[name] and (
                    self.replaced(name) or not self.old and _is_kind(self.other / name, stat.S_IFREG)):
                return True
        elif not crashed and self.as_copied(name, stamp) and (
                not self.old or _is_kind(self.other / name, stat.S_IFREG)):     # the copy is still there
            return True
        return _holds(self.other / name, self.root / name, cut_short=crashed and not self.old)

    def as_copied(self, name: str, stamp: tuple) -> bool:
        """Whether a file still holds what this move read and wrote. Times do not tell, since
        Windows and FAT drives keep none of the last change that a program cannot set back."""
        copied = self.made.get(name)
        return copied is not None and copied == (
            stamp if name.startswith('Data/') else _digest(self.root / name))

    def folder_goes(self, name: str) -> bool:
        return name in (self.made or ()) or self.replaced(name) or _is_kind(self.other / name, stat.S_IFDIR)


def _digest(path: Path) -> bytes:
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'blake2b').digest()


def _stamp(info: os.stat_result) -> tuple[int, int, int]:
    """Equal only while nobody wrote to a file. Never compared by which is newer."""
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _identity(folder: Path) -> tuple[int, int]:
    info = os.stat(folder)
    return info.st_dev, info.st_ino


def _is_kind(path: Path, kind: int) -> bool:
    try:
        return stat.S_IFMT(os.lstat(path).st_mode) == kind
    except (FileNotFoundError, NotADirectoryError):
        return False


def _holds(whole: Path, part: Path, *, cut_short: bool) -> bool:
    """Whether whole is another file with the content of part, or one that begins with it if part
    may be cut short."""
    try:
        there, here = os.lstat(whole), os.lstat(part)
    except (FileNotFoundError, NotADirectoryError):
        return False
    if not stat.S_ISREG(there.st_mode) or not stat.S_ISREG(here.st_mode) or os.path.samestat(there, here):
        return False
    if there.st_size < here.st_size or there.st_size != here.st_size and not cut_short:
        return False
    with whole.open('rb') as left, part.open('rb') as right:
        while chunk := right.read(HEAD):
            if left.read(len(chunk)) != chunk:
                return False
        return cut_short or not left.read(1)


def _remove(delete, path: Path) -> bool:
    """Delete one entry. False when that fails."""
    try:
        try:
            delete(path)
        except PermissionError:
            force_delete(delete, path)
    except FileNotFoundError:
        pass
    except OSError:
        return False
    return True


def _empty_state(state: Path) -> bool:
    """Delete Scuffle's own state but for the marker. False when more stays."""
    done = all(remove_tree(path) if path.is_dir() else _remove(os.unlink, path)
               for path in list(state.iterdir()) if path.name != 'move.json')
    system.sync_directory(state)
    return done


def _remove_folder(path: Path) -> None:
    if is_link(path):
        return      # Windows would remove a junction as if it were a folder
    try:
        path.rmdir()
        system.sync_directory(path.parent)
    except OSError:
        pass        # a mount point, or something the user put there since


def _holds_anything(folder: Path) -> bool:
    try:
        return os.path.isdir(folder) and any(folder.iterdir())
    except OSError:
        return True     # it cannot be listed, so the user gets its name
