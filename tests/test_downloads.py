"""Queue controls and restart recovery use private libraries and deterministic workers."""
from contextlib import contextmanager
import errno
import hashlib
import json
import logging
import os
import threading

import pytest

from scuffle import imports
from scuffle.downloads import DONE, FAILED, PAUSED, QUEUED, RUNNING, DownloadManager
from scuffle.library import Cancelled, Library, Plan, atomic_json
from scuffle.ngdp.models import DownloadEntry
from scuffle.ngdp.store import CascStore
from scuffle.settings import Settings, data_dir


@pytest.fixture
def managers(tmp_path, monkeypatch):
    # Control scheduling explicitly so assertions do not race a daemon.
    monkeypatch.setattr(DownloadManager, '_run', lambda self: None)
    made = []

    def create(**kwargs):
        settings = Settings(root=str(tmp_path / 'games'), **kwargs)
        manager = DownloadManager(settings, Library(settings.root))
        made.append(manager)
        return manager

    yield create
    for manager in made:
        manager.shutdown()


def saved():
    return json.loads((data_dir() / 'downloads.json').read_text())


def test_queue_restores_order_kinds_and_errors_without_resuming(managers):
    manager = managers()
    manager.enqueue('wow', 'install')
    manager.enqueue('wowf', 'update')
    failed = manager.enqueue('wowt', 'verify')
    failed.status, failed.error = FAILED, 'Damaged files'
    manager.enqueue('wow_classic', 'repair')
    current = manager._next()
    assert current.status == RUNNING
    manager.move('wow_classic', -1)
    restored = managers()
    assert [(j.client, j.kind, j.status) for j in restored.jobs] == [
        ('wow', 'install', PAUSED), ('wow_classic', 'repair', PAUSED),
        ('wowt', 'verify', FAILED), ('wowf', 'update', PAUSED)]
    assert restored.job('wowt').error == 'Damaged files'
    assert all(j.total_bytes == 0 for j in restored.jobs)


def test_completed_and_cancelled_jobs_are_not_restored(managers):
    manager = managers()
    done = manager.enqueue('wow', 'install')
    done.status = DONE
    manager.enqueue('wowf', 'install')
    manager.enqueue('wowt', 'install')
    manager.cancel('wowf')
    manager._next()
    manager.cancel('wowt')
    assert saved()['jobs'] == []
    assert managers().jobs == []


def test_auto_resume_is_opt_in_and_leaves_failures_visible(managers):
    manager = managers()
    manager.enqueue('wow', 'install')
    failed = manager.enqueue('wowf', 'verify')
    failed.status, failed.error = FAILED, 'Damage'
    manager.pause_all()
    manager.library.create()              # an interrupted install has its folder
    restored = managers(resume_downloads=True)
    assert restored.job('wow').status == QUEUED
    assert restored.job('wowf').status == FAILED


def test_malformed_queue_entries_and_other_roots_are_ignored(managers):
    manager = managers()
    manager.enqueue('wow', 'install')
    payload = saved()
    payload['jobs'] += [None, {}, {'client': '../wow', 'kind': 'install', 'status': QUEUED},
                        {'client': 'wowf', 'kind': [], 'status': QUEUED},
                        {'client': 'wowt', 'kind': 'install', 'status': []}, payload['jobs'][0]]
    atomic_json(manager._path, payload)
    assert [j.client for j in managers().jobs] == ['wow']
    payload['root'] += '-different'
    atomic_json(manager._path, payload)
    assert managers().jobs == []
    manager._path.write_text('{broken')
    assert managers().jobs == []


def test_restore_reads_stored_objects_instead_of_saved_counters(managers):
    manager = managers()
    library = manager.library
    library.create()
    blobs = [b'BLTE\0\0\0\0N' + b'x' * size for size in (10, 30)]
    entries = [DownloadEntry(hashlib.md5(b).digest(), len(b), 0) for b in blobs]
    with CascStore(library.root) as store:
        plan = Plan(library.client_dir('wow') / 'plan.sqlite', store.inventory_path)
        plan.add(entries)
        plan.close()
        store.put(entries[0].ekey, blobs[0])
        store.checkpoint()
    atomic_json(library.client_dir('wow') / 'pending.json', {'phase': 'downloading'})
    job = manager.enqueue('wow', 'install')
    job.done_bytes, job.total_bytes = 900, 1000
    manager.pause_all()
    restored = managers().job('wow')
    assert (restored.done_bytes, restored.total_bytes) == (len(blobs[0]), sum(map(len, blobs)))
    # A plan left from a different build must not supply a percentage during planning.
    atomic_json(library.client_dir('wow') / 'pending.json', {'phase': 'preparing'})
    assert managers().job('wow').total_bytes == 0
    atomic_json(library.client_dir('wow') / 'pending.json', {'phase': 'downloading'})
    (library.client_dir('wow') / 'plan.sqlite').write_bytes(b'broken')
    assert managers().job('wow').total_bytes == 0


def test_move_preserves_current_job_and_persists_waiting_order(managers):
    manager = managers()
    for code in ['wow', 'wowf', 'wowt', 'wow_classic']:
        manager.enqueue(code, 'install')
    current = manager._next()
    manager.pause('wowt')
    manager.move('wow_classic', -100)
    manager.move('wow', 100)
    assert manager.current() is current
    assert [j.client for j in manager.pending()] == ['wow_classic', 'wowf', 'wowt']
    manager.move('wow_classic', 1)
    assert [j['client'] for j in saved()['jobs']] == ['wow', 'wowf', 'wow_classic', 'wowt']


def test_resume_all_preserves_order_and_does_not_retry_failures(managers):
    manager = managers()
    for code in ['wow', 'wowf', 'wowt']:
        manager.enqueue(code, 'install')
    manager.job('wowf').status = FAILED
    manager.pause_all()
    manager.resume_all()
    assert [(j.client, j.status) for j in manager.jobs] == [('wow', QUEUED), ('wowf', FAILED), ('wowt', QUEUED)]
    assert [j['status'] for j in saved()['jobs']] == [QUEUED, FAILED, QUEUED]


