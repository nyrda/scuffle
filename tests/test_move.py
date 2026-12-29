"""Moving the installation folder, with real folders, a real store and real crashes.

A second file system is simulated where it matters: the rename of the installation
folder fails with EXDEV, as it does between drives, so the move copies instead.
"""
import errno
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading

import pytest

from test_library import FixtureCDN, SyntheticBuild, run_build

from scuffle import move, settings as settings_module
from scuffle.library import Cancelled, Library, LibraryError, Updater
from scuffle.ngdp.store import StoreError
from scuffle.settings import Settings

SRC = Path(__file__).resolve().parents[1] / 'src'


@pytest.fixture
def installed(tmp_path):
    """Two installed clients that share content, with the setting pointing at them."""
    root = tmp_path / 'drive-a' / 'Scuffle'
    forever = SyntheticBuild()
    retail = SyntheticBuild('0.0.2.2', changed=b'retail only', product='wow', folder='_retail_')
    run_build(root, FixtureCDN(forever, tmp_path / 'forever-cache'))
    run_build(root, FixtureCDN(retail, tmp_path / 'retail-cache'), product='wow')
    (root / '_retail_/WTF/account.wtf').write_bytes(b'personal settings')
    settings = Settings(root=str(root))
    settings.save()
    return root, settings, {'wowf': forever, 'wow': retail}


def tree(root: Path) -> dict:
    """Every file's bytes, without the locks a library recreates."""
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob('*'))
            if p.is_file() and p.name not in {'library.lock', 'store.lock'} and not p.name.endswith('-shm')}


def complete(root: Path, builds: dict, scratch: Path) -> bool:
    """Whether root is a whole installation: both clients verify. Checked on a copy, so a
    partial folder is never written to by the check itself."""
    if not (root / '.scuffle/identity.json').is_file():
        return False
    probe = scratch / f'probe-{len(list(scratch.glob("probe-*")))}'
    shutil.copytree(root, probe)
    (probe / move.MARKER).unlink(missing_ok=True)
    library = Library(probe)
    if library.installed() != sorted(builds):
        return False
    for code, build in builds.items():
        try:
            # A store cut short, such as one half deleted, does not even open.
            updater = Updater(library, code, FixtureCDN(build, scratch / 'verify-cache'))
        except (StoreError, OSError, LibraryError):
            return False
        try:
            if not updater.verify()['ok']:
                return False
        finally:
            updater.close()
    return True


def across_drives(monkeypatch, source: Path):
    """Renaming the installation folder fails as it does between two drives."""
    original = os.rename

    def rename(a, b, *args, **kwargs):
        if Path(a) == source:
            raise OSError(errno.EXDEV, 'Invalid cross-device link')
        return original(a, b, *args, **kwargs)
    monkeypatch.setattr(move.os, 'rename', rename)


def assert_moved(source, target, settings, builds, scratch):
    assert not source.exists()
    assert Settings.load().root == settings.root == str(target)
    assert complete(target, builds, scratch)
    assert not move.journal_path().exists() and not (target / move.MARKER).exists()
    with Library(target).locked():          # an ordinary installation again
        pass


@pytest.mark.parametrize('drives', ['same', 'other'])
@pytest.mark.parametrize('destination', ['new', 'empty'])
def test_move_carries_every_client_to_the_new_folder(installed, tmp_path, monkeypatch, drives, destination):
    source, settings, builds = installed
    before = tree(source)
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    if destination == 'empty':
        target.mkdir()
    if drives == 'other':
        across_drives(monkeypatch, source)
    closed = []

    def removing(event):
        # While the old folder goes, the new one stays closed to other processes' jobs.
        if event['stage'] == 'removing_old':
            with pytest.raises(LibraryError, match='being moved'):
                with Library(target).locked():
                    pass
            closed.append(True)
    result = move.move(Library(source), target, settings, progress=removing)
    assert result['moved'] and result['copied'] == (drives == 'other') and not result['leftover']
    assert closed == ([True] if drives == 'other' else [])
    assert_moved(source, target, settings, builds, tmp_path)
    after = tree(target)
    # The copy's check opens the copied catalogue, which may rewrite its pages but not its rows.
    assert set(after) == set(before)
    assert {k: v for k, v in after.items() if 'sqlite' not in k} == {k: v for k, v in before.items() if 'sqlite' not in k}
    assert (target / '_retail_/WTF/account.wtf').read_bytes() == b'personal settings'


def test_a_copy_that_lost_bytes_on_the_new_drive_is_never_switched_to(installed, tmp_path, monkeypatch):
    source, settings, builds = installed
    before = tree(source)
    across_drives(monkeypatch, source)
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    copied, fsync, damaged = target / '_retail_/Wow.exe', os.fsync, []

    def flaky_drive(handle):
        # The new drive loses the end of a file while it takes it, as a failing disk can.
        if not damaged and copied.exists() and os.path.samestat(os.fstat(handle), copied.stat()):
            os.lseek(handle, -1, os.SEEK_END)
            os.write(handle, b'?')
            damaged.append(copied)
        fsync(handle)
    monkeypatch.setattr(move.os, 'fsync', flaky_drive)
    with pytest.raises(LibraryError, match='differs from the original') as failure:
        move.move(Library(source), target, settings)
    # Nothing tells the damaged file from one the user wrote there meanwhile.
    assert damaged and failure.value.kept == str(target) and list(tree(target)) == ['_retail_/Wow.exe']
    assert tree(source) == before and Settings.load().root == str(source)
    assert not move.journal_path().exists()


@pytest.mark.skipif(sys.platform == 'win32' or os.geteuid() == 0, reason='needs a folder this user cannot write')
def test_a_switch_the_journal_could_not_record_is_undone(installed, tmp_path, monkeypatch):
    source, settings, builds = installed
    across_drives(monkeypatch, source)
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    data = move.journal_path().parent

    def full_data_folder(event):
        if event['stage'] == 'verifying':
            data.chmod(0o500)       # the journal cannot record the switch now
    try:
        with pytest.raises(OSError):
            move.move(Library(source), target, settings, progress=full_data_folder)
        assert settings.root == Settings.load().root == str(source)
        assert complete(source, builds, tmp_path)
    finally:
        data.chmod(0o700)
    move.recover(settings)
    assert settings.root == str(source) and complete(source, builds, tmp_path) and not target.exists()


def refusal(case, source, target, monkeypatch):
    """Arrange one reason a move must not start. Returns has_jobs for the move."""
    if case == 'running':
        monkeypatch.setattr(move.system, 'running_executables', lambda *a: [
            (1, str(source / '_retail_/Wow.exe'), str(source / '_retail_'))])
    elif case == 'job':
        return lambda: True
    elif case == 'not_empty':
        target.mkdir()
        (target / 'notes.txt').write_text('mine')
    elif case == 'file':
        target.write_text('a file')
    elif case == 'inside':
        return 'inside'
    elif case == 'link':
        (source / '_retail_/INTERFACE/elsewhere').symlink_to(target.parent, target_is_directory=True)
    elif case == 'mount':
        mounted = source / '_retail_/Screenshots'
        mounted.mkdir()
        monkeypatch.setattr(move, 'mount_points', lambda: [Path('/'), mounted.resolve()])
    elif case == 'space':
        across_drives(monkeypatch, source)
        monkeypatch.setattr(move.shutil, 'disk_usage', lambda path: shutil._ntuple_diskusage(10**12, 10**12, 1000))
    elif case == 'no_parent':
        return 'no_parent'
    return lambda: False


@pytest.mark.parametrize('case, words', [
    ('running', 'Close World of Warcraft'), ('job', 'Finish or remove every download'),
    ('not_empty', 'not empty'), ('file', 'a file, not a folder'),
    ('inside', 'inside the installation folder'), ('link', 'link at _retail_/INTERFACE/elsewhere'),
    ('mount', 'mounted at'), ('space', 'free, but the installation needs'), ('no_parent', 'does not exist')])
