#!/usr/bin/env bash
# Рушій ABKit (glibc, x86_64) для тестів з маркером browser у WSL і CI.
# Друкує шлях до ABHost; його передають у PRICE_RADAR_ABKIT_HOST.
set -euo pipefail

version=0.2.10
build=20261210-053324-adbbe09
sha256=1e57dc42d82be11c8baa4a00ce97ddda06cdcb7e3e42f6c60dacfb602d2c0302
root="${ABKIT_CACHE:-$HOME/.cache/abkit}/$version"
host="$root/abkit/ABHost"

if [ ! -x "$host" ]; then
  mkdir -p "$root"
  archive="$root.tar.gz.part"
  curl -fsSL --retry 3 -o "$archive" "https://build.stencil.so/d/abkit/$build/abkit-$version-linux-x64.tar.gz"
  echo "$sha256  $archive" | sha256sum -c --quiet -
  tar -xzf "$archive" -C "$root"
  rm -f "$archive"
fi
echo "$host"
