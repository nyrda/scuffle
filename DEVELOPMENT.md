# Developing Scuffle

Scuffle is a Python 3 and PySide6 app. The Nix dev shell has everything it
needs, including `umu-launcher` and the Windows bridge. [DESIGN.md](DESIGN.md)
explains how it works.

## Running and testing

```sh
nix develop -c env PYTHONPATH=src python3 -m scuffle   # the window, from the checkout
nix develop -c pytest -q                                # the tests, a few minutes
nix build                                               # the Nix package, runs the tests
```

`tools/check_uninstall_mutations.py` and `tools/check_move_mutations.py` break
the uninstall and move code on purpose and check that the tests catch each
change. Run them with `nix develop -c python3 tools/<script>`. Their reports go
under `.pytest_cache/`.

The tests never reach the network. The sign-in window's browser engine has
network code of its own, so `tests/conftest.py` makes every name it looks up
this machine. A test's stand-in for Battle.net's page then answers under
Battle.net's name, and nothing else can be reached. The `sign_in_site` fixture
does the same for the request Scuffle makes itself when it signs in again with
a kept browser session. The engine comes with the PySide6 of the Nix dev shell
and package, and with the `pyside6-webengine` wheel in the Windows package and
the AppImage. `packaging/appimage/test-ubuntu.sh` signs in with the AppImage's
own engine, as a user and as root.

## Screenshots

```sh
nix develop -c env QT_QPA_PLATFORM=offscreen PYTHONPATH=src \
  python3 tools/screens.py /tmp/scuffle-screens
nix develop -c python3 tools/readme_screenshot.py
```

`tools/screens.py` renders every page and state of the window at three window
sizes, for review after a change to the UI. `tools/readme_screenshot.py` draws
`docs/screenshot.png`, the picture in the README. Both make up their clients,
downloads and sign-in in memory, with a fixed client catalog from
`tests/fixtures/catalog-us.json`, so they need no installation and no network.
The sign-in window shows a stand-in page there, so no picture holds Battle.net's
artwork.
The README picture only changes when the window does, so run the script and
commit the new picture after changing the window.

`tools/measure_launch.py` starts an installed client as Play does and prints
when each step of the start happened, until the game's process runs. It uses
the saved sign-in and ends the game again. `--logon` goes on to the character
list, for which the game's window must be visible:

```sh
nix develop -c env PYTHONPATH=src python3 tools/measure_launch.py wowf --runs 3
```

## Client snapshot

```sh
nix develop -c env PYTHONPATH=src python3 tools/catalog_snapshot.py
```

Scuffle reads Battle.net's public catalog at run time.
`src/scuffle/catalog_snapshot.py` holds a copy of what it read, for a first
start without a network. The script reads the catalog from Blizzard's CDN and
writes that file again, one product to a line. Run it before a release, or when
Blizzard adds or renames a client, and commit the result. The tests read the
captured catalog in `tests/fixtures/battlenet` instead, see
`tests/fixtures/README.md`.

## AppImage

```sh
nix build .#appimage
packaging/appimage/test-ubuntu.sh result/Scuffle-0.1.0-x86_64.AppImage
```

The first command writes `result/Scuffle-0.1.0-x86_64.AppImage`. The second
runs it in a plain Ubuntu container with podman, without network, and checks
the command line, the window on X11, Wayland and offscreen, and the bundled
`umu-run`. On NixOS, try the AppImage with `appimage-run` with `zstd` added to
its libraries.

## AUR packages

`packaging/aur/scuffle/PKGBUILD` builds Scuffle and the Windows bridge from the
release archive against Arch's Python, PySide6, Qt WebEngine and `umu-launcher`.
`packaging/aur/scuffle-bin/PKGBUILD` extracts the release AppImage under
`/opt/scuffle` and puts a `/usr/bin/scuffle` wrapper in front of `AppRun` with
`SCUFFLE_EXEC=/usr/bin/scuffle`, so it needs neither FUSE nor `multilib` and
leaves updates to pacman.

CI builds and installs both packages in an `archlinux:base-devel` container on
every run. On a release tag of `nyrda/scuffle`, it hashes the published GitHub
release files with `updpkgsums` and publishes both through
`packaging/aur/publish.sh`, using the `AUR_SSH_PRIVATE_KEY` secret.

## Windows package

PyInstaller cannot cross-compile, so `Scuffle.exe` is built on Windows:

```sh
packaging/windows/remote-build.sh <ssh host>
```

The script copies the working tree, with its uncommitted changes, to
`scuffle-build` in the remote home folder, runs `packaging/windows/build.ps1`
there and fetches the result. The Windows machine needs Python 3.14 from
python.org with the `py` launcher. On a Windows checkout,
`packaging/windows/build.ps1` builds the same file directly.

The build tools are pinned with hashes in `packaging/windows/requirements.txt`.
After changing `requirements.in`, regenerate it with the command at its top.

The package is a folder, `dist\Scuffle`, with `Scuffle.exe` and the folder of
its version, `scuffle-<version>`, beside it. `build.ps1` zips it as
`dist\Scuffle-<version>-windows-x64.zip` for a release. It is not one file,
because a one-file program unpacks itself on every start, and with the sign-in
window's browser engine inside that took about 9 seconds.

The engine runs pages in `QtWebEngineProcess.exe`, with its resources beside
it. The build fails when PyInstaller leaves one of them out, and `build.ps1`
then checks that `Scuffle.exe diagnostics` reports the sign-in window.

## Self-update checks

`packaging/windows/test-self-update.ps1` and `packaging/appimage/test-self-update.sh`
run on every CI run. Each makes two real packages, one pointing at a local stand-in
for GitHub (`tools/self_update_server.py`) and a newer one, and updates one to the
other. A wrong checksum must change nothing. A good release must replace the
running program, restart it and clear away the old file. The AppImage check needs
the image `test-ubuntu.sh` builds. Smart App Control and SmartScreen do not exist on
GitHub's Windows Server runners, so an update on a Windows 11 desktop is still
worth trying by hand.

## What the packages contain

Both packages bundle other programs, unchanged and each under its own license:

| Program | License | In |
| --- | --- | --- |
| CPython, from python-build-standalone on Linux | PSF License | both |
| Qt for Python (PySide6, Shiboken6) and the Qt libraries it ships | LGPL 3 | both |
| PyInstaller's bootloader | GPL 2 with an exception for bundled programs | `Scuffle.exe` in the Windows package |
| umu-launcher | GPL 3 | AppImage |
| jeepney | MIT | AppImage |
| The xcb utility libraries from Debian 12 | MIT and X11 | AppImage |
| The AppImage type 2 runtime, with the libraries it links | MIT, and theirs | AppImage |

The exact versions and download addresses are in `packaging/appimage/default.nix`
and `packaging/windows/requirements.txt`. Their sources are at those projects.

## Releases

A tag such as `v0.1.0` that matches the version in `pyproject.toml` makes CI
build the AppImage and Windows packages, test them, publish a GitHub release
with `Scuffle-<version>-windows-x64.zip`, `Scuffle-<version>-x86_64.AppImage`
and their `SHA256SUMS`, and publish `scuffle` and `scuffle-bin` to the AUR.
Each release file gets a GitHub build attestation, which needs the repository to
be public. Before tagging, refresh the client snapshot and the README picture,
and raise the version in `pyproject.toml`.

```sh
git tag v0.1.0
git push origin v0.1.0
```