def test_game_pause_owns_only_its_jobs_and_holds_new_jobs(managers):
    manager = managers()
    for code in ['wow', 'wowf', 'wowt']:
        manager.enqueue(code, 'install')
    manager.pause('wowf')
    manager.set_game_running(True)
    manager.set_game_running(True)
    manager.pause('wowt')
    manager.enqueue('wow_classic', 'install')
    assert all(j.status == PAUSED for j in manager.jobs)
    manager.set_game_running(False)
    assert [j.status for j in manager.jobs] == [QUEUED, PAUSED, PAUSED, QUEUED]
    manager.set_game_running(True)
    manager.pause_all()
    manager.set_game_running(False)
    assert all(j.status == PAUSED for j in manager.jobs)


@pytest.mark.parametrize('game', [False, True])
def test_resume_during_pause_waits_for_worker_to_stop(tmp_path, monkeypatch, game):
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def execute(self, job):
        calls.append(job.client)
        if len(calls) == 1:
            started.set()
            assert release.wait(5)
            assert self._pause.is_set()
            raise Cancelled('Paused')
        return {}

    monkeypatch.setattr(DownloadManager, '_execute', execute)
    manager = DownloadManager(Settings(), Library(tmp_path / 'games'))
    manager.listeners.append(lambda job: finished.set() if job.status == DONE else None)
    try:
        manager.enqueue('wow', 'install')
        assert started.wait(5)
        if game:
            manager.set_game_running(True)
            manager.set_game_running(False)
        else:
            manager.pause_all()
            manager.resume_all()
        release.set()
        assert finished.wait(5)
        assert calls == ['wow', 'wow']
        assert saved()['jobs'] == []
    finally:
        release.set()
        manager.shutdown()
        manager._worker.join(5)


def test_shutdown_keeps_waiting_jobs_paused_and_stops_scheduling(managers):
    manager = managers()
    manager.enqueue('wow', 'install')
    manager.shutdown()
    manager.resume_all()
    assert manager._next() is None
    assert saved()['jobs'][0]['status'] == PAUSED


def test_a_download_held_for_a_game_says_so_and_resuming_it_by_hand_runs_it(managers):
    manager = managers()
    manager.enqueue('wow', 'install')
    manager.set_game_running(True)
    job = manager.job('wow')
    assert job.status == PAUSED and job.held
    manager.enqueue('wowf', 'install')            # a new download waits for the game too
    assert manager.job('wowf').held
    manager.enqueue('wow', 'install')             # the Resume button on a held download
    assert job.status == QUEUED and not job.held
    assert manager._next() is job                 # it runs although the game still does


def test_an_automatic_update_needs_consent_and_never_doubles_a_clients_job(managers):
    manager = managers()
    assert manager.enqueue_automatic('wow', '12.0.7.1') is None         # the switch is off
    assert manager.jobs == []
    manager.settings.auto_update = True
    manager.settings.auto_update_except = ['wowf']
    job = manager.enqueue_automatic('wow', '12.0.7.1')
    assert (job.kind, job.status, job.automatic) == ('update', QUEUED, True)
    assert manager.enqueue_automatic('wow', '12.0.7.1') is None         # already queued
    assert manager.enqueue_automatic('wowf', '12.0.7.1') is None        # excepted
    assert manager.enqueue_automatic('wowt', '12.0.7.1') is None        # a test client needs its own choice
    # Any job of the client stays, the user's own pause and failure too.
    manager.enqueue('wow_classic', 'update')
    manager.pause('wow_classic')
    manager.enqueue('wow_anniversary', 'update').status = FAILED
    assert manager.enqueue_automatic('wow_classic', '5.5.3.1') is None
    assert manager.enqueue_automatic('wow_anniversary', '2.5.5.1') is None
    assert [(j.client, j.status, j.automatic) for j in manager.jobs] == [
        ('wow', QUEUED, True), ('wow_classic', PAUSED, False), ('wow_anniversary', FAILED, False)]
    assert saved()['jobs'][0] == {'client': 'wow', 'kind': 'update', 'status': QUEUED, 'error': '',
                                  'automatic': True, 'version': '12.0.7.1'}


def test_automatic_updates_wait_for_any_game_of_the_folder_and_start_after_the_last(managers):
    manager = managers(auto_update=True)
    manager.enqueue_automatic('wow', '12.0.7.1')
    manager.set_playing(True)
    held = manager.job('wow')
    assert held.status == PAUSED and held.held
    manager.enqueue('wowf', 'install')                 # the user's own download is not held
    assert manager.enqueue_automatic('wow_classic', '5.5.3.1').status == PAUSED
    assert manager._next() is manager.job('wowf')
    manager.set_playing(False)
    assert [(j.client, j.status) for j in manager.jobs] == [
        ('wow', QUEUED), ('wowf', RUNNING), ('wow_classic', QUEUED)]


def test_recording_a_published_configuration_and_a_job_never_hold_the_folder_together(managers, monkeypatch):
    from scuffle import downloads
    manager = managers()
    manager.library.create()
    inside, release = threading.Event(), threading.Event()

    def refresh(library, code, client):
        inside.set()
        assert release.wait(10)
        return True
    monkeypatch.setattr(downloads, 'refresh_published', refresh)
    refreshing = threading.Thread(target=manager.refresh_published, args=('wow', None))
    refreshing.start()
    assert inside.wait(10)
    manager.enqueue('wowf', 'install')
    picked = []
    worker = threading.Thread(target=lambda: picked.append(manager._next()))
    worker.start()
    worker.join(0.2)
    assert worker.is_alive() and not picked             # the job waits for the folder
    release.set()
    refreshing.join(10)
    worker.join(10)
    assert picked == [manager.job('wowf')]
    # While that job runs, the next check's refresh leaves the folder to it.
    assert manager.refresh_published('wow', None) is False


@pytest.mark.parametrize('first', ['play', 'activation'])
def test_play_and_replacing_the_installed_build_exclude_each_other(managers, first):
    manager = managers(auto_update=True)
    job = manager.enqueue_automatic('wow', '12.0.7.1')
    assert manager._next() is job
    if first == 'play':
        manager.set_playing(True)
        assert manager._may_activate(job) is False and not manager.activating('wow')
    else:
        assert manager._may_activate(job) is True
        manager.set_playing(True)           # too late to stop it, so the start waits for it
        assert manager.activating('wow')


