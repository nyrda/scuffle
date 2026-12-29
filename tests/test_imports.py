"""Finding installations to import and copying their settings, with folders made in a temporary home."""
import errno
import os
from pathlib import Path
import stat
import sys

import pytest

from scuffle import imports, system
from scuffle.auth import protobuf
from scuffle.imports import NotImportable, Place, Search


def battle_net(folder: Path, clients: dict[str, str], *, listed=None, executables=True) -> Path:
    """A folder laid out as Battle.net installs one: .build.info, Data/data and one folder per client."""
    (folder / 'Data/data').mkdir(parents=True)
    (folder / 'Data/data/0000000001.idx').write_bytes(b'')
    products = clients.values() if listed is None else listed
    (folder / '.build.info').write_text('Branch!STRING:0|Product!STRING:0\n' +
                                        ''.join(f'eu|{code}\n' for code in products))
    for name, code in clients.items():
        (folder / name).mkdir()
        if code:
            (folder / name / '.flavor.info').write_text(f'Product Flavor!STRING:0\n{code}\n')
        if executables:
            (folder / name / 'Wow.exe').write_bytes(b'inert')
    return folder


def snapshot(folder: Path) -> dict:
    return {str(p.relative_to(folder)): (p.read_bytes() if p.is_file() and not p.is_symlink() else None,
                                         p.lstat().st_mtime_ns)
            for p in sorted(folder.rglob('*'))} | {'.': folder.stat().st_mtime_ns}


def test_inspect_names_the_clients_by_flavor_and_folder_and_skips_leftovers(tmp_path):
    folder = battle_net(tmp_path / 'World of Warcraft',
                        {'_retail_': 'wow', '_classic_era_': '', '_ptr_': 'wowt', '_beta_': 'wow_beta'},
                        listed=['wow', 'wow_classic_era', 'wowt'], executables=False)
    (folder / '_classic_era_/WowClassic.exe').write_bytes(b'inert')
    found = imports.inspect(folder)
    # _beta_ is a leftover: Battle.net no longer lists it and it has no game.
    assert list(found.clients) == ['wow', 'wow_classic_era', 'wowt']
    assert found.clients['wow_classic_era'] == '_classic_era_'
    # Choosing a client's own folder imports the installation around it.
    assert imports.inspect(folder / '_retail_').path == folder


def test_inspect_finds_the_forever_ptr_by_its_folder(tmp_path):
    folder = battle_net(tmp_path / 'World of Warcraft', {'_classic_beta_': '', '_forever_': ''},
                        listed=['wowf', 'wow_classic_beta'])
    assert imports.inspect(folder).clients == {'wowf': '_forever_', 'wow_classic_beta': '_classic_beta_'}


@pytest.mark.parametrize('case, reason', [
    ('empty', 'No World of Warcraft installation'),
    ('scuffle', 'Scuffle installation folder'),
    ('no_content', 'no game content'),
    ('unknown', 'no client Scuffle knows'),
])
def test_inspect_explains_why_a_folder_cannot_be_imported(tmp_path, case, reason):
    folder = tmp_path / 'chosen'
    folder.mkdir()
    if case == 'scuffle':
        battle_net(folder / 'x', {'_retail_': 'wow'})
        folder = folder / 'x'
        (folder / '.scuffle').mkdir()
    elif case == 'no_content':
        battle_net(folder / 'x', {'_retail_': 'wow'})
        folder = folder / 'x'
        (folder / 'Data/data/0000000001.idx').unlink()
    elif case == 'unknown':
        battle_net(folder / 'x', {'_mystery_': ''}, listed=[])
        folder = folder / 'x'
    with pytest.raises(NotImportable, match=reason):
        imports.inspect(folder)


def product_db(paths: list[str]) -> bytes:
    """Battle.net's product.db: installs, each with its settings holding the installation path."""
    def install(path):
        return protobuf.blob(1, 'wow_enus') + protobuf.blob(2, 'wow') + protobuf.blob(3, protobuf.blob(1, path))
    return b''.join(protobuf.blob(1, install(path)) for path in paths)


