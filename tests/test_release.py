import hashlib
import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError

from tools.release import (GitHub, IMAGE, REPO, WEB, ReleaseError, bundle, changelog_sections,
                           deployment, deployment_status, ensure_tag, merged_pr, publish_release,
                           registry_image, validate_policy, verify_image, version_tuple)

SHA = 'a' * 40
DIGEST = 'sha256:' + 'b' * 64
PINNED = IMAGE + '@' + DIGEST
ENTRY = '# Changelog\n\n## [1.0.0] - 2026-11-03\n\n### Added\n- Initial reliable bot release.\n'


def next_changelog(version='1.0.1', old=ENTRY):
    return '# Changelog\n\n## [' + version + '] - 2026-11-04\n\n- Improve the release pipeline.\n\n' + old[old.index('## ['):]


class VersionPolicyTests(unittest.TestCase):
    def test_first_release_is_one_zero_zero(self):
        self.assertEqual(validate_policy('1.0.0', ENTRY, title='feat: versioned releases')[0], '1.0.0')
        for version in ('0.1.0', '1.0.1', '2.0.0'):
            with self.assertRaises(ReleaseError):
                validate_policy(version, ENTRY.replace('1.0.0', version))

    def test_semver_rejects_prefixes_prereleases_leading_zero_and_injection(self):
        for version in ('v1.0.0', '01.0.0', '1.0', '1.0.0-beta.1', '1.0.0+build', '1.0.0\n', '1.0.0;sh'):
            with self.assertRaises(ReleaseError):
                version_tuple(version)
        self.assertEqual(version_tuple('12.3.456'), (12, 3, 456))

    def test_exact_patch_minor_or_major_bump(self):
        for version in ('1.0.1', '1.1.0', '2.0.0'):
            validate_policy(version, next_changelog(version), previous='1.0.0', previous_changelog=ENTRY,
                            title='fix: release reliability')
        for version in ('1.0.0', '0.9.0', '1.0.2', '1.1.1', '3.0.0'):
            with self.assertRaises(ReleaseError):
                validate_policy(version, next_changelog(version), previous='1.0.0', previous_changelog=ENTRY)

    def test_feature_and_breaking_change_bumps(self):
        with self.assertRaisesRegex(ReleaseError, 'Features require'):
            validate_policy('1.0.1', next_changelog(), previous='1.0.0', previous_changelog=ENTRY,
                            title='feat(bot): new feature')
        with self.assertRaisesRegex(ReleaseError, 'major version'):
            validate_policy('1.1.0', next_changelog('1.1.0'), previous='1.0.0', previous_changelog=ENTRY,
                            title='feat(bot)!: incompatible feature')
        validate_policy('2.0.0', next_changelog('2.0.0'), previous='1.0.0', previous_changelog=ENTRY,
                        title='feat!: incompatible feature')

    def test_title_requires_convention_and_cannot_skip_ci(self):
        for title in ('Do stuff', 'feat: x', 'fix: update [skip ci]', 'ci: update [actions skip]', 'feat: one\ntwo'):
            with self.assertRaises(ReleaseError):
                validate_policy('1.0.0', ENTRY, title=title)

    def test_changelog_must_match_and_history_cannot_be_rewritten(self):
        with self.assertRaisesRegex(ReleaseError, 'must match'):
            validate_policy('1.0.1', ENTRY)
        with self.assertRaisesRegex(ReleaseError, 'do not rewrite'):
            validate_policy('1.0.1', next_changelog().replace('Initial reliable', 'Changed previous'),
                            previous='1.0.0', previous_changelog=ENTRY)

    def test_changelog_rejects_empty_placeholder_duplicate_and_invalid_date(self):
        for text in (ENTRY.replace('- Initial reliable bot release.', ''), ENTRY + ENTRY,
                     ENTRY.replace('2026-11-03', '2026-02-30'), ENTRY.replace('Initial', 'TODO'),
                     ENTRY.replace('## [1.0.0]', '## [Unreleased]')):
            with self.assertRaises(ReleaseError):
                changelog_sections(text)


