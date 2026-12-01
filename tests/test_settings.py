"""Check the stored settings and which clients the list shows."""
import json

import pytest

from scuffle import catalog, settings as settings_module
from scuffle.settings import Settings


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setattr(settings_module, 'config_dir', lambda: tmp_path)
    return tmp_path / 'settings.json'


@pytest.mark.parametrize('switch, expected', [
    (True, sorted(c.code for c in catalog.clients() if c.test)),
    (False, []),
])
def test_the_old_test_client_switch_becomes_a_per_client_choice(config, switch, expected):
    config.write_text(json.dumps({'root': '/games', 'show_test_clients': switch}))
    assert sorted(Settings.load().extra_clients) == expected


def test_settings_from_before_hidden_clients_still_load(config):
    config.write_text(json.dumps({'root': '/games', 'region': 'us', 'extra_clients': ['wowt'], 'selected': 'wowt'}))
    loaded = Settings.load()
    assert loaded.extra_clients == ['wowt'] and loaded.hidden_clients == [] and not loaded.show_other_clients


def test_client_codes_the_catalog_does_not_know_are_kept_and_broken_entries_dropped(config):
    # The catalog follows what Blizzard publishes, so a code unknown today may return.
    config.write_text(json.dumps({'extra_clients': ['wow_future_ptr', 42, '../escape'], 'hidden_clients': 'wow',
                                  'show_other_clients': 'yes'}))
    loaded = Settings.load()
    assert loaded.extra_clients == ['wow_future_ptr'] and loaded.hidden_clients == []
    assert loaded.show_other_clients is False
    loaded.save()
    assert Settings.load().extra_clients == ['wow_future_ptr']


def test_hiding_and_showing_a_client_again():
    settings = Settings(extra_clients=['wowt'])
    settings.unlisted('wowt')
    settings.unlisted('wow')
    assert settings.extra_clients == [] and settings.hidden_clients == ['wow', 'wowt']
    settings.listed('wowt')
    settings.listed('wow')
    # A test client is shown by choice. A live one only needs to stop being hidden.
    assert settings.extra_clients == ['wowt'] and settings.hidden_clients == []


def test_the_list_shows_public_clients_chosen_test_clients_and_installed_ones():
    shown = [c.code for c in catalog.visible(extra=['wow_classic_era_ptr'], installed=['wowt'])]
    assert 'wow_classic_era_ptr' in shown and 'wowt' in shown
    assert 'wow_beta' not in shown
    assert all(code in shown for code in [c.code for c in catalog.clients() if not c.test])


def test_hidden_clients_leave_the_list_unless_they_have_a_download():
    shown = [c.code for c in catalog.visible(hidden=['wow', 'wowt', 'wowf'], installed=['wowt'],
                                             downloading=['wowf'])]
    assert 'wow' not in shown and 'wowt' not in shown       # installed, and still hidden
    assert 'wowf' in shown                                  # its download keeps it


def test_other_clients_appear_only_while_they_are_shown():
    catalog.apply({'wowe1': {'version': '9.0.1.35078', 'public': True, 'locales': ['enUS']}})
    try:
        chosen = {'extra': ['wowe1'], 'installed': []}
        assert 'wowe1' not in [c.code for c in catalog.visible(**chosen)]
        assert 'wowe1' in [c.code for c in catalog.visible(**chosen, show_other=True)]
        assert 'wowe1' in [c.code for c in catalog.visible(downloading=['wowe1'])]
    finally:
        catalog.apply(None)


def test_launch_options_of_a_discovered_client_survive_a_restart(config):
    from scuffle.launch_options import ClientOptions
    saved = Settings()
    saved.client_launch = {'wowlivetest': ClientOptions(switches=['-console'])}
    saved.save()
    # The catalog has not found the client yet when settings load at start.
    loaded = Settings.load()
    assert loaded.client_launch == saved.client_launch and not loaded.problems


def test_an_installed_other_client_stays_listed_while_other_clients_are_off():
    other = catalog.get('wowlivetest')
    codes = lambda **kw: [c.code for c in catalog.visible([other], **kw)]
    assert codes() == [] and codes(extra=['wowlivetest']) == []
    assert codes(installed=['wowlivetest']) == ['wowlivetest']
    assert codes(installed=['wowlivetest'], hidden=['wowlivetest']) == []


def test_old_settings_default_to_manual_resume_no_game_pause_and_notifications_without_the_tray(config):
    config.write_text('{"workers": 8, "bandwidth_limit": 7000000}')
    settings = Settings.load()
    assert not settings.resume_downloads and not settings.pause_while_playing
    assert settings.show_notifications and not settings.keep_in_tray and settings.announced_updates == {}
    assert settings.workers == 8 and settings.bandwidth_limit == 7_000_000