@pytest.mark.skipif(sys.platform == 'win32', reason='Wine prefixes are Linux only, and Windows has no d: file name')
def test_search_finds_prefixes_steam_and_drives_and_leaves_the_scuffle_folder_out(tmp_path):
    home = tmp_path / 'home'
    battle_net(home / '.wine/drive_c/Program Files (x86)/World of Warcraft', {'_retail_': 'wow'})
    # A Lutris prefix with the game in a place only Battle.net's own record names.
    lutris = home / 'Games/battlenet'
    battle_net(tmp_path / 'elsewhere/Blizzard/World of Warcraft', {'_classic_': 'wow_classic'})
    (lutris / 'drive_c/ProgramData/Battle.net/Agent').mkdir(parents=True)
    (lutris / 'drive_c/ProgramData/Battle.net/Agent/product.db').write_bytes(
        product_db(['D:/Blizzard/World of Warcraft', 'C:/missing']))
    (lutris / 'dosdevices').mkdir()
    # Relative, as Wine writes its own links, so it must not depend on the working folder.
    (lutris / 'dosdevices/d:').symlink_to('../../../../elsewhere')
    battle_net(home / '.local/share/Steam/steamapps/compatdata/2501/pfx/drive_c/Games/World of Warcraft',
               {'_classic_era_': 'wow_classic_era'})
    drive = tmp_path / 'mnt'
    battle_net(drive / 'games/World of Warcraft', {'_anniversary_': 'wow_anniversary'})
    scuffle = drive / 'games/Scuffle'
    battle_net(scuffle, {'_retail_': 'wow'})
    places = [p for p in imports.linux_places(home) if p.path.is_relative_to(home)]
    places.append(Place(drive, 'Mounted drive', 3))
    search = Search(places, exclude=scuffle)
    found = {f.path: f for f in search}
    assert search.complete
    assert {path.relative_to(tmp_path).as_posix(): f.where for path, f in found.items()} == {
        'home/.wine/drive_c/Program Files (x86)/World of Warcraft': 'Wine prefix',
        'elsewhere/Blizzard/World of Warcraft': 'Wine prefix battlenet',
        'home/.local/share/Steam/steamapps/compatdata/2501/pfx/drive_c/Games/World of Warcraft':
            'Steam prefix 2501',
        'mnt/games/World of Warcraft': 'Mounted drive',
    }


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='Mounts are read on Linux only')
@pytest.mark.parametrize('name', [b'caf\xe9', 'a\x85b'.encode(), b'a\rb', b'two words'])
def test_search_skips_a_network_mount_whatever_its_name(tmp_path, monkeypatch, name):
    share = tmp_path / 'mnt' / os.fsdecode(name)
    battle_net(share / 'World of Warcraft', {'_retail_': 'wow'})
    local = battle_net(tmp_path / 'mnt/disk/World of Warcraft', {'_retail_': 'wow'})
    table = tmp_path / 'mounts'
    table.write_bytes(b'proc /proc proc rw 0 0\nhost:/games ' + os.fsencode(share).replace(b' ', b'\\040')
                      + b' nfs4 rw 0 0\n')
    monkeypatch.setattr(imports, 'Path', lambda path: table if path == '/proc/self/mounts' else Path(path))
    assert [found.path for found in Search([Place(tmp_path / 'mnt', 'Mounted drive', 3)])] == [local]


@pytest.mark.skipif(sys.platform == 'win32', reason='Wine prefixes are Linux only, and Windows has no d: file name')
def test_a_recorded_path_with_a_doubled_backslash_stays_inside_its_drive(tmp_path):
    (tmp_path / 'dosdevices').mkdir()
    (tmp_path / 'dosdevices/d:').symlink_to('../games')
    assert imports.prefix_path(tmp_path, r'C:\\Games\WoW') == tmp_path / 'drive_c/Games/WoW'
    assert imports.prefix_path(tmp_path, r'D:\\Games\WoW') == tmp_path.resolve() / 'games/Games/WoW'


