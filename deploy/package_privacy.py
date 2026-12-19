"""Fail closed rather than publishing a private bot into an existing public package."""
import json
import os
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen


PACKAGES = ('reels-bot', 'reels-bot-web', 'reels-bot-caddy')


def check_private(token, *, allow_missing=False, open_url=urlopen, package='reels-bot'):
    if package not in PACKAGES:
        raise ValueError('Unknown package')
    request = Request('https://api.github.com/users/angrydish/packages/container/' + package,
        headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json',
                 'X-GitHub-Api-Version': '2022-11-28'})
    try:
        with open_url(request, timeout=20) as response:
            data = json.loads(response.read(65536))
    except HTTPError as exc:
        if exc.code == 404 and allow_missing:
            return  # First publication in GHCR is private by default.
        raise ValueError(f'Cannot verify package privacy: HTTP {exc.code}') from None
    if data.get('visibility') != 'private':
        raise ValueError('Refusing to publish: GHCR package must be private')


if __name__ == '__main__':
    try:
        for package in PACKAGES:
            check_private(os.environ['REGISTRY_TOKEN'], package=package,
                          allow_missing='--allow-missing' in sys.argv[1:])
    except Exception as exc:
        print(str(exc) if isinstance(exc, ValueError) else 'Cannot verify GHCR package privacy')
        raise SystemExit(1)
