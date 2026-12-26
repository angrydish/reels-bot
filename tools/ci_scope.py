"""Read NUL-delimited paths, including both sides of renames. Unknown changes run everything."""
import sys

JOBS = ('bot', 'web', 'caddy', 'rollback')
SHARED = (b'web/backend/disk.py', b'web/backend/mtclient.py',
          b'reels_bot/core.py', b'reels_bot/publications.py', b'reels_bot/__init__.py')
DEPLOYMENT = (b'reels_bot/healthcheck.py', b'reels_bot/source_start.py', b'reels_bot/__main__.py',
              b'tests/test_deploy.py', b'tests/test_health.py', b'tests/test_image_retention.py',
              b'tests/deploy_smoke.py', b'tests/miniapp_smoke.py')


def checks(paths):
    selected = set()
    for path in paths:
        if path in (b'VERSION', b'CHANGELOG.md', b'README.md', b'LICENSE', b'SECURITY.md',
                    b'.github/pull_request_template.md') or path.startswith(b'docs/'):
            continue
        if path in DEPLOYMENT:
            selected.update(('bot', 'rollback'))
        elif path in SHARED:
            selected.update(('bot', 'web'))
        elif path in (b'web/Dockerfile', b'caddy/Dockerfile'):
            return set(JOBS)
        elif path.startswith((b'web/', b'tests/browser/')):
            selected.add('web')
        elif path.startswith(b'caddy/') or path == b'tests/caddy_logs.py':
            selected.add('caddy')
        elif path.startswith((b'reels_bot/', b'tests/test_')) and path.endswith(b'.py'):
            selected.add('bot')
        else:
            # Compose, deploy/, Dockerfile, dependencies, workflows and unknown paths.
            return set(JOBS)
    return selected


if __name__ == '__main__':
    jobs = checks(sys.stdin.buffer.read().rstrip(b'\0').split(b'\0'))
    for job in JOBS:
        print(f'{job}={str(job in jobs).lower()}')
