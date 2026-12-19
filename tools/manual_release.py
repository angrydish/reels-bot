"""Build locally, test the exact image and publish a reviewed main release."""
import argparse
import fcntl
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from deploy.package_privacy import PACKAGES, check_private
from .release import (DIGEST_RE, GitHub, IMAGE, ROOT, ReleaseError, bundle, git,
                      merged_pr, publish_release, validate_project, verify_image)


def registry(tag):
    result = subprocess.run(['docker', 'buildx', 'imagetools', 'inspect', tag,
                             '--format', '{{json .Manifest}}'], capture_output=True, text=True, timeout=90)
    if result.returncode:
        if result.stderr.strip() == f'ERROR: {tag}: not found':
            return None
        raise ReleaseError('Cannot check GHCR tag; check docker login ghcr.io and Buildx')
    digest = json.loads(result.stdout)['digest']
    if not DIGEST_RE.fullmatch(digest):
        raise ReleaseError('Unexpected GHCR digest')
    return tag.split(':')[0] + '@' + digest


def run(*args, cwd=ROOT, env=None):
    subprocess.run(args, cwd=cwd, env=env, check=True)


def build_and_test(src, version, sha, existing):
    local = 'reels-bot:release-' + sha
    run('docker', 'compose', '--project-directory', '.', '--env-file', '.env.example',
        '-f', 'deploy/compose.prod.yaml', 'config', '--no-env-resolution', '--quiet',
        cwd=src, env={**os.environ, 'BOT_IMAGE': local})
    if existing:
        run('docker', 'pull', existing)
        run('docker', 'tag', existing, local)
    else:
        run('docker', 'build', '--platform', 'linux/amd64', '--provenance=false',
            '--build-arg', 'BOT_VERSION=' + version, '--build-arg', 'BOT_REVISION=' + sha,
            '-t', local, '.', cwd=src)
    image_id = subprocess.check_output(['docker', 'image', 'inspect', '-f', '{{.Id}}', local],
                                       text=True).strip()
    verify_image(image_id, version, sha)
    mounts = []
    for folder in ('tests', 'deploy', 'tools'):
        mounts.extend(['-v', f'{src / folder}:/app/{folder}:ro'])
    run('docker', 'run', '--rm', '--network', 'none', '--memory=384m', '--cpus=1', '--pids-limit=64',
        '--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
        '--mount', 'type=volume,destination=/tmp', *mounts, image_id,
        'python', '-m', 'unittest', 'discover', '-s', 'tests', '-q')
    run(sys.executable, 'tests/deploy_smoke.py', image_id, cwd=src)
    return image_id


def check_main(api, sha, version):
    if api.request('git/ref/heads/main')['object']['sha'] != sha:
        raise ReleaseError('Not the current GitHub main commit; update your checkout')
    if not api.request('immutable-releases').get('enabled'):
        raise ReleaseError('Enable immutable GitHub releases first')
    tag = api.request('git/ref/tags/v' + version, missing=True)
    if tag and (tag['object']['type'] != 'commit' or tag['object']['sha'] != sha):
        raise ReleaseError('Version tag already reserved for another commit')
    try:
        for package in PACKAGES:
            check_private(api.token, package=package, allow_missing=True)
    except ValueError as exc:
        raise ReleaseError('Cannot confirm private GHCR package. Check gh auth refresh -h github.com -s read:packages') from exc


def push(tag, image_id, existing):
    if registry(tag) != existing:
        raise ReleaseError('GHCR tag changed while testing; refusing to publish')
    if existing:
        return existing
    run('docker', 'tag', image_id, tag)
    run('docker', 'push', tag)
    pinned = registry(tag)
    digests = json.loads(subprocess.check_output(
        ['docker', 'image', 'inspect', '--format', '{{json .RepoDigests}}', image_id], text=True))
    if not pinned or pinned not in (digests or []):
        raise ReleaseError('Remote digest does not match the tested image')
    return pinned


