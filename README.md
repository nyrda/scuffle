# Scuffle

Scuffle installs, updates and launches World of Warcraft without the Battle.net
app. It is made for Linux and the Steam Deck, where the Battle.net app often
breaks under Wine and Proton, and it runs on Windows too. All installed WoW
clients share one folder, so what they have in common is stored once.

![Scuffle with World of Warcraft: Forever ready to play and Classic Era updating](docs/screenshot.png)

- Every public client: Forever, Retail, Mists of Pandaria Classic, Burning
  Crusade Anniversary, Classic Era (Hardcore and Season of Discovery), plus
  the PTRs, including the Forever PTR, and betas.
- Pause and resume download queue that survives restarts, speed limit, optional
  automatic updates and cleanup of unused content.
- Battle.net's own sign-in page, inside Scuffle or in your browser, with
  lasting sessions.
- App launcher and Steam shortcuts, plus Linux launch options for Proton,
  GameMode, MangoHud and Gamescope.
- Non-destructive import from an existing Battle.net installation without
  downloading what you already have.

## Scuffle does not modify the game

Scuffle replaces the Battle.net app, not any part of the game. Downloading and
updating from Blizzard's servers need no login. Scuffle signs you in on
Battle.net's own page and starts the game the way the Battle.net app does. The
game files stay exactly as Blizzard ships them. Scuffle never hooks into the
game or reads its memory, and it does not need to stay open once the game runs.

You can try it next to Battle.net. **Import…** copies your existing
installation instead of downloading it again and leaves the original untouched,
so you can go back at any time.

Scuffle is not affiliated with or endorsed by Blizzard Entertainment. Unofficial
launchers are not supported under Blizzard's EULA, so you use Scuffle at your
own risk. See [DESIGN.md](DESIGN.md) for how it works.

## Install

Scuffle is experimental and developed primarily for Linux. Back up your `WTF`
and `Interface` folders before you switch. Releases are on
[GitHub Releases](https://github.com/nyrda/scuffle/releases) with `SHA256SUMS`
and build attestations (`gh attestation verify <file> -R nyrda/scuffle`).

**Arch (AUR)**: `scuffle-bin` unpacks the release AppImage under `/opt/scuffle`
with no build step and no `multilib`. `scuffle` builds from source against
Arch's Python, PySide6 and `umu-launcher` (needs `multilib`).

```sh
yay -S scuffle-bin   # or scuffle, to build from source
```

**Linux (AppImage)**: runs on Ubuntu 22.04+, Fedora, Arch and SteamOS. Python,
Qt, `umu-launcher` and the Wine bridge are bundled. Proton still comes from
Steam, ProtonUp-Qt, ProtonPlus or another launcher (non-Steam installs can put
GE-Proton under `~/.local/share/umu/compatibilitytools`). Keep the AppImage in a
permanent folder such as `~/Applications` so shortcuts and self-updates stay
valid. Needs FUSE (`fuse3`), or run with `--appimage-extract-and-run`.

```sh
chmod +x Scuffle-<version>-x86_64.AppImage
./Scuffle-<version>-x86_64.AppImage
```

**Nix / NixOS**: builds Scuffle from source. On NixOS you can also add
`github:nyrda/scuffle` as a flake input and include its `default` package in
`environment.systemPackages`.

```sh
nix profile add github:nyrda/scuffle   # or nix run github:nyrda/scuffle
```

**Windows**: unpack `Scuffle-<version>-windows-x64.zip` and run `Scuffle.exe`.
It is not signed yet, so Windows 11 Smart App Control can block it.

**Updates**: the AppImage and Windows builds check GitHub once a day and update
when you click **Update and restart** (or run `scuffle self-update`). Arch and
Nix installs are only notified, since the package manager owns the files.

## Signing in

- **In Scuffle.** The first **Play** opens Battle.net's own sign-in page inside
  Scuffle, with its address above it. Scuffle never reads the page or what you
  type, and never touches Battle.net's own saved login. It reads only the final
  redirect address and Battle.net's cookies, stores them using DPAPI (Windows
  DPAPI natively under `%LOCALAPPDATA%\Scuffle\session`, or Wine's DPAPI via
  the open-source C helper in `bridge/` with `0600` owner-only permissions
  under `~/.local/share/scuffle/session` on Linux), and renews expired game
  sessions automatically.
- **In your own browser.** Click **Use my browser instead** for a password
  manager or security key. After signing in, the browser stops on
  `http://localhost:0/?ST=...`. Copy that address and switch back to Scuffle.
  Because Scuffle holds no browser cookies in this mode, Battle.net asks again
  about once a day.
