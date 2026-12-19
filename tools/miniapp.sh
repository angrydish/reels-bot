#!/usr/bin/env bash
set -euo pipefail
version=$(cat VERSION)
image="ghcr.io/angrydish/reels-bot:v${version}"
publish=${1:-}
for part in web caddy; do
  tag="$image-$part"
  existing=''
  if [[ "$publish" == publish ]]; then
    existing=$(python3 - "$part" <<'PY'
import os, sys
from tools.release import registry_image
print(registry_image(open('VERSION').read().strip(), os.environ['REGISTRY_ACTOR'],
                     os.environ['REGISTRY_TOKEN'], component=sys.argv[1]))
PY
)
  fi
  if [[ -n "$existing" ]]; then
    DOCKER_CONFIG="$REGISTRY_CONFIG" docker pull "$existing"
    docker tag "$existing" "$tag"
    test "$(docker inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$tag")" = "$GITHUB_SHA"
  else
    docker build --label "org.opencontainers.image.revision=${GITHUB_SHA:-local}" \
      --label "io.vidik.component=$part" --label "io.vidik.version=$version" -t "$tag" "$part"
  fi
  if [[ "$part" == web ]]; then
    docker run --rm --network none --read-only --memory=192m --cpus=0.5 --pids-limit=32 \
      -v "$PWD/web/tests:/tests:ro" -v "$PWD/reels_bot:/src/reels_bot:ro" -e PYTHONPATH=/src \
      "$tag" python -m unittest discover -s /tests
  else
    docker run --rm --network none -e DUCKDNS_NAME=sample -e DUCKDNS_API_TOKEN=placeholder \
      "$tag" caddy validate --config /etc/caddy/Caddyfile
  fi
  if [[ "$publish" == publish && -z "$existing" ]]; then
    DOCKER_CONFIG="$REGISTRY_CONFIG" docker push "$tag"
  fi
done
fixture=$(mktemp -d)
trap 'rm -rf -- "$fixture"' EXIT
cp .env.example "$fixture/.env"
cp deploy/compose.prod.yaml "$fixture/"
BOT_IMAGE="$image" DUCKDNS_NAME=sample VIDIK_WEB_IMAGE="$image-web" VIDIK_CADDY_IMAGE="$image-caddy" \
  VIDIK_CHAT_IDS=-100 VIDIK_ENABLED=true docker compose --project-directory "$fixture" --env-file "$fixture/.env" \
  --profile miniapp -f "$fixture/compose.prod.yaml" config --quiet
