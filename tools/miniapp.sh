#!/usr/bin/env bash
set -euo pipefail
version=$(cat VERSION)
repo="ghcr.io/angrydish/reels-bot"
parts=(web caddy)
if [[ $# != 0 ]]; then
  [[ $1 == verify && ( ${2:-} == web || ${2:-} == caddy ) ]] || exit 2
  parts=("$2")
fi
for part in "${parts[@]}"; do
  tag="$repo-$part:v$version"
  if [[ $# == 0 ]]; then
    docker build --label "org.opencontainers.image.revision=${GITHUB_SHA:-local}" \
      --label "org.opencontainers.image.source=https://github.com/angrydish/reels-bot" \
      --label "org.opencontainers.image.version=$version" \
      --label "io.vidik.component=$part" --label "io.vidik.version=$version" -t "$tag" "$part"
  fi
  if [[ "$part" == web ]]; then
    docker run --rm --network none --read-only --tmpfs /tmp:rw,size=8m,mode=1777 --memory=192m --cpus=0.5 --pids-limit=32 \
      -v "$PWD/web/tests:/tests:ro" -v "$PWD/reels_bot:/src/reels_bot:ro" -e PYTHONPATH=/src \
      "$tag" python -m unittest discover -s /tests
  else
    docker run --rm --network none -e DUCKDNS_NAME=sample -e DUCKDNS_API_TOKEN=placeholder \
      "$tag" caddy validate --config /etc/caddy/Caddyfile
    python3 tests/caddy_logs.py "$tag"
  fi
done
fixture=$(mktemp -d)
trap 'rm -rf -- "$fixture"' EXIT
cp .env.example "$fixture/.env"
cp deploy/compose.prod.yaml "$fixture/"
BOT_IMAGE="$repo:v$version" DUCKDNS_NAME=sample VIDIK_WEB_IMAGE="$repo-web:v$version" VIDIK_CADDY_IMAGE="$repo-caddy:v$version" \
  VIDIK_CHAT_IDS=-100 VIDIK_ENABLED=true docker compose --project-directory "$fixture" --env-file "$fixture/.env" \
  --profile miniapp -f "$fixture/compose.prod.yaml" config --quiet
