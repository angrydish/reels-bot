"""Fail closed rather than publishing a private bot into an existing public package."""
import json
import os
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen


PACKAGES = ('reels-bot', 'reels-bot-web', 'reels-bot-caddy')


def visibility(token, path, open_url, *, allow_missing=False):
    request = Request('https://api.github.com/' + path,
        headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json',
                 'X-GitHub-Api-Version': '2022-11-28'})
    try:
        with open_url(request, timeout=20) as response:
            data = json.loads(response.read(65536))
    except HTTPError as exc:
        if exc.code == 404 and allow_missing:
            return 'missing'
        raise ValueError(f'Cannot verify package privacy: HTTP {exc.code}') from None
    value = data.get('visibility')
    if value not in ('public', 'private'):
        raise ValueError(f'Cannot verify visibility: {path}')
    return value


def check_packages(token, *, allow_missing=False, open_url=urlopen):
    repo = visibility(token, 'repos/angrydish/reels-bot', open_url)
    for package in PACKAGES:
        access = visibility(token, 'users/angrydish/packages/container/' + package,
                            open_url, allow_missing=allow_missing)
        if access == 'public' and repo != 'public':
            raise ValueError(f'Refusing to publish private source to public package {package}')


if __name__ == '__main__':
    try:
        check_packages(os.environ['REGISTRY_TOKEN'], allow_missing='--allow-missing' in sys.argv[1:])
    except Exception as exc:
        print(str(exc) if isinstance(exc, ValueError) else 'Cannot verify GHCR package privacy')
        raise SystemExit(1)