def test_search_never_follows_links_and_ends_on_a_loop(tmp_path):
    drive = tmp_path / 'drive'
    (drive / 'a').mkdir(parents=True)
    (drive / 'a/loop').symlink_to(drive)
    battle_net(tmp_path / 'outside/World of Warcraft', {'_retail_': 'wow'})
    (drive / 'a/link').symlink_to(tmp_path / 'outside')
    search = Search([Place(drive, 'Mounted drive', 50)], folders=10_000)
    assert list(search) == [] and search.complete


@pytest.mark.parametrize('budget', ['seconds', 'folders'])
def test_search_stops_at_its_budget_and_says_so(tmp_path, budget):
    deep = tmp_path / 'drive'
    for index in range(30):
        (deep / f'folder{index:02}' / 'inner').mkdir(parents=True)
    battle_net(deep / 'zz/World of Warcraft', {'_retail_': 'wow'})
    limits = {'seconds': 0} if budget == 'seconds' else {'folders': 5}
    search = Search([Place(deep, 'Mounted drive', 3)], **limits)
    assert list(search) == [] and not search.complete


def test_copying_settings_keeps_the_targets_files_and_never_writes_the_source(tmp_path):
    source = tmp_path / 'bnet/_retail_'
    files = {'WTF/Config.wtf': b'SET gxApi "D3D12"\n', 'WTF/Account/ME/bindings-cache.wtf': b'bind',
             'WTF/Account/ME/macros-cache.txt': b'mine', 'Interface/AddOns/Bag/Bag.toc': b'## Title: Bag',
             'Logs/huge.log': b'not settings'}
    for name, data in files.items():
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_bytes(data)
    (tmp_path / 'private.txt').write_bytes(b'outside the client folder')
    (source / 'Interface/AddOns/linked.txt').symlink_to(tmp_path / 'private.txt')
    (source / 'Interface/AddOns/Dev').symlink_to(tmp_path)
    target = tmp_path / 'scuffle/_retail_'
    default = b'SET portal "EU"\n'
    (target / 'WTF/Account/ME').mkdir(parents=True)
    (target / 'WTF/Config.wtf').write_bytes(default)
    (target / 'WTF/Account/ME/macros-cache.txt').write_bytes(b'already here')
    before = snapshot(tmp_path / 'bnet')
    result = imports.copy_settings(source, target, replaceable={'WTF/Config.wtf': default})
    assert snapshot(tmp_path / 'bnet') == before
    assert (target / 'WTF/Config.wtf').read_bytes() == files['WTF/Config.wtf']
    assert (target / 'WTF/Account/ME/bindings-cache.wtf').read_bytes() == b'bind'
    assert (target / 'WTF/Account/ME/macros-cache.txt').read_bytes() == b'already here'
    assert (target / 'Interface/AddOns/Bag/Bag.toc').read_bytes() == b'## Title: Bag'
    assert not (target / 'Logs').exists()
    assert not (target / 'Interface/AddOns/linked.txt').exists() and not (target / 'Interface/AddOns/Dev').exists()
    assert (result['copied'], result['kept'], result['skipped']) == (3, 1, 2)
    # Running it again changes nothing: an edited Config.wtf is the user's now.
    (target / 'WTF/Config.wtf').write_bytes(b'edited')
    result = imports.copy_settings(source, target, replaceable={'WTF/Config.wtf': default})
    # The two files with the source's content are what the first run copied, so they still count.
    assert (result['copied'], result['kept'], result['skipped']) == (2, 2, 2)
    assert (target / 'WTF/Config.wtf').read_bytes() == b'edited'


