#!/bin/bash
# Builds Aurora-SSD-<version>.dmg.
#
# The image holds the official Aurora Installer exactly as its publisher
# released it (signed and notarized, checked below), the aurora-ssd Linux
# tool and the guide. Nothing from the machine that builds it goes inside.
set -euo pipefail

upstream_tag="v0.2.0-beta.2.1"
upstream_dmg="Aurora-Installer-0.2.0.dmg"
upstream_sha256="dda67cab17fc20645127e2b5a400dd7c47329c9fb2fbef75eb9f37b59c9e1bc7"
upstream_team="B55DTZ6VSU"
upstream_url="https://github.com/aurora-silicon/aurora-installer/releases/download/$upstream_tag/$upstream_dmg"

fail() {
  echo "build-dmg: $*" >&2
  exit 1
}

root="$(cd "$(dirname "$0")/.." && pwd -P)"
version="$(tr -d '[:space:]' < "$root/VERSION")"
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "VERSION has an invalid format"
work="${AURORA_SSD_WORK:-$root/build}"
output="${1:-$root/dist}"
[[ $(uname -s) == Darwin ]] || fail "this script runs on macOS"
[[ -f $root/linux/aurora-ssd ]] || fail "linux/aurora-ssd is missing"

mkdir -p "$work" "$output"
download="$work/$upstream_dmg"
if [[ ! -f $download ]]; then
  curl --fail --location --silent --show-error --output "$download.part" "$upstream_url"
  mv "$download.part" "$download"
fi
actual="$(shasum -a 256 "$download" | cut -d ' ' -f 1)"
[[ $actual == "$upstream_sha256" ]] || fail "unexpected SHA-256 for $upstream_dmg: $actual"

mount="$work/mount"
stage="$work/stage/Aurora SSD"
rm -rf "$work/stage"
mkdir -p "$mount" "$stage"
detach() {
  hdiutil detach "$mount" -quiet 2> /dev/null || true
}
trap detach EXIT
hdiutil attach -readonly -nobrowse -noautoopen -mountpoint "$mount" "$download" > /dev/null 2>&1 \
  || fail "could not open $upstream_dmg"
app="$stage/Aurora Installer.app"
ditto "$mount/Aurora Installer.app" "$app"
detach
trap - EXIT

# The bundled installer must still be the publisher's notarized build.
codesign --verify --deep --strict "$app" || fail "the installer signature is not valid"
team="$(codesign -dv "$app" 2>&1 | sed -n 's/^TeamIdentifier=//p')"
[[ $team == "$upstream_team" ]] || fail "unexpected signing team: ${team:-none}"
assessment="$(spctl --assess --type execute -vv "$app" 2>&1)" || fail "Gatekeeper rejects the installer"
[[ $assessment == *"source=Notarized Developer ID"* ]] || fail "the installer is not notarized"

mkdir -p "$stage/aurora-ssd" "$stage/Licencias"
install -m 0755 "$root/linux/aurora-ssd" "$stage/aurora-ssd/aurora-ssd"
install -m 0644 "$root/macos/LEEME.html" "$stage/LEEME.html"
install -m 0644 "$root/LICENSE" "$stage/Licencias/LICENSE-aurora-ssd.txt"
install -m 0644 "$root/NOTICE" "$stage/Licencias/NOTICE.txt"
install -m 0644 "$root/licenses/aurora-installer-LICENSE.txt" "$stage/Licencias/LICENSE-aurora-installer.txt"
find "$work/stage" -name .DS_Store -delete
xattr -cr "$stage/aurora-ssd" "$stage/Licencias" "$stage/LEEME.html"

image="$output/Aurora-SSD-$version.dmg"
rm -f "$image"
hdiutil create -quiet -volname "Aurora SSD" -srcfolder "$stage" -fs HFS+ -format UDZO \
  -imagekey zlib-level=9 "$image"
install -m 0755 "$root/linux/aurora-ssd" "$output/aurora-ssd"
(cd "$output" && shasum -a 256 "Aurora-SSD-$version.dmg" aurora-ssd > SHA256SUMS)
cat "$output/SHA256SUMS"
