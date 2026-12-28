"""The diagnostics report: what it tells, and the private data it never carries."""
import http.client
import json
from pathlib import Path
import sys

import pytest

from scuffle import cli, diagnostics, system
from scuffle.downloads import FAILED, QUEUED, Job
from scuffle.launch_options import LinuxOptions
from scuffle.library import Library
from scuffle.settings import Settings, config_dir, data_dir

TICKET = 'EU-0123456789abcdef0123456789abcdef-314159265'
OPAQUE = 'Zq7' * 22           # an unlabelled token, as a server may echo one
BLOB = '01000000d08c9ddf0115d1118c7a00c04fc297eb' * 4      # how a DPAPI blob starts, in hex


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A user zebulon with a home of their own, so every folder Scuffle uses lies inside it."""
    home = tmp_path / 'zebulon'
    for name, value in {'HOME': home, 'USERPROFILE': home, 'XDG_CONFIG_HOME': home / '.config',
                        'XDG_DATA_HOME': home / '.local/share', 'XDG_CACHE_HOME': home / '.cache',
                        'APPDATA': home / 'AppData/Roaming', 'LOCALAPPDATA': home / 'AppData/Local',
                        'PATH': home / 'bin', 'USER': 'zebulon', 'LOGNAME': 'zebulon', 'USERNAME': 'zebulon'}.items():
        monkeypatch.setenv(name, str(value))
    (home / 'bin').mkdir(parents=True)
    return home


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def installed_library(root: Path, version='11.2.5.64253') -> Library:
    library = Library(root)
    library.create()
    from test_library import client_record
    write(library.client_dir('wow') / 'state.json', json.dumps(client_record('wow', '_retail_', version)))
    return library


def test_the_report_tells_what_a_bug_needs_and_leaves_out_every_private_detail(home):
    data = data_dir()
    # The session and everything beside it, as a signed-in user has them.
    write(data / 'session/session.dpapi', 'sessionsecretcontent')
    write(data / 'session/game-token.dpapi', 'gametokensecret')
    write(data / 'session/history.jsonl', json.dumps({'event': 'rejected', 'detail': 'historysecretdetail'}))
    write(data / 'session/accounts.json', json.dumps({'owner': 987654321, 'game_accounts': [
        {'id': 123456789, 'name': 'WANDERER', 'region': 'EU'}, {'id': 223456789, 'name': 'Wowalt', 'region': 'EU'}]}))
    # Files of other programs that a report must not quote.
    write(home / '.local/share/applications/scuffle.desktop', 'Exec=desktopsecretexec')
    write(home / '.steam/steam/config/loginusers.vdf', '"AccountName" "steamsecretaccount"')
    proton = home / '.steam/root/compatibilitytools.d/GE-Proton10-3'
    write(proton / 'proton', '#!/usr/bin/env python3\n')
    write(proton / 'files/bin/wine', '')
    write(proton / 'version', '1712345678 GE-Proton10-3\n')
    umu = write(home / 'bin/umu-run', '#!/bin/sh\necho "umu-launcher version 9.9 (3.14.8 (main))"\n')
    umu.chmod(0o755)
    write(data / 'logs/steam-battlenet.log', '\n'.join([
        f'trace:process:start {home}/Games/Scuffle/_retail_/Wow.exe --game-account WANDERER EU',
        f'"WEB_TOKEN"="{TICKET}"',
        # An account from an earlier sign-in, which the saved list no longer names.
        'trace:reg:RegSetValueExW L"GAME_ACCOUNT" type 1 L"OLDACCOUNT"',
        'wine: process exited normally']))
    settings = Settings(root=str(home / 'Games/Scuffle'), proton=str(proton), workers=12,
                        game_accounts={'987654321': 123456789}, auto_update=True, auto_update_except=['wow_classic'],
                        auto_update_failures={'wow': {'version': '11.2.5.64999', 'at': 1}},
                        linux_launch=LinuxOptions(gamemode=True, environment={'DXVK_HUD': 'hunter2value'},
                                                  wrapper='gamescope --mode-secretarg --'))
    library = installed_library(home / 'Games/Scuffle')
    # Long, so a secret sits where a cut to a few hundred characters would leave part of it.
    error = (f'Download failed at {home}/Games/Scuffle for WANDERER (owner 987654321, '
             f'zeb.private@example.com) at /download?access_token=shorttok1 for account 123456789. '
             f'https://eu.actual.battle.net/login?ST={TICKET}&x=1 blob {BLOB} {"Retrying. " * 20}{OPAQUE}')
    jobs = [Job('wow_classic_era_ptr', 'install', status=FAILED, error=error),
            Job('wow_classic', 'update', status=QUEUED, done_bytes=1, total_bytes=4)]

    text = diagnostics.report(settings, library, jobs, updates={'wow': False}, qt_platform='wayland')

    for secret in ['zebulon', str(home), 'WANDERER', 'shorttok1', OPAQUE[:12], BLOB[:16], 'Wowalt', '987654321', '123456789', '223456789', TICKET,
                   'sessionsecretcontent', 'gametokensecret', 'historysecretdetail', BLOB, 'zeb.private@example.com',
                   'hunter2value', 'mode-secretarg', 'OLDACCOUNT', 'desktopsecretexec', 'steamsecretaccount']:
        assert secret.lower() not in text.lower()
    assert 'World of Warcraft (wow): 11.2.5.64253, eu, enUS, up to date' in text
    # Reading the accounts never moves an older Scuffle's session into a login folder.
    assert (data / 'session/session.dpapi').is_file() and not (data / 'session/logins').exists()
    assert f'Folder: {Path("~/Games/Scuffle")}, a Scuffle installation' in text
    assert 'Connections: 12, speed limit none' in text
    assert 'Automatic updates: yes, except wow_classic, failed wow' in text
    assert 'Battle.net: signed in, 2 WoW accounts, one chosen' in text
    assert 'install, failed' in text and 'Error: Download failed at ~/Games/Scuffle for <account>' in text
    assert 'update, queued, 25%' in text
    if not system.WINDOWS:
        assert 'Proton: GE-Proton10-3, version GE-Proton10-3, chosen, ~/.steam/root/compatibilitytools.d' in text
        assert 'umu-run: umu-launcher version 9.9, ~/bin/umu-run' in text
        assert 'Launch options: GameMode' in text and 'Wrapper: gamescope' in text
        assert 'Environment: DXVK_HUD, values left out' in text
        assert 'File: ~/.local/share/scuffle/logs/steam-battlenet.log' in text
        assert '| wine: process exited normally' in text


def test_a_report_leaves_out_every_signed_in_battle_net_account(home):
    logins = data_dir() / 'session/logins'
    for owner, tag, number, name in [(987654321, 'Zebtag#7395', 1, 'WANDERER'), (887654321, None, 2, 'Altchar')]:
        write(logins / f'{owner}/session.dpapi', 'sessionsecretcontent')
        write(logins / f'{owner}/login.json', json.dumps({'number': number, 'battle_tag': tag}))
        write(logins / f'{owner}/accounts.json', json.dumps({'owner': owner, 'game_accounts': [
            {'id': owner + 1, 'name': name, 'region': 'EU'}]}))
    write(data_dir() / 'session/active', '887654321')
    error = 'Sign-in failed for Zebtag#7395 (987654321), then for Altchar (887654321, game account 887654322)'
    jobs = [Job('wow', 'install', status=FAILED, error=error)]

    text = diagnostics.report(Settings(), Library(home / 'Games/Scuffle'), jobs, updates={}, qt_platform='wayland')

    for secret in ['Zebtag', '2210', 'WANDERER', 'Altchar', '987654321', '887654321', '887654322', 'sessionsecretcontent']:
        assert secret.lower() not in text.lower()
    assert 'Battle.net: signed in, 2 Battle.net accounts, 1 WoW account' in text


def test_the_report_tells_where_a_sign_in_happens(home, monkeypatch):
    # Only the sign-in window keeps Battle.net's browser session, so a report of daily sign-ins needs this.
    pytest.importorskip('PySide6.QtWebEngineWidgets')
    from scuffle.ui import websignin
    monkeypatch.setattr(websignin, 'sandbox_works', lambda: True)
    assert "Sign-in: Scuffle's window\n" in diagnostics.report(Settings(), None, [])
    monkeypatch.setattr(websignin, 'sandbox_works', lambda: False)
    assert "Sign-in: Scuffle's window (unsandboxed)\n" in diagnostics.report(Settings(), None, [])
    chosen = diagnostics.report(Settings(sign_in_with_browser=True), None, [])
    assert 'Sign-in: the browser, by choice\n' in chosen


def test_installed_as_identifies_extracted_appimage(monkeypatch):
    monkeypatch.setattr(system, 'WINDOWS', False)
    monkeypatch.delenv('APPIMAGE', raising=False)
    monkeypatch.setenv('APPDIR', '/tmp/unrelated-appimage')
    assert diagnostics.installed_as() not in {'AppImage', 'extracted AppImage'}
    monkeypatch.setenv('APPDIR', str(Path(sys.executable).resolve().parent))
    assert diagnostics.installed_as() == 'extracted AppImage'
    monkeypatch.setenv('APPIMAGE', '/home/user/Applications/Scuffle.AppImage')
    assert diagnostics.installed_as() == 'AppImage'


def test_diagnostics_scrubs_cookie_headers_long_battletags_and_bounds_game_logs(home):
    games = data_dir() / 'logs/games'
    games.mkdir(parents=True)
    # Large log with a secret header and long BattleTag near the tail.
    payload = ('noise line\n' * 10000) + (
        'Cookie: sid=short123\n'
        'Authorization: Bearer abc\n'
        'ok line for Hero#12345678\n'
    )
    (games / 'wow-2026-01-01.log').write_text(payload)
    text = diagnostics.report(Settings(), None, [])
    assert 'short123' not in text
    assert 'Bearer abc' not in text
    assert 'Hero#12345678' not in text
    assert '<battletag>' in text


def test_a_report_comes_together_when_its_sources_are_missing_or_broken(home):
    root = home / 'Games/Scuffle'
    library = installed_library(root)
    (library.client_dir('wow') / 'state.json').write_text('{not json')
    (data_dir() / 'logs/steam-battlenet.log').mkdir(parents=True)      # a log that is no file
    write(data_dir() / 'session/accounts.json', '[unreadable')
    settings = Settings(root=str(root), proton=str(home / 'gone/GE-Proton9-1'))

    text = diagnostics.report(settings, library, [])

    assert 'Clients\n  World of Warcraft (wow): damaged record\n' in text
    assert 'Downloads\n  None\n' in text and 'Battle.net: not signed in' in text
    if not system.WINDOWS:
        assert 'Proton: GE-Proton9-1, chosen, missing at ~/gone/GE-Proton9-1' in text
        assert 'umu-run: not found' in text and 'No log yet.' in text


def test_the_report_tells_of_a_damaged_uninstall_record(home):
    library = installed_library(home / 'Games/Scuffle')
    library.uninstall_record.write_text('{"code": "wo')
    text = diagnostics.report(Settings(), library, [])
    assert 'World of Warcraft (wow): 11.2.5.64253' in text and 'unfinished uninstall with a damaged record' in text


def test_on_windows_the_report_leaves_out_the_linux_runtime(home, monkeypatch):
    monkeypatch.setattr(system, 'WINDOWS', True)
    text = diagnostics.report(Settings(), None, [])
    assert 'Runtime' not in text and 'Proton' not in text and 'Not available' not in text
    assert 'System: Windows' in text and 'Folder: not chosen' in text


def test_the_command_line_prints_the_saved_queue_even_with_broken_settings(home, capsys):
    root = home / 'Games/Scuffle'
    installed_library(root)
    write(config_dir() / 'settings.json', json.dumps({'region': 'nowhere'}))
    write(data_dir() / 'downloads.json', json.dumps({'root': str(root.resolve()), 'jobs': [
        {'client': 'wowt', 'kind': 'install', 'status': 'failed', 'error': 'The CDN did not answer'}]}))

    cli.main(['--root', str(root), 'diagnostics'])

    text = capsys.readouterr().out
    assert text.startswith('Scuffle diagnostics\n')
    assert '(wowt): install, failed\n    Error: The CDN did not answer' in text
    assert '(wow): 11.2.5.64253, eu, enUS, not checked' in text


def test_cli_entrypoint_turns_known_runtime_errors_into_clean_exit(monkeypatch):
    from scuffle.auth.bgs import BuildRefused, CredentialRejected, TicketRejected
    from scuffle.launch import LaunchError
    from scuffle.runtime.bridge import BridgeError
    from scuffle.runtime.game import RuntimeFailure
    monkeypatch.setattr(cli.memory, 'tune', lambda: None)
    monkeypatch.setattr(cli.events, 'setup', lambda: None)
    monkeypatch.setattr(cli.system, 'attach_console', lambda: None)
    for error in (LaunchError('no proton'), RuntimeFailure('close failed'), BridgeError('bridge failed'),
                  BuildRefused('old build'), CredentialRejected('expired'), TicketRejected('bad ticket'),
                  http.client.IncompleteRead(b'', 5)):
        monkeypatch.setattr(cli, 'main', lambda e=error: (_ for _ in ()).throw(e))
        with pytest.raises(SystemExit) as raised:
            cli.entrypoint()
        assert str(raised.value) == str(error)
    monkeypatch.setattr(cli, 'main', lambda: (_ for _ in ()).throw(RuntimeError('unexpected')))
    with pytest.raises(RuntimeError, match='unexpected'):
        cli.entrypoint()
