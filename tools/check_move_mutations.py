"""Deliberately break moving the installation folder and require the move tests to catch it.

Run with nix develop -c python3 tools/check_move_mutations.py.
Sources are restored after every mutation. Reports stay in .pytest_cache.
"""
from check_uninstall_mutations import ROOT, replace, run

OUTPUT = ROOT / '.pytest_cache' / 'move-mutations'
MOVE = 'src/scuffle/move.py'
LIB = 'src/scuffle/library.py'
QUEUE = 'src/scuffle/downloads.py'
LAUNCH = 'src/scuffle/launch.py'
APP = 'src/scuffle/ui/app.py'
MOVE_FLOW = 'src/scuffle/ui/move_flow.py'


def test(name, parameter='', file='move'):
    return f'tests/test_{file}.py::test_{name}{parameter}'


CARRY = test('move_carries_every_client_to_the_new_folder')
REFUSE = test('move_refuses_in_plain_words_and_changes_nothing')
BUSY = test('nothing_starts_during_a_move_and_cancel_leaves_the_source_as_it_was')
CRASH = test('a_crash_at_any_step_leaves_one_complete_folder_and_recovery_settles_it')
ONLY_COPY = test('finishing_a_move_never_deletes_the_only_copy')
NEW_FILES = test('files_put_into_the_new_folder_stay_when_the_copy_is_undone')
OLD_FILES = [test('recovery_keeps_what_the_user_changed_in_the_old_folder', f'[{case}]')
             for case in ('switched-right', 'deleting-right', 'switched-ahead')]
