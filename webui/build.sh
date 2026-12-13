#!/bin/sh
# Build the tiered-qbit WebUI: qBittorrent's own WebUI from the given release, plus
# overall-progress.patch (an "Overall Progress" column). Load it in qBit with
# Options -> WebUI -> "Use alternative WebUI" pointing at OUT_DIR.
#
# Usage: webui/build.sh OUT_DIR [QBT_RELEASE_TAG]   (default tag: release-5.3.1)
# Needs git and network access to github.com.
set -eu
OUT=${1:?usage: build.sh OUT_DIR [TAG]}
TAG=${2:-release-5.3.1}
HERE=$(cd "$(dirname "$0")" && pwd)
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

git -c advice.detachedHead=false clone -q --depth 1 --branch "$TAG" --filter=blob:none --sparse \
    https://github.com/qbittorrent/qBittorrent.git "$TMP/src"
git -C "$TMP/src" sparse-checkout set src/webui/www
git -C "$TMP/src" apply "$HERE/overall-progress.patch"

rm -rf "$OUT"
mkdir -p "$OUT"
cp -R "$TMP/src/src/webui/www/private" "$TMP/src/src/webui/www/public" "$OUT/"
cp "$TMP/src/COPYING" "$TMP/src/COPYING.GPLv2" "$TMP/src/COPYING.GPLv3" "$OUT/"
cp "$HERE/overall-progress.patch" "$OUT/"
cat > "$OUT/MODIFIED.txt" <<NOTE
This is the qBittorrent WebUI from qBittorrent $TAG
(https://github.com/qbittorrent/qBittorrent, src/webui/www), licensed under the GNU GPL
(see COPYING), modified by tiered-qbit: overall-progress.patch adds an "Overall Progress"
column (completed bytes / total size, files set to "Do not download" included).
NOTE
echo "WebUI ($TAG + overall-progress.patch) written to $OUT"