def test_copied_settings_are_on_the_drive_before_they_count(tmp_path, monkeypatch):
    source, target = tmp_path / 'bnet/_retail_', tmp_path / 'scuffle/_retail_'
    for name in ('WTF/Config.wtf', 'WTF/Account/ME/macros-cache.txt', 'Interface/AddOns/Bag/Bag.toc'):
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_bytes(b'the user\'s')
    target.mkdir(parents=True)
    # What a power loss leaves: a file's size and a folder's names as they were when last synced.
    synced = {}
    sync = os.fsync
    def note_sync(fd):
        sync(fd)
        info = os.fstat(fd)
        synced[info.st_ino] = set(os.listdir(fd)) if stat.S_ISDIR(info.st_mode) else info.st_size
    def checked(place):
        def place_synced(old, new):
            assert synced.get(os.stat(old).st_ino) == os.stat(old).st_size, f'{new} could be left empty'
            place(old, new)
        return place_synced
    monkeypatch.setattr(os, 'fsync', note_sync)
    for name in ('replace', 'rename', 'link'):
        monkeypatch.setattr(os, name, checked(getattr(os, name)))
    # Again, as after a run that was killed once every file was in place but no folder was synced.
    for _ in range(2):
        synced.clear()
        assert imports.copy_settings(source, target)['copied'] == 3
        if sys.platform != 'win32':         # which has no folder to sync
            for path in target.rglob('*'):
                assert path.name in synced.get(path.parent.stat().st_ino, ()), f'{path} could be missing'


