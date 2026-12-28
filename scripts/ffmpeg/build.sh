#!/usr/bin/env bash
# Build the pinned ffmpeg (media/shree_media/data/ffmpeg.json) into PREFIX: source checked against its
# SHA-256, configured with the pinned flags. Used by jobs/Dockerfile and CI's golden job, so both run the
# same ffmpeg. Needs: build tools, nasm, pkg-config, curl and the -dev packages of x264, libvpx, soxr, zlib.
#   scripts/ffmpeg/build.sh /opt/ffmpeg [path/to/ffmpeg.json]
set -euo pipefail
prefix="${1:?usage: build.sh PREFIX [ffmpeg.json]}"
pin="${2:-$(dirname "$0")/../../media/shree_media/data/ffmpeg.json}"
read_pin() { python3 -c "import json,sys; d=json.load(open(sys.argv[1])); print(${1})" "$pin"; }
version="$(read_pin 'd["version"]')"
source="$(read_pin 'd["source"]')"
sha256="$(read_pin 'd["sha256"]')"
mapfile -t flags < <(read_pin '"\n".join(d["configure"])')
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
curl -fsSL --retry 3 -o "$work/src.tar.gz" "$source"
echo "$sha256  $work/src.tar.gz" | sha256sum -c -
tar -xzf "$work/src.tar.gz" -C "$work"
cd "$work"/FFmpeg-*
test "$(cat RELEASE)" = "$version"
./configure --prefix="$prefix" "${flags[@]}"
make -j"$(nproc)"
make install
"$prefix/bin/ffmpeg" -hide_banner -version | head -1