def test_move_refuses_in_plain_words_and_changes_nothing(installed, tmp_path, monkeypatch, case, words):
    source, settings, builds = installed
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    has_jobs = refusal(case, source, target, monkeypatch)
    if has_jobs == 'inside':
        target, has_jobs = source / '_retail_' / 'Moved', lambda: False
    elif has_jobs == 'no_parent':
        target, has_jobs = tmp_path / 'missing' / 'Games', lambda: False
    before, outside = tree(source), sorted(target.parent.rglob('*')) if target.parent.exists() else []
    with pytest.raises(LibraryError, match=words):
        move.move(Library(source), target, settings, has_jobs=has_jobs)
    assert tree(source) == before
    assert Settings.load().root == settings.root == str(source)
    assert not move.journal_path().exists() and not (source / move.MARKER).exists()
    if target.parent.exists():
        assert sorted(target.parent.rglob('*')) == outside


def test_nothing_starts_during_a_move_and_cancel_leaves_the_source_as_it_was(installed, tmp_path, monkeypatch):
    from scuffle.downloads import DONE, DownloadManager
    from scuffle.launch import Launcher, LaunchError
    source, settings, builds = installed
    def stamps():
        # Files only: the marker comes and goes in .scuffle, so that folder's own time changes.
        return {p: p.stat().st_mtime_ns for p in source.rglob('*')
                if p.is_file() and p.name not in {'library.lock', 'store.lock'}}
    before = stamps()
    before_bytes = tree(source)
    across_drives(monkeypatch, source)
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    manager = DownloadManager(settings, Library(source))
    copying, release = threading.Event(), threading.Event()

    def hold(task):
        # Listeners run on the worker, so this keeps the move in the middle of its copy.
        on_worker = threading.current_thread().name == 'scuffle-downloads'
        if on_worker and task.stage == 'copying' and task.done_bytes and not release.is_set():
            copying.set()
            release.wait(10)
    manager.move_listeners.append(hold)
    try:
        task = manager.start_move(str(target))
        assert copying.wait(10)
        with pytest.raises(LibraryError, match='moved'):
            manager.enqueue('wowf', 'verify')
        with pytest.raises(LibraryError, match='being moved'):
            with Library(source).locked():
                pass
        launcher = Launcher(settings, Library(source), runtime=object(), vault=object())
        with pytest.raises(LaunchError, match='being moved'):
            launcher.play('wow', lambda url: b'')
        manager.cancel_move()
        release.set()
        for _ in range(500):
            if not task.active:
                break
            threading.Event().wait(0.02)
        assert task.status == DONE and task.result == {'cancelled': True}
    finally:
        release.set()
        manager.shutdown()
        manager._worker.join(5)
    assert not target.exists()
    assert tree(source) == before_bytes
    assert stamps() == before
    assert Settings.load().root == str(source) and not move.journal_path().exists()
    with Library(source).locked():
        pass


def crashing_move(crash_at: int, drives: str, source: Path, target: Path, folders: dict | None = None) -> None:
    """Move, dying like a power loss at the crash_at-th file operation. Runs in a child process."""
    for name, folder in (folders or {}).items():
        setattr(settings_module, name, lambda folder=folder: Path(folder))
    count = 0

    def crashing(original):
        def call(*args, **kwargs):
            nonlocal count
            count += 1
            if count == crash_at:
                os._exit(70)            # nothing after this runs, no cleanup either
            return original(*args, **kwargs)
        return call
    rename = os.rename

    def cross(a, b, *args, **kwargs):
        if drives == 'other' and Path(a) == source:
            raise OSError(errno.EXDEV, 'Invalid cross-device link')
        return rename(a, b, *args, **kwargs)
    os.rename = crashing(cross)
    for name in ('replace', 'rmdir', 'unlink', 'mkdir'):
        setattr(os, name, crashing(getattr(os, name)))
    shutil.copystat = crashing(shutil.copystat)     # after each copied file
    settings = Settings.load()
    move.move(Library(settings.root), target, settings)


def crash(step: int, drives: str, source: Path, target: Path) -> bool:
    """Run the move in a new process that dies at step. True when it got to the end instead."""
    if hasattr(os, 'fork'):
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', DeprecationWarning)     # the child never returns to pytest
            pid = os.fork()
        if pid == 0:
            try:
                crashing_move(step, drives, source, target)
                os._exit(0)
            except BaseException:
                os._exit(1)
        code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
    else:
        # A new process, unlike a fork, does not inherit folders a test patched, so they go along.
        folders = {name: str(getattr(settings_module, name)()) for name in ('config_dir', 'data_dir', 'cache_dir')}
        code = subprocess.run([sys.executable, '-c', 'import json, sys, test_move; from pathlib import Path; '
                               'test_move.crashing_move(int(sys.argv[1]), sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4]), '
                               'json.loads(sys.argv[5]))',
                               str(step), drives, str(source), str(target), json.dumps(folders)], timeout=60,
                              env=os.environ | {'PYTHONPATH': os.pathsep.join([str(SRC), str(Path(__file__).parent)])}).returncode
    assert code in (0, 70), f'the move failed at step {step} instead of crashing'
    return code == 0


@pytest.fixture
def scratch(tmp_path):
    """A folder in memory where Linux has one. Every step syncs dozens of files, which a disk makes slow."""
    if not Path('/dev/shm').is_dir():
        yield tmp_path
        return
    import tempfile
    folder = Path(tempfile.mkdtemp(prefix='scuffle-move-', dir='/dev/shm'))
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


@pytest.mark.parametrize('drives', ['same', 'other'])
def test_a_crash_at_any_step_leaves_one_complete_folder_and_recovery_settles_it(scratch, monkeypatch, drives):
    """Kills the move at every rename, write, copy and deletion in turn, then starts again."""
    tmp_path = scratch
    for name in ('XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME'):
        monkeypatch.setenv(name, str(tmp_path / 'home' / name.lower()))
    # No game runs here. Listing every process of the machine at each step costs most of the time.
    monkeypatch.setattr(move.system, 'running_executables', lambda *names: [])
    source = tmp_path / 'drive-a' / 'Scuffle'
    builds = {'wowf': SyntheticBuild()}
    run_build(source, FixtureCDN(builds['wowf'], tmp_path / 'cache'))
    Settings(root=str(source)).save()
    pristine = tmp_path / 'pristine'
    shutil.copytree(source, pristine)
    settings_file = Settings.path().read_bytes()
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    finished, step, seen = False, 0, set()
    while not finished:
        step += 1
        finished = crash(step, drives, source, target)
        # At the moment of the crash, one whole installation exists.
        whole = [root for root in (source, target) if complete(root, builds, tmp_path)]
        assert whole, step
        if drives == 'other' and source not in whole:
            # Deleting the old folder begins only once the setting names the checked copy.
            assert target in whole and Settings.load().root == str(target), step
        settings = Settings.load()
        result = move.recover(settings)          # what the next start does
        root = Path(settings.root)
        assert root in whole and Settings.load().root == settings.root, step
        assert not move.journal_path().exists() and not (root / move.MARKER).exists(), step
        assert not (target if root == source else source).exists(), step
        with Library(root).locked():
            pass
        seen.add(result and result['recovered'])
        # The next step starts from the original installation again.
        shutil.rmtree(root)
        shutil.copytree(pristine, source)
        Settings.path().write_bytes(settings_file)
        for probe in tmp_path.glob('probe-*'):
            shutil.rmtree(probe)
        assert step < 400
    # Both ways out were taken: crashes before the switch undo the move, after it finish it.
    assert {'undone', 'finished'} <= seen, seen


def test_recovery_never_deletes_a_folder_the_move_did_not_make(scratch, monkeypatch):
    """After a crash mid-copy the user replaces the new folder with their own. It stays."""
    for name in ('XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME'):
        monkeypatch.setenv(name, str(scratch / 'home' / name.lower()))
    monkeypatch.setattr(move.system, 'running_executables', lambda *names: [])
    source, target = scratch / 'drive-a' / 'Scuffle', scratch / 'drive-b' / 'Games'
    build = SyntheticBuild()
    run_build(source, FixtureCDN(build, scratch / 'cache'))
    Settings(root=str(source)).save()
    target.parent.mkdir()
    assert not crash(40, 'other', source, target)       # in the middle of the copy
    assert (target / move.MARKER).is_file()
    shutil.rmtree(target)
    target.mkdir()
    (target / 'mine.txt').write_text('the user\'s own file')
    settings = Settings.load()
    assert move.recover(settings)['recovered'] == 'undone'
    assert (target / 'mine.txt').read_text() == 'the user\'s own file'
    assert settings.root == str(source) and complete(source, {'wowf': build}, scratch)
    assert not move.journal_path().exists()