@pytest.mark.skipif(sys.platform == 'win32', reason='Windows has no folder to sync')
def test_a_folder_that_cannot_be_synced_is_reported_beside_what_was_copied(tmp_path, monkeypatch):
    source, target = tmp_path / 'bnet/_retail_', tmp_path / 'scuffle/_retail_'
    (source / 'WTF').mkdir(parents=True)
    (source / 'WTF/Config.wtf').write_bytes(b'the user\'s')
    target.mkdir(parents=True)
    sync = os.fsync
    def refuse_folders(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(errno.EIO, 'Input/output error')
        sync(fd)
    monkeypatch.setattr(os, 'fsync', refuse_folders)
    result = imports.copy_settings(source, target)
    assert (result['copied'], result['failed']) == (1, 0) and 'Input/output error' in result['error']


@pytest.mark.skipif(sys.platform == 'win32' or not hasattr(os, 'geteuid') or os.geteuid() == 0,
                    reason='needs a folder this user may not list')
def test_a_target_folder_that_cannot_be_listed_keeps_the_users_files(tmp_path):
    source, target = tmp_path / 'bnet/_retail_', tmp_path / 'scuffle/_retail_'
    for game, content in ((source, b'imported'), (target, b'the user\'s')):
        (game / 'WTF/Account').mkdir(parents=True)
        (game / 'WTF/Account/macros.txt').write_bytes(content)
    (source / 'WTF/Config.wtf').write_bytes(b'imported')
    account = target / 'WTF/Account'
    account.chmod(0o300)        # may be written to, so a rename into it works
    try:
        result = imports.copy_settings(source, target)
    finally:
        account.chmod(0o700)
    assert (account / 'macros.txt').read_bytes() == b'the user\'s' and os.listdir(account) == ['macros.txt']
    assert (result['copied'], result['failed']) == (1, 1) and 'Permission denied' in result['error']


def written_to(fd) -> bytes:
    """What a copy holds as it is synced, or nothing for a folder."""
    if stat.S_ISDIR(os.fstat(fd).st_mode):
        return b''
    end = os.lseek(fd, 0, os.SEEK_CUR)
    os.lseek(fd, 0, os.SEEK_SET)
    content = os.read(fd, 99)
    os.lseek(fd, end, os.SEEK_SET)
    return content


@pytest.mark.parametrize('links', [True, False])
def test_a_file_the_game_writes_while_its_import_is_copied_stays(tmp_path, monkeypatch, links):
    source, target = tmp_path / 'bnet/_retail_', tmp_path / 'scuffle/_retail_'
    default, names = b'SET portal "EU"\n', ('WTF/Config.wtf', 'WTF/new.txt')
    for name in (*names, 'WTF/other.txt'):
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_bytes(f'imported {name}'.encode())
    (target / 'WTF').mkdir(parents=True)
    (target / 'WTF/Config.wtf').write_bytes(default)
    sync = os.fsync
    def write_meanwhile(fd):
        sync(fd)
        for name in names:
            if written_to(fd) == f'imported {name}'.encode():
                (target / name).write_bytes(b'the user\'s')
    monkeypatch.setattr(os, 'fsync', write_meanwhile)
    if not links:
        def no_second_name(*args):
            raise PermissionError(errno.EPERM, 'Operation not permitted')
        monkeypatch.setattr(os, 'link', no_second_name)
    result = imports.copy_settings(source, target, replaceable={'WTF/Config.wtf': default})
    assert all((target / name).read_bytes() == b'the user\'s' for name in names)
    assert (target / 'WTF/other.txt').read_bytes() == b'imported WTF/other.txt'
    assert (result['copied'], result['kept'], result['failed']) == (1, 2, 0) and not result['error']
    assert sorted(os.listdir(target / 'WTF')) == ['Config.wtf', 'new.txt', 'other.txt']


@pytest.mark.parametrize('now', ['link', 'folder'])
def test_what_takes_the_place_of_the_default_preferences_during_the_copy_stays(tmp_path, monkeypatch, now):
    source, target, elsewhere = tmp_path / 'bnet/_retail_', tmp_path / 'scuffle/_retail_', tmp_path / 'mine.wtf'
    default, preferences = b'SET portal "EU"\n', target / 'WTF/Config.wtf'
    for path, content in ((source / 'WTF/Config.wtf', b'imported'), (preferences, default), (elsewhere, default)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    sync = os.fsync
    def replace_meanwhile(fd):
        sync(fd)
        if written_to(fd) == b'imported':
            preferences.unlink()
            if now == 'folder':
                preferences.mkdir()
                return
            try:
                preferences.symlink_to(elsewhere)
            except OSError:
                preferences.write_bytes(b'mine')    # Windows without the right to make links
    monkeypatch.setattr(os, 'fsync', replace_meanwhile)
    result = imports.copy_settings(source, target, replaceable={'WTF/Config.wtf': default})
    assert (result['copied'], result['kept'], result['failed']) == (0, 1, 0)
    assert preferences.is_dir() if now == 'folder' else preferences.read_bytes() != b'imported'
    assert elsewhere.read_bytes() == default


@pytest.mark.skipif(sys.platform == 'win32', reason='Windows renames without replacing by itself')
def test_a_name_that_cannot_be_looked_at_is_not_free(tmp_path, monkeypatch):
    source, target = tmp_path / 'copy', tmp_path / 'macros.txt'
    source.write_bytes(b'imported')
    target.write_bytes(b'the user\'s')
    def refused(error):
        def call(path, *args, **kwargs):
            raise OSError(error, os.strerror(error), str(path))
        return call
    with monkeypatch.context() as patch:
        patch.setattr(os, 'link', refused(errno.EPERM))     # as on a FAT drive
        patch.setattr(os, 'stat', refused(errno.EIO))
        patch.setattr(os, 'lstat', refused(errno.EIO))
        with pytest.raises(OSError, match='Input/output error'):
            system.rename_to_free(source, target)
    assert target.read_bytes() == b'the user\'s' and source.exists()


def test_of_two_files_whose_names_differ_only_in_case_one_is_copied(tmp_path):
    source, target = tmp_path / 'bnet/_retail_', tmp_path / 'scuffle/_retail_'
    (source / 'WTF').mkdir(parents=True)
    for index in range(50):
        (source / f'WTF/file{index}').write_bytes(b'lower')
        (source / f'WTF/FILE{index}').write_bytes(b'upper')
    if len(os.listdir(source / 'WTF')) == 50:
        pytest.skip('This disk ignores case')
    # A link is not copied, so it never stands in for the file of that name.
    (source / 'Interface').mkdir()
    for index in range(50):
        (source / f'Interface/file{index}').symlink_to(source / f'WTF/file{index}')
        (source / f'Interface/FILE{index}').write_bytes(b'upper')
    target.mkdir(parents=True)
    result = imports.copy_settings(source, target)
    assert (result['copied'], result['kept'], result['skipped']) == (100, 50, 50)
    assert len(os.listdir(target / 'WTF')) == len(os.listdir(target / 'Interface')) == 50


def test_a_link_that_takes_a_files_place_during_the_copy_is_not_followed(tmp_path):
    source, target, private = tmp_path / 'bnet/_retail_', tmp_path / 'scuffle/_retail_', tmp_path / 'private'
    settings = source / 'WTF/Config.wtf'
    settings.parent.mkdir(parents=True)
    target.mkdir(parents=True)
    settings.write_bytes(b'user')
    private.write_bytes(b'not part of the installation')
    asked = []
    def swap():
        asked.append(True)
        if len(asked) == 2:         # the first time is for the folder, this one for the file
            settings.unlink()
            settings.symlink_to(private)
        return False
    result = imports.copy_settings(source, target, cancelled=swap)
    assert settings.is_symlink() and (result['copied'], result['skipped']) == (0, 1)
    assert not os.listdir(target / 'WTF')


def test_copying_settings_never_writes_through_a_link_in_the_target(tmp_path):
    source = tmp_path / 'bnet/_retail_'
    (source / 'WTF').mkdir(parents=True)
    (source / 'WTF/Config.wtf').write_bytes(b'user')
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    target = tmp_path / 'scuffle/_retail_'
    target.mkdir(parents=True)
    (target / 'wtf').symlink_to(elsewhere, target_is_directory=True)
    result = imports.copy_settings(source, target)
    assert os.listdir(elsewhere) == [] and result['copied'] == 0


def test_inspect_reads_regions_from_build_info_and_client_region_maps_them(tmp_path):
    source = tmp_path / 'World of Warcraft'
    (source / 'Data/data').mkdir(parents=True)
    (source / 'Data/data/0000000001.idx').write_bytes(b'x')
    (source / '_retail_').mkdir()
    (source / '_classic_era_').mkdir()
    (source / '.build.info').write_text(
        'Branch!STRING:0|Active!DEC:1|Build Key!HEX:16|CDN Key!HEX:16|Install Key!HEX:16|IM Size!DEC:4|'
        'CDN Path!STRING:0|CDN Hosts!STRING:0|CDN Servers!STRING:0|Tags!STRING:0|Armadillo!STRING:0|'
        'Last Activated!STRING:0|Version!STRING:0|KeyRing!HEX:16|Product!STRING:0\n'
        'us|1|00|00|00|0|tpr/wow|h|s|t||now|12.1.5.70575||wow\n'
        'eu|0|00|00|00|0|tpr/wow|h|s|t||now|12.1.5.70575||wow\n'
        'kr|1|00|00|00|0|tpr/wow|h|s|t||now|1.15.7.1||wow_classic_era\n'
        'unknown|1|00|00|00|0|tpr/wow|h|s|t||now|12.0.0.1||wowt\n'
    )
    found = imports.inspect(source)
    assert found is not None
    assert found.regions == {'wow': 'us', 'wow_classic_era': 'kr'}
    assert imports.client_region(source, 'wow') == 'us'
    assert imports.client_region(source, 'wow_classic_era') == 'kr'
    assert imports.client_region(source, 'wowt') is None


def test_steam_roots_include_flatpak_data_and_snap(tmp_path):
    roots = imports._steam_roots(tmp_path)
    assert tmp_path / '.var/app/com.valvesoftware.Steam/data/Steam' in roots
    assert tmp_path / 'snap/steam/common/.local/share/Steam' in roots
