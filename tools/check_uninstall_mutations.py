"""Deliberately break uninstall behavior and require each new test to catch it.

Run with nix develop -c python3 tools/check_uninstall_mutations.py.
Sources are restored after every mutation. Reports stay in .pytest_cache.
"""
from pathlib import Path
import importlib.util
import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / '.pytest_cache' / 'uninstall-mutations'
LIB = 'src/scuffle/library.py'
STORE = 'src/scuffle/ngdp/store.py'
SYSTEM = 'src/scuffle/system.py'
QUEUE = 'src/scuffle/downloads.py'
APP = 'src/scuffle/ui/app.py'
UPDATES = 'src/scuffle/ui/updates.py'
CLIENT_PAGE = 'src/scuffle/ui/pages/client.py'
UNINSTALL_PAGE = 'src/scuffle/ui/pages/uninstall.py'


def test(file, name, parameter=''):
    return f'tests/test_{file}.py::test_uninstall_{name}{parameter}'


def replace(path, old, new):
    return (path, old, new)


def method(path, name, next_name, body):
    source = (ROOT / path).read_text()
    start = source.index(f'    def {name}(')
    end = source.index(f'    def {next_name}(', start)
    old = source[start:end]
    signature = old[:old.index('\n') + 1]
    return replace(path, old, signature + body + '\n')


