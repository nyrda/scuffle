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
OLD_FILES = [test('recovery_keeps_what_the_user_changed_in_the_old_folder', f'[{phase}]')
             for phase in ('switched', 'deleting')]
AWAY = test('a_drive_away_at_the_recovery_does_not_lock_the_installation')
PARTLY = test('an_old_folder_deleted_in_part_goes_but_for_what_differs_since')
ARRIVES = test('what_arrives_while_a_folder_is_deleted_stays')
RETRY = test('a_move_can_be_tried_again_at_once_after_the_old_folder_changed')
AFTER_CRASH = test('after_a_crash_a_copy_goes_only_while_the_old_folder_holds_its_content')
RUNNING = [test('a_running_move_deletes_only_what_is_as_it_copied_it', f'[{folder}]') for folder in ('old', 'new')]
DISAPPEARS = test('deleting_stops_when_the_new_installation_disappears')
MADE_THERE = test('an_installation_the_user_made_at_the_new_place_is_not_taken_for_the_copy')
CLEARED = [test('a_rename_whose_marker_another_account_cleared_is_finished', f'[{marker}]')
           for marker in ('cleared', 'of_another_move')]
FAILS_LATE = test('what_fails_after_the_switch_waits_for_the_next_start')
LINKED_BACK = test('nothing_is_deleted_through_a_link_to_a_folder_the_user_moved')
MOVED_AWAY = test('a_folder_moved_away_and_linked_back_during_the_deletion_stays')
LINKS_IN = test('a_folder_the_new_one_has_only_as_a_link_into_the_old_one_stays')
OLD_STATE = test('an_old_folder_whose_client_state_is_damaged_stays_while_its_game_runs')
COPIED_STATE = test('a_client_state_damaged_in_the_copy_does_not_block_its_removal')
MADE_AGAIN = test('a_new_installation_at_a_place_of_a_dead_move_is_used')
NO_RECORD = test('an_installation_opens_after_the_user_deleted_the_record_of_its_move')
READ_ERROR = test('a_marker_that_fails_to_be_read_waits_for_the_next_start')
HELD_OPEN = test('a_rename_counts_as_done_while_its_record_is_held_open')
REPLACED = test('an_old_folder_replaced_by_a_link_to_the_new_one_during_the_deletion_stays')
LINKED_FILE = test('a_file_the_new_folder_has_only_as_a_link_to_the_old_one_stays')
LOSES = test('what_the_new_folder_loses_during_the_deletion_stays_in_the_old_one')
MADE_MEANWHILE = test('a_new_installation_in_the_place_of_the_copy_stops_the_deletion')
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
                "    _delete_marked(record, old=True, made=made)\n"
                "    record['phase'] = 'switched'\n    write_journal(record)\n    try:")]),
    ('undo-a-switched-move', [CRASH + '[other]'], [
        replace(MOVE, "switched = record['phase'] in ('switched', 'deleting') and", 'switched = False and')]),
    ('trust-the-rename-side-blindly', [CRASH + '[same]'], [
        replace(MOVE, '        if marker_token(target) == token:\n            switched = True',
                '        if True:\n            switched = True')]),
    ('delete-without-the-token', [test('recovery_never_deletes_a_folder_the_move_did_not_make')], [
        replace(MOVE, "            partial = record['mode'] == 'copy' and carries(target, token)",
                "            partial = record['mode'] == 'copy'"),
        replace(MOVE, "        if carries(root, record['token']):", '        if True:')]),
    ('trust-a-vanished-copy', [test('recovery_keeps_the_old_folder_when_the_new_one_vanished_after_a_crash')], [
        replace(MOVE, "in ('switched', 'deleting') and Library(target).exists()", "in ('switched', 'deleting')"),
        replace(MOVE, "        elif switched and record['phase'] == 'switched'", '        elif False')]),
    ('forget-the-failed-save', [test('recovery_deletes_nothing_while_the_setting_cannot_be_saved')], [
        replace(MOVE, '        settings.root = previous\n        raise', '        raise')]),
    ('trust-the-unrecorded-phase', [test('a_switch_the_journal_could_not_record_is_undone')], [
        replace(MOVE, '                persisted = read_journal()', '                persisted = record')]),
    ('open-the-copy-before-cleanup', [CARRY + '[new-other]', CARRY + '[empty-other]'], [
        replace(MOVE, "    emit({'stage': 'removing_old'})\n    leftover, kept",
                "    clear_marker(target)\n    emit({'stage': 'removing_old'})\n    leftover, kept")]),
    ('delete-the-only-copy', [f'{ONLY_COPY}[{now}]' for now in ('old_leads_to_new', 'new_leads_to_old', 'new_lies_in_old')], [
        replace(MOVE, '        if os.path.samefile(source, target):', '        if False:'),
        replace(MOVE, '    if is_link(root):\n        # The user', '    if False:\n        # The user'),
        replace(MOVE, 'or self.own & {_identity(self.other), _identity(self.installation.parent)}:', 'or False:'),
        replace(MOVE, '        if self.leads_back(folder):\n            return True\n', '')]),
    ('delete-the-users-files', [f'{NEW_FILES}[{ends}]' for ends in ('cancelled', 'incomplete', 'same_name')]
     + OLD_FILES + RUNNING + [AFTER_CRASH, PARTLY], [
        replace(MOVE, 'if self.file_goes(name, stamp):', 'if True:')]),
    ('delete-what-only-this-folder-has', OLD_FILES + [AFTER_CRASH], [
        replace(MOVE, '    except (FileNotFoundError, NotADirectoryError):\n        return False\n    if not stat.S_ISREG',
                '    except (FileNotFoundError, NotADirectoryError):\n        return True\n    if not stat.S_ISREG')]),
    ('compare-only-sizes', OLD_FILES + [AFTER_CRASH, RUNNING[0]], [
        replace(MOVE, "    with whole.open('rb') as left, part",
                "    if there.st_size == here.st_size:\n        return True\n    with whole.open('rb') as left, part")]),
    ('take-the-beginning-for-the-whole', OLD_FILES + RUNNING, [
        replace(MOVE, 'cut_short=crashed and not self.old', 'cut_short=True')]),
    ('keep-a-copy-cut-short', [AFTER_CRASH], [
        replace(MOVE, 'cut_short=crashed and not self.old', 'cut_short=False')]),
    ('ignore-what-changed-since-the-copy', RUNNING, [
        replace(MOVE, 'return copied is not None and copied == (', 'return copied is not None and bool(')]),
    ('remember-a-file-of-the-user', [test('a_file_put_in_the_place_of_one_being_copied_stays', '[Data/data/data.000]')], [
        replace(MOVE, 'if os.path.samestat(opened, copied):', 'if True:')]),
    ('delete-what-was-replaced-meanwhile', [test('a_file_replaced_while_it_is_compared_stays')], [
        replace(MOVE, '_stamp(os.lstat(path)) != stamp or ', '')]),
    ('look-again-before-the-checks', [test('a_file_replaced_during_the_checks_after_it_was_compared_stays')], [
        replace(MOVE, 'if self.file_goes(name, stamp):', 'if self.file_goes(name, stamp) and _stamp(os.lstat(path)) == stamp:'),
        replace(MOVE, '_stamp(os.lstat(path)) != stamp or ', '')]),
    ('stay-locked-after-a-failed-start', [test('a_move_that_fails_at_its_start_leaves_the_installation_open', f'[{fails}-{drives}]')
                                          for fails in ('journal', 'marker') for drives in ('same', 'other')], [
        replace(MOVE, '                if persisted is not None:', '                if persisted is not None and made:')]),
    ('compare-the-data-of-a-copy', [AFTER_CRASH], [
        replace(MOVE, 'or not self.old and _is_kind(self.other / name, stat.S_IFREG)', 'or False')]),
    ('delete-all-data-of-a-copy', [AFTER_CRASH], [
        replace(MOVE, 'or not self.old and _is_kind(self.other / name, stat.S_IFREG)', 'or not self.old')]),
    ('delete-data-nothing-replaces', [f'{MADE_THERE}[deleting]', LINKS_IN], [
        replace(MOVE, "== 'Data' and self.other_has_game_data()", "== 'Data'"),
        replace(MOVE, '        if self.leads_back(folder):\n            return True\n', ''),
        replace(MOVE, 'return self.leads_back(folder) or _stamp', 'return _stamp')]),
    ('delete-what-the-new-folder-links-to', [LINKS_IN], [
        replace(MOVE, '            return _identity(self.other / folder) in self.own', '            return False'),
        replace(MOVE, ' or os.path.samestat(there, here):', ':'),
        replace(MOVE, 'if is_link(self.other / folder) or', 'if')]),
    ('go-on-without-the-new-folder', [f'{DISAPPEARS}[{now}-{after}]' for now in ('gone', 'an_empty_folder', 'a_link')
                                      for after in ('_retail_/WTF/account.wtf', '.build.info')], [
        replace(MOVE, '            raise LibraryError(f\'{self.other} is no installation of its own any more.\')', '            pass')]),
    ('go-on-with-an-empty-mount-point', [f'{DISAPPEARS}[an_empty_folder-_retail_/WTF/account.wtf]'], [
        replace(MOVE, 'if not _is_kind(self.installation, stat.S_IFREG)', 'if not self.other.exists()'),
        replace(MOVE, 'or self.marked and not _is_kind(self.other / MARKER, stat.S_IFREG)', 'or False'),
        replace(MOVE, 'and (\n                not self.old or _is_kind(self.other / name, stat.S_IFREG)):', 'and (\n                True):'),
        replace(MOVE, '_identity(self.other), _identity(self.installation.parent)}', '_identity(self.other)}')]),
    ('go-on-with-a-linked-state', [f'{DISAPPEARS}[a_linked_state-{after}]'
                                   for after in ('_retail_/WTF/account.wtf', '.build.info')], [
        replace(MOVE, '_identity(self.other), _identity(self.installation.parent)}', '_identity(self.other)}')]),
    ('compare-a-file-with-itself', [REPLACED], [
        replace(MOVE, ' or os.path.samestat(there, here):', ':'),
        replace(MOVE, 'elif not crashed and self.as_copied', 'elif False and self.as_copied'),
        replace(MOVE, 'if device != self.device or is_link(self.root / part):', 'if False:')]),
    ('miss-a-mount-that-appears', [test('a_mount_that_appears_during_the_deletion_stops_it')], [
        replace(MOVE, '        self.check_other()\n        refuse_mounts(self.root)\n', '        self.check_other()\n')]),
    ('delete-what-a-file-links-to', [f'{LINKED_FILE}[{name}]' for name in ('_retail_/WTF/account.wtf', 'Data/data/data.001')], [
        replace(MOVE, '        if _is_kind(self.other / name, stat.S_IFLNK):', '        if False:'),
        replace(MOVE, 'and (\n                not self.old or _is_kind(self.other / name, stat.S_IFREG)):', 'and (\n                True):')]),
    ('trust-a-copy-the-user-wrote-to', [test('a_file_written_to_while_it_is_copied_stays'), test(
            'a_file_put_in_the_place_of_one_being_copied_stays', '[_retail_/Wow.exe]')], [
        replace(MOVE, 'made.setdefault(name, written.digest())', 'made.setdefault(name, _digest(target / name))')]),
    ('delete-the-original-of-a-lost-copy', [f'{LOSES}[_retail_/WTF]'], [
        replace(MOVE, 'and (\n                not self.old or _is_kind(self.other / name, stat.S_IFREG)):', 'and (\n                True):')]),
    ('look-for-game-data-only-once', [f'{LOSES}[Data]'], [
        replace(MOVE, "        self.marked = ", "        self.had_data = self.other_has_game_data()\n        self.marked = "),
        replace(MOVE, "== 'Data' and self.other_has_game_data()", "== 'Data' and self.had_data")]),
    ('delete-for-an-installation-made-meanwhile', [f'{MADE_MEANWHILE}[{moment}]' for moment in ('before', 'during')], [
        replace(MOVE, " or Library(source).exists() and not carries(target, record['token']):", ':'),
        replace(MOVE, 'or self.marked and not _is_kind(self.other / MARKER, stat.S_IFREG)', 'or False')]),
    ('begin-for-an-installation-made-meanwhile', [f'{MADE_MEANWHILE}[before]'], [
        replace(MOVE, " or Library(source).exists() and not carries(target, record['token']):", ':')]),
    ('look-for-links-back-only-once', [test('a_folder_of_the_new_one_replaced_by_a_link_into_the_old_one_stays', f'[{linked}]')
                                       for linked in ('_retail_/WTF', '_retail_')], [
        replace(MOVE, 'return self.leads_back(folder) or _stamp', 'return _stamp')]),
    ('begin-with-any-folder-found', [f'{MADE_MEANWHILE}[between]'], [
        replace(MOVE, 'self.marked = old and made is not None or ', 'self.marked = ')]),
    ('look-only-at-the-ends', [test('a_large_file_damaged_in_its_middle_is_noticed_before_the_switch')], [
        replace(MOVE, "size <= WHOLE or not relative.startswith('Data/') or", 'size <= WHOLE or')]),
    ('go-on-for-an-installation-made-meanwhile', [f'{MADE_MEANWHILE}[during]'], [
        replace(MOVE, 'or self.marked and not _is_kind(self.other / MARKER, stat.S_IFREG)', 'or False')]),
    ('wait-for-a-place-made-again', [f'{MADE_AGAIN}[{phase}]' for phase in ('copying', 'deleting')], [
        replace(MOVE, ' or carries(Path(settings.root), token):',
                ' or any(same_place(settings.root, p) for p in (source, target)):')]),
    ('take-the-own-marker-for-anothers', [f'{NO_RECORD}[{phase}]' for phase in ('copying', 'switched')], [
        replace(MOVE, "    if record.get('journal') == str(journal_path()):", '    if False:')]),
    ('take-a-read-error-for-no-marker', [f'{READ_ERROR}[{phase}]' for phase in ('copying', 'deleting')], [
        replace(MOVE, '    except (FileNotFoundError, NotADirectoryError, ValueError):\n        return None\n    return record',
                '    except (OSError, ValueError):\n        return None\n    return record')]),
    ('wait-for-a-pipe', [test('recovery_does_not_wait_for_a_pipe_in_the_place_of_a_marker')], [
        replace(MOVE, 'if is_link(path.parent) or not stat.S_ISREG(os.lstat(path).st_mode):', 'if is_link(path.parent):')]),
    ('look-again-only-for-each-folder', [f'{DISAPPEARS}[{now}-_retail_/WTF/account.wtf]' for now in ('gone', 'a_link')], [
        replace(MOVE, '                self.check_other()\n                self.check_path(', '                self.check_path('),
        replace(MOVE, 'and (\n                not self.old or _is_kind(self.other / name, stat.S_IFREG)):', 'and (\n                True):'),
        replace(MOVE, 'return self.leads_back(folder) or _stamp', 'return _stamp')]),
    ('look-no-more-before-the-state-goes', [f'{DISAPPEARS}[{now}-.build.info]' for now in ('gone', 'a_link')]
     + [f'{MOVED_AWAY}[.scuffle]'], [
        replace(MOVE, '        self.check(STATE_DIR)\n', '')]),
    ('take-any-installation-for-the-copy', [f'{MADE_THERE}[switched]'], [
        replace(MOVE, "        elif switched and record['phase'] == 'switched'", '        elif False')]),
    ('undo-without-the-old-folder', [test('a_switched_move_without_its_marker_and_old_folder_is_finished')], [
        replace(MOVE, '            switched = not Library(source).exists()', '            switched = False')]),
    ('forget-a-rename-without-its-marker', CLEARED, [
        replace(MOVE, '            switched = Library(target).exists()\n', '            switched = False\n')]),
    ('clear-the-marker-of-another-move', CLEARED[1:], [
        replace(MOVE, "    if (read_marker(root) or {}).get('token', token) == token:", '    if True:')]),
    ('fail-after-the-switch', [f'{FAILS_LATE}[{held}]' for held in ('old_marker', 'unreadable', 'folder')], [
        replace(MOVE, '    except (LibraryError, OSError):\n        return str(root)', '    except LibraryError:\n        return str(root)'),
        replace(MOVE, '            except OSError:\n                done = False', '            except LibraryError:\n                done = False')]),
    ('forget-a-marker-that-cannot-be-read', [f'{FAILS_LATE}[unreadable]'], [
        replace(MOVE, '    except (FileNotFoundError, NotADirectoryError, ValueError):\n        return None\n    return record',
                '    except (OSError, ValueError):\n        return None\n    return record')]),
    ('fail-when-the-new-marker-stays', [f'{FAILS_LATE}[new_marker]',
                                        test('a_recovery_counts_as_done_while_the_marker_of_the_copy_is_held_open')], [
        replace(MOVE, '    except OSError:\n        # Such as its marker', '    except LibraryError:\n        # Such as its marker')]),
    ('fail-a-rename-whose-record-stays', [f'{HELD_OPEN}[{held}]' for held in ('marker', 'journal')], [
        replace(MOVE, '    except OSError:\n        return False\n    return True', '    except LibraryError:\n        return False\n    return True')]),
    ('follow-a-folder-moved-away-under-its-files', [f'{MOVED_AWAY}[_retail_/WTF]', f'{MOVED_AWAY}[_retail_]', REPLACED], [
        replace(MOVE, "                self.check_path(folder)\n                # The second", '                # The second')]),
    ('fail-when-the-journal-cannot-be-written', [f'{FAILS_LATE}[journal]'], [
        replace(MOVE, "        except OSError:\n            return str(source), ''\n        record", "        except LibraryError:\n            return str(source), ''\n        record")]),
    ('open-a-copy-the-journal-does-not-know', [f'{FAILS_LATE}[journal]'], [
        replace(MOVE, "    if not leftover or record['phase'] == 'deleting' and not same_place(source / STATE_DIR, target / STATE_DIR):", '    if True:')]),
    ('open-the-old-folder-through-a-link', [f'{DISAPPEARS}[a_link-.build.info]'], [
        replace(MOVE, " and not same_place(source / STATE_DIR, target / STATE_DIR):", ':')]),
    ('delete-through-a-link', [f'{LINKED_BACK}[{folder}]' for folder in ('old', 'new')], [
        replace(MOVE, '    if is_link(root):\n        # The user', '    if False:\n        # The user')]),
    ('follow-a-folder-moved-away', [f'{MOVED_AWAY}[{moved}]' for moved in ('_retail_', '_retail_/INTERFACE', '.scuffle')], [
        replace(MOVE, 'if device != self.device or is_link(self.root / part):', 'if False:')]),
    ('miss-another-case', [test('the_same_folder_in_another_case_is_the_same_place')], [
        replace(MOVE, '        return os.path.samefile(a, b)       # macOS', '        return False       # macOS')]),
    ('forget-what-this-move-made', [RETRY], [
        replace(MOVE, 'elif not crashed and self.as_copied', 'elif False and self.as_copied'),
        replace(MOVE, 'name in (self.made or ()) or ', '')]),
    ('delete-what-arrives', [f'{ARRIVES}[old]', f'{ARRIVES}[new]'], [
        replace(MOVE, '        if folder and not os.listdir(path) and self.folder_goes(folder) and not self.leads_back(folder):\n'
                      '            self.check_path(folder)\n            done.append(_remove(os.rmdir, path))',
                '        if folder:\n            done.append(remove_tree(path))')]),
    ('delete-data-that-changes-meanwhile', [f'{ARRIVES}[old]'], [
        replace(MOVE, 'if stamp == self.data[name] and (', 'if (')]),
    ('delete-under-a-game-with-a-damaged-state', [OLD_STATE], [
        replace(MOVE, '    if old and library.damaged():', '    if False:')]),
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
        replace(MOVE, '        elif Library(source).exists():', '        elif True:'),
        replace(MOVE, '    if not switched and not problem and not Library(source).exists():', '    if False:')]),
    ('leave-an-old-marker', [test('an_installation_an_earlier_version_left_locked_opens_again')], [
        replace(MOVE, '            _clear_stale_marker(settings.root)\n', '')]),
    ('trust-the-setting-in-memory', [f'{LATE_SAVE}[same]', f'{LATE_SAVE}[other]'], [
        replace(MOVE, ' or same_place(settings_module.Settings.load().root, target):', ':')]),
    ('stop-at-a-damaged-client-state', [COPIED_STATE], [
        replace(MOVE, '    if old and library.damaged():', '    if library.damaged():')]),
    ('move-while-busy', [REFUSE + '[running-Close World of Warcraft]', REFUSE + '[job-Finish or remove every download]'], [
        replace(MOVE, '                refuse_busy(library, has_jobs)\n', '')]),
    ('move-links-and-mounts', [REFUSE + '[link-link at _retail_/INTERFACE/elsewhere]', REFUSE + '[mount-mounted at]'], [
        replace(MOVE, "            if is_link(path):\n", '            if False:\n'),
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
