#!/usr/bin/env bash
# Move only the floating aliases, after all three versioned images passed verification.
set -euo pipefail
version=$(cat VERSION)
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
digest() {
  docker buildx imagetools inspect "$1" --format '{{json .Manifest}}' |
    python3 -c 'import json,sys; print(json.load(sys.stdin)["digest"])'
}
declare -A images
packages=(reels-bot-web reels-bot-caddy reels-bot)
for package in "${packages[@]}"; do
  images[$package]=$(digest "ghcr.io/angrydish/$package:v$version")
  [[ "${images[$package]}" =~ ^sha256:[0-9a-f]{64}$ ]]
done
for package in "${packages[@]}"; do
  repo="ghcr.io/angrydish/$package"
  docker buildx imagetools create --prefer-index=false --tag "$repo:latest" "$repo@${images[$package]}"
  test "$(digest "$repo:latest")" = "${images[$package]}"
done
