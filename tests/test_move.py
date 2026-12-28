"""Moving the installation folder, with real folders, a real store and real crashes.

A second file system is simulated where it matters: the rename of the installation
folder fails with EXDEV, as it does between drives, so the move copies instead.
"""
import errno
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
    damaged = []

    def flaky_drive(event):
        # The new drive loses the end of a file it already took, as a failing disk can. Copying
        # reports only now and then, so a fast copy may never report after this file.
        copied = target / '_retail_/Wow.exe'
        if event['stage'] == 'verifying' and not damaged:
            times = copied.stat()
            copied.write_bytes(copied.read_bytes()[:-1] + b'?')
            os.utime(copied, ns=(times.st_atime_ns, times.st_mtime_ns))     # nobody wrote it, so its time stays
            damaged.append(copied)
    with pytest.raises(LibraryError, match='differs from the original'):
        move.move(Library(source), target, settings, progress=flaky_drive)
    assert damaged and not target.exists()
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
    for step in range(1, 400):
        assert not crash(step, 'other', source, target)
        if move.journal_path().is_file() and json.loads(move.journal_path().read_text())['phase'] == phase \
                and (not holding or (target / holding).exists()):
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


@pytest.mark.parametrize('phase, clock', [('switched', 'right'), ('deleting', 'right'), ('switched', 'ahead')])
def test_recovery_keeps_what_the_user_changed_in_the_old_folder(scratch, monkeypatch, phase, clock):
    """The game or an addon manager ran from the old folder after the crash."""
    old = 1_600_000_000
    before = scratch / 'downloads'      # made before the move, and moved in as whole folders after it
    for name in ('Mod/mod.lua', 'WTF/Config.wtf'):
        (before / name).parent.mkdir(parents=True)
        (before / name).write_text('from elsewhere')
        os.utime(before / name, (old, old))
    source, target, builds = crash_in_phase(scratch, monkeypatch, phase)
    game = source / '_forever_'
    if clock == 'ahead':                # when the move began, and right again since
        later = move.time.time() + 7200
        os.utime(source / move.MARKER, (later, later))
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
    (game / 'Wow.exe').read_bytes()             # only read
    result = move.recover(Settings.load())
    assert tree(source) == {'.build.info': restored, '_forever_/Screenshots/new.jpg': b'a picture',
                            '_forever_/WTF/Config.wtf': b'from elsewhere',
                            '_forever_/INTERFACE/Mod/mod.lua': b'from elsewhere'}
    assert (game / 'Empty').is_dir()
    assert result['recovered'] == 'finished' and result['kept'] == str(source) and not result['leftover']
    assert Settings.load().root == str(target) and not move.journal_path().exists()
    with Library(target).locked():
        pass


def test_an_old_folder_deleted_in_part_goes_although_the_new_one_was_used_since(installed, tmp_path, monkeypatch):
    """Another program held one file open. The game then ran from the new folder until the next start."""
    source, settings, builds = installed
    across_drives(monkeypatch, source)
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    unlink = os.unlink

    def held(path, *args, **kwargs):
        if Path(path).name == 'Wow.exe':
            raise PermissionError(errno.EACCES, 'open in another program', str(path))
        unlink(path, *args, **kwargs)
    monkeypatch.setattr(move.os, 'unlink', held)
    result = move.move(Library(source), target, settings)
    assert result['leftover'] == str(source) and move.journal_path().exists()
    monkeypatch.setattr(move.os, 'unlink', unlink)
    assert (source / '_retail_/Wow.exe').is_file() and not (source / '_retail_/WTF').exists()
    (target / '_retail_/Wow.exe').write_bytes(b'updated since')
    result = move.recover(settings)
    assert not result['leftover'] and not result['kept'] and not source.exists()
    assert not move.journal_path().exists()


@pytest.mark.parametrize('folder', ['old', 'new'])
def test_what_arrives_while_a_folder_is_deleted_stays(installed, tmp_path, monkeypatch, folder):
    source, settings, builds = installed
    across_drives(monkeypatch, source)
    target = tmp_path / 'drive-b' / 'Games'
    target.parent.mkdir()
    going = source if folder == 'old' else target
    mine = {'notes.txt': b'mine', '_retail_/Screenshots/1.jpg': b'a picture', 'Data/data/mine.zip': b'zipped',
            '.build.info': b'written again'}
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


def test_after_a_crash_only_copies_of_what_changed_since_go(scratch, monkeypatch):
    """The game ran from the old folder before the next start, and the user moved a file by hand."""
    source, target, builds = crash_in_phase(scratch, monkeypatch, 'copying', holding='.scuffle/identity.json')
    changed, moved, restored = (f'_forever_/{name}' for name in ('Wow.exe', 'WTF/Config.wtf', '.flavor.info'))
    (source / changed).write_bytes(b'changed since')
    (source / moved).unlink()                   # so the copy is all there is
    (target / restored).write_bytes(b'an older one of the user')
    os.utime(target / restored, (1_600_000_000, 1_600_000_000))
    copied = (target / moved).read_bytes()
    result = move.recover(Settings.load())
    assert tree(target) == {moved: copied, restored: b'an older one of the user'}
    assert result['recovered'] == 'undone' and result['kept'] == str(target)
    # Trying again is refused until that folder is empty, so the words say it.
    assert 'Empty that folder or choose another one' in move.kept_words(result['kept'], result['destination'])
    assert 'Empty' not in move.kept_words(str(source), result['destination'])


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


def test_an_installation_an_earlier_version_left_locked_opens_again(installed):
    """Its drive was away while the move was settled, so only the marker on it is left."""
    source, settings, builds = installed
    move.put_marker(source, {'token': 'a' * 32, 'source': str(source), 'destination': '/gone'})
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
def test_a_marker_that_names_a_private_folder_of_another_account_stays(installed, tmp_path):
    source, settings, builds = installed
    private = tmp_path / 'private'
    record = {'token': 'a' * 32, 'source': str(source), 'destination': str(private / 'Games')}
    move.put_marker(source, record)
    move.put_marker(private / 'Games', record)
    private.chmod(0)
    try:
        assert move.recover(settings) is None and Library(source).moving()
    finally:
        private.chmod(0o700)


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


def test_an_old_folder_whose_client_state_is_damaged_stays_while_its_game_runs(scratch, monkeypatch):
    source, target, builds = crash_in_phase(scratch, monkeypatch, 'switched')
    (source / '.scuffle/clients/wowf/state.json').write_text('{"pro')
    game = [(1, str(source / '_forever_/Wow.exe'), str(source / '_forever_'))]
    monkeypatch.setattr(move.system, 'running_executables', lambda *names: game)
    before = tree(source)
    assert move.recover(Settings.load())['leftover'] == str(source)
    assert tree(source) == before and move.journal_path().exists()


def test_a_client_state_cut_short_in_the_copy_does_not_block_its_removal(scratch, monkeypatch):
    """A crash or a full drive while state.json is copied leaves the start of it, or nothing."""
    source, target, builds = crash_in_phase(scratch, monkeypatch, 'copying')
    state = target / '.scuffle/clients/wowf/state.json'
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_bytes((source / '.scuffle/clients/wowf/state.json').read_bytes()[:20])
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