REMOVAL = test('library', 'removes_only_selected_client_and_unused_content')
BACKUP = test('library', 'settings_backup_preserves_user_files')
BUSY = test('library', 'refuses_busy_client_without_changing_files')
MENU = test('ui', 'menu_is_only_available_for_idle_installed_clients')
FLOW = test('ui', 'confirmation_cancel_and_explicit_choice')
WORKER = test('downloads', 'worker_uses_library_without_cdn_and_cannot_cancel')
RECREATED = test('library', 'recovery_leaves_a_folder_made_in_the_old_place_since')
STORE_TESTS = 'tests/test_store.py::test_'       # the cleanup after an uninstall deletes there
# Each mutation changes a behavior, rather than the assertion or its error text.
MUTATIONS = [
    ('skip-cleanup', [REMOVAL, test('library', 'defers_cleanup_while_another_client_runs')], [
        replace(LIB, 'cleanup = self.cleanup(threshold=0.0)', 'cleanup = {}')]),
    ('skip-build-info', [REMOVAL], [
        replace(LIB, '        self.write_build_info()\n        self.uninstall_record.unlink()',
                '        self.uninstall_record.unlink()')]),
    ('discard-shared-content', [REMOVAL], [
        replace(LIB, "        live = self.state_dir / 'live.sqlite'\n",
                "        plans = []\n        live = self.state_dir / 'live.sqlite'\n")]),
    ('discard-settings', [BACKUP + '[True]'], [
        replace(LIB, "if record['keep_settings'] and system.present(trash):", 'if False and system.present(trash):')]),
    ('ignore-delete-settings-choice', [BACKUP + '[False]'], [
        replace(LIB, "if record['keep_settings'] and system.present(trash):", 'if system.present(trash):')]),
    ('allow-running-client', [BUSY + '[running]'], [
        replace(LIB, "if self.running(code):\n            raise LibraryError('Close the client before uninstalling')",
                "if False:\n            raise LibraryError('Close the client before uninstalling')")]),
    ('allow-pending-update', [BUSY + '[pending]', BUSY + '[empty_pending]'], [
        replace(LIB, 'if self.pending(code) is not None:', 'if False:')]),
    ('allow-download-job', [BUSY + '[job]'], [
        replace(LIB, 'if self.has_download_job(code):', 'if False:')]),
    ('skip-path-safety', [test('library', 'refuses_symlinks_without_touching_the_target'),
                          test('library', 'refuses_unsafe_or_other_client_folder'),
                          test('library', 'never_crosses_into_another_file_system')], [
        # Remove the cooperating checks as a unit, including the pre-existing
        # lock check. Leaving a second guard would produce an equivalent mutant.
        replace(LIB, '        self.reject_symlinks()\n', ''),
        replace(LIB, 'if self.state_dir.is_symlink() or self.uninstall_record.is_symlink():', 'if False:'),
        method(LIB, '_removal_path', '_removal_tree', '        return self.root / relative\n'),
        method(LIB, '_removal_tree', '_uninstall_folder', '        pass\n'),
        method(LIB, '_uninstall_folder', 'uninstall', '        return self.root / folder\n')]),
    ('skip-lock-recovery', [test('library', 'interruption_recovers_on_next_start')], [
        replace(LIB, 'if system.present(self.uninstall_record):', 'if False:')]),
    ('skip-startup-recovery', [test('library', 'restart_worker_finishes_journal_even_without_auto_resume')], [
        replace(QUEUE, 'if (code := library.removing()):', 'if False:')]),
    ('recover-over-running-game', [test('library', 'recovery_refuses_a_game_started_after_the_crash')], [
        replace(LIB, 'if self.runs_from(game):', 'if False:')]),
    ('take-unreadable-for-absent', [test('library', 'trash_stays_while_a_record_cannot_be_looked_at'),
                                    test('library', 'refuses_a_game_folder_that_cannot_be_looked_at'),
                                    'tests/test_library.py::test_cleanup_stops_at_a_client_that_cannot_be_looked_at',
                                    'tests/test_library.py::test_preferences_that_cannot_be_looked_at_are_not_replaced'], [
        replace(SYSTEM, 'except (FileNotFoundError, NotADirectoryError):', 'except OSError:')]),
    ('look-into-folders-of-no-client', [
        'tests/test_library.py::test_a_folder_that_is_no_client_and_cannot_be_looked_at_stops_only_the_cleanup'], [
        replace(LIB, 'if wanted(client.name) and system.present(client / name)]', 'if system.present(client / name)]')]),
    ('take-a-broken-link-for-a-state', [
        'tests/test_library.py::test_a_client_state_that_is_a_broken_link_is_not_installed_and_stops_the_cleanup'], [
        replace(LIB, 'return [code for code in self._recorded() if self.state(code)]', 'return self._recorded()')]),
    ('clean-up-past-a-broken-link', [
        'tests/test_library.py::test_a_client_state_that_is_a_broken_link_is_not_installed_and_stops_the_cleanup'], [
        replace(LIB, "for state in self._client_files('state.json', catalog.is_product):\n            code = state.parent.name\n",
                'for code in self.installed():\n')]),
    ('take-an-unreadable-link-for-a-missing-client', [
        'tests/test_library.py::test_a_linked_client_state_that_cannot_be_looked_at_is_no_missing_client'], [
        replace(LIB, '    except FileNotFoundError:\n        return None\n    except (ValueError, RecursionError)',
                '    except OSError:\n        return None\n    except (ValueError, RecursionError)')]),
    ('take-a-damaged-uninstall-record-for-none', [
        test('library', 'with_a_damaged_record_changes_nothing_until_the_user_settled_it')], [
        replace(LIB, '        raise DamagedRecord(problem)', '        return None')]),
    ('drop-the-row-of-a-damaged-client', [test('library', 'goes_on_beside_a_client_with_a_damaged_record')], [
        replace(LIB, 'return build_info(states, [rows[code] for code in damaged if code in rows])',
                'return build_info(states)')]),
    ('overlook-the-game-of-a-damaged-client', [
        'tests/test_downloads.py::test_an_automatic_update_waits_for_the_game_of_a_client_with_a_damaged_record'], [
        replace(LIB, 'clients = sorted(self.installed() + self.damaged())', 'clients = self.installed()')]),
    ('repair-without-reading-what-is-stored', [
        'tests/test_downloads.py::test_a_repair_of_a_damaged_client_state_also_fetches_damaged_stored_content_again[common]',
        'tests/test_downloads.py::test_a_repair_of_a_damaged_client_state_also_fetches_damaged_stored_content_again[encoding]'], [
        replace(LIB, 'self.check_stored = check_stored', 'self.check_stored = False')]),
    ('trust-the-record-of-another-client', [test('library', 'removes_a_client_beside_one_with_a_damaged_record')], [
        replace(LIB, 'for snapshot in (self.state(other.name), self.pending(other.name)):',
                "for snapshot in (json.loads((other / 'state.json').read_text()), self.pending(other.name)):")]),
    ('leave-an-earlier-attempts-moves-unsynced', [test('library', 'syncs_what_an_attempt_that_stopped_had_moved')], [
        replace(LIB, 'for folder in (backup, trash, self.clients_dir, self.root):', 'for folder in ():')]),
    ('publish-past-an-unreadable-runtime-map', [
        'tests/test_store.py::test_a_runtime_map_that_cannot_be_looked_at_stops_a_publish'], [
        replace(STORE, 'if system.present(shmem):', 'if shmem.exists():')]),
    ('leave-the-published-end-behind', [
        'tests/test_store.py::test_the_published_end_never_lies_past_the_segments_that_are_left'], [
        replace(STORE, 'WHERE (segment,tail_end)>(?,?)", (*end, *end))', 'WHERE 0 AND (segment,tail_end)>(?,?)", (*end, *end))')]),
    ('begin-an-update-check-that-cannot-run', [
        'tests/test_ui.py::test_an_update_check_that_cannot_read_the_folder_does_not_block_the_next'], [
        replace(UPDATES, 'for code in installed:', 'for code in library.installed():'),
        replace(UPDATES, 'installed = library.installed() ', 'installed = None ')]),
    ('split-the-mount-table-as-text', [test('library', 'sees_mounts_below_folders_with_any_name')], [
        replace(LIB, "in table.split(b'\\n')", 'in map(os.fsencode, os.fsdecode(table).splitlines())')]),
    ('change-what-a-link-points-to', [test('library', 'deletes_a_link_in_a_read_only_folder_and_leaves_its_target_alone')], [
        replace(LIB, 'mode = os.lstat(target).st_mode', 'mode = os.stat(target).st_mode')]),
    ('sync-one-side-of-a-rename', [test('library', 'syncs_both_folders_of_the_client_state_it_moves')], [
        replace(LIB, '            system.sync_directory(trash)\n            system.sync_directory(self.clients_dir)\n',
                '            system.sync_directory(self.clients_dir)\n')]),
    ('claim-a-recreated-game-folder', [RECREATED], [
        replace(LIB, 'game = None if system.present(trash) else ', 'game = ')]),
    ('hide-which-folder-blocks', [test('library', 'names_a_folder_that_is_not_the_clients_and_goes_on_without_it')], [
        replace(LIB, 'if not system.present(mark) or not stat.S_ISREG(mark.lstat().st_mode) \\\n                    or mark', 'if mark')]),
    ('forget-a-segment-only-in-memory', [STORE_TESTS + 'cleanup_forgets_a_segment_durably_before_its_file_goes'], [
        replace(STORE, 'synchronous=FULL")\n                try:\n                    self._db.execute("DELETE FROM segments',
                'synchronous=NORMAL")\n                try:\n                    self._db.execute("DELETE FROM segments')]),
    ('hide-why-a-cleanup-failed', [STORE_TESTS + 'a_cleanup_that_cannot_forget_reports_why_and_can_run_again'], [
        replace(STORE, '                except BaseException:\n                    self._db.rollback()\n                    raise\n', ''),
        replace(STORE, '\n        except BaseException:\n            self._db.rollback()\n            raise\n', '\n')]),
    ('stay-locked-after-a-power-loss',
     [STORE_TESTS + 'a_deleted_segment_whose_row_a_power_loss_brought_back_does_not_lock_the_store'], [
        replace(STORE, 'if durable and self._db.execute("SELECT 1 FROM objects WHERE segment=? LIMIT 1", (segment,)).fetchone():',
                'if durable:')]),
    ('hide-a-lost-segment', [STORE_TESTS + 'explicit_segment_repair_drops_damaged_inventory_and_preserves_other_segment[missing]'], [
        replace(STORE, 'if durable and self._db.execute("SELECT 1 FROM objects WHERE segment=? LIMIT 1", (segment,)).fetchone():',
                'if False:')]),
    ('take-on-a-forgotten-segment',
     [STORE_TESTS + 'a_cleanup_that_stops_before_it_deletes_a_segment_leaves_the_store_whole'], [
        replace(STORE, 'forgotten = segment not in known and segment < newest', 'forgotten = False')]),
    ('replace-existing-job', [test('downloads', 'cannot_replace_a_download_job')], [
        replace(QUEUE, "if kind == 'uninstall' and existing and existing.status != DONE and existing.kind != 'uninstall':",
                'if False:')]),
    ('restore-unconfirmed-uninstall', [test('downloads', 'queue_ignores_unstarted_requests_on_restore')], [
        replace(QUEUE, "('install', 'update', 'verify', 'repair'):",
                "('install', 'update', 'verify', 'repair', 'uninstall'):")]),
    ('use-updater-for-uninstall', [WORKER], [
        replace(QUEUE, "        if job.kind == 'uninstall':\n            job.stage", '        if False:\n            job.stage')]),
    ('lose-database-errors', [test('downloads', 'worker_reports_database_errors')], [
        replace(QUEUE, 'http.client.HTTPException, sqlite3.Error)', 'http.client.HTTPException)')]),
    ('show-menu-for-uninstalled-client', [MENU + '[none]'], [
        replace(CLIENT_PAGE, 'self.folder_action, self.uninstall_action, self.menu_separator',
                'self.folder_action, self.menu_separator')]),
    ('enable-menu-while-busy', [MENU + f'[{p}]' for p in ['running', 'external_running', 'queued', 'paused', 'failed', 'pending']], [
        replace(APP, '    def uninstall_reason(self, code: str) -> str:\n',
                "    def uninstall_reason(self, code: str) -> str:\n        return ''\n")]),
    ('unsafe-confirmation-default', [FLOW], [
        replace(UNINSTALL_PAGE, 'self.keep.setChecked(True)', 'self.keep.setChecked(False)')]),
    ('ignore-confirmed-choice', [FLOW], [
        replace(APP, 'keep_settings=page.keep.isChecked()', 'keep_settings=not page.keep.isChecked()')]),
    ('skip-final-busy-check', [test('ui', 'confirmation_rechecks_if_client_starts')], [
        replace(APP, 'reason = self.uninstall_reason(page.code)', "reason = ''")]),
    ('skip-storage-refresh', [test('ui', 'completion_refreshes_storage_and_not_installed_notice')], [
        replace(APP, "job.kind in {'install', 'update', 'repair', 'uninstall'}", "job.kind in {'install', 'update'}")]),
    ('lose-optional-client-notice', [test('ui', 'completion_refreshes_storage_and_not_installed_notice', '[wow_classic_era_ptr]')], [
        replace(APP, "client=job.client if job.client in self.client_list.rows else ''", 'client=job.client')]),
]


