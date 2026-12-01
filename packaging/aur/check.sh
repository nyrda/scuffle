#!/usr/bin/env bash
# Builds, installs and verifies both AUR packages in an Arch Linux container:
# check.sh AUR_DIR VERSION, where AUR_DIR holds scuffle/ and scuffle-bin/ PKGBUILDs
# (plus local source files beside them when testing before a GitHub release).
#
# scuffle-bin is tested before enabling multilib so its recipe cannot silently depend on
# multilib packages. Both installed launchers are tested with a real inherited APPIMAGE
# file in the environment to verify they clear it.
set -euo pipefail

aur_dir=$1
version=$2
fake_appimage=$(mktemp /tmp/scuffle-other.XXXXXX.AppImage)
trap 'rm -f "$fake_appimage"' EXIT

id builder > /dev/null 2>&1 || useradd -m builder
echo 'builder ALL=(ALL) NOPASSWD: ALL' > /etc/sudoers.d/builder
git config --global --add safe.directory '*'
sudo -u builder git config --global --add safe.directory '*'

chown -R builder "$aur_dir"
for dir in "$aur_dir/scuffle" "$aur_dir/scuffle-bin"; do
  (cd "$dir" && sudo -u builder updpkgsums)
done

check_common() {
  local pkg=$1
  local kind=$2
  test "$(scuffle --version)" = "scuffle $version"
  local diag
  diag=$(sudo -u builder env APPIMAGE="$fake_appimage" QT_QPA_PLATFORM=offscreen scuffle diagnostics)
  echo "$diag"
  grep -q "Scuffle: $version, $kind" <<<"$diag"
  grep -q "Sign-in: Scuffle's window" <<<"$diag"
  grep -q "umu-run: umu-launcher" <<<"$diag"
  grep -qx "Exec=/usr/bin/scuffle" /usr/share/applications/scuffle.desktop
  test -f /usr/share/icons/hicolor/scalable/apps/scuffle.svg
  for size in 16 22 24; do
    test -f "/usr/share/icons/hicolor/${size}x${size}/apps/scuffle.svg"
  done
  test -f "/usr/share/licenses/$pkg/LICENSE"
}

# scuffle-bin runs without multilib and without mingw-w64-gcc.
(cd "$aur_dir/scuffle-bin" && sudo -u builder makepkg -si --noconfirm)
check_common scuffle-bin "extracted AppImage"
sudo -u builder env SCUFFLE_EXEC=/usr/bin/scuffle /opt/scuffle/usr/python/bin/python3.14 -I -B -c \
  'from scuffle import selfupdate, shortcuts; assert not selfupdate.can_install(); assert shortcuts.program() == ["/usr/bin/scuffle"]'
shopt -s nullglob
qt=/opt/scuffle/usr/python/lib/python3.14/site-packages/PySide6/Qt
wayland=("$qt"/plugins/platforms/libqwayland*.so)
test -x "$qt/libexec/QtWebEngineProcess"
test -f "$qt/plugins/platforms/libqxcb.so"
test "${#wayland[@]}" -gt 0
out=$(LD_LIBRARY_PATH="$qt/lib" ldd "$qt/libexec/QtWebEngineProcess" "$qt/plugins/platforms/libqxcb.so" "${wayland[@]}")
if grep -q "not found" <<<"$out"; then
  grep "not found" <<<"$out" >&2
  exit 1
fi
pacman -Rns --noconfirm scuffle-bin

# scuffle builds from source and needs multilib for umu-launcher.
if ! grep -q '^\[multilib\]' /etc/pacman.conf; then
  printf '\n[multilib]\nInclude = /etc/pacman.d/mirrorlist\n' >> /etc/pacman.conf
fi
for attempt in 1 2 3; do
  pacman -Sy --noconfirm && break
  [[ $attempt == 3 ]] && exit 1
  sleep $((5 * attempt))
done
(cd "$aur_dir/scuffle" && sudo -u builder makepkg -si --noconfirm)
check_common scuffle "Python package"
test -f /usr/lib/scuffle/wow_auth_bridge.exe
sudo -u builder env SCUFFLE_EXEC=/usr/bin/scuffle python3 -c \
  'from scuffle import selfupdate, shortcuts; assert not selfupdate.can_install(); assert shortcuts.program() == ["/usr/bin/scuffle"]'
