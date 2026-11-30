#!/usr/bin/env bash
# Publishes AUR packages: publish.sh DIR..., where each DIR holds a PKGBUILD and any local
# sources beside it. Run it on Arch, with makepkg, git and ssh.
#
# A package is published when one of its files differs from the AUR's, in its PKGBUILD in
# more than pkgrel. pkgrel is 1 for a new pkgver and one more than the AUR's for the same.
#
# AUR_SSH_PRIVATE_KEY_FILE (preferred) or AUR_SSH_PRIVATE_KEY holds the private key of the
# AUR account that maintains the packages.
set -euo pipefail

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
if [[ -n ${AUR_SSH_PRIVATE_KEY_FILE:-} ]]; then
  if [[ ! -r $AUR_SSH_PRIVATE_KEY_FILE ]]; then
    echo "publish.sh: cannot read AUR_SSH_PRIVATE_KEY_FILE ($AUR_SSH_PRIVATE_KEY_FILE)" >&2
    exit 1
  fi
  install -m600 "$AUR_SSH_PRIVATE_KEY_FILE" "$work/key"
elif [[ -n ${AUR_SSH_PRIVATE_KEY:-} ]]; then
  install -m600 /dev/stdin "$work/key" <<<"$AUR_SSH_PRIVATE_KEY"
else
  echo 'publish.sh: AUR_SSH_PRIVATE_KEY_FILE or AUR_SSH_PRIVATE_KEY must be set' >&2
  exit 1
fi
# The ED25519 key that https://aur.archlinux.org lists, SHA256:RFzBCUItH9LZS0cKB5UE6ceAYhBD5C8GeOBip8Z11+4.
echo 'aur.archlinux.org ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEuBKrPzbawxA/k2g6NcyV5jmqwJ2s+zpgZGZ7tpLIcN' > "$work/known_hosts"
export GIT_SSH_COMMAND="ssh -i $work/key -o IdentitiesOnly=yes -o UserKnownHostsFile=$work/known_hosts -o StrictHostKeyChecking=yes"

srcinfo() { sed -n "s/^\t$2 = //p" "$1"; }

for dir in "$@"; do
  (
    cd "$dir"
    makepkg --printsrcinfo > "$work/new.SRCINFO"
    mapfile -t sums < <(srcinfo "$work/new.SRCINFO" sha256sums)
    if [[ ${#sums[@]} -eq 0 ]]; then
      echo "publish.sh: $dir has no sha256sums" >&2
      exit 1
    fi
    for sum in "${sums[@]}"; do
      if [[ ! $sum =~ ^[0-9a-f]{64}$ ]]; then
        echo "publish.sh: $dir has unfilled sha256sum ($sum), run updpkgsums first" >&2
        exit 1
      fi
    done
    pkg=$(sed -n 's/^pkgname = //p' "$work/new.SRCINFO")
    pkgver=$(srcinfo "$work/new.SRCINFO" pkgver)
    aur=$work/$pkg
    git clone --quiet "ssh://aur@aur.archlinux.org/$pkg.git" "$aur" 2> >(grep -v 'empty repository' >&2)
    # The PKGBUILD and any sources it has beside it, rather than downloads.
    mapfile -t files < <(echo PKGBUILD; srcinfo "$work/new.SRCINFO" source | grep -v '://')

    if [[ -f $aur/.SRCINFO ]]; then
      current=$(srcinfo "$aur/.SRCINFO" pkgver)
      if (( $(vercmp "$pkgver" "$current") < 0 )); then
        echo "$pkg: AUR already has newer $current, skipping $pkgver"
        exit 0
      fi
    fi

    same=true
    for file in "${files[@]}"; do
      if [[ $file == PKGBUILD ]]; then
        [[ -f $aur/PKGBUILD ]] && diff -q <(grep -v '^pkgrel=' PKGBUILD) <(grep -v '^pkgrel=' "$aur/PKGBUILD") > /dev/null || same=false
      else
        cmp -s "$file" "$aur/$file" || same=false
      fi
    done
    if $same; then
      echo "$pkg: the AUR has these files"
      exit 0
    fi

    pkgrel=1
    if [[ -f $aur/.SRCINFO && $(srcinfo "$aur/.SRCINFO" pkgver) == "$pkgver" ]]; then
      pkgrel=$(($(srcinfo "$aur/.SRCINFO" pkgrel) + 1))
    fi
    for file in "${files[@]}"; do
      if [[ $file == PKGBUILD ]]; then
        sed "s/^pkgrel=.*/pkgrel=$pkgrel/" PKGBUILD > "$aur/PKGBUILD"
      else
        cp "$file" "$aur/$file"
      fi
    done
    cd "$aur"
    makepkg --printsrcinfo > .SRCINFO
    git add "${files[@]}" .SRCINFO
    message=("Update to $pkgver-$pkgrel")
    if [[ -n ${GITHUB_SHA:-} ]]; then
      message+=("From $GITHUB_SERVER_URL/$GITHUB_REPOSITORY/commit/$GITHUB_SHA")
    fi
    git -c user.name=nyrda -c user.email=nyrda@keymasq.tools commit --quiet "${message[@]/#/-m}"
    git push --quiet origin HEAD:master
    echo "$pkg: published $pkgver-$pkgrel"
  )
done