class FakeAPI:
    def __init__(self):
        self.ref = None
        self.release = None
        self.calls = []
        self.fail_upload = None
        self.lock = True

    def request(self, path, *, method='GET', data=None, missing=False, upload=None):
        self.calls.append((method, path, data))
        if path.startswith('git/ref/tags/'):
            return self.ref
        if path == 'git/refs':
            self.ref = {'object': {'type': 'commit', 'sha': data['sha']}}
            return self.ref
        if path.startswith('releases/tags/'):
            return self.release
        if path == 'releases':
            self.release = {**data, 'id': 123, 'assets': [], 'html_url': WEB + '/releases/tag/v1.0.0', 'immutable': False}
            return self.release
        if path.startswith('releases/123/assets?'):
            from urllib.parse import parse_qs, urlparse
            name = parse_qs(urlparse(path).query)['name'][0]
            if self.fail_upload == name:
                raise ReleaseError('Simulated upload failure')
            asset = {'name': name, 'digest': 'sha256:' + hashlib.sha256(upload).hexdigest()}
            self.release['assets'].append(asset)
            return asset
        if path == 'releases/123' and method == 'PATCH':
            self.release.update(data, immutable=self.lock)
            return self.release
        if path == 'deployments':
            return {'id': 456}
        if path == 'deployments/456/statuses':
            return {'state': data['state']}
        raise AssertionError('Unexpected API path: ' + path)


class ReleaseBundleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root/'VERSION').write_text('1.0.0\n')
        (self.root/'CHANGELOG.md').write_text(ENTRY)
        (self.root/'docs').mkdir()
        (self.root/'docs/DEPLOYMENT.md').write_text('Production installation instructions\n')
        (self.root/'docs/MINIAPP.md').write_text('Mini App installation instructions\n')
        (self.root/'docs/CONTRIBUTING.md').write_text('Release and development instructions\n')
        (self.root/'.env.example').write_text('BOT_TOKEN=PUT_TOKEN_HERE\n')
        (self.root/'deploy').mkdir()
        (self.root/'deploy/compose.prod.yaml').write_text('services: {}\n')
        (self.root/'deploy/deploy.py').write_text('# Deployment entrypoint\n')
        (self.root/'deploy/update.py').write_text('# Manual updater\n')
        (self.root/'update.sh').write_text('#!/bin/bash\n')
        (self.root/'.env').write_text('NEVER_INCLUDE_REAL_TOKEN\n')
        (self.root/'secrets').mkdir()
        (self.root/'secrets/cookies.txt').write_text('NEVER_INCLUDE_COOKIES\n')
        self.notes, self.assets = bundle('1.0.0', SHA, PINNED, 7, root=self.root)
        self.api = FakeAPI()

    def test_bundle_has_explicit_manifest_and_no_secrets(self):
        by_name = {path.name: path for path in self.assets}
        manifest = json.loads(by_name['release.json'].read_text())
        self.assertEqual(manifest['commit'], SHA)
        self.assertEqual(manifest['image']['reference'], PINNED)
        self.assertEqual(manifest['tag'], 'v1.0.0')
        archive = by_name['reels-bot-v1.0.0-deploy.tar.gz']
        with tarfile.open(archive) as tar:
            self.assertEqual(set(tar.getnames()), {'reels-bot-v1.0.0/' + name for name in
                ('VERSION', 'deploy/compose.prod.yaml', 'deploy/deploy.py', 'deploy/update.py', 'update.sh',
                 'release.json', '.env.example',
                 'DEPLOYMENT.md', 'MINIAPP.md', 'CONTRIBUTING.md', 'CHANGELOG.md')})
            for member in tar:
                if member.name.endswith('/update.sh'):
                    self.assertEqual(member.mode, 0o755)
                data = tar.extractfile(member).read()
                self.assertNotIn(b'NEVER_INCLUDE', data)
                self.assertEqual(member.uid, 0)
                self.assertEqual(member.mtime, 0)
        for line in by_name['SHA256SUMS'].read_text().splitlines():
            digest, name = line.split('  ')
            self.assertEqual(digest, hashlib.sha256(by_name[name].read_bytes()).hexdigest())
        self.assertIn(PINNED, self.notes)
        self.assertIn('/pull/7', self.notes)

    def test_bundle_is_byte_reproducible_on_retry(self):
        _, second = bundle('1.0.0', SHA, PINNED, 7, root=self.root, destination=self.root/'second')
        self.assertEqual({p.name: p.read_bytes() for p in self.assets}, {p.name: p.read_bytes() for p in second})

    def test_bundle_rejects_mutable_foreign_or_mismatched_metadata(self):
        for image in (IMAGE + ':latest', 'evil.example/x@' + DIGEST):
            with self.assertRaises(ReleaseError):
                bundle('1.0.0', SHA, image, 7, root=self.root)
        with self.assertRaises(ReleaseError):
            bundle('1.0.1', SHA, PINNED, 7, root=self.root)

    def test_tag_assets_and_release_are_published_in_order_then_locked(self):
        url = publish_release(self.api, '1.0.0', SHA, self.notes, self.assets)
        self.assertEqual(url, WEB+'/releases/tag/v1.0.0')
        self.assertFalse(self.api.release['draft'])
        self.assertTrue(self.api.release['immutable'])
        writes = [(method, path) for method, path, _ in self.api.calls if method != 'GET']
        self.assertEqual(writes[0], ('POST', 'git/refs'))
        self.assertEqual(writes[1], ('POST', 'releases'))
        self.assertEqual(writes[-1], ('PATCH', 'releases/123'))
        self.assertEqual(len(self.api.release['assets']), 4)

    def test_published_retry_is_read_only(self):
        publish_release(self.api, '1.0.0', SHA, self.notes, self.assets)
        self.api.calls.clear()
        publish_release(self.api, '1.0.0', SHA, self.notes, self.assets)
        self.assertTrue(all(method == 'GET' for method, _, _ in self.api.calls))

    def test_partial_upload_can_resume_without_replacing_existing_asset(self):
        self.api.fail_upload = 'release.json'
        with self.assertRaises(ReleaseError):
            publish_release(self.api, '1.0.0', SHA, self.notes, self.assets)
        self.assertTrue(self.api.release['draft'])
        self.assertEqual(len(self.api.release['assets']), 1)
        self.api.fail_upload = None
        publish_release(self.api, '1.0.0', SHA, self.notes, self.assets)
        uploads = [path for method, path, _ in self.api.calls if method == 'POST' and 'assets?' in path]
        self.assertEqual(sum('name=CHANGELOG.md' in path for path in uploads), 1)

    def test_refuses_to_move_a_tag_or_replace_notes_or_assets(self):
        self.api.ref = {'object': {'type': 'commit', 'sha': 'c'*40}}
        with self.assertRaisesRegex(ReleaseError, 'another commit'):
            publish_release(self.api, '1.0.0', SHA, self.notes, self.assets)
        self.api.ref = None
        publish_release(self.api, '1.0.0', SHA, self.notes, self.assets)
        with self.assertRaisesRegex(ReleaseError, 'notes differ'):
            publish_release(self.api, '1.0.0', SHA, 'different notes', self.assets)
        self.api.release['assets'][0]['digest'] = 'sha256:'+'0'*64
        with self.assertRaisesRegex(ReleaseError, 'asset differs'):
            publish_release(self.api, '1.0.0', SHA, self.notes, self.assets)

    def test_unlocked_or_incomplete_release_cannot_deploy(self):
        self.api.lock = False
        with self.assertRaisesRegex(ReleaseError, 'not locked'):
            publish_release(self.api, '1.0.0', SHA, self.notes, self.assets)
        with self.assertRaisesRegex(ReleaseError, 'immutable'):
            deployment(self.api, '1.0.0', SHA, PINNED, '123')

    def test_deployment_links_the_version_and_digest_and_records_result(self):
        publish_release(self.api, '1.0.0', SHA, self.notes, self.assets)
        identifier = deployment(self.api, '1.0.0', SHA, PINNED, '123')
        deployment_status(self.api, identifier, 'success', '1.0.0', '123')
        create = next(data for method, path, data in self.api.calls if path == 'deployments')
        self.assertEqual(create['ref'], 'v1.0.0')
        self.assertEqual(create['payload']['image'], PINNED)
        self.assertEqual(self.api.calls[-1][2]['state'], 'success')