def run(mutations, output, expected) -> None:
    """Apply each mutation, run its tests, and require every expected test case to catch one.

    expected tells from a collected test id whether it belongs to the checked tests.
    """
    output.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    for name in ('XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME', 'APPDATA', 'LOCALAPPDATA'):
        env[name] = str(output / 'private-home' / name)
    env['QT_QPA_PLATFORM'] = 'offscreen'
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    results, covered = [], set()
    for name, tests, changes in mutations:
        originals = {path: (ROOT / path).read_text() for path, _, _ in changes}
        try:
            for path, old, new in changes:
                file = ROOT / path
                source = file.read_text()
                if old not in source:
                    raise RuntimeError(f'{name}: mutation anchor missing in {path}')
                file.write_text(source.replace(old, new))
                Path(importlib.util.cache_from_source(str(file))).unlink(missing_ok=True)
            report = output / f'{name}.xml'
            run = subprocess.run([sys.executable, '-m', 'pytest', '-q', *tests, f'--junitxml={report}'],
                                 cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
            (output / f'{name}.log').write_text(run.stdout + run.stderr)
            cases = list(ET.parse(report).getroot().iter('testcase'))
            killed = [c.attrib['name'] for c in cases if c.find('failure') is not None]
            passed = [c.attrib['name'] for c in cases if c.find('failure') is None]
            ok = run.returncode == 1 and killed and not passed
            covered.update(killed)
            results.append({'mutation': name, 'killed': killed, 'survived_or_error': passed, 'ok': bool(ok)})
            print(f'{name}: {len(killed)} test cases detected the mutation' + ('' if ok else ' FAILED'), flush=True)
        finally:
            for path, source in originals.items():
                (ROOT / path).write_text(source)
                Path(importlib.util.cache_from_source(str(ROOT / path))).unlink(missing_ok=True)
    collection = subprocess.run([sys.executable, '-m', 'pytest', '--collect-only', '-q'],
                                cwd=ROOT, env=env, capture_output=True, text=True, check=True)
    wanted = {line.split('::')[-1] for line in collection.stdout.splitlines() if '::' in line and expected(line)}
    missing = sorted(wanted - covered)
    summary = {'mutations': results, 'covered_test_cases': len(covered), 'missing': missing}
    (output / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
    print(f'Covered {len(covered)}/{len(wanted)} new test cases; report: {output / "summary.json"}')
    if missing or not all(row['ok'] for row in results):
        raise SystemExit(1)


def main():
    run(MUTATIONS, OUTPUT, lambda test_id: '::test_uninstall_' in test_id)


if __name__ == '__main__':
    main()
