import unittest

from tools.ci_scope import checks


class CheckSelectionTests(unittest.TestCase):
    def test_release_metadata_does_not_expand_a_change(self):
        metadata = [b'VERSION', b'CHANGELOG.md', b'docs/GUIDE.md']
        self.assertEqual(checks(metadata), set())
        self.assertEqual(checks(metadata + [b'reels_bot/workers/tiktok.py', b'tests/test_tiktok.py']), {'bot'})
        self.assertEqual(checks(metadata + [b'web/frontend/src/main.tsx', b'tests/browser/feed.cjs']), {'web'})
        self.assertEqual(checks(metadata + [b'caddy/Caddyfile', b'tests/caddy_logs.py']), {'caddy'})

    def test_code_used_in_both_containers_or_their_tests(self):
        for path in (b'web/backend/mtclient.py', b'web/backend/disk.py',
                     b'reels_bot/core.py', b'reels_bot/publications.py'):
            with self.subTest(path=path):
                self.assertEqual(checks([path]), {'bot', 'web'})

    def test_deployment_changes_cannot_skip_rollback(self):
        for path in (b'deploy/update.py', b'deploy/compose.prod.yaml', b'compose.yaml', b'update.sh',
                     b'Dockerfile', b'web/Dockerfile', b'reels_bot/source_start.py', b'reels_bot/healthcheck.py',
                     b'tests/miniapp_smoke.py', b'tests/deploy_smoke.py', b'.github/actions/test-image/action.yml'):
            with self.subTest(path=path):
                self.assertTrue({'bot', 'rollback'} <= checks([path]))

    def test_combines_both_sides_of_renames_and_falls_back_to_all(self):
        self.assertEqual(checks([b'reels_bot/bot.py', b'web/backend/new.py']), {'bot', 'web'})
        for path in (b'new-infrastructure', b'tools/ci_scope.py', b'.github/workflows/ci.yml'):
            self.assertEqual(checks([b'docs/GUIDE.md', path]), {'bot', 'web', 'caddy', 'rollback'})