@pytest.mark.parametrize('workers, limit, expected', [
    (0, -1, (1, 0)),
    (1000, 20_000_000_000, (64, 10_000_000_000)),
    ('many', 'fast', (16, 0)),
    (None, None, (16, 0)),
    (True, False, (16, 0)),
    ([], {}, (16, 0)),
])
def test_invalid_download_settings_load_safely(config, workers, limit, expected):
    config.write_text(json.dumps({'workers': workers, 'bandwidth_limit': limit,
                                  'pause_while_playing': 'yes', 'resume_downloads': 1}))
    settings = Settings.load()
    assert (settings.workers, settings.bandwidth_limit) == expected
    assert settings.pause_while_playing is False and settings.resume_downloads is False
    settings.save()
    assert Settings.load().workers == expected[0]


@pytest.mark.parametrize('switch', ['yes', 1, None, [True]])
def test_automatic_updates_need_a_true_switch_and_bad_entries_are_dropped(config, switch):
    config.write_text(json.dumps({
        'auto_update': switch, 'auto_update_except': ['wow_classic', '../wow', 7, {}],
        'auto_update_extra': 'wowt',
        'auto_update_failures': {'wow': {'version': '12.0.7.1', 'at': 100}, 'wowf': {'version': 3, 'at': 1},
                                 'wowt': {'version': '1', 'at': '1'}, '../x': {'version': '1', 'at': 1}, 'wowz': []}}))
    loaded = Settings.load()
    # Anything but true is no consent, and nothing updates by itself.
    assert loaded.auto_update is False
    assert not any(loaded.updates_automatically(c.code) for c in catalog.clients())
    assert loaded.auto_update_except == ['wow_classic'] and loaded.auto_update_extra == []
    assert loaded.auto_update_failures == {'wow': {'version': '12.0.7.1', 'at': 100}}
    loaded.save()
    assert json.loads(config.read_text())['auto_update'] is False


def test_the_switch_covers_live_clients_less_their_exceptions_and_test_clients_choose_alone(config):
    settings = Settings()
    assert not settings.updates_automatically('wow')             # off by default
    settings.set_updates_automatically('wow', True)               # a live client turns the switch on
    settings.set_updates_automatically('wow_classic', False)
    settings.set_updates_automatically('wowt', True)
    settings.save()
    loaded = Settings.load()
    assert loaded.auto_update and loaded.auto_update_except == ['wow_classic'] and loaded.auto_update_extra == ['wowt']
    assert [loaded.updates_automatically(code) for code in ['wow', 'wowf', 'wow_classic', 'wowt', 'wow_beta']] == \
        [True, True, False, True, False]
    loaded.auto_update = False
    assert not loaded.updates_automatically('wowf') and loaded.updates_automatically('wowt')


def test_a_failed_automatic_update_waits_three_hours_unless_a_newer_version_is_out():
    settings = Settings(auto_update_failures={'wow': {'version': '12.0.7.1', 'at': 1000}})
    assert settings.failed_recently('wow', '12.0.7.1', 1000 + 3 * 3600 - 1)
    assert not settings.failed_recently('wow', '12.0.7.1', 1000 + 3 * 3600)
    assert not settings.failed_recently('wow', '12.0.8.2', 1001)
    assert not settings.failed_recently('wowf', '12.0.7.1', 1001)


@pytest.mark.parametrize('tz, expected', [
    ('America/New_York', 'us'),
    (':America/Los_Angeles', 'us'),
    ('Asia/Singapore', 'us'),
    ('Asia/Bangkok', 'us'),
    ('Asia/Tokyo', 'us'),
    ('Asia/Seoul', 'kr'),
    ('Asia/Taipei', 'tw'),
    ('Asia/Vladivostok', 'eu'),
    ('Europe/Berlin', 'eu'),
    ('Etc/UTC', 'eu'),
    ('UTC', 'eu'),
])
def test_default_region_infers_region_from_timezone(monkeypatch, config, tz, expected):
    from datetime import datetime as real_datetime, timedelta, timezone
    # Pretend the host process started in UTC-5 so EU/UTC zones must match explicitly without falling through.
    class FakeDatetime(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return real_datetime(2026, 1, 1, 12, 0, tzinfo=timezone(timedelta(hours=-5)))
    monkeypatch.setattr(settings_module, 'datetime', FakeDatetime)
    monkeypatch.setenv('TZ', tz)
    assert settings_module.default_region() == expected
    assert Settings.load().region == expected
    config.write_text(json.dumps({'region': 'tw'}))
    assert Settings.load().region == 'tw'


def test_empty_xdg_variables_fall_back_to_home(monkeypatch):
    from pathlib import Path
    monkeypatch.setattr(settings_module.system, 'WINDOWS', False)
    monkeypatch.setenv('XDG_CONFIG_HOME', '')
    monkeypatch.setenv('XDG_DATA_HOME', '')
    monkeypatch.setenv('XDG_CACHE_HOME', '')
    assert settings_module.config_dir() == Path.home() / '.config/scuffle'
    assert settings_module.data_dir() == Path.home() / '.local/share/scuffle'
    assert settings_module.cache_dir() == Path.home() / '.cache/scuffle'
