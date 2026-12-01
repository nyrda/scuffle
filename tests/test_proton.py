"""Check Proton discovery across launchers, extra Steam libraries and env paths."""
from pathlib import Path

from scuffle.runtime import proton


def make_proton(path: Path, *bins: str, version: str = '') -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / 'proton').write_text('#!/bin/sh\n')
    for rel in bins or ('files/bin/wine',):
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('#!/bin/sh\n')
    if version:
        (path / 'version').write_text(version + '\n')
    return path


def test_find_protons_discovers_extra_steam_libraries_flatpak_snap_heroic_and_bottles(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    extra = tmp_path / 'games-drive/SteamLibrary'
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.delenv('XDG_DATA_HOME', raising=False)
    monkeypatch.delenv('XDG_CONFIG_HOME', raising=False)
    monkeypatch.delenv('STEAM_EXTRA_COMPAT_TOOLS_PATHS', raising=False)
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: home))

    # Native Steam libraryfolders.vdf pointing at a second drive.
    steam_apps = home / '.steam/root/steamapps'
    steam_apps.mkdir(parents=True)
    (steam_apps / 'libraryfolders.vdf').write_text(
        '"libraryfolders"\n{\n  "0" { "path" "' + str(home / '.steam/root') + '" }\n'
        '  "1" { "path" "' + str(extra) + '" }\n}\n'
    )
    make_proton(extra / 'steamapps/common/Proton 10.0')
    make_proton(home / '.var/app/com.valvesoftware.Steam/data/Steam/compatibilitytools.d/GE-Proton10-1')
    make_proton(home / 'snap/steam/common/.local/share/Steam/compatibilitytools.d/GE-Proton10-2')
    make_proton(home / '.config/heroic/tools/proton/GE-Proton10-3')
    make_proton(home / '.local/share/bottles/runners/GE-Proton10-4')

    found = {item.name for item in proton.find_protons()}
    assert {'Proton 10.0', 'GE-Proton10-1', 'GE-Proton10-2', 'GE-Proton10-3', 'GE-Proton10-4'} <= found


def test_find_protons_skips_unreadable_directory_and_reads_extra_compat_env(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.delenv('XDG_DATA_HOME', raising=False)
    monkeypatch.delenv('XDG_CONFIG_HOME', raising=False)
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: home))

    blocked = home / '.steam/root/compatibilitytools.d'
    blocked.mkdir(parents=True)
    extra_compat = tmp_path / 'nix-proton'
    make_proton(extra_compat / 'GE-Proton10-Nix')
    monkeypatch.setenv('STEAM_EXTRA_COMPAT_TOOLS_PATHS', str(extra_compat))

    blocked.chmod(0o000)
    try:
        found = {item.name for item in proton.find_protons()}
    finally:
        blocked.chmod(0o755)
    assert 'GE-Proton10-Nix' in found