AWAY = test('a_drive_away_at_the_recovery_does_not_lock_the_installation')
PARTLY = test('an_old_folder_deleted_in_part_goes_although_the_new_one_was_used_since')
ARRIVES = test('what_arrives_while_a_folder_is_deleted_stays')
RETRY = test('a_move_can_be_tried_again_at_once_after_the_old_folder_changed')
AFTER_CRASH = test('after_a_crash_only_copies_of_what_changed_since_go')
OTHER_ACCOUNT = test('a_start_of_another_account_leaves_a_folder_closed_while_it_moves')
LATE_SAVE = test('a_setting_that_failed_after_it_was_written_names_the_old_folder_again')
UI_MOVE = test('move_takes_the_installation_to_the_chosen_folder_and_the_window_follows', file='ui')
UI_RECOVER = test('the_window_undoes_a_move_a_crash_cut_short_before_it_opens_the_folder', file='ui')
UI_OFFER = test('move_is_offered_only_without_a_download_or_a_game', file='ui')
# Each mutation removes one guarantee the move gives, not an assertion or its wording.
MUTATIONS = [
    ('forget-setting-after-rename', [CARRY + '[new-same]', CARRY + '[empty-same]', UI_MOVE], [
        replace(MOVE, "    try:\n        save_root(settings, target)\n    except OSError as error:\n        # The setting",
                "    try:\n        pass\n    except OSError as error:\n        # The setting")]),
    ('forget-setting-after-copy', [CARRY + '[new-other]', CARRY + '[empty-other]'], [
        replace(MOVE, "    try:\n        save_root(settings, target)\n    except OSError as error:\n        record['phase']",
                "    try:\n        pass\n    except OSError as error:\n        record['phase']")]),
    ('skip-copy-check', [test('a_copy_that_lost_bytes_on_the_new_drive_is_never_switched_to')], [
        replace(MOVE, '    _verify(source, target, folders, files, cancelled)\n', '')]),
    ('delete-source-before-switch', [CRASH + '[other]'], [
        replace(MOVE, "    record['phase'] = 'switched'\n    write_journal(record)\n    try:",
                "    _delete_marked(record, old=True)\n"
                "    record['phase'] = 'switched'\n    write_journal(record)\n    try:")]),
    ('undo-a-switched-move', [CRASH + '[other]'], [
        replace(MOVE, "switched = record['phase'] in ('switched', 'deleting')", 'switched = False')]),
    ('trust-the-rename-side-blindly', [CRASH + '[same]'], [
        replace(MOVE, '        if marker_token(target) == token:\n            switched = True',
                '        if True:\n            switched = True')]),
    ('delete-without-the-token', [test('recovery_never_deletes_a_folder_the_move_did_not_make')], [
        replace(MOVE, "        partial = record['mode'] == 'copy' and marker_token(target) == token",
                "        partial = record['mode'] == 'copy'"),
        replace(MOVE, "    if marker_token(root) == record['token']:", '    if True:')]),
    ('trust-a-vanished-copy', [test('recovery_keeps_the_old_folder_when_the_new_one_vanished_after_a_crash')], [
        replace(MOVE, '        if switched and not Library(target).exists():', '        if False:')]),
    ('forget-the-failed-save', [test('recovery_deletes_nothing_while_the_setting_cannot_be_saved')], [
        replace(MOVE, '        settings.root = previous\n        raise', '        raise')]),
    ('trust-the-unrecorded-phase', [test('a_switch_the_journal_could_not_record_is_undone')], [
        replace(MOVE, '                persisted = read_journal()', '                persisted = record')]),
    ('open-the-copy-before-cleanup', [CARRY + '[new-other]', CARRY + '[empty-other]'], [
        replace(MOVE, "    emit({'stage': 'removing_old'})\n    leftover, kept",
                "    clear_marker(target)\n    emit({'stage': 'removing_old'})\n    leftover, kept")]),
    ('delete-the-only-copy', [f'{ONLY_COPY}[{now}]' for now in ('old_leads_to_new', 'new_leads_to_old', 'new_lies_in_old')], [
        replace(MOVE, '        if os.path.samefile(source, target):', '        if False:'),
        replace(MOVE, 'if any(os.path.samestat(info, stays) for info in folders.values()):', 'if False:')]),
    ('delete-the-users-files', [f'{NEW_FILES}[{ends}]' for ends in ('cancelled', 'incomplete', 'same_name')]
     + OLD_FILES + [AFTER_CRASH], [
        replace(MOVE, '(made.get(name) == _stamp(info) or goes(name, info))', 'True')]),
    ('delete-what-only-this-folder-has', OLD_FILES + [AFTER_CRASH], [
        replace(MOVE, '        except (FileNotFoundError, NotADirectoryError):\n            return False\n',
                '        except (FileNotFoundError, NotADirectoryError):\n            return True\n')]),
    ('trust-times-alone', OLD_FILES + [AFTER_CRASH], [
        replace(MOVE, 'or changed(namesake, not old) and not changed(info, old)', 'or not changed(info, old)')]),
    ('trust-an-older-date', OLD_FILES[:2], [
        replace(MOVE, '(max(info.st_mtime_ns, info.st_ctime_ns) if in_old else info.st_mtime_ns)', 'info.st_mtime_ns')]),
    ('keep-old-versions', [PARTLY, AFTER_CRASH], [
        replace(MOVE, '                or changed(namesake, not old) and not changed(info, old)\n', '')]),
    ('forget-what-this-move-made', [RETRY], [
        replace(MOVE, 'made.get(name) == _stamp(info) or ', ''),
        replace(MOVE, 'name in made or ', '')]),
    ('delete-what-arrives', [f'{ARRIVES}[old]', f'{ARRIVES}[new]'], [
        replace(MOVE, '            if folder and not os.listdir(path):\n                done = _remove(os.rmdir, path) and done',
                '            if folder:\n                done = remove_tree(path) and done')]),
    ('delete-what-changes-meanwhile', [f'{ARRIVES}[old]', f'{ARRIVES}[new]'], [
        replace(MOVE, '        if seen and _stamp(', '        if False and _stamp(')]),
    ('delete-under-a-game-with-a-damaged-state',
     [test('an_old_folder_whose_client_state_is_damaged_stays_while_its_game_runs')], [
        replace(MOVE, '        if old:\n            raise\n', '')]),
    ('open-what-another-account-moves', [f'{OTHER_ACCOUNT}[copying]'], [
        replace(MOVE, ' and not _moved_by_another(Path(root)):', ':')]),
    ('mark-the-old-folder-only-once', [f'{OTHER_ACCOUNT}[starting]'], [
        replace(MOVE, "    put_marker(source, record)\n    done, last", '    done, last')]),
    ('open-what-names-a-private-folder', [test('a_marker_that_names_a_private_folder_of_another_account_stays')], [
        replace(MOVE, '        except PermissionError:\n            return True\n', '')]),
    ('wait-for-folders-nobody-uses', [test('a_move_whose_folders_are_gone_is_forgotten_once_another_installation_is_used', f'[{phase}]')
                                      for phase in ('copying', 'deleting')], [
        replace(MOVE, '    if problem:\n        if not settings.root', '    if problem:\n        if True or not settings.root')]),
    ('settle-while-the-drive-is-away', [f'{AWAY}[{drives}-{point}]' for drives in ('same', 'other')
                                        for point in ('missing', 'empty')], [
        replace(MOVE, '        elif Library(source).exists() or Library(target).exists():', '        elif True:'),
        replace(MOVE, '    if not switched and not problem and not Library(source).exists():', '    if False:')]),
    ('leave-an-old-marker', [test('an_installation_an_earlier_version_left_locked_opens_again')], [
        replace(MOVE, '            _clear_stale_marker(settings.root)\n', '')]),
    ('trust-the-setting-in-memory', [f'{LATE_SAVE}[same]', f'{LATE_SAVE}[other]'], [
        replace(MOVE, ' or same_place(settings_module.Settings.load().root, target):', ':')]),
    ('stop-at-a-damaged-client-state', [test('a_client_state_cut_short_in_the_copy_does_not_block_its_removal')], [
        replace(MOVE, '        return False        # its state was cut short', '        raise               # its state was cut short')]),
    ('move-while-busy', [REFUSE + '[running-Close World of Warcraft]', REFUSE + '[job-Finish or remove every download]'], [
        replace(MOVE, '            refuse_busy(library, has_jobs)\n', '')]),
    ('move-links-and-mounts', [REFUSE + '[link-link at _retail_/INTERFACE/elsewhere]', REFUSE + '[mount-mounted at]'], [
        replace(MOVE, "if stat.S_ISLNK(info.st_mode) or getattr(path, 'is_junction', lambda: False)():", 'if False:'),
        replace(MOVE, '    if mounted:\n', '    if False:\n')]),
    ('ignore-free-space', [REFUSE + '[space-free, but the installation needs]'], [
        replace(MOVE, '    if free < total + SPARE:\n        raise', '    if False:\n        raise')]),
    ('accept-any-destination', [REFUSE + f'[{case}]' for case in (
            'not_empty-not empty', 'file-a file, not a folder', 'inside-inside the installation folder',
            'no_parent-does not exist')], [
        replace(MOVE, '            target = check_destination(library, destination)\n',
                '            target = Path(destination)\n')]),
    ('lock-ignores-the-marker', [BUSY], [
        replace(LIB, '                if self.moving():\n                    # Checked', '                if False:\n                    # Checked')]),
    ('queue-during-a-move', [BUSY], [
        replace(QUEUE, "            if self.moving and self.moving.active:\n                raise LibraryError('Wait until",
                "            if False:\n                raise LibraryError('Wait until")]),
    ('play-during-a-move', [BUSY], [
        replace(LAUNCH, '        if self.library.moving():', '        if False:')]),
    ('ignore-cancel', [BUSY], [
        replace(QUEUE, 'cancelled=lambda: task.cancel_requested or self._stopping', 'cancelled=lambda: False')]),
    ('window-skips-recovery', [UI_RECOVER], [
        replace(APP, '        self.move_notice = recover_move(self.settings)', '        self.move_notice = None')]),
    ('worker-skips-the-leftover-copy', [UI_RECOVER], [
        replace(QUEUE, '        if record:\n            self.moving = MoveTask(', '        if False:\n            self.moving = MoveTask(')]),
    ('offer-move-while-busy', [UI_OFFER + '[job]', UI_OFFER + '[game]'], [
        replace(MOVE_FLOW, '    def reason(self) -> str:\n        """Why the installation folder cannot move now, or nothing."""\n',
                '    def reason(self) -> str:\n        """Why the installation folder cannot move now, or nothing."""\n        return \'\'\n')]),
]


def main():
    run(MUTATIONS, OUTPUT, lambda test_id: test_id.startswith('tests/test_move.py::')
        or 'tests/test_ui.py::test_move_' in test_id or UI_RECOVER in test_id)


if __name__ == '__main__':
    main()