def test_an_update_waiting_for_the_connection_lets_others_go_first_and_waits_longer_each_time(managers, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr('scuffle.downloads.time.monotonic', lambda: now[0])
    manager = managers(auto_update=True)
    job = manager.enqueue_automatic('wow', '12.0.7.1')

    def lose(progressed=False):
        assert manager._next() is job
        with manager._lock:
            job.status, manager._current = manager._wait_for_connection(job, progressed=progressed), None
        return job.retry_at - now[0]
    waits = []
    for _ in range(6):
        waits.append(lose())
        now[0] = job.retry_at
    assert waits == [10, 30, 60, 120, 300, 300]
    assert lose(progressed=True) == 10              # it got further, so this is a new loss
    # Another download does not wait behind it. Once the wait is over it is queued like any other.
    other = manager.enqueue('wowf', 'update')
    assert manager._next() is other
    assert job.reconnecting
    now[0] = job.retry_at
    assert job.status == QUEUED and not job.reconnecting
    # A game that starts meanwhile holds it as any automatic update, and it starts right after the game.
    manager.set_playing(True)
    assert job.status == PAUSED and job.held
    manager.set_playing(False)
    assert job.status == QUEUED and not job.retry_at


def test_an_automatic_update_paused_or_resumed_by_hand_is_the_users_own(managers):
    manager = managers(auto_update=True)
    manager.enqueue_automatic('wow', '12.0.7.1')
    manager.enqueue_automatic('wowf', '12.0.7.1')
    manager.set_playing(True)
    manager.enqueue('wow', 'update')                   # Resume on the held update runs it now
    assert manager.job('wow').status == QUEUED and not manager.job('wow').automatic
    manager.pause('wowf')
    manager.set_playing(False)                         # the last game's exit resumes no user's pause
    assert manager.job('wowf').status == PAUSED and not manager.job('wowf').automatic


@pytest.mark.parametrize('consent', [True, False])
def test_an_interrupted_automatic_update_carries_on_after_a_restart_while_consent_lasts(managers, consent):
    manager = managers(auto_update=True)
    manager.library.create()
    manager.enqueue_automatic('wow', '12.0.7.1')
    manager.shutdown()                                 # closing Scuffle pauses it, which is no user's pause
    # Resuming other downloads on start is no consent to this one.
    restored = managers(auto_update=consent, resume_downloads=True)
    job = restored.job('wow')
    assert (job.status, job.automatic, job.version) == (QUEUED if consent else PAUSED, True, '12.0.7.1')


def test_auto_resume_waits_when_the_folder_is_gone_such_as_an_unmounted_drive(managers, tmp_path):
    import shutil
    manager = managers()
    manager.enqueue('wow', 'install')
    manager.pause_all()
    manager.library.create()
    shutil.rmtree(tmp_path / 'games')
    restored = managers(resume_downloads=True)
    assert restored.job('wow').status == PAUSED
    assert not (tmp_path / 'games').exists()


def test_a_failed_queue_save_never_stops_the_downloads(managers, monkeypatch):
    from scuffle import downloads
    manager = managers()
    def full(path, value):
        raise OSError(28, 'No space left on device')
    monkeypatch.setattr(downloads, 'atomic_json', full)
    job = manager.enqueue('wow', 'install')
    assert manager._next() is job and job.status == RUNNING


@pytest.mark.parametrize('status', [QUEUED, RUNNING, PAUSED, FAILED])
def test_uninstall_cannot_replace_a_download_job(managers, status):
    from scuffle.library import LibraryError
    manager = managers()
    existing = manager.enqueue('wow', 'update')
    existing.status = status
    with pytest.raises(LibraryError, match='download job'):
        manager.enqueue('wow', 'uninstall')
    assert manager.job('wow') is existing
    assert manager.library.has_download_job('wow')


def test_uninstall_queue_ignores_unstarted_requests_on_restore(managers):
    manager = managers()
    job = manager.enqueue('wow', 'uninstall', keep_settings=False)
    assert not job.keep_settings and saved()['jobs'][0]['kind'] == 'uninstall'
    assert managers().job('wow') is None


def test_uninstall_worker_uses_library_without_cdn_and_cannot_cancel(managers, monkeypatch):
    manager = managers()
    manager.library.create()
    calls = []
    def uninstall(code, *, keep_settings, progress):
        calls.append((threading.get_ident(), code, keep_settings))
        assert not manager.library.has_download_job(code)
        manager.pause(code)
        manager.cancel(code)
        assert not manager._pause.is_set() and not manager.current().cancel_requested
        progress({'stage': 'cleaning_up'})
        return {'uninstalled': code, 'backup': ''}
    monkeypatch.setattr(manager.library, 'uninstall', uninstall)
    monkeypatch.setattr(manager, 'client_factory', lambda *args: pytest.fail('Uninstall must not use the CDN'))
    job = manager.enqueue('wow', 'uninstall', keep_settings=False)
    finished = threading.Event()
    manager.listeners.append(lambda job: finished.set() if job.status in {DONE, FAILED} else None)
    # This fixture suppresses the constructor's worker, so explicitly start the real loop.
    # Bind the production implementation saved before the fixture patched scheduling.
    worker = threading.Thread(target=REAL_DOWNLOAD_RUN, args=(manager,), daemon=True)
    worker.start()
    assert finished.wait(5)
    manager.shutdown()
    worker.join(5)
    assert job.status == DONE and job.result['uninstalled'] == 'wow'
    assert calls == [(worker.ident, 'wow', False)] and worker.ident != threading.get_ident()
    assert job.stage == 'cleaning_up'


# Keep a handle to the real worker; the managers fixture only replaces scheduling.
REAL_DOWNLOAD_RUN = DownloadManager._run


def test_uninstall_worker_reports_database_errors(managers, monkeypatch):
    import sqlite3
    manager = managers()
    manager.library.create()
    def fail(*args, **kwargs):
        raise sqlite3.OperationalError('Cannot read the content inventory')
    monkeypatch.setattr(manager.library, 'uninstall', fail)
    job = manager.enqueue('wow', 'uninstall')
    finished = threading.Event()
    manager.listeners.append(lambda job: finished.set() if job.status in {DONE, FAILED} else None)
    worker = threading.Thread(target=REAL_DOWNLOAD_RUN, args=(manager,), daemon=True)
    worker.start()
    try:
        assert finished.wait(5)
        assert job.status == FAILED and job.error == 'Cannot read the content inventory'
        assert manager.current() is None
    finally:
        manager.shutdown()
        worker.join(5)


def test_a_long_stage_before_the_transfer_reports_its_count_until_bytes_move(managers, monkeypatch):
    from scuffle import downloads
    manager = managers()
    seen = []

    class Updater:
        def __init__(self, *args, progress, **kwargs):
            self.progress = progress

        def run(self, **options):
            self.progress({'stage': 'planned', 'objects': 9, 'encoded_bytes': 100, 'missing_objects': 1,
                           'missing_bytes': 10})
            self.progress({'stage': 'cdn_indexes', 'missing_objects': 1})
            self.progress({'stage': 'cdn_indexes', 'done': 1200, 'total': 1411})
            seen.append(manager.current().step)
            self.progress({'stage': 'downloading', 'done': 8, 'total': 9, 'bytes': 90, 'total_bytes': 100})
            seen.append(manager.current().step)
            return {}

        def close(self):
            pass
    monkeypatch.setattr(downloads, 'Updater', Updater)
    monkeypatch.setattr(manager, 'client_factory', lambda *args: None)
    monkeypatch.setattr(manager.library, 'cleanup', lambda **kwargs: {})
    job = manager.enqueue('wow', 'install')
    finished = threading.Event()
    manager.listeners.append(lambda job: finished.set() if job.status in {DONE, FAILED} else None)
    worker = threading.Thread(target=REAL_DOWNLOAD_RUN, args=(manager,), daemon=True)
    worker.start()
    assert finished.wait(5)
    manager.shutdown()
    worker.join(5)
    assert job.status == DONE, job.error
    assert seen == [(1200, 1411), None]


def battle_net_copy(store_root, folder, code='wowf', client='_forever_'):
    """A Battle.net-style installation whose content is the given store's, with a client folder of settings."""
    import shutil
    shutil.copytree(store_root / 'Data', folder / 'Data')
    (folder / '.build.info').write_text(f'Branch!STRING:0|Product!STRING:0\neu|{code}\n')
    game = folder / client
    (game / 'WTF/Account/ME').mkdir(parents=True)
    (game / '.flavor.info').write_text(f'Product Flavor!STRING:0\n{code}\n')
    (game / 'Wow.exe').write_bytes(b'inert')
    (game / 'WTF/Config.wtf').write_bytes(b'SET gxWindow "1"\n')
    (game / 'WTF/Account/ME/bindings-cache.wtf').write_bytes(b'bind')
    (game / 'Interface/AddOns/Bag').mkdir(parents=True)
    (game / 'Interface/AddOns/Bag/Bag.toc').write_bytes(b'## Title: Bag')
    return folder


def tree(folder):
    return {str(p.relative_to(folder)): (p.read_bytes() if p.is_file() else None, p.stat().st_mtime_ns)
            for p in sorted(folder.rglob('*'))}


def importable(tmp_path):
    """An installation that holds a whole build, and the CDN that publishes the build."""
    from test_library import FixtureCDN, SyntheticBuild, seed_store
    build = SyntheticBuild()
    source = battle_net_copy(seed_store(tmp_path / 'store', build), tmp_path / 'bnet/World of Warcraft')
    return source, FixtureCDN(build, tmp_path / 'cache')


def test_an_import_seeds_the_install_and_copies_settings_without_changing_the_source(managers, tmp_path):
    source, cdn = importable(tmp_path)
    before = tree(source)
    manager = managers()
    manager.client_factory = lambda code, region: cdn
    manager.enqueue('wowf', 'install', seed_from=str(source), copy_settings=True)
    job = manager._next()
    result = manager._execute(job)
    assert result['complete'] and result['downloaded_objects'] == 0 and not cdn.fetched_keys
    game = manager.library.root / '_forever_'
    # The user's Config.wtf replaces the default one the install wrote.
    assert (game / 'WTF/Config.wtf').read_bytes() == b'SET gxWindow "1"\n'
    assert (game / 'WTF/Account/ME/bindings-cache.wtf').read_bytes() == b'bind'
    # The install made INTERFACE for its own file. Addons join it instead of a second spelling beside it.
    assert (game / 'INTERFACE/AddOns/Bag/Bag.toc').read_bytes() == b'## Title: Bag'
    assert [n for n in os.listdir(game) if n.lower() == 'interface'] == ['INTERFACE']
    assert result['settings']['copied'] == 3
    assert tree(source) == before


def test_closing_stops_the_settings_copy_between_files_and_a_resumed_import_copies_the_rest(
        managers, tmp_path, monkeypatch):
    source, cdn = importable(tmp_path)
    addon = source / '_forever_/Interface/AddOns/Bag'
    for index in range(200):
        (addon / f'{index}.lua').write_bytes(b'code %d' % index)

    def run(manager, closes):
        """What the worker does until Scuffle closes."""
        manager.client_factory = lambda code, region: cdn
        manager.listeners.append(lambda job: manager._stopping or (closes(job) and manager.shutdown()))
        manager.enqueue('wowf', 'install')         # Resume
        REAL_DOWNLOAD_RUN(manager)
        return manager.job('wowf')

    # Closed before the first file, so the Config.wtf the install wrote is still there to replace.
    manager = managers()
    manager.enqueue('wowf', 'install', seed_from=str(source), copy_settings=True)
    game = manager.library.root / '_forever_'
    assert run(manager, lambda job: job.stage == 'copying_settings').status == PAUSED
    assert b'gxWindow' not in (game / 'WTF/Config.wtf').read_bytes() and not (game / 'WTF/Account').exists()
    (game / 'WTF/Account/ME').mkdir(parents=True)
    (game / 'WTF/Account/ME/bindings-cache.wtf').write_bytes(b'made here')

    # Closed again halfway. Several threads copy, so the count of the moment is asked, not each step.
    manager, copied, copy = managers(), [], imports._synced_copy
    @contextmanager
    def close_halfway(*args):
        with copy(*args) as made:
            yield made
        copied.append(args)
        if len(copied) >= 50 and not manager._stopping:
            manager.shutdown()
    monkeypatch.setattr(imports, '_synced_copy', close_halfway)
    assert run(manager, lambda job: False).status == PAUSED
    done, total = manager.job('wowf').step
    assert 0 < done <= len(copied) + 1 < 100 and total == 203

    job = run(managers(), lambda job: job.status == DONE)
    settings = job.result['settings']
    # What the closed runs copied counts too. Only the file made here was kept.
    assert (settings['copied'], settings['kept'], settings['failed']) == (202, 1, 0)
    assert job.step is None and len(copied) == 202
    assert (game / 'WTF/Config.wtf').read_bytes() == b'SET gxWindow "1"\n'
    assert (game / 'WTF/Account/ME/bindings-cache.wtf').read_bytes() == b'made here'
    assert {p.name: p.read_bytes() for p in (game / 'INTERFACE/AddOns/Bag').iterdir()} == \
        {p.name: p.read_bytes() for p in addon.iterdir()}


def test_an_import_keeps_its_source_through_a_restart_and_a_retry(managers, tmp_path):
    source = str(tmp_path / 'bnet/World of Warcraft')
    manager = managers()
    manager.enqueue('wow', 'install', seed_from=source, copy_settings=True)
    manager.enqueue('wowf', 'install')
    manager.enqueue('wowt', 'install', seed_from='relative/World of Warcraft')
    manager.pause_all()
    restored = managers()
    job = restored.job('wow')
    assert (job.seed_from, job.copy_settings) == (source, True)
    assert restored.job('wowf').seed_from == ''
    # A relative source is kept as the full path it meant when it was queued.
    assert restored.job('wowt').seed_from == os.path.abspath('relative/World of Warcraft')
    job.status, job.error = FAILED, 'Lost the connection'
    retried = restored.enqueue('wow', 'install')       # Try again
    assert (retried.seed_from, retried.copy_settings) == (source, True)


def test_an_import_whose_source_is_gone_fails_clearly_before_reading_anything(managers, tmp_path):
    manager = managers()
    manager.client_factory = lambda *args: pytest.fail('A missing source must not start the install')
    manager.enqueue('wow', 'install', seed_from=str(tmp_path / 'unplugged/World of Warcraft'))
    job = manager._next()
    with pytest.raises(Exception, match='not available.*unplugged'):
        manager._execute(job)
    assert not manager.library.client_dir('wow').exists()


@pytest.mark.parametrize('case', ['inside_root', 'download_exists'])
def test_an_import_is_refused_inside_the_installation_folder_or_over_a_download(managers, tmp_path, case):
    from scuffle.library import LibraryError
    manager = managers()
    source = str(tmp_path / 'other')
    if case == 'inside_root':
        source = str(manager.library.root / 'World of Warcraft')
    else:
        manager.enqueue('wow', 'install')
    with pytest.raises(LibraryError):
        manager.enqueue('wow', 'install', seed_from=source)
    job = manager.job('wow')
    assert job is None or job.seed_from == ''


def test_an_import_uses_the_source_clients_region_over_settings_region(managers, tmp_path, monkeypatch):
    from scuffle import downloads
    source = tmp_path / 'bnet/World of Warcraft'
    (source / 'Data/data').mkdir(parents=True)
    (source / 'Data/data/0000000001.idx').write_bytes(b'x')
    (source / '_retail_').mkdir()
    (source / '.build.info').write_text(
        'Branch!STRING:0|Active!DEC:1|Version!STRING:0|Product!STRING:0\n'
        'us|1|12.1.5.70575|wow\n'
    )
    seen = []

    class DummyUpdater:
        def __init__(self, library, code, client, *, region, **kwargs):
            seen.append((code, region))
        def run(self, **options):
            return {'complete': True}
        def close(self):
            pass

    manager = managers(region='eu')
    manager.client_factory = lambda code, region: (code, region)
    monkeypatch.setattr(downloads, 'Updater', DummyUpdater)
    manager.enqueue('wow', 'install', seed_from=str(source))
    job = manager._next()
    manager._execute(job)
    assert seen == [('wow', 'us')]


@pytest.fixture
def working(tmp_path):
    """Queues with their real worker, for an installation of Forever and a CDN with a newer build."""
    from test_library import FixtureCDN, SyntheticBuild, run_build
    root = tmp_path / 'games'
    run_build(root, FixtureCDN(SyntheticBuild(), tmp_path / 'first'))
    update = FixtureCDN(SyntheticBuild('0.0.1.2', changed=b'version two'), tmp_path / 'update')
    made = []

    def create(folder=root, **kwargs):
        manager = DownloadManager(Settings(root=str(folder), **kwargs), Library(folder),
                                  client_factory=lambda code, region: update)
        made.append(manager)
        return manager

    yield create
    for manager in made:
        manager.shutdown()
        manager._worker.join(10)


def ended(job):
    from test_library import wait_until
    wait_until(lambda: job.status in {DONE, FAILED, PAUSED})
    return job.status


def damage_state(library, code='wowf', *, without=None, text=None):
    path = library.client_dir(code) / 'state.json'
    if text is None:
        text = json.dumps({k: v for k, v in json.loads(path.read_text()).items() if k != without})
    path.write_bytes(text.encode('latin-1'))


@pytest.mark.parametrize('kind', ['verify', 'update'])
@pytest.mark.parametrize('damage', [
    {'without': 'build_config'}, {'text': '{cut sho'}, {'text': '\xff'}, pytest.param({'text': '[' * 200_000}, id='nested')])
def test_a_job_that_meets_a_damaged_client_state_fails_in_words_and_the_queue_goes_on(working, damage, kind):
    from test_library import wait_until
    manager = working()
    damage_state(manager.library, **damage)
    job = manager.enqueue('wowf', kind)
    assert ended(job) == FAILED
    assert 'record of Forever is damaged' in job.error and 'state.json. Repair the client' in job.error
    wait_until(lambda: not manager.busy())
    assert ended(manager.enqueue('wow', 'update')) == FAILED         # the next job has its turn
    assert manager.job('wow').error == 'World of Warcraft is not installed'


@pytest.mark.parametrize('product, detail', [(b'{cut sho', 'JSONDecodeError'), (b'[]', 'AttributeError')])
def test_a_job_that_meets_what_nobody_foresaw_fails_in_words_and_the_queue_goes_on(working, product, detail):
    from test_library import wait_until
    manager = working()
    build = manager.client_factory('wowf', 'eu').build
    build.version['ProductConfig'] = hashlib.md5(product).hexdigest()
    build.configs[build.version['ProductConfig']] = product
    job = manager.enqueue('wowf', 'update')
    assert ended(job) == FAILED and 'may be damaged' in job.error and detail in job.error
    wait_until(lambda: not manager.busy())
    assert ended(manager.enqueue('wow', 'update')) == FAILED


def test_a_repair_writes_a_damaged_client_state_again_for_the_region_it_was_installed_for(working):
    manager = working(region='us', locale='deDE')
    asked, factory = [], manager.client_factory
    manager.client_factory = lambda code, region: (asked.append(region), factory(code, region))[1]
    preferences = manager.library.root / '_forever_/WTF/Config.wtf'
    preferences.write_bytes(b'the choices of the user')
    damage_state(manager.library, text='{"product": "wowf"}')
    job = manager.enqueue('wowf', 'repair')
    assert ended(job) == DONE, job.error
    state = manager.library.state('wowf')
    assert asked == ['eu'] and (state['region'], state['locale'], state['version']) == ('eu', 'enUS', '0.0.1.2')
    assert manager.library.playable('wowf') and preferences.read_bytes() == b'the choices of the user'


@pytest.mark.parametrize('name', ['common', 'wow', 'encoding'])
def test_a_repair_of_a_damaged_client_state_also_fetches_damaged_stored_content_again(working, name):
    from test_library import corrupt_stored_object
    manager = working()
    library = manager.library
    assert ended(manager.enqueue('wowf', 'update')) == DONE
    cdn = manager.client_factory('wowf', 'eu')
    broken = getattr(cdn.build, name)
    corrupt_stored_object(library.root, broken.ekey)
    for copy in library.metadata.glob(broken.ekey.hex() + '.*'):
        copy.unlink()           # the decoded copy beside the store would hide a damaged manifest
    damage_state(library, text='{}')
    cdn.metadata_keys.clear(), cdn.fetched_keys.clear()
    job = manager.enqueue('wowf', 'repair')
    assert ended(job) == DONE, job.error
    assert cdn.metadata_keys + cdn.fetched_keys == [broken.ekey]       # and nothing that is whole
    job = manager.enqueue('wowf', 'verify')
    assert ended(job) == DONE, job.error


def test_an_automatic_update_waits_for_the_game_of_a_client_with_a_damaged_record(working, tmp_path, monkeypatch):
    from test_library import FixtureCDN, SyntheticBuild, files_of, run_build, wait_until
    manager = working(auto_update=True)
    library = manager.library
    run_build(library.root, FixtureCDN(SyntheticBuild('0.0.2.2', changed=b'retail', product='wow', folder='_retail_'),
                                       tmp_path / 'retail'), product='wow')
    damage_state(library, 'wow', text='{}')
    game = library.root / '_retail_'
    games = [(7, str(game / 'Wow.exe'), str(game))]
    monkeypatch.setattr('scuffle.system.running_executables', lambda *names: list(games))
    stored = files_of(library.root / 'Data')
    job = manager.enqueue_automatic('wowf', '0.0.1.2')
    assert ended(job) == PAUSED and job.held
    assert files_of(library.root / 'Data') == stored and library.state('wowf')['version'] == '0.0.1.1'
    games.clear()
    manager.set_playing(False)              # what the window says once its scan finds no game
    wait_until(lambda: job.status == DONE)


def test_a_damaged_client_that_blizzard_no_longer_offers_is_forgotten_by_hand(working, tmp_path):
    import shutil
    from scuffle import move
    from scuffle.ngdp.cdn import CDNError
    from test_library import FixtureCDN, SyntheticBuild, files_of, info_rows, run_build, wait_until

    class Gone(FixtureCDN):
        def discover(self):
            raise CDNError('404')

    manager = working()
    library, factory = manager.library, manager.client_factory
    event = SyntheticBuild('0.0.3.3', changed=b'event content', product='wowe1', folder='_event_')
    run_build(library.root, FixtureCDN(event, tmp_path / 'event'), product='wowe1')
    manager.client_factory = lambda code, region: Gone(event, tmp_path / 'gone') if code == 'wowe1' else factory(code, region)
    damage_state(library, 'wowe1', text='{}')
    game = files_of(library.root / '_event_')
    job = manager.enqueue('wowe1', 'repair')
    assert ended(job) == FAILED and '404' in job.error
    assert 'delete the folder that file is in' in library.damage('wowe1')
    # As the message says. What the failed repair left behind goes with it.
    manager.cancel('wowe1')
    shutil.rmtree(library.client_dir('wowe1'))
    assert not library.damaged() and files_of(library.root / '_event_') == game
    wait_until(lambda: not manager.busy())
    job = manager.enqueue('wowf', 'update')
    assert ended(job) == DONE and 'deferred' not in job.result.get('cleanup', {}), job.error
    assert list(info_rows(library)) == ['wowf']
    move.refuse_busy(library, lambda: False)
    with library.locked():
        library.cleanup()


def test_a_damaged_uninstall_record_opens_the_queue_and_no_job_starts_by_itself(working):
    from test_library import files_of
    first = working()
    first.shutdown()
    first._worker.join(10)
    library = first.library
    atomic_json(data_dir() / 'downloads.json', {'root': str(library.root), 'jobs': [
        {'client': 'wowf', 'kind': 'update', 'status': QUEUED, 'error': ''},
        {'client': 'wow', 'kind': 'update', 'status': QUEUED, 'error': '', 'automatic': True, 'version': '9'}]})
    library.uninstall_record.write_text('{"code": "wowf"')
    before = files_of(library.root)
    manager = working(resume_downloads=True, auto_update=True)
    assert [(j.client, j.kind, j.status) for j in manager.jobs] == [('wowf', 'update', PAUSED), ('wow', 'update', PAUSED)]
    assert manager.enqueue_automatic('wow_classic', '1.2.3') is None and not manager.busy()
    # One the user asks for ends with what to do, and it can be taken off the list again.
    for kind in ('update', 'uninstall'):
        manager.cancel('wowf')
        job = manager.enqueue('wowf', kind)
        assert ended(job) == FAILED and str(library.uninstall_record) in job.error
    manager.cancel('wowf')
    assert manager.job('wowf') is None and files_of(library.root) == before


def test_a_move_that_meets_a_damaged_client_state_fails_in_words_and_the_queue_goes_on(working, tmp_path):
    from test_library import wait_until
    manager = working()
    damage_state(manager.library, without='folder')
    task = manager.start_move(str(tmp_path / 'elsewhere'))
    wait_until(lambda: not manager.busy())
    assert task.status == FAILED and 'record of Forever is damaged' in task.error
    assert ended(manager.enqueue('wow', 'update')) == FAILED


@pytest.mark.parametrize('text', ['{}', '[]', 'null', '{"product": "wowf"}', '{cut sho',
                                  pytest.param('[' * 200_000, id='nested')])
def test_a_damaged_client_state_does_not_keep_the_queue_from_opening(working, text):
    manager = working()
    manager.shutdown()
    damage_state(manager.library, text=text)
    assert ended(working().enqueue('wow', 'update')) == FAILED       # it opens, and its worker works


@pytest.mark.parametrize('text', ['[]', '{cut sho', pytest.param('[' * 200_000, id='nested')])
def test_a_damaged_identity_fails_the_job_and_the_queue_opens_and_goes_on(working, text):
    manager = working()
    manager.shutdown()
    (manager.library.state_dir / 'identity.json').write_text(text)
    manager = working()
    assert ended(manager.enqueue('wowf', 'update')) == FAILED
    assert ended(manager.enqueue('wow', 'update')) == FAILED


def test_settings_that_cannot_be_saved_after_an_automatic_update_do_not_end_the_queue(working):
    manager = working(auto_update=True)
    manager.settings.extra_clients.append('Not a code')      # saving raises more than a disk's OSError
    assert ended(manager.enqueue_automatic('wowf', '0.0.1.2')) == DONE
    assert ended(manager.enqueue('wow', 'update')) == FAILED         # the next job has its turn


def start_game_late(manager, monkeypatch, seen=lambda: None, *, staging=False):
    """Forever starts after the last regular look, so only the updater's own look finds it: after the
    last object, or with staging while the new files are written beside the installed ones."""
    from scuffle import downloads, library, system
    cdn, game, games = manager.client_factory('wowf', 'eu'), manager.library.executable('wowf'), []
    def processes(*names):
        if games:
            seen()
        return [(4242, str(game), str(game.parent))] if games else []
    monkeypatch.setattr(system, 'running_executables', processes)
    monkeypatch.setattr(downloads, 'GAME_CHECK', 60)
    if staging:
        decode = library.decode_blte
        def start_with_the_first_file(source, destination, *args):
            if 'staging' in destination.parts:
                games.append('wowf')
            return decode(source, destination, *args)
        monkeypatch.setattr(library, 'decode_blte', start_with_the_first_file)
        return games
    fetch = cdn.fetch_many
    def start_after_the_last_object(*args, **kwargs):
        yield from fetch(*args, **kwargs)
        games.append('wowf')
    monkeypatch.setattr(cdn, 'fetch_many', start_after_the_last_object)
    return games


@pytest.mark.parametrize('staging', [False, True])
@pytest.mark.parametrize('automatic', [True, False])
def test_a_game_that_starts_right_before_its_files_are_replaced_holds_only_an_automatic_update(
        working, monkeypatch, automatic, staging):
    manager = working(auto_update=True)
    games = start_game_late(manager, monkeypatch, staging=staging)
    job = manager.enqueue_automatic('wowf', '0.0.1.2') if automatic else manager.enqueue('wowf', 'update')
    if not automatic:
        assert ended(job) == FAILED and job.error == 'Close Forever before its files are replaced'
        assert manager.library.state('wowf')['version'] == '0.0.1.1' and manager.library.playable('wowf')
        assert not manager.activating('wowf')
        return
    assert ended(job) == PAUSED and job.held
    assert not manager.settings.auto_update_failures and manager.library.state('wowf')['version'] == '0.0.1.1'
    games.clear()
    manager.set_playing(False)              # what the window says once its scan finds no game
    from test_library import wait_until
    wait_until(lambda: job.status == DONE)
    assert manager.library.state('wowf')['version'] == '0.0.1.2'


@pytest.mark.parametrize('automatic', [True, False])
def test_a_pause_while_the_updater_looks_for_the_game_is_a_pause_and_no_failure(working, monkeypatch, automatic):
    manager = working(auto_update=True)
    start_game_late(manager, monkeypatch, seen=lambda: manager.pause('wowf'))
    job = manager.enqueue_automatic('wowf', '0.0.1.2') if automatic else manager.enqueue('wowf', 'update')
    assert ended(job) == PAUSED, job.error
    assert not job.held                     # the user's own pause, which no game's exit ends


def test_a_job_resumed_by_hand_during_a_game_lets_no_later_automatic_update_past_it(managers):
    manager = managers(auto_update=True)
    manager.set_game_running(True)          # pause_while_playing holds every job
    manager.set_playing(True)
    manager.enqueue('wowf', 'verify')
    job = manager.enqueue('wowf', 'verify')
    assert manager._next() is job           # resumed by hand, it runs during the game
    job.status, manager._current = DONE, None
    update = manager.enqueue_automatic('wowf', '0.0.1.2')
    assert update.status == PAUSED and update.held
    manager.set_game_running(False)
    manager.set_playing(False)
    assert update.status == QUEUED and not update.held


@pytest.mark.parametrize('mount_point', ['empty', 'missing'])
def test_nothing_is_installed_into_the_mount_point_of_a_drive_that_went_away(working, tmp_path, mount_point):
    manager = working(auto_update=True)
    root, drive = manager.library.root, tmp_path / 'drive'
    os.rename(root, drive)
    if mount_point == 'empty':
        root.mkdir()
    install = manager.enqueue('wow', 'install')
    assert ended(install) == FAILED and 'Connect its drive' in install.error
    update = manager.enqueue_automatic('wowf', '0.0.1.2')
    assert ended(update) == FAILED and 'Connect its drive' in update.error
    assert not root.exists() if mount_point == 'missing' else not any(root.iterdir())
    # The drive is back. The next check tries the update again at once.
    if mount_point == 'empty':
        root.rmdir()
    os.rename(drive, root)
    assert ended(manager.enqueue_automatic('wowf', '0.0.1.2')) == DONE


def test_a_folder_the_queue_made_itself_is_not_made_again_but_reinstalling_in_it_works(working, tmp_path):
    manager = working(tmp_path / 'new')
    for kind in ('install', 'uninstall', 'install'):
        job = manager.enqueue('wowf', kind)
        assert ended(job) == DONE, job.error
    os.rename(manager.library.root, tmp_path / 'drive')
    assert ended(manager.enqueue('wow', 'install')) == FAILED
    assert not manager.library.root.exists()


def test_an_installation_the_queue_made_counts_as_seen_even_when_the_job_then_cannot_take_it(
        working, tmp_path, monkeypatch):
    from scuffle.library import LibraryError
    manager = working(tmp_path / 'new')
    def taken(library):
        raise LibraryError('Another Scuffle operation is running')
    with monkeypatch.context() as patch:
        patch.setattr(Library, 'locked', taken)
        assert ended(manager.enqueue('wowf', 'install')) == FAILED
    os.rename(manager.library.root, tmp_path / 'drive')
    install = manager.enqueue('wowf', 'install')
    assert ended(install) == FAILED and 'Connect its drive' in install.error
    assert not manager.library.root.exists()


@pytest.mark.parametrize('seen_by', ['check', 'uninstall', 'move', 'update', 'late uninstall'])
def test_a_drive_that_came_back_after_the_queue_opened_counts_as_seen(
        working, tmp_path, monkeypatch, seen_by):
    from test_library import wait_until
    root, drive = tmp_path / 'games', tmp_path / 'drive'
    os.rename(root, drive)
    manager = working()
    os.rename(drive, root)
    if seen_by == 'check':
        manager.refresh_published('wowf', manager.client_factory('wowf', 'eu'))      # as every update check does
    elif seen_by == 'uninstall':
        assert ended(manager.enqueue('wowf', 'uninstall')) == DONE
    elif seen_by in ('update', 'late uninstall'):
        exists = [False]                # it comes back after the look before the job
        real = Library.exists
        monkeypatch.setattr(Library, 'exists', lambda library: exists.pop() if exists else real(library))
        assert ended(manager.enqueue('wowf', seen_by.split()[-1])) == DONE
        assert not exists
    else:
        task = manager.start_move(str(root / 'inside'))         # which is refused
        wait_until(lambda: not manager.busy())
        assert task.status == FAILED
    os.rename(root, drive)
    root.mkdir()
    install = manager.enqueue('wow', 'install')
    assert ended(install) == FAILED and 'Connect its drive' in install.error
    assert not any(root.iterdir())


def not_ready(name):
    """What Windows raises for a drive without its disk."""
    failure = PermissionError(errno.EACCES, 'The device is not ready', name)
    failure.winerror = 21
    return failure


@pytest.mark.parametrize('failure, away', [
    (lambda name: PermissionError(errno.EACCES, 'Permission denied', name), False),
    (lambda name: OSError(errno.EIO, 'Input/output error', name), True), (not_ready, True)])
def test_only_a_missing_drive_asks_for_the_drive_and_the_log_keeps_the_reason(
        working, unreadable, caplog, failure, away):
    manager = working()
    identity = manager.library.state_dir / 'identity.json'
    def stop_answering(code, region):
        raise failure(str(identity))
    manager.client_factory = stop_answering         # from the middle of the job on
    with caplog.at_level(logging.INFO, 'scuffle'), unreadable(identity, failure):
        job = manager.enqueue('wowf', 'update')
        assert ended(job) == FAILED
    reason = failure('').strerror
    assert ('Connect its drive' in job.error) == away and (reason in job.error) != away
    assert reason in caplog.text


def test_resuming_a_stopping_automatic_update_by_hand_is_saved_and_told_at_once(managers):
    manager = managers(auto_update=True)
    manager.library.create()
    job = manager.enqueue_automatic('wow', '12.0.7.1')
    assert manager._next() is job
    manager.set_playing(True)                          # it stops, once its current object is stored
    told = []
    manager.listeners.append(told.append)
    assert manager.enqueue('wow', 'update') is job
    # Scuffle crashes here. The update is the user's own, which only another choice carries on.
    restored = managers(auto_update=True).job('wow')
    assert not restored.automatic and restored.status == PAUSED
    assert told == [job] and not job.held


@pytest.mark.parametrize('stage', ['objects', 'files'])
def test_pausing_the_check_of_a_small_installation_stops_it(working, monkeypatch, stage):
    from scuffle import library
    from scuffle.ngdp.store import CascStore
    manager, looked = working(), []
    owner, name = (CascStore, 'verify') if stage == 'objects' else (library, 'md5_file')
    look = getattr(owner, name)
    def pause_at_the_first(*args):
        looked.append(args)
        if len(looked) == 1:
            manager.pause('wowf')
        return look(*args)
    monkeypatch.setattr(owner, name, pause_at_the_first)
    job = manager.enqueue('wowf', 'verify')
    assert ended(job) == PAUSED and len(looked) == 1
    manager.enqueue('wowf', 'verify')                  # Resume
    from test_library import wait_until
    wait_until(lambda: job.status in {DONE, FAILED})
    assert job.status == DONE, job.error


def test_a_failure_from_a_clock_that_was_ahead_does_not_hold_the_update_back(managers):
    import time
    manager = managers(auto_update=True)
    manager.settings.auto_update_failures['wow'] = {'version': '12.0.7.1', 'at': int(time.time()) + 86400}
    assert manager.enqueue_automatic('wow', '12.0.7.1')