- **Accounts.** Sign out, switch Battle.net accounts or choose between WoW
  accounts from the sidebar.

## First start and importing

Select a client and press **Choose folder…**. Accept the suggested folder
or pick an empty one, then press **Install** to start the download. All clients
share this folder. You can point Scuffle at a folder it already manages or use
**Settings › General › Move…** to move an installation to another drive.

If you already have World of Warcraft installed, choose **Import…**. On first
use, choose where Scuffle should keep its copy, then select the original
installation and the clients to copy. You need free space for both copies.
Scuffle searches Wine, Lutris, Bottles, Steam and Windows folders. It reuses
content that matches the live build and can copy your `WTF` and `Interface`
folders. Your Battle.net installation stays untouched.

On Linux you can install the game before installing Proton. Scuffle uses the
newest installed build by default. To pick a build or check for a new one,
open **Settings › Launch** and use the Proton list or **Check again**.

Scuffle finds Proton builds in Steam (native, Flatpak and Snap,
including extra Steam libraries and `STEAM_EXTRA_COMPAT_TOOLS_PATHS`), Heroic,
Lutris, Bottles (Proton runners) and `~/.local/share/umu/compatibilitytools`,
and shares one Wine prefix in `~/.local/share/scuffle/prefix`. Scuffle keeps
settings in `~/.config/scuffle`, data and logs in `~/.local/share/scuffle`, and
cache in `~/.cache/scuffle`.

## Controls

Use the D-pad or left stick to move, **A** to confirm and **B** to go back.
From the client list, press Right to focus the main action. In Settings, use
Up and Down to move between controls, **A** to open a list and Left or Right
to adjust a number. The shoulder buttons move between controls, including
out of text fields and folder trees.
On a keyboard, use the arrows, Enter, Escape and Tab or Shift+Tab.
Scuffle accepts Linux joystick devices and Windows XInput controllers while
its window is active.

## Features

- **Clients.** Shows live clients by default. Add PTRs, betas or other public
  builds in **Settings › Clients**, or hide any client from its **⋯** menu.
  Hold Shift while running for **Force quit**. **Uninstall…** keeps shared
  content and backs up `WTF`, `Interface` and `Screenshots` by default.
- **Several games at once.** Different clients can run side by side, each with
  its own **WoW account**, since a WoW account plays in one game at a time.
  The next game waits until the one before it has logged in. On Linux every
  game runs in the first one's container, so a client's own launch variables
  apply only when it starts first.
- **Downloads and updates.** One job at a time with queue ordering, speed limit
  and optional **Install updates automatically** (which always waits while any
  game from the folder runs). **Start Scuffle when I sign in, in the tray**
  keeps clients updated in the background.
- **Shortcuts.** **Add to app launcher** (or Start menu) and **Add to Steam**
  in each installed client's **⋯** menu. Launches straight into the game when
  signed in and up to date.
- **Launch options.** Per-client `Wow.exe` arguments and environment variables,
  plus global Linux toggles for GameMode, MangoHud, Wayland, HDR, wrapper
  commands (such as `gamescope`) and Proton logs.
- **Tray and notifications.** Keep downloads running in the tray, launch recent
  clients from the tray menu, and get notified on finished updates or crashes.

## Command line

```sh
scuffle --root /games/Scuffle clients
scuffle --root /games/Scuffle install wow --region eu --locale enUS
scuffle --root /games/Scuffle install wow --seed-from "/games/World of Warcraft"
scuffle --root /games/Scuffle update wow
scuffle --root /games/Scuffle verify wow
scuffle --root /games/Scuffle play wow_classic_era --mode hardcore
scuffle diagnostics
```

Commands refuse to run while the window is open, except `clients` and
`diagnostics`. `--seed-from` copies verified content without modifying the
source, and progress prints to stderr as JSON lines.

## Bug reports

**Copy diagnostics** in **Settings › Diagnostics** (or `scuffle diagnostics`)
produces a plain-text report with credentials, account names and your home path
removed. **Open logs folder** holds `scuffle.log` (and on Linux, the last ten
runs per client). Paste the report in an
[issue](https://github.com/nyrda/scuffle/issues).

## Development and license

Architecture and design notes are in [DESIGN.md](DESIGN.md). Building, testing
and packaging are in [DEVELOPMENT.md](DEVELOPMENT.md).

Scuffle is under the [MIT License](LICENSE). The AppImage and Windows builds
also bundle Python, PySide6 (LGPL 3) and the tools listed in
[DEVELOPMENT.md](DEVELOPMENT.md) under their own licenses.
