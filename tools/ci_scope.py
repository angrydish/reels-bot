"""Read NUL-delimited paths, including both sides of renames. Unknown changes run everything."""
import sys


def checks(paths):
    selected = set()
    for path in paths:
        if path in (b'VERSION', b'CHANGELOG.md', b'README.md', b'LICENSE') or path.startswith(b'docs/'):
            continue
        if path in (b'web/backend/disk.py', b'web/backend/mtclient.py'):
            return {'bot', 'web', 'caddy'}
        if path.startswith((b'web/', b'tests/browser/')):
            selected.add('web')
        elif path.startswith(b'caddy/'):
            selected.add('caddy')
        else:
            return {'bot', 'web', 'caddy'}
    return selected


if __name__ == '__main__':
    jobs = checks(sys.stdin.buffer.read().rstrip(b'\0').split(b'\0'))
    for job in ('bot', 'web', 'caddy'):
        print(f'{job}={str(job in jobs).lower()}')
