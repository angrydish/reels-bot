"""Version/changelog policy and immutable release publication, using only the stdlib."""
import argparse
import base64
import gzip
import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import time
from datetime import date
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

REPO = 'angrydish/reels-bot'
WEB = 'https://github.com/' + REPO
IMAGE = 'ghcr.io/' + REPO
ROOT = Path(__file__).resolve().parents[1]
VERSION_RE = re.compile(r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z')
SHA_RE = re.compile(r'[0-9a-f]{40}\Z')
DIGEST_RE = re.compile(r'sha256:[0-9a-f]{64}\Z')
TITLE_RE = re.compile(r'(feat|fix|perf|refactor|docs|test|build|ci|chore|revert)(?:\([\w./-]+\))?(!)?: .{3,}\Z')


class ReleaseError(Exception):
    pass


def version_tuple(value):
    if not isinstance(value, str) or not VERSION_RE.fullmatch(value):
        raise ReleaseError('VERSION must be a stable SemVer, for example 1.2.3 (without v)')
    return tuple(map(int, value.split('.')))


def changelog_sections(text):
    headers = list(re.finditer(r'^## (.+)$', text, re.MULTILINE))
    sections = []
    for index, header in enumerate(headers):
        match = re.fullmatch(r'\[([^\]]+)\] - (\d{4}-\d{2}-\d{2})', header[1])
        if not match:
            raise ReleaseError('Changelog headings must look like ## [1.2.3] - 2026-11-03')
        version_tuple(match[1])
        try:
            date.fromisoformat(match[2])
        except ValueError:
            raise ReleaseError('Invalid changelog date') from None
        end = headers[index + 1].start() if index + 1 < len(headers) else len(text)
        body = text[header.end():end].strip()
        if not re.search(r'^- \S.{5,}', body, re.MULTILINE) or re.search(r'\b(TODO|TBD)\b', body):
            raise ReleaseError('Every changelog entry needs real, non-placeholder bullet points')
        sections.append((match[1], match[2], body))
    versions = [version_tuple(section[0]) for section in sections]
    if not versions or versions != sorted(set(versions), reverse=True):
        raise ReleaseError('Changelog versions must be unique, newest first')
    return sections


def validate_policy(version, changelog, *, previous=None, previous_changelog=None, title=None):
    current = version_tuple(version)
    sections = changelog_sections(changelog)
    if sections[0][0] != version:
        raise ReleaseError('VERSION and the newest changelog entry must match')
    match = TITLE_RE.fullmatch(title) if title else None
    if title is not None and (not match or re.search(r'\[(?:skip ci|ci skip|no ci|skip actions|actions skip)\]', title, re.I)):
        raise ReleaseError('Use a Conventional Commit PR title, e.g. feat: add albums; no skip-ci markers')
    if previous is None:
        if version != '1.0.0' or len(sections) != 1 or previous_changelog is not None:
            raise ReleaseError('The first release must be 1.0.0')
    else:
        major, minor, patch = version_tuple(previous)
        allowed = {(major, minor, patch + 1), (major, minor + 1, 0), (major + 1, 0, 0)}
        if current not in allowed:
            raise ReleaseError('Bump VERSION exactly once: patch, minor or major')
        if match and match[2] and current != (major + 1, 0, 0):
            raise ReleaseError('Breaking changes (!) require a major version bump')
        if match and match[1] == 'feat' and current == (major, minor, patch + 1):
            raise ReleaseError('Features require a minor or major version bump')
        if previous_changelog is None or sections[1:] != changelog_sections(previous_changelog):
            raise ReleaseError('Add one new changelog section; do not rewrite released entries')
    return sections[0]


def git(*args, root=ROOT, optional=False):
    result = subprocess.run(['git', '-C', str(root), *args], text=True, capture_output=True, timeout=30)
    if result.returncode:
        if optional:
            return None
        raise ReleaseError('Git query failed')
    return result.stdout.strip()


def validate_project(base, title, root=ROOT):
    if not SHA_RE.fullmatch(base):
        raise ReleaseError('Expected an exact base commit SHA')
    git('cat-file', '-e', base + '^{commit}', root=root)
    previous = git('show', base + ':VERSION', root=root, optional=True)
    previous_changelog = git('show', base + ':CHANGELOG.md', root=root, optional=True)
    if (previous is None) != (previous_changelog is None):
        raise ReleaseError('Base commit has incomplete version metadata')
    return validate_policy((root / 'VERSION').read_text().strip(), (root / 'CHANGELOG.md').read_text(),
                           previous=previous, previous_changelog=previous_changelog, title=title)


class GitHub:
    def __init__(self, token=None, open_url=urlopen):
        self.token = token if token is not None else os.environ['GH_TOKEN']
        self.open_url = open_url

    def request(self, path, *, method='GET', data=None, missing=False, upload=None):
        base = 'https://uploads.github.com' if upload is not None else 'https://api.github.com'
        headers = {'Authorization': 'Bearer ' + self.token, 'Accept': 'application/vnd.github+json',
                   'X-GitHub-Api-Version': '2022-11-28', 'User-Agent': 'reels-bot-release'}
        body = None
        if data is not None:
            body = json.dumps(data).encode()
            headers['Content-Type'] = 'application/json'
        if upload is not None:
            body = upload
            headers['Content-Type'] = 'application/octet-stream'
        request = Request(base + '/repos/' + REPO + '/' + path, data=body, method=method, headers=headers)
        try:
            with self.open_url(request, timeout=60) as response:
                raw = response.read(2 * 1024**2)
            return json.loads(raw) if raw else None
        except HTTPError as exc:
            if missing and exc.code == 404:
                return None
            raise ReleaseError(f'GitHub {method} failed: HTTP {exc.code}') from None
        except (URLError, OSError, ValueError):
            raise ReleaseError('GitHub request failed; no credentials or response body displayed') from None


def merged_pr(api, sha):
    if not SHA_RE.fullmatch(sha):
        raise ReleaseError('Expected an exact release commit SHA')
    candidates = api.request('commits/' + sha + '/pulls?per_page=100')
    matches = [pr for pr in candidates if pr.get('merged_at') and pr.get('merge_commit_sha') == sha
               and pr.get('base', {}).get('ref') == 'main'
               and pr.get('base', {}).get('repo', {}).get('full_name') == REPO
               and pr.get('head', {}).get('ref') != 'main']
    if len(matches) != 1:
        raise ReleaseError('Release requires exactly one merged PR into main; direct pushes cannot release')
    return matches[0]


def registry_image(version, actor, token, open_url=urlopen, *, component=''):
    version_tuple(version)
    if component not in ('', 'web', 'caddy'):
        raise ReleaseError('Unknown component')
    repository = REPO + ('-' + component if component else '')
    auth = base64.b64encode((actor + ':' + token).encode()).decode()
    query = urlencode({'service': 'ghcr.io', 'scope': 'repository:' + repository + ':pull'})
    request = Request('https://ghcr.io/token?' + query, headers={'Authorization': 'Basic ' + auth})
    try:
        with open_url(request, timeout=30) as response:
            bearer = json.loads(response.read(65536))['token']
        request = Request('https://ghcr.io/v2/' + repository + '/manifests/v' + version, method='HEAD',
            headers={'Authorization': 'Bearer ' + bearer,
                     'Accept': ', '.join(('application/vnd.oci.image.manifest.v1+json',
                         'application/vnd.oci.image.index.v1+json', 'application/vnd.docker.distribution.manifest.v2+json',
                         'application/vnd.docker.distribution.manifest.list.v2+json'))})
        try:
            with open_url(request, timeout=30) as response:
                digest = response.headers.get('Docker-Content-Digest', '')
        except HTTPError as exc:
            if exc.code == 404:
                return ''
            raise
        if not DIGEST_RE.fullmatch(digest):
            raise ReleaseError('Registry returned an invalid digest')
        return 'ghcr.io/' + repository + '@' + digest
    except (HTTPError, URLError, OSError, ValueError, KeyError):
        raise ReleaseError('Cannot safely check the versioned registry image') from None


def verify_image(image, version, sha, run=subprocess.run):
    version_tuple(version)
    if not SHA_RE.fullmatch(sha):
        raise ReleaseError('Invalid image revision')
    result = run(['docker', 'image', 'inspect', image], capture_output=True, text=True, check=True, timeout=30)
    metadata = json.loads(result.stdout)[0]
    labels = metadata['Config'].get('Labels') or {}
    expected = {'org.opencontainers.image.version': version, 'org.opencontainers.image.revision': sha,
                'org.opencontainers.image.source': WEB, 'org.opencontainers.image.url': WEB + '/releases/tag/v' + version}
    if any(labels.get(key) != value for key, value in expected.items()):
        raise ReleaseError('Image metadata does not match this exact release; refusing to reuse or publish it')
    if metadata.get('Os') != 'linux' or metadata.get('Architecture') != 'amd64':
        raise ReleaseError('Unexpected release image platform')
    test = (metadata['Config'].get('Healthcheck') or {}).get('Test')
    if not test or test[0] == 'NONE':
        raise ReleaseError('Release image must have a healthcheck')


def bundle(version, sha, image, pr, *, root=ROOT, destination=None):
    version_tuple(version)
    if not SHA_RE.fullmatch(sha) or not image.startswith(IMAGE + '@') or not DIGEST_RE.fullmatch(image.split('@')[-1]):
        raise ReleaseError('Bundle needs an exact commit and immutable project image')
    if type(pr) is not int or pr < 1:
        raise ReleaseError('Invalid pull request number')
    current = changelog_sections((root / 'CHANGELOG.md').read_text())[0]
    if current[0] != version or (root / 'VERSION').read_text().strip() != version:
        raise ReleaseError('Release files disagree')
    destination = destination or root / 'dist' / ('v' + version)
    destination.mkdir(parents=True, exist_ok=True)
    manifest = {'version': version, 'tag': 'v' + version, 'commit': sha,
                'image': {'tag': IMAGE + ':v' + version, 'reference': image, 'platform': 'linux/amd64'},
                'release': WEB + '/releases/tag/v' + version, 'pull_request': WEB + '/pull/' + str(pr)}
    (destination / 'release.json').write_text(json.dumps(manifest, indent=2, sort_keys=True) + '\n')
    (destination / 'CHANGELOG.md').write_text((root / 'CHANGELOG.md').read_text())
    archive = destination / ('reels-bot-v' + version + '-deploy.tar.gz')
    # An allowlist, not a checkout archive: never package .env, cookies, SQLite or credentials.
    files = {'deploy/compose.prod.yaml': 'deploy/compose.prod.yaml', 'deploy/deploy.py': 'deploy/deploy.py',
             'deploy/update.py': 'deploy/update.py', 'update.sh': 'update.sh',
             '.env.example': '.env.example', 'DEPLOYMENT.md': 'docs/DEPLOYMENT.md',
             'MINIAPP.md': 'docs/MINIAPP.md',
             'CONTRIBUTING.md': 'docs/CONTRIBUTING.md', 'CHANGELOG.md': 'CHANGELOG.md',
             'VERSION': 'VERSION', 'release.json': None}
    with archive.open('wb') as raw, gzip.GzipFile(filename='', fileobj=raw, mode='wb', mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode='w') as tar:
            for name, source in sorted(files.items()):
                data = (root / source).read_bytes() if source else (destination / 'release.json').read_bytes()
                entry = tarfile.TarInfo('reels-bot-v' + version + '/' + name)
                entry.size, entry.mode, entry.mtime = len(data), (0o755 if name == 'update.sh' else 0o644), 0
                tar.addfile(entry, io.BytesIO(data))
    assets = [destination / 'CHANGELOG.md', destination / 'release.json', archive]
    checksums = ''.join(hashlib.sha256(path.read_bytes()).hexdigest() + '  ' + path.name + '\n'
                        for path in sorted(assets))
    (destination / 'SHA256SUMS').write_text(checksums)
    assets.append(destination / 'SHA256SUMS')
    notes = ('## ✨ Что изменилось\n\n' + current[2] + '\n\n'
             '## 🐳 Образ контейнера\n\n'
             f'Бот: `{IMAGE}:v{version}` · платформа: `linux/amd64`\n\n'
             f'Web: `{IMAGE}-web:v{version}` · Caddy: `{IMAGE}-caddy:v{version}`\n\n'
             f'```text\n{image}\n```\n\n'
             f'Исходный код: [`{sha[:12]}`]({WEB}/commit/{sha}) · [Pull request #{pr}]({WEB}/pull/{pr})\n\n'
             '## 📦 Файлы релиза\n\n'
             '- **CHANGELOG.md** — полная история изменений.\n'
             '- **release.json** — точная связь версии, commit и digest образа.\n'
             '- **reels-bot-v' + version + '-deploy.tar.gz** — production Compose, entrypoint и инструкция; без секретов.\n'
             '- **SHA256SUMS** — контрольные суммы файлов (`sha256sum -c SHA256SUMS`).\n\n'
             f'## 🚀 Развёртывание\n\n[Инструкция]({WEB}/blob/v{version}/docs/DEPLOYMENT.md)\n\n'
             f'```bash\n./update.sh {version} {image}\n```\n\n'
             'VPS получает этот же образ **по digest**, без повторной сборки. При неудачном запуске возвращается предыдущий образ; база автоматически не откатывается.\n')
    (destination / 'notes.md').write_text(notes)
    return notes, assets


def ensure_tag(api, tag, sha):
    reference = api.request('git/ref/tags/' + tag, missing=True)
    if reference is None:
        api.request('git/refs', method='POST', data={'ref': 'refs/tags/' + tag, 'sha': sha})
        return
    obj = reference['object']
    for _ in range(5):
        if obj['type'] == 'commit':
            if obj['sha'] != sha:
                raise ReleaseError('Version tag already belongs to another commit; it will not be moved')
            return
        if obj['type'] != 'tag':
            break
        obj = api.request('git/tags/' + obj['sha'])['object']
    raise ReleaseError('Unexpected version tag target')


def publish_release(api, version, sha, notes, assets):
    version_tuple(version)
    if not SHA_RE.fullmatch(sha):
        raise ReleaseError('Invalid release commit')
    tag = 'v' + version
    ensure_tag(api, tag, sha)
    release = api.request('releases/tags/' + tag, missing=True)
    if release is None:
        release = api.request('releases', method='POST', data={'tag_name': tag, 'target_commitish': sha,
            'name': 'Видик-бот ' + tag, 'body': notes, 'draft': True, 'prerelease': False})
    elif release.get('body') != notes:
        raise ReleaseError('Existing release notes differ; refusing to overwrite the release')
    existing = {asset['name']: asset for asset in release.get('assets', [])}
    if set(existing) - {path.name for path in assets}:
        raise ReleaseError('Unexpected existing release assets')
    for path in assets:
        expected = 'sha256:' + hashlib.sha256(path.read_bytes()).hexdigest()
        asset = existing.get(path.name)
        if asset:
            if asset.get('digest') != expected:
                raise ReleaseError('Existing release asset differs: ' + path.name)
        else:
            if not release['draft']:
                raise ReleaseError('Published release is incomplete; it will not be modified')
            asset = api.request('releases/' + str(release['id']) + '/assets?' + urlencode({'name': path.name}),
                                method='POST', upload=path.read_bytes())
            if asset.get('digest') != expected:
                raise ReleaseError('Uploaded release asset checksum mismatch')
    if release['draft']:
        release = api.request('releases/' + str(release['id']), method='PATCH',
                              data={'draft': False, 'make_latest': 'legacy'})
    if not release.get('immutable'):
        raise ReleaseError('Release was not locked; enable immutable releases in repository settings')
    return release['html_url']


def deployment(api, version, sha, image, run_id):
    version_tuple(version)
    if not SHA_RE.fullmatch(sha) or not image.startswith(IMAGE + '@') or not DIGEST_RE.fullmatch(image.split('@')[-1]):
        raise ReleaseError('Deployment requires an exact release commit and image digest')
    release = api.request('releases/tags/v' + version)
    if release.get('draft') or not release.get('immutable') or image not in release.get('body', ''):
        raise ReleaseError('Only complete, immutable, published releases can be deployed')
    reference = api.request('git/ref/tags/v' + version)
    if reference['object'].get('type') != 'commit' or reference['object'].get('sha') != sha:
        raise ReleaseError('Deployment tag does not match the source commit')
    record = api.request('deployments', method='POST', data={'ref': 'v' + version, 'auto_merge': False,
        'required_contexts': [], 'environment': 'production', 'production_environment': True,
        'description': 'Видик-бот v' + version, 'payload': {'version': version, 'commit': sha, 'image': image}})
    deployment_status(api, record['id'], 'in_progress', version, run_id)
    return record['id']


def deployment_status(api, identifier, state, version, run_id):
    version_tuple(version)
    if type(identifier) is not int or identifier < 1 or state not in ('in_progress', 'success', 'failure'):
        raise ReleaseError('Invalid deployment status')
    if not re.fullmatch(r'[0-9]+', run_id):
        raise ReleaseError('Invalid workflow run ID')
    api.request('deployments/' + str(identifier) + '/statuses', method='POST', data={
        'state': state, 'environment': 'production', 'auto_inactive': True,
        'log_url': WEB + '/actions/runs/' + run_id, 'environment_url': WEB + '/releases/tag/v' + version})


def emit(**values):
    for key, value in values.items():
        if '\n' in str(value) or '\r' in str(value):
            raise ReleaseError('Unsafe workflow output')
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
            for key, value in values.items():
                output.write(f'{key}={value}\n')
    print(json.dumps(values, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('policy', 'guard', 'registry', 'verify-image', 'publish',
                                            'deployment-start', 'deployment-finish'))
    parser.add_argument('--base')
    parser.add_argument('--title')
    parser.add_argument('--image')
    parser.add_argument('--deployment-id', type=int)
    parser.add_argument('--state', choices=('success', 'failure'))
    args = parser.parse_args()
    version = (ROOT / 'VERSION').read_text().strip()
    version_tuple(version)
    sha = os.environ.get('GITHUB_SHA') or git('rev-parse', 'HEAD')
    if args.command == 'policy':
        event = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text()) if os.environ.get('GITHUB_EVENT_PATH') else {}
        pr = event.get('pull_request')
        base = args.base or (pr['base']['sha'] if pr else git('merge-base', 'HEAD', 'origin/main'))
        title = args.title or (pr['title'] if pr else git('log', '-1', '--format=%s'))
        if pr and (pr['base']['ref'] != 'main' or pr['head']['ref'] == 'main'):
            raise ReleaseError('Use a feature branch and a pull request into main')
        validate_project(base, title)
        emit(version=version)
    elif args.command == 'guard':
        if os.environ.get('GITHUB_REF') != 'refs/heads/main' or os.environ.get('GITHUB_REPOSITORY') != REPO:
            raise ReleaseError('Releases are allowed only from this repository main branch')
        api = GitHub()
        for attempt in range(5):
            try:
                pr = merged_pr(api, sha)
                break
            except ReleaseError:
                if attempt == 4:
                    raise
                time.sleep(2)
        validate_project(git('rev-parse', sha + '^'), pr['title'])
        # Existing tags can only be reused for precisely the same source tree.
        reference = GitHub().request('git/ref/tags/v' + version, missing=True)
        if reference:
            obj = reference['object']
            if obj['type'] != 'commit' or obj['sha'] != sha:
                raise ReleaseError('This version is already reserved for another commit')
        emit(version=version, tag='v' + version, pr=pr['number'])
    elif args.command == 'registry':
        emit(image=registry_image(version, os.environ['REGISTRY_ACTOR'], os.environ['REGISTRY_TOKEN']))
    elif args.command == 'verify-image':
        verify_image(args.image, version, sha)
        print('Image version, source commit, release URL, platform and healthcheck verified')
    elif args.command == 'publish':
        pr = merged_pr(GitHub(), sha)
        for attempt in range(5):
            actual = registry_image(version, os.environ['REGISTRY_ACTOR'], os.environ['REGISTRY_TOKEN'])
            if actual or attempt == 4:
                break
            time.sleep(2)
        if actual != args.image:
            raise ReleaseError('Versioned package and tested image digest disagree')
        notes, assets = bundle(version, sha, args.image, pr['number'])
        url = publish_release(GitHub(), version, sha, notes, assets)
        emit(version=version, tag='v' + version, image=args.image, url=url)
        if os.environ.get('GITHUB_STEP_SUMMARY'):
            with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as output:
                output.write(f'## 📦 [{version}]({url})\n\n`{args.image}`\n\n' + notes)
    elif args.command == 'deployment-start':
        emit(id=deployment(GitHub(), version, sha, args.image, os.environ['GITHUB_RUN_ID']))
    elif args.command == 'deployment-finish':
        deployment_status(GitHub(), args.deployment_id, args.state, version, os.environ['GITHUB_RUN_ID'])


if __name__ == '__main__':
    try:
        main()
    except (ReleaseError, OSError, subprocess.SubprocessError, KeyError, ValueError) as exc:
        print(str(exc) if isinstance(exc, ReleaseError) else 'Release step failed; credentials are not displayed')
        raise SystemExit(1)