def miniapp(src, version, sha, check_only):
    results = []
    for part in ('web', 'caddy'):
        tag = f'{IMAGE}-{part}:v{version}'
        existing = None if check_only else registry(tag)
        if existing:
            run('docker', 'pull', existing)
            run('docker', 'tag', existing, tag)
        else:
            run('docker', 'build', '--platform', 'linux/amd64', '--provenance=false',
                '--label', 'org.opencontainers.image.source=https://github.com/angrydish/reels-bot',
                '--label', 'org.opencontainers.image.revision=' + sha,
                '--label', 'org.opencontainers.image.version=' + version,
                '--label', 'io.vidik.component=' + part, '--label', 'io.vidik.version=' + version,
                '-t', tag, part, cwd=src)
        info = json.loads(subprocess.check_output(['docker','image','inspect',tag], text=True))[0]
        labels = info['Config']['Labels']
        if (labels.get('org.opencontainers.image.revision') != sha or
                labels.get('io.vidik.component') != part or labels.get('io.vidik.version') != version):
            raise ReleaseError('Unexpected Mini App release metadata')
        run('bash', 'tools/miniapp.sh', 'verify', part, cwd=src)
        results.append((tag, info['Id'], existing))
    return results


def release(check_only):
    if git('status', '--porcelain'):
        raise ReleaseError('Commit or set aside local changes first')
    sha = git('rev-parse', 'HEAD')
    version = (ROOT / 'VERSION').read_text().strip()
    tag = IMAGE + ':v' + version
    base = git('rev-parse', 'HEAD^')
    existing = None
    if check_only:
        base = git('merge-base', 'HEAD', 'origin/main') if git('branch', '--show-current') != 'main' else base
        title = git('log', '-1', '--format=%s')
    else:
        if git('branch', '--show-current') != 'main':
            raise ReleaseError('Publish from main only; use ./release.sh --check on feature branches')
        token = os.getenv('GH_TOKEN') or subprocess.check_output(
            ['gh', 'auth', 'token', '--hostname', 'github.com'], text=True).strip()
        api = GitHub(token)
        pr = merged_pr(api, sha)
        title = pr['title']
        check_main(api, sha, version)
        existing = registry(tag)
    validate_project(base, title)
    run('git', 'diff', '--check', base, sha)
    with tempfile.TemporaryDirectory(prefix='reels-release-') as tmp:
        src = Path(tmp)
        # Only tracked files at the checked commit can enter the Docker context.
        with tempfile.TemporaryFile() as archive:
            subprocess.run(['git', 'archive', sha], cwd=ROOT, stdout=archive, check=True)
            archive.seek(0)
            subprocess.run(['tar', '-xf', '-'], stdin=archive, cwd=src, check=True)
        image_id = build_and_test(src, version, sha, existing)
        components = miniapp(src, version, sha, check_only)
        if check_only:
            print('Checks passed; nothing published:', image_id)
            return
        check_main(api, sha, version)
        for component in components:
            push(*component)
        pinned = push(tag, image_id, existing)
        check_main(api, sha, version)
        for package in PACKAGES:
            check_private(api.token, package=package)
        run('bash', 'tools/promote.sh', cwd=src)
        notes, assets = bundle(version, sha, pinned, pr['number'], root=src,
                               destination=ROOT / 'dist' / ('v' + version))
        print(publish_release(api, version, sha, notes, assets))
        print(f'VPS: ./update.sh {version} {pinned}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='Build and test without publishing')
    args = parser.parse_args()
    try:
        (ROOT / 'dist').mkdir(exist_ok=True)
        with (ROOT / 'dist' / '.release.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            release(args.check)
    except BlockingIOError:
        sys.exit('Another local release is running')
    except ReleaseError as exc:
        sys.exit(str(exc))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        sys.exit('Release failed: ' + type(exc).__name__)