CRASH_STEPS = {}        # where a phase was found before, since each try is a process of its own on Windows


def crash_in_phase(scratch, monkeypatch, phase, holding=''):
    """A real installation whose move to another drive died with its journal in phase, and with
    the file holding in the new folder."""
    for name in ('XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME'):
        monkeypatch.setenv(name, str(scratch / 'home' / name.lower()))
    monkeypatch.setattr(move.system, 'running_executables', lambda *names: [])
    source, target = scratch / 'drive-a' / 'Scuffle', scratch / 'drive-b' / 'Games'
    builds = {'wowf': SyntheticBuild()}
    run_build(source, FixtureCDN(builds['wowf'], scratch / 'cache'))
    Settings(root=str(source)).save()
    target.parent.mkdir()
    pristine, settings_file = scratch / 'pristine', Settings.path().read_bytes()
    shutil.copytree(source, pristine)
    for step in range(CRASH_STEPS.get((phase, holding), 1), 400):
        assert not crash(step, 'other', source, target)
        if move.journal_path().is_file() and json.loads(move.journal_path().read_text())['phase'] == phase \
                and (not holding or (target / holding).exists()):
            CRASH_STEPS[phase, holding] = step
            return source, target, builds
        move.recover(Settings.load())
        for root in (source, target):
            shutil.rmtree(root, ignore_errors=True)
        shutil.copytree(pristine, source)
        Settings.path().write_bytes(settings_file)
    raise AssertionError(f'the move never reached {phase}')


@pytest.mark.parametrize('phase', ['switched', 'deleting'])
def test_recovery_keeps_the_old_folder_when_the_new_one_vanished_after_a_crash(scratch, monkeypatch, phase):
    """The copy was checked and switched to, then the user deleted it before Scuffle started again."""
    source, target, builds = crash_in_phase(scratch, monkeypatch, phase)
    shutil.rmtree(target)
    left = tree(source)
    settings = Settings.load()
    if phase == 'switched':
        # Nothing was deleted yet, so the old folder is whole and the move is undone.
        assert move.recover(settings)['recovered'] == 'undone'
        assert settings.root == Settings.load().root == str(source)
        assert complete(source, builds, scratch) and not move.journal_path().exists()
    else:
        with pytest.raises(LibraryError, match='deletes nothing more'):
            move.recover(settings)
        assert move.journal_path().exists()
        assert tree(source) == left         # what is left of the old folder stays


@pytest.mark.skipif(sys.platform == 'win32' or os.geteuid() == 0, reason='needs a folder this user cannot write')
def test_recovery_deletes_nothing_while_the_setting_cannot_be_saved(scratch, monkeypatch):
    """As the window and then the worker recover, with a settings folder that refuses writes."""
    source, target, builds = crash_in_phase(scratch, monkeypatch, 'switched')
    settings = Settings.load()
    Settings.path().parent.chmod(0o500)
    try:
        for delete in (False, True):
            with pytest.raises(OSError):
                move.recover(settings, delete=delete)
            # The object goes on naming what the file names, so a retry saves again first.
            assert settings.root == Settings.load().root == str(source)
            assert complete(source, builds, scratch) and move.journal_path().exists()
    finally:
        Settings.path().parent.chmod(0o700)
    assert move.recover(settings)['recovered'] == 'finished'
    assert Settings.load().root == str(target) and not source.exists()


@pytest.mark.parametrize('ends', ['cancelled', 'incomplete', 'same_name'])
def test_files_put_into_the_new_folder_stay_when_the_copy_is_undone(installed, tmp_path, monkeypatch, ends):
    """The user drops files into the new folder while the copy runs. Only the copy goes again."""
    from scuffle.downloads import DownloadManager
    source, settings, builds = installed
    before = tree(source)
    across_drives(monkeypatch, source)
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    mine = {'notes.txt': b'my own notes', '_retail_/WTF/other.wtf': b'more of mine'}
    if ends == 'same_name':
        mine['_retail_/WTF/account.wtf'] = b'personal settings, but newer'
    manager = DownloadManager(settings, Library(source))

    def drop(task):
        if task.stage == 'copying' and not (target / 'notes.txt').exists():
            for name, content in mine.items():
                (target / name).parent.mkdir(parents=True, exist_ok=True)
                (target / name).write_bytes(content)
        elif task.stage == 'copying' and task.done_bytes and ends == 'cancelled':
            manager.cancel_move()       # in the middle of a file
    manager.move_listeners.append(drop)
    try:
        task = manager.start_move(str(target))
        for _ in range(500):
            if not task.active:
                break
            threading.Event().wait(0.02)
    finally:
        manager.shutdown()
        manager._worker.join(5)
    assert not task.active and not task.result.get('moved')
    assert tree(target) == mine and not (target / '.scuffle').exists()
    assert task.result['kept'] == str(target)
    assert tree(source) == before and Settings.load().root == str(source)
    assert not move.journal_path().exists()


def rewrite(path: Path, content: bytes) -> None:
    """Change a file but keep its date, as an archive or a restored backup does."""
    times = path.stat()
    path.write_bytes(content)
    os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))


@pytest.mark.parametrize('phase', ['switched', 'deleting'])
def test_recovery_keeps_what_the_user_changed_in_the_old_folder(scratch, monkeypatch, phase):
    """The game or an addon manager ran from the old folder after the crash."""
    old = 1_600_000_000
    before = scratch / 'downloads'      # made before the move, and moved in as whole folders after it
    for name in ('Mod/mod.lua', 'WTF/Config.wtf'):
        (before / name).parent.mkdir(parents=True)
        (before / name).write_text('from elsewhere')
        os.utime(before / name, (old, old))
    source, target, builds = crash_in_phase(scratch, monkeypatch, phase)
    game = source / '_forever_'
    (game / 'Screenshots').mkdir()
    (game / 'Screenshots/new.jpg').write_text('a picture')
    shutil.rmtree(game / 'WTF')
    os.rename(before / 'WTF', game / 'WTF')
    os.rename(before / 'Mod', game / 'INTERFACE/Mod')
    (game / 'Empty').mkdir()
    restored = (source / '.build.info').read_bytes()[::-1]
    (source / '.build.info').write_bytes(restored)      # a backup of the same size with its older date
    os.utime(source / '.build.info', (old, old))
    (target / '.build.info').write_bytes(b'updated since')
    changed, shortened = (game / 'Wow.exe').read_bytes()[::-1], (game / '.flavor.info').read_bytes()[:-3]
    rewrite(game / 'Wow.exe', changed)          # as large and as old as the one in the new folder
    rewrite(game / '.flavor.info', shortened)
    result = move.recover(Settings.load())
    assert tree(source) == {'.build.info': restored, '_forever_/Screenshots/new.jpg': b'a picture',
                            '_forever_/Wow.exe': changed, '_forever_/.flavor.info': shortened,
                            '_forever_/WTF/Config.wtf': b'from elsewhere',
                            '_forever_/INTERFACE/Mod/mod.lua': b'from elsewhere'}
    assert (game / 'Empty').is_dir()
    assert result['recovered'] == 'finished' and result['kept'] == str(source) and not result['leftover']
    assert Settings.load().root == str(target) and not move.journal_path().exists()
    with Library(target).locked():
        pass


def test_an_old_folder_deleted_in_part_goes_but_for_what_differs_since(installed, tmp_path, monkeypatch):
    """Another program held two files open. The game then ran from the new folder until the next start."""
    source, settings, builds = installed
    across_drives(monkeypatch, source)
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    unlink = os.unlink

    def held(path, *args, **kwargs):
        if Path(path).name in ('Wow.exe', 'account.wtf'):
            raise PermissionError(errno.EACCES, 'open in another program', str(path))
        unlink(path, *args, **kwargs)
    monkeypatch.setattr(move.os, 'unlink', held)
    result = move.move(Library(source), target, settings)
    assert result['leftover'] == str(source) and move.journal_path().exists()
    monkeypatch.setattr(move.os, 'unlink', unlink)
    old = (source / '_retail_/Wow.exe').read_bytes()
    assert (source / '_retail_/WTF/account.wtf').is_file() and not (source / '_forever_/WTF').exists()
    (target / '_retail_/Wow.exe').write_bytes(b'updated since')
    os.utime(source / '_retail_/WTF/account.wtf')       # its time says nothing, its content does
    result = move.recover(settings)
    # Nothing tells an old version from one the user put there, so it stays and is reported.
    assert tree(source) == {'_retail_/Wow.exe': old}
    assert not result['leftover'] and result['kept'] == str(source)
    assert not move.journal_path().exists()