class APIAndIdentityTests(unittest.TestCase):
    def test_only_matching_merged_pr_is_eligible(self):
        good = {'number': 7, 'merged_at': 'now', 'merge_commit_sha': SHA,
                'base': {'ref': 'main', 'repo': {'full_name': REPO}}, 'head': {'ref': 'feat/releases'}}
        api = SimpleNamespace(request=lambda path: [good])
        self.assertEqual(merged_pr(api, SHA)['number'], 7)
        for data in ([], [{**good, 'merged_at': None}], [{**good, 'merge_commit_sha': 'b'*40}], [good, good],
                     [{**good, 'head': {'ref': 'main'}}], [{**good, 'base': {'ref': 'dev'}}]):
            with self.assertRaises(ReleaseError):
                merged_pr(SimpleNamespace(request=lambda path: data), SHA)

    def test_image_must_match_exact_version_commit_release_and_platform(self):
        data = {'Os': 'linux', 'Architecture': 'amd64', 'Config': {'Labels': {
            'org.opencontainers.image.source': WEB, 'org.opencontainers.image.version': '1.0.0',
            'org.opencontainers.image.revision': SHA, 'org.opencontainers.image.url': WEB+'/releases/tag/v1.0.0'},
            'Healthcheck': {'Test': ['CMD', 'python', 'healthcheck.py']}}}
        def run(*args, **kwargs):
            return SimpleNamespace(stdout=json.dumps([data]))
        verify_image(IMAGE+':v1.0.0', '1.0.0', SHA, run)
        for key in tuple(data['Config']['Labels']):
            old = data['Config']['Labels'][key]
            data['Config']['Labels'][key] = 'wrong'
            with self.assertRaises(ReleaseError):
                verify_image(IMAGE+':v1.0.0', '1.0.0', SHA, run)
            data['Config']['Labels'][key] = old
        data['Architecture'] = 'arm64'
        with self.assertRaises(ReleaseError):
            verify_image(IMAGE+':v1.0.0', '1.0.0', SHA, run)

    def test_registry_only_accepts_404_as_missing_and_never_echoes_token(self):
        requests = []
        status = 404
        def open_url(request, **kwargs):
            requests.append(request)
            if '/token?' in request.full_url:
                return io.BytesIO(b'{"token":"ephemeral-bearer"}')
            if status != 200:
                raise HTTPError(request.full_url, status, 'SECRET_TOKEN', {}, None)
            response = io.BytesIO()
            response.headers = {'Docker-Content-Digest': DIGEST}
            return response
        self.assertEqual(registry_image('1.0.0', 'actor', 'SECRET_TOKEN', open_url), '')
        status = 403
        with self.assertRaisesRegex(ReleaseError, '^Cannot safely check the versioned registry image$'):
            registry_image('1.0.0', 'actor', 'SECRET_TOKEN', open_url)
        status = 200
        self.assertEqual(registry_image('1.0.0', 'actor', 'SECRET_TOKEN', open_url), PINNED)
        for part in ('web','caddy'):
            ref = registry_image('2.7.0', 'actor', 'SECRET_TOKEN', open_url, component=part)
            self.assertEqual(ref, IMAGE + '-' + part + '@' + DIGEST)
            self.assertIn('reels-bot-' + part + '%3Apull', requests[-2].full_url)
            self.assertTrue(requests[-1].full_url.endswith('/reels-bot-' + part + '/manifests/v2.7.0'))
        self.assertTrue(all('SECRET_TOKEN' not in request.full_url for request in requests))

    def test_github_permission_errors_are_sanitized_and_not_treated_as_missing(self):
        def open_url(request, **kwargs):
            raise HTTPError(request.full_url, 403, 'SECRET_TOKEN', {}, None)
        with self.assertRaisesRegex(ReleaseError, '^GitHub GET failed: HTTP 403$'):
            GitHub('SECRET_TOKEN', open_url).request('releases/tags/v1.0.0', missing=True)