@pytest.mark.parametrize('folder', ['old', 'new'])
def test_what_arrives_while_a_folder_is_deleted_stays(installed, tmp_path, monkeypatch, folder):
    source, settings, builds = installed
    across_drives(monkeypatch, source)
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    going = source if folder == 'old' else target
    mine = {'notes.txt': b'mine', '_retail_/Screenshots/1.jpg': b'a picture', 'Data/data/mine.zip': b'zipped',
            '.build.info': b'written again', 'Data/data/data.000': b'written again too'}
    unlink, deleted = os.unlink, []

    def deleting(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if Path(path).is_relative_to(going) and Path(path).name == 'Wow.exe' and not deleted:
            deleted.append(path)
            for name, content in mine.items():
                (going / name).parent.mkdir(parents=True, exist_ok=True)
                (going / name).write_bytes(content)
    monkeypatch.setattr(move.os, 'unlink', deleting)

    def cancel(event):
        if event['stage'] == 'verifying' and folder == 'new':
            (target / 'My folder').mkdir()
            raise Cancelled('Cancelled')
    if folder == 'old':
        result = move.move(Library(source), target, settings)
        assert not result['leftover'] and result['kept'] == str(source)
    else:
        with pytest.raises(Cancelled) as stopped:
            move.move(Library(source), target, settings, progress=cancel)
        assert stopped.value.kept == str(target) and (target / 'My folder').is_dir()
    assert deleted and tree(going) == mine and not (going / '.scuffle').exists()
    assert not move.journal_path().exists() and complete(target if folder == 'old' else source, builds, tmp_path)


def test_a_large_file_damaged_in_its_middle_is_noticed_before_the_switch(installed, tmp_path, monkeypatch):
    source, settings, builds = installed
    across_drives(monkeypatch, source)
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    name = '_retail_/Screenshots/raid.tga'
    (source / name).parent.mkdir(exist_ok=True)
    (source / name).write_bytes(bytes(6 << 20))

    def damage(event):
        if event['stage'] == 'verifying':
            with (target / name).open('r+b') as copy:
                copy.seek(3 << 20)
                copy.write(b'?')
    with pytest.raises(LibraryError, match='differs from the original'):
        move.move(Library(source), target, settings, progress=damage)
    assert (source / name).read_bytes() == bytes(6 << 20) and settings.root == str(source)


def test_a_move_can_be_tried_again_at_once_after_the_old_folder_changed(installed, tmp_path, monkeypatch):
    """An addon manager updates while the copy runs. The copies of the old versions are not the user's."""
    source, settings, builds = installed
    across_drives(monkeypatch, source)
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    addon = source / '_retail_/INTERFACE/Mod'
    addon.mkdir()
    for name in ('mod.lua', 'gone.lua'):
        (addon / name).write_text('the first version')
    (addon / 'locale').mkdir()

    def update(event):
        if event['stage'] == 'verifying':
            (addon / 'mod.lua').write_text('the second')
            (addon / 'gone.lua').unlink()
            (addon / 'locale').rmdir()
    with pytest.raises(LibraryError, match='changed while it was copied') as failure:
        move.move(Library(source), target, settings, progress=update)
    assert not failure.value.kept and not target.exists()
    assert move.move(Library(source), target, settings)['moved']
    assert (target / '_retail_/INTERFACE/Mod/mod.lua').read_text() == 'the second'


def test_after_a_crash_a_copy_goes_only_while_the_old_folder_holds_its_content(scratch, monkeypatch):
    """The game ran from the old folder before the next start, and the user moved a file by hand."""
    source, target, builds = crash_in_phase(scratch, monkeypatch, 'copying', holding='.scuffle/identity.json')
    changed, moved, replaced, cut = (f'_forever_/{name}' for name in ('Wow.exe', 'WTF/Config.wtf', '.flavor.info', 'cut.lua'))
    copied = {name: (target / name).read_bytes() for name in (changed, moved)}
    (source / changed).write_bytes(b'changed since')
    (source / moved).unlink()                   # so the copy is all there is
    mine = (target / replaced).read_bytes()[::-1]
    rewrite(target / replaced, mine)
    (source / cut).write_bytes(b'the whole file')
    (target / cut).write_bytes(b'the who')      # as a crash in the middle of it leaves it
    # Data is too large to compare, so there a name is enough.
    data = next((source / 'Data/data').glob('data.*'))
    data.write_bytes(data.read_bytes()[::-1])
    (target / 'Data/mine.zip').write_bytes(b'zipped')
    result = move.recover(Settings.load())
    assert tree(target) == copied | {replaced: mine, 'Data/mine.zip': b'zipped'}
    assert result['recovered'] == 'undone' and result['kept'] == str(target)
    # Trying again is refused until that folder is empty, so the words say it.
    assert 'Empty that folder or choose another one' in move.kept_words(result['kept'], result['destination'])
    assert 'Empty' not in move.kept_words(str(source), result['destination'])


def test_a_file_replaced_while_it_is_compared_stays(scratch, monkeypatch):
    source, target, builds = crash_in_phase(scratch, monkeypatch, 'switched')
    game, new, read = source / '_forever_/Wow.exe', scratch / 'new', Path.open
    new.write_bytes(b'a new version')

    def replaced(path, *args, **kwargs):
        handle = read(path, *args, **kwargs)
        if path == game and new.exists():
            if sys.platform == 'win32':     # which replaces no open file
                with handle:
                    handle = io.BytesIO(handle.read())
            os.replace(new, game)
        return handle
    monkeypatch.setattr(Path, 'open', replaced)
    assert move.recover(Settings.load())['kept'] == str(source)
    assert tree(source) == {'_forever_/Wow.exe': b'a new version'}


def test_a_file_replaced_during_the_checks_after_it_was_compared_stays(scratch, monkeypatch):
    source, target, builds = crash_in_phase(scratch, monkeypatch, 'switched')
    game, new, read, look = source / '_forever_/Wow.exe', scratch / 'new', Path.open, os.lstat
    new.write_bytes(b'a new version')
    compared = []

    def compare(path, *args, **kwargs):
        if path == game:
            compared.append(path)
        return read(path, *args, **kwargs)

    def replaced(path, *args, **kwargs):
        found = look(path, *args, **kwargs)
        if compared and new.exists() and path == game.parent:
            os.replace(new, game)
        return found
    monkeypatch.setattr(Path, 'open', compare)
    monkeypatch.setattr(os, 'lstat', replaced)
    assert move.recover(Settings.load())['kept'] == str(source)
    assert tree(source) == {'_forever_/Wow.exe': b'a new version'}


@pytest.mark.parametrize('folder', ['old', 'new'])
def test_a_running_move_deletes_only_what_is_as_it_copied_it(installed, tmp_path, monkeypatch, folder):
    source, settings, builds = installed
    across_drives(monkeypatch, source)
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    going = source if folder == 'old' else target
    changed, shortened = (going / name for name in ('_retail_/WTF/account.wtf', '_retail_/Wow.exe'))
    mine = {}
    # Windows and FAT drives keep no time of the last change besides the one a program can set.
    monkeypatch.setattr(move, '_stamp', lambda info: (info.st_size, info.st_mtime_ns))

    def edit(event):
        if event['stage'] == ('removing_old' if folder == 'old' else 'verifying'):
            for path, content in ((changed, changed.read_bytes()[::-1]), (shortened, shortened.read_bytes()[:-1])):
                rewrite(path, content)
                mine[path.relative_to(going).as_posix()] = content
            if folder == 'new':
                raise Cancelled('Cancelled')
    if folder == 'old':
        assert move.move(Library(source), target, settings, progress=edit)['kept'] == str(source)
    else:
        with pytest.raises(Cancelled) as stopped:
            move.move(Library(source), target, settings, progress=edit)
        assert stopped.value.kept == str(target)
    assert mine and tree(going) == mine and not move.journal_path().exists()


@pytest.mark.skipif(sys.platform == 'win32', reason='Windows replaces no open file')
@pytest.mark.parametrize('name', ['_retail_/Wow.exe', 'Data/data/data.000'])
def test_a_file_put_in_the_place_of_one_being_copied_stays(installed, tmp_path, monkeypatch, name):
    source, settings, builds = installed
    across_drives(monkeypatch, source)
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    copied, mine = target / name, tmp_path / 'mine'
    mine.write_bytes(b'the file of the user')

    def cancelled():        # asked after every part of a file
        if copied.exists() and mine.exists():
            os.replace(mine, copied)
        return False
    with pytest.raises(LibraryError, match='copy is incomplete'):
        move.move(Library(source), target, settings, cancelled=cancelled)
    assert tree(target) == {name: b'the file of the user'}


def test_a_file_written_to_while_it_is_copied_stays(installed, tmp_path, monkeypatch):
    """The user restores a backup over the copy before Scuffle has closed the file."""
    source, settings, builds = installed
    across_drives(monkeypatch, source)
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    copied, copystat, mine = target / '_retail_/WTF/account.wtf', shutil.copystat, []

    def restore(original, copy, **kwargs):      # right before Scuffle notes the times of its copy
        copystat(original, copy, **kwargs)
        if Path(copy) == copied:
            mine.append(b'M' * copied.stat().st_size)
            copied.write_bytes(mine[0])
    monkeypatch.setattr(move.shutil, 'copystat', restore)
    with pytest.raises(LibraryError, match='differs from the original') as failure:
        move.move(Library(source), target, settings)
    assert failure.value.kept == str(target) and tree(target) == {'_retail_/WTF/account.wtf': mine[0]}


@pytest.mark.parametrize('lost', ['_retail_/WTF', 'Data'])
def test_what_the_new_folder_loses_during_the_deletion_stays_in_the_old_one(installed, tmp_path, monkeypatch, lost):
    source, settings, builds = installed
    across_drives(monkeypatch, source)
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    for name in ('_retail_/WTF/b.wtf', '_retail_/WTF/c.wtf', 'Data/data/data.001', 'Data/data/data.002'):
        (source / name).write_text(name)
    unlink, left = os.unlink, []

    def deleting(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if not left and Path(path).is_relative_to(source / lost):       # the first of them that goes
            left.append(tree(source / lost))
            shutil.rmtree(target / lost)
    monkeypatch.setattr(move.os, 'unlink', deleting)
    assert move.move(Library(source), target, settings)['kept'] == str(source)
    assert left and left[0] and tree(source / lost) == left[0]


@pytest.mark.parametrize('moment', ['before', 'between', 'during'])
def test_a_new_installation_in_the_place_of_the_copy_stops_the_deletion(installed, tmp_path, monkeypatch, moment):
    """The user replaces the new folder by an empty installation while the move still runs."""
    source, settings, builds = installed
    across_drives(monkeypatch, source)
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    unlink, left = os.unlink, []

    def replace_copy():
        left.append(tree(source))
        shutil.rmtree(target)
        Library(target).create()

    def removing(event):
        if event['stage'] == 'removing_old' and moment == 'before':
            replace_copy()

    def deleting(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if not left and Path(path).is_relative_to(source):
            replace_copy()
    replace = os.replace

    def recording(old, new):
        replace(old, new)
        if moment == 'between' and Path(new) == move.journal_path() and b'"deleting"' in Path(new).read_bytes():
            replace_copy()
    monkeypatch.setattr(move.os, 'replace', recording)
    monkeypatch.setattr(move.os, 'unlink', deleting)
    result = move.move(Library(source), target, settings, progress=removing)
    assert result['leftover'] == str(source) and tree(source) == left[0]
    settings = Settings.load()
    result = move.recover(settings)
    left[0].pop(move.MARKER)
    if moment == 'before':
        # Nothing was deleted, so the old folder is used again.
        assert result['recovered'] == 'undone' and settings.root == str(source)
        assert complete(source, builds, tmp_path)
    else:
        assert result['kept'] == str(source) and (source / '_retail_/WTF/account.wtf').is_file()
        assert not {name for name in left[0].keys() - tree(source).keys() if not name.startswith('.scuffle/')}


@pytest.mark.parametrize('after', ['_retail_/WTF/account.wtf', '.build.info'])
@pytest.mark.parametrize('now', ['gone', 'an_empty_folder', *(pytest.param(link, marks=pytest.mark.skipif(
    sys.platform == 'win32', reason='needs links any user can make')) for link in ('a_link', 'a_linked_state'))])
def test_deleting_stops_when_the_new_installation_disappears(installed, tmp_path, monkeypatch, after, now):
    """The user deletes the new folder, or replaces it or its state by a link to the old one, while
    the old one goes. An unplugged drive leaves its empty mount point."""
    source, settings, builds = installed
    across_drives(monkeypatch, source)
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    for name in ('b.wtf', 'c.wtf'):     # go after account.wtf
        (source / '_retail_/WTF' / name).write_text(name)
    unlink, left = os.unlink, []

    def deleting(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if Path(path) == source / after:
            gone = target / '.scuffle' if now == 'a_linked_state' else target
            os.rename(gone, tmp_path / 'away')
            if now == 'an_empty_folder':
                gone.mkdir()
            elif now != 'gone':
                gone.symlink_to(source / gone.relative_to(target))
            left.append(tree(source))
    monkeypatch.setattr(move.os, 'unlink', deleting)
    result = move.move(Library(source), target, settings)
    assert left == [tree(source)] and '.scuffle/identity.json' in left[0]       # nothing more went
    assert result['leftover'] == str(source) and move.journal_path().exists()
    gone = target / '.scuffle' if now == 'a_linked_state' else target
    if now == 'an_empty_folder':
        gone.rmdir()
    elif now != 'gone':
        gone.unlink()
    os.rename(tmp_path / 'away', gone)          # its drive is back
    assert move.recover(settings)['recovered'] == 'finished'
    assert not move.journal_path().exists() and not (source / '.scuffle').exists()
    assert complete(target, builds, tmp_path)


@pytest.mark.parametrize('phase', ['switched', 'deleting'])
def test_an_installation_the_user_made_at_the_new_place_is_not_taken_for_the_copy(scratch, monkeypatch, phase):
    source, target, builds = crash_in_phase(scratch, monkeypatch, phase)
    data = {name: content for name, content in tree(source).items() if name.startswith('Data/')}
    shutil.rmtree(target)
    Library(target).create()
    made = tree(target)
    settings = Settings.load()
    result = move.recover(settings)
    assert not move.journal_path().exists() and tree(target) == made
    if phase == 'switched':
        # The copy would carry the marker of the move, so the old folder is still whole.
        assert result['recovered'] == 'undone' and settings.root == Settings.load().root == str(source)
        assert complete(source, builds, scratch)
    else:
        # The new folder has no game data that replaces the old.
        assert result['kept'] == str(source) and data
        assert data.items() <= tree(source).items()


def test_a_switched_move_without_its_marker_and_old_folder_is_finished(scratch, monkeypatch):
    source, target, builds = crash_in_phase(scratch, monkeypatch, 'switched')
    (target / move.MARKER).unlink()
    shutil.rmtree(source)
    settings = Settings.load()
    result = move.recover(settings)
    assert result['recovered'] == 'finished' and not result['leftover'] and not result['kept']
    assert settings.root == Settings.load().root == str(target) and complete(target, builds, scratch)
    assert not move.journal_path().exists()


@pytest.mark.parametrize('marker', ['cleared', 'of_another_move'])
def test_a_rename_whose_marker_another_account_cleared_is_finished(installed, tmp_path, marker):
    """The folder was renamed, then came a crash. Another account opened the new place first."""
    source, settings, builds = installed
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    record = {'token': 'a' * 32, 'source': str(source), 'destination': str(target)}
    move.write_journal(record | {'mode': 'rename', 'phase': 'moving', 'created': True})
    os.rename(source, target)
    if marker == 'of_another_move':
        move.put_marker(target, record | {'token': 'b' * 32})
    assert move.recover(settings)['recovered'] == 'finished'
    assert settings.root == Settings.load().root == str(target)
    assert not move.journal_path().exists() and complete(target, builds, tmp_path)
    assert move.marker_token(target) == (None if marker == 'cleared' else 'b' * 32)


@pytest.mark.parametrize('held', ['old_marker', 'new_marker', 'unreadable', 'folder', 'journal'])
def test_what_fails_after_the_switch_waits_for_the_next_start(installed, tmp_path, monkeypatch, held):
    """The setting names the new folder by then, so the move did not fail."""
    source, settings, builds = installed
    across_drives(monkeypatch, source)
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    (source / '_retail_/WTF/other.wtf').write_text('more')
    unlink, replace, sync = Path.unlink, os.replace, move.system.sync_directory

    def refuse(path):
        raise PermissionError(errno.EACCES, 'open in another program', str(path))

    def held_unlink(path, *args, **kwargs):
        if path == {'old_marker': source, 'new_marker': target}.get(held, tmp_path) / move.MARKER:
            refuse(path)
        unlink(path, *args, **kwargs)

    def held_read(read):
        def call(path, *args, **kwargs):
            if held == 'unreadable' and path == source / move.MARKER:
                refuse(path)
            return read(path, *args, **kwargs)
        return call

    def held_replace(old, new):
        if held == 'journal' and Path(new) == move.journal_path() and b'"deleting"' in Path(old).read_bytes():
            refuse(new)
        replace(old, new)

    def held_sync(folder):
        if held == 'folder' and Path(folder) == source:
            refuse(folder)
        sync(folder)
    with monkeypatch.context() as holding:
        holding.setattr(Path, 'unlink', held_unlink)
        holding.setattr(move.os, 'replace', held_replace)

        def removing(event):
            if event['stage'] == 'removing_old':
                holding.setattr(move.system, 'sync_directory', held_sync)
                holding.setattr(Path, 'read_text', held_read(Path.read_text))
                holding.setattr(Path, 'read_bytes', held_read(Path.read_bytes))
        result = move.move(Library(source), target, settings, progress=removing)
    assert result['moved'] and result['leftover'] == str(source) and move.journal_path().exists()
    assert settings.root == Settings.load().root == str(target)
    # Closed only where its marker could not go, or is still needed to tell the copy.
    assert Library(target).moving() == (held in ('new_marker', 'journal'))
    result = move.recover(settings)
    assert result['recovered'] == 'finished' and not result['leftover'] and not result['kept']
    assert_moved(source, target, settings, builds, tmp_path)


@pytest.mark.parametrize('held', ['marker', 'journal'])
def test_a_rename_counts_as_done_while_its_record_is_held_open(installed, tmp_path, monkeypatch, held):
    source, settings, builds = installed
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    unlink = Path.unlink

    def held_unlink(path, *args, **kwargs):
        if path == (target / move.MARKER if held == 'marker' else move.journal_path()):
            raise PermissionError(errno.EACCES, 'open in another program', str(path))
        unlink(path, *args, **kwargs)
    with monkeypatch.context() as holding:
        holding.setattr(Path, 'unlink', held_unlink)
        assert move.move(Library(source), target, settings)['pending']
        assert move.recover(settings)['pending'] and move.journal_path().exists()
    assert settings.root == Settings.load().root == str(target) and not source.exists()
    assert move.recover(settings)['recovered'] == 'finished'
    assert_moved(source, target, settings, builds, tmp_path)


def test_a_recovery_counts_as_done_while_the_marker_of_the_copy_is_held_open(scratch, monkeypatch):
    source, target, builds = crash_in_phase(scratch, monkeypatch, 'switched')
    clear = move.clear_marker

    def held(root):
        if Path(root) == target:
            raise PermissionError(errno.EACCES, 'open in another program', str(root))
        clear(root)
    with monkeypatch.context() as holding:
        holding.setattr(move, 'clear_marker', held)
        result = move.recover(Settings.load())
        assert result['recovered'] == 'finished' and result['leftover'] and move.journal_path().exists()
    settings = Settings.load()
    assert not move.recover(settings)['leftover']
    assert_moved(source, target, settings, builds, scratch)


@pytest.mark.skipif(sys.platform == 'win32', reason='needs links any user can make')
@pytest.mark.parametrize('folder', ['old', 'new'])
def test_nothing_is_deleted_through_a_link_to_a_folder_the_user_moved(scratch, monkeypatch, folder):
    source, target, builds = crash_in_phase(scratch, monkeypatch, 'deleting' if folder == 'old' else 'copying',
                                            holding='.scuffle/identity.json')
    going = source if folder == 'old' else target
    os.rename(going, scratch / 'elsewhere')
    going.symlink_to(scratch / 'elsewhere')
    before = tree(scratch / 'elsewhere')
    result = move.recover(Settings.load())
    assert tree(scratch / 'elsewhere') == before and going.is_symlink()
    assert not result['leftover'] and result['kept'] == str(going) and not move.journal_path().exists()


@pytest.mark.skipif(sys.platform == 'win32', reason='needs links any user can make')
@pytest.mark.parametrize('moved', ['_retail_', '_retail_/WTF', '_retail_/INTERFACE', '.scuffle'])
def test_a_folder_moved_away_and_linked_back_during_the_deletion_stays(installed, tmp_path, monkeypatch, moved):
    source, settings, builds = installed
    across_drives(monkeypatch, source)
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    (source / '_retail_/INTERFACE/Mod').mkdir()
    (source / '_retail_/INTERFACE/Mod/mod.lua').write_text('an addon')
    (source / '_retail_/WTF/b.wtf').write_text('goes after account.wtf')
    unlink, elsewhere, before = os.unlink, tmp_path / 'elsewhere', []

    def deleting(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if Path(path) == source / '_retail_/WTF/account.wtf':       # the first that goes
            os.rename(source / moved, elsewhere)
            (source / moved).symlink_to(elsewhere)
            before.append(tree(elsewhere))
    monkeypatch.setattr(move.os, 'unlink', deleting)
    assert move.move(Library(source), target, settings)['leftover'] == str(source)
    assert before and before[0] and tree(elsewhere) == before[0] and move.journal_path().exists()


@pytest.mark.skipif(sys.platform == 'win32', reason='needs links any user can make')
def test_an_old_folder_replaced_by_a_link_to_the_new_one_during_the_deletion_stays(installed, tmp_path, monkeypatch):
    source, settings, builds = installed
    across_drives(monkeypatch, source)
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    for name in ('b.wtf', 'c.wtf'):     # go after account.wtf, from the same folder
        (source / '_retail_/WTF' / name).write_text(name)
    unlink, before = os.unlink, []

    def deleting(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if Path(path) == source / '_retail_/WTF/account.wtf':
            os.replace(source, tmp_path / 'away')
            source.symlink_to(target)
            before.append(tree(target))
    monkeypatch.setattr(move.os, 'unlink', deleting)
    assert move.move(Library(source), target, settings)['leftover'] == str(source)
    assert before == [tree(target)] and move.journal_path().exists()


def test_a_mount_that_appears_during_the_deletion_stops_it(installed, tmp_path, monkeypatch):
    """A bind mount of the same drive shows only in the mount table."""
    source, settings, builds = installed
    across_drives(monkeypatch, source)
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    unlink, mounts, before = os.unlink, [], []

    def deleting(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if Path(path) == source / '_retail_/WTF/account.wtf':
            mounts.append(source / '_retail_/INTERFACE')
            before.append(tree(source))
    monkeypatch.setattr(move, 'mount_points', lambda: list(mounts))
    monkeypatch.setattr(move.os, 'unlink', deleting)
    assert move.move(Library(source), target, settings)['leftover'] == str(source)
    assert before == [tree(source)] and move.journal_path().exists()


@pytest.mark.skipif(sys.platform == 'win32', reason='needs links any user can make')
@pytest.mark.parametrize('name', ['_retail_/WTF/account.wtf', 'Data/data/data.001'])
def test_a_file_the_new_folder_has_only_as_a_link_to_the_old_one_stays(installed, tmp_path, monkeypatch, name):
    source, settings, builds = installed
    across_drives(monkeypatch, source)
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    (source / 'Data/data/data.001').write_bytes(b'more game data')      # so the new folder has some without it
    content = (source / name).read_bytes()

    def link(event):
        if event['stage'] == 'removing_old':
            (target / name).unlink()
            (target / name).symlink_to(source / name)
    result = move.move(Library(source), target, settings, progress=link)
    assert result['kept'] == str(source) and not result['leftover']
    assert (source / name).read_bytes() == (target / name).read_bytes() == content


@pytest.mark.skipif(sys.platform == 'win32', reason='needs links any user can make')
def test_a_folder_the_new_one_has_only_as_a_link_into_the_old_one_stays(scratch, monkeypatch):
    source, target, builds = crash_in_phase(scratch, monkeypatch, 'switched')
    only = {}
    for name in ('_forever_/WTF', 'Data'):
        shutil.rmtree(target / name)
        (target / name).symlink_to(source / name)
        only |= {f'{name}/{path}': content for path, content in tree(source / name).items()}
    result = move.recover(Settings.load())
    assert only and tree(source) == only and result['kept'] == str(source)


@pytest.mark.parametrize('linked', ['_retail_/WTF', '_retail_'])
@pytest.mark.skipif(sys.platform == 'win32', reason='needs links any user can make')
def test_a_folder_of_the_new_one_replaced_by_a_link_into_the_old_one_stays(installed, tmp_path, monkeypatch, linked):
    """The user does that while the files of that very folder are being deleted."""
    source, settings, builds = installed
    across_drives(monkeypatch, source)
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    (source / '_retail_/WTF/b.wtf').write_text('goes after account.wtf')
    unlink, left = os.unlink, []

    def deleting(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if Path(path) == source / '_retail_/WTF/account.wtf':
            left.append(tree(source / linked))
            os.rename(target / linked, tmp_path / 'away')
            (target / linked).symlink_to(source / linked)
    monkeypatch.setattr(move.os, 'unlink', deleting)
    assert move.move(Library(source), target, settings)['kept'] == str(source)
    assert left and left[0] and tree(source / linked) == left[0] == tree(target / linked)


@pytest.mark.parametrize('now', ['old_leads_to_new', 'new_leads_to_old', 'new_lies_in_old'])
@pytest.mark.skipif(sys.platform == 'win32', reason='needs links any user can make')
def test_finishing_a_move_never_deletes_the_only_copy(installed, tmp_path, monkeypatch, now):
    """A game kept the old folder from being deleted. The user then joined both places."""
    source, settings, builds = installed
    across_drives(monkeypatch, source)
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    game = []
    monkeypatch.setattr(move.system, 'running_executables', lambda *names: game)

    def start_game(event):
        if event['stage'] == 'removing_old':
            game.append((1, str(source / '_retail_/Wow.exe'), str(source / '_retail_')))
    assert move.move(Library(source), target, settings, progress=start_game)['leftover'] == str(source)
    game.clear()
    if now == 'old_leads_to_new':
        # As after a crash that came before the new folder's marker was cleared.
        move.put_marker(target, move.read_journal())
        shutil.rmtree(source)
        source.symlink_to(target)
    elif now == 'new_leads_to_old':
        shutil.rmtree(target)
        target.symlink_to(source)
    else:
        os.replace(target, source / 'Games')
        target.symlink_to(source / 'Games')
    result = move.recover(Settings.load())
    assert complete(target, builds, tmp_path)
    # One folder with two names is settled. A folder in the other waits until the user parts them.
    assert result['leftover'] == ('' if now != 'new_lies_in_old' else str(source))
    assert move.journal_path().exists() == (now == 'new_lies_in_old')
    with Library(target).locked():
        pass


@pytest.mark.parametrize('mount_point', ['missing', 'empty'])
@pytest.mark.parametrize('drives', ['same', 'other'])
def test_a_drive_away_at_the_recovery_does_not_lock_the_installation(scratch, monkeypatch, drives, mount_point):
    for name in ('XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME'):
        monkeypatch.setenv(name, str(scratch / 'home' / name.lower()))
    monkeypatch.setattr(move.system, 'running_executables', lambda *names: [])
    source, target = scratch / 'drive-a' / 'Scuffle', scratch / 'drive-a' / 'Games'
    builds = {'wowf': SyntheticBuild()}
    run_build(source, FixtureCDN(builds['wowf'], scratch / 'cache'))
    Settings(root=str(source)).save()
    for step in range(1, 60):
        # Until right after the rename, before the setting is saved, or until the copy has begun.
        assert not crash(step, drives, source, target)
        if (target / move.MARKER).is_file():
            break
        move.recover(Settings.load())
    installation = source if drives == 'other' else target
    assert (installation / move.MARKER).is_file()
    away = scratch / 'away'
    os.rename(installation, away)
    if mount_point == 'empty':
        installation.mkdir()
    for _ in range(2):                          # as the window and then the worker, or several starts
        with pytest.raises(LibraryError, match='Connect its drive'):
            move.recover(Settings.load())
    if mount_point == 'empty':
        installation.rmdir()
    os.rename(away, installation)
    settings = Settings.load()
    assert move.recover(settings)['recovered'] == ('undone' if drives == 'other' else 'finished')
    assert settings.root == Settings.load().root == str(installation)
    assert complete(installation, builds, scratch) and not move.journal_path().exists()
    assert not (target if drives == 'other' else source).exists()
    with Library(installation).locked():
        pass


@pytest.mark.parametrize('phase', ['copying', 'switched'])
def test_an_installation_opens_after_the_user_deleted_the_record_of_its_move(scratch, monkeypatch, phase):
    """As the message about a damaged record says. Both folders still carry the marker then."""
    source, target, builds = crash_in_phase(scratch, monkeypatch, phase, holding='.scuffle/identity.json')
    move.journal_path().write_text('{"cut sh')
    with pytest.raises(LibraryError, match='Delete that file'):
        move.recover(Settings.load())
    assert Library(source).moving() and Library(target).moving()
    move.journal_path().unlink()
    settings = Settings.load()
    assert move.recover(settings) is None
    with Library(settings.root).locked():
        pass
    assert complete(Path(settings.root), builds, scratch)


def test_an_installation_an_earlier_version_left_locked_opens_again(installed):
    """Its drive was away while the move was settled, so only the marker on it is left."""
    source, settings, builds = installed
    record = {'token': 'a' * 32, 'source': str(source), 'destination': '/gone'}
    (source / move.MARKER).write_text(json.dumps(record))       # without the place of the journal
    assert move.recover(settings) is None
    with Library(source).locked():
        pass


@pytest.mark.parametrize('moment', ['copying', 'starting'])
def test_a_start_of_another_account_leaves_a_folder_closed_while_it_moves(installed, tmp_path, monkeypatch, moment):
    """Another account keeps its journal in a data folder of its own, but names the same installation."""
    source, settings, builds = installed
    across_drives(monkeypatch, source)
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    data, usage, started = settings_module.data_dir, move.shutil.disk_usage, []

    def other_account():
        started.append(True)
        with monkeypatch.context() as other:
            other.setattr(settings_module, 'data_dir', lambda: tmp_path / 'other-data')
            assert move.recover(Settings(root=str(source))) is None

    def space(path):        # asked while only the old folder carries the marker
        if moment == 'starting':
            other_account()
        return usage(path)

    def copying(event):
        if event['stage'] == 'copying' and not event['bytes']:
            if moment == 'copying':
                other_account()
            with pytest.raises(LibraryError, match='being moved'):
                with Library(source).locked():
                    pass
    monkeypatch.setattr(move.shutil, 'disk_usage', space)
    result = move.move(Library(source), target, settings, progress=copying)
    assert started and settings_module.data_dir is data
    assert not result['leftover'] and not result['kept']
    assert_moved(source, target, settings, builds, tmp_path)


@pytest.mark.skipif(sys.platform == 'win32' or os.geteuid() == 0, reason='needs a folder this user cannot read')
@pytest.mark.parametrize('private', ['folder', 'marker'])
def test_a_marker_that_names_a_private_folder_of_another_account_stays(installed, tmp_path, monkeypatch, private):
    source, settings, builds = installed
    other = tmp_path / 'private' / 'Games'
    record = {'token': 'a' * 32, 'source': str(source), 'destination': str(other)}
    with monkeypatch.context() as account:
        account.setattr(settings_module, 'data_dir', lambda: tmp_path / 'other-data')
        move.put_marker(source, record)
        move.put_marker(other, record)
    closed = other.parent if private == 'folder' else other / move.MARKER    # written for its owner alone
    closed.chmod(0)
    try:
        assert move.recover(settings) is None and Library(source).moving()
    finally:
        closed.chmod(0o700)


@pytest.mark.parametrize('phase', ['copying', 'deleting'])
def test_a_move_whose_folders_are_gone_is_forgotten_once_another_installation_is_used(scratch, monkeypatch, phase):
    source, target, builds = crash_in_phase(scratch, monkeypatch, phase, holding='.scuffle/identity.json')
    third = scratch / 'Third'
    shutil.copytree(scratch / 'pristine', third)
    shutil.rmtree(source if phase == 'copying' else target)
    left = target if phase == 'copying' else source
    before = tree(left)
    with pytest.raises(LibraryError):
        move.recover(Settings.load())           # nothing else to use yet
    settings = Settings(root=str(third))
    settings.save()
    result = move.recover(settings, delete=False)
    assert result['recovered'] == 'nothing' and result['kept'] == str(left)
    before.pop(move.MARKER)
    assert tree(left) == before and not move.journal_path().exists()
    assert settings.root == Settings.load().root == str(third) and move.recover(settings) is None
    assert move.move(Library(third), scratch / 'Fourth', settings)['moved']


@pytest.mark.parametrize('phase', ['copying', 'deleting'])
def test_a_new_installation_at_a_place_of_a_dead_move_is_used(scratch, monkeypatch, phase):
    """One drive is gone for good. The user empties the other folder and installs there again."""
    source, target, builds = crash_in_phase(scratch, monkeypatch, phase, holding='.scuffle/identity.json')
    gone, place = (source, target) if phase == 'copying' else (target, source)
    shutil.rmtree(gone)
    with pytest.raises(LibraryError, match='If it is gone for good, delete .*move.json'):
        move.recover(Settings.load())
    shutil.rmtree(place)
    shutil.copytree(scratch / 'pristine', place)
    settings, before = Settings(root=str(place)), tree(place)
    settings.save()
    result = move.recover(settings)
    assert result['recovered'] == 'nothing' and not result['kept'] and not move.journal_path().exists()
    assert tree(place) == before and settings.root == Settings.load().root == str(place)
    assert move.move(Library(place), scratch / 'Fourth', settings)['moved']


@pytest.mark.parametrize('phase', ['copying', 'deleting'])
def test_a_marker_that_fails_to_be_read_waits_for_the_next_start(scratch, monkeypatch, phase):
    """The drive answers with an error, which does not say that the folder is another's."""
    source, target, builds = crash_in_phase(scratch, monkeypatch, phase, holding='.scuffle/identity.json')
    going, stays = (target, source) if phase == 'copying' else (source, target)
    read, before = Path.read_text, tree(going)

    def failing(path, *args, **kwargs):
        if path == going / move.MARKER:
            raise OSError(errno.EIO, 'Input/output error', str(path))
        return read(path, *args, **kwargs)
    with monkeypatch.context() as drive:
        drive.setattr(Path, 'read_text', failing)
        assert move.recover(Settings.load())['leftover'] == str(going)
    assert tree(going) == before and move.journal_path().exists()
    result = move.recover(Settings.load())
    assert not result['leftover'] and not result['kept'] and not going.exists()
    assert complete(stays, builds, scratch) and not move.journal_path().exists()


@pytest.mark.skipif(not hasattr(os, 'mkfifo'), reason='needs a named pipe')
def test_recovery_does_not_wait_for_a_pipe_in_the_place_of_a_marker(scratch, monkeypatch):
    source, target, builds = crash_in_phase(scratch, monkeypatch, 'copying', holding=move.MARKER)
    (target / move.MARKER).unlink()
    os.mkfifo(target / move.MARKER)
    recovery = threading.Thread(target=lambda: move.recover(Settings.load()), daemon=True)
    recovery.start()
    recovery.join(30)
    assert not recovery.is_alive() and complete(source, builds, scratch)


# Cut short, and JSON that is no client state.
DAMAGED = ['{"pro', '{"product": "wowf"}', '["wowf"]', '{"folder": null}']


@pytest.mark.parametrize('state', DAMAGED)
def test_an_old_folder_whose_client_state_is_damaged_stays_while_its_game_runs(scratch, monkeypatch, state):
    source, target, builds = crash_in_phase(scratch, monkeypatch, 'switched')
    (source / '.scuffle/clients/wowf/state.json').write_text(state)
    game = [(1, str(source / '_forever_/Wow.exe'), str(source / '_forever_'))]
    monkeypatch.setattr(move.system, 'running_executables', lambda *names: game)
    before = tree(source)
    assert move.recover(Settings.load())['leftover'] == str(source)
    assert tree(source) == before and move.journal_path().exists()


@pytest.mark.parametrize('state', DAMAGED)
def test_a_client_state_damaged_in_the_copy_does_not_block_its_removal(scratch, monkeypatch, state):
    """A crash, a full drive or a failing one while state.json is copied."""
    source, target, builds = crash_in_phase(scratch, monkeypatch, 'copying')
    copied = target / '.scuffle/clients/wowf/state.json'
    copied.parent.mkdir(parents=True, exist_ok=True)
    copied.write_text(state)
    move.put_marker(target, move.read_journal())
    result = move.recover(Settings.load())
    assert result['recovered'] == 'undone' and not result['leftover'] and not target.exists()
    assert not move.journal_path().exists() and complete(source, builds, scratch)


@pytest.mark.parametrize('drives', ['same', 'other'])
def test_a_setting_that_failed_after_it_was_written_names_the_old_folder_again(installed, tmp_path, monkeypatch, drives):
    source, settings, builds = installed
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    if drives == 'other':
        across_drives(monkeypatch, source)
    sync, failed = move.system.sync_directory, []

    def failing_drive(folder):
        # The file is replaced by then. Only making that durable fails.
        if Path(folder) == Settings.path().parent and not failed:
            failed.append(folder)
            raise OSError(errno.EIO, 'Input/output error')
        sync(folder)
    monkeypatch.setattr(move.system, 'sync_directory', failing_drive)
    with pytest.raises(LibraryError, match='settings could not be saved'):
        move.move(Library(source), target, settings)
    assert failed and settings.root == Settings.load().root == str(source)
    assert complete(source, builds, tmp_path) and not target.exists() and not move.journal_path().exists()


@pytest.mark.parametrize('drives', ['same', 'other'])
@pytest.mark.parametrize('fails', ['journal', 'marker'])
def test_a_move_that_fails_at_its_start_leaves_the_installation_open(installed, tmp_path, monkeypatch, drives, fails):
    source, settings, builds = installed
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    if drives == 'other':
        across_drives(monkeypatch, source)
    written = move.journal_path() if fails == 'journal' else source / move.MARKER
    sync, failed = move.system.sync_directory, []

    def failing_drive(folder):
        # The file has its name by then. Only making that durable fails.
        if Path(folder) == written.parent and written.exists() and not failed:
            failed.append(folder)
            raise OSError(errno.EIO, 'Input/output error')
        sync(folder)
    monkeypatch.setattr(move.system, 'sync_directory', failing_drive)
    with pytest.raises(OSError, match='Input/output error'):
        move.move(Library(source), target, settings)
    assert failed and not move.journal_path().exists() and not (source / move.MARKER).exists()
    with Library(source).locked():
        pass                # nothing is refused, without a restart
    assert complete(source, builds, tmp_path) and not target.exists() and Settings.load().root == str(source)


def test_the_same_folder_in_another_case_is_the_same_place(tmp_path, monkeypatch):
    folder, other_case = tmp_path / 'Games', tmp_path / 'GAMES'
    folder.mkdir()
    assert not move.same_place(folder, tmp_path / 'other')
    if not other_case.exists():         # as macOS sees names, where this drive does not
        monkeypatch.setattr(move.os.path, 'samefile', lambda a, b: str(a).casefold() == str(b).casefold())
    assert move.same_place(folder, other_case) and not move.same_place(folder, tmp_path)
