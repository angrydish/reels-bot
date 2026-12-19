import io
import json
import os
import subprocess
import tempfile
import unittest
from urllib.error import HTTPError
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from deploy.deploy import Deployer, DeploymentError, deployment_lock, read_payload
from deploy.dispatch import configuration, dispatch
from deploy.package_privacy import check_packages
from deploy.update import MiniApp, Updater

IMAGE = 'ghcr.io/angrydish/reels-bot@sha256:' + 'a' * 64
OLD = 'sha256:' + 'b' * 64
TOKEN = 'temporary-registry-token'


class FakeDocker:
    def __init__(self, *, existing=True, healthy=True, previous_health=True, fail_pull=False, new_health=True):
        self.exists = existing
        self.image = OLD if existing else None
        self.healthy = healthy
        self.previous_health = previous_health
        self.fail_pull = fail_pull
        self.new_health = new_health
        self.calls = []
        self.restarts = '0'

    def __call__(self, command, **kwargs):
        args = command[1:]
        self.calls.append((list(args), kwargs.get('input'), dict(kwargs['env'])))
        output = ''
        if args[0] == 'pull' and self.fail_pull:
            raise subprocess.CalledProcessError(1, command, stderr=TOKEN)
        if args[:2] == ['image', 'inspect']:
            if '{{.Id}}' in args:
                output = 'sha256:' + 'a' * 64 if args[-1] == IMAGE else args[-1]
            else:
                healthy = self.new_health if args[-1] == IMAGE else self.previous_health
                output = json.dumps({'Test': ['CMD', 'python', 'healthcheck.py']} if healthy else None)
        elif args[0] == 'inspect':
            if args[2] == '{{.Image}}':
                output = self.image
            else:
                health = ('healthy' if self.healthy else 'starting') if self.image == IMAGE else (
                    'healthy' if self.previous_health else 'none')
                output = f'running {health} {self.restarts if self.image == IMAGE else "0"}'
        elif args[0] == 'compose' and '--file' in args:
            operation = args[args.index('--file') + 2]
            if operation == 'ps':
                output = 'container-id' if self.exists else ''
            elif operation == 'up':
                self.exists, self.image = True, kwargs['env']['BOT_IMAGE']
        return SimpleNamespace(stdout=output)


class DeployTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / '.env').write_text('BOT_TOKEN=not-a-real-token\n')
        (self.root / '.env').chmod(0o600)
        (self.root / 'compose.prod.yaml').write_text('services: {}\n')
        for name in ('data', 'secrets', 'tmp'):
            (self.root / name).mkdir()
        (self.root / 'data' / 'bot.sqlite3').write_bytes(b'database')
        (self.root / 'data' / 'bot.sqlite3-wal').write_bytes(b'wal')
        self.patch = patch('deploy.deploy.MIN_FREE_BYTES', 0)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.logger = patch('deploy.deploy.log')
        self.log = self.logger.start()
        self.addCleanup(self.logger.stop)
        self.now = 0

    def deployer(self, runner):
        def sleep(seconds):
            self.now += seconds
        return Deployer(self.root, run=runner, clock=lambda: self.now, sleep=sleep)

    def updater(self, runner, version='1.2.1'):
        def docker(command, **kwargs):
            if command[1] == 'buildx':
                return SimpleNamespace(stdout=json.dumps({'digest': IMAGE.split('@')[1]}))
            if command[1:] == ['image', 'inspect', IMAGE]:
                return SimpleNamespace(stdout=json.dumps([{
                    'Os': 'linux', 'Architecture': 'amd64', 'Id': 'sha256:' + 'a' * 64,
                    'Config': {'Labels': {'org.opencontainers.image.source': 'https://github.com/angrydish/reels-bot',
                                          'org.opencontainers.image.version': version,
                                          'org.opencontainers.image.revision': 'd' * 40}}}]))
            return runner(command, **kwargs)
        return Updater(self.root, run=docker, clock=lambda: self.now, sleep=self.deployer(runner).sleep)

    def test_install_release_from_fresh_checkout(self):
        root = self.root / 'checkout'
        (root / 'deploy').mkdir(parents=True)
        (root / 'deploy/compose.prod.yaml').write_text('services: {}\n')
        (root / '.env').write_text('BOT_TOKEN=example\n')
        runner = FakeDocker(existing=False)
        def commands(command, **kwargs):
            if command[-3:] == ['config', '--format', 'json']:
                self.assertIn(str(root / 'deploy/compose.prod.yaml'), command)
                return SimpleNamespace(stdout=json.dumps({'services': {
                    'bot': {'environment': {'BOT_TOKEN': 'example'}}}}))
            return runner(command, **kwargs)
        self.root = root
        updater = self.updater(commands)
        updater.bootstrap()
        updater.rollout(lambda: updater.prepare_version('1.2.1', IMAGE))
        self.assertEqual(runner.image, IMAGE)
        self.assertIsNone(json.loads((root / '.deployment/current.json').read_text())['previous_image'])
        self.assertEqual((root / '.env').stat().st_mode & 0o777, 0o600)
        with patch.object(updater, 'docker', return_value='/another/installation'):
            with self.assertRaisesRegex(DeploymentError, 'Another reels-bot'):
                updater.check_project()

    def test_manual_update_from_local_image_retry_then_offline_rollback(self):
        runner = FakeDocker()
        updater = self.updater(runner)
        updater.rollout(lambda: updater.prepare_version('1.2.1', IMAGE))
        self.assertEqual(runner.image, IMAGE)
        self.assertIn(['pull', IMAGE], [c[0] for c in runner.calls])
        self.assertFalse(any(c[0][0] == 'login' for c in runner.calls))
        # Docker inspect .Image returns the local ID, not Compose's registry ref.
        runner.image = 'sha256:' + 'a' * 64
        runner.calls.clear()
        updater.rollout(lambda: updater.prepare_version('1.2.1'))
        self.assertFalse(any('stop' in c[0] for c in runner.calls))
        runner.calls.clear()
        with patch('deploy.deploy.MIN_FREE_BYTES', 10**20):
            updater.rollout(updater.prepare_rollback, pulling=False)
        self.assertEqual(runner.image, OLD)
        self.assertFalse(any(c[0][0] in ('pull', 'login') for c in runner.calls))
        self.assertEqual(updater.previous(OLD), 'sha256:' + 'a' * 64)

    def test_manual_rejects_mismatched_pin_before_pull_and_bad_version_before_stop(self):
        runner = FakeDocker()
        updater = self.updater(runner, version='1.1.1')
        with self.assertRaisesRegex(DeploymentError, 'digest'):
            updater.rollout(lambda: updater.prepare_version('1.2.1', IMAGE[:-1] + 'b'))
        self.assertFalse(any(c[0][0] == 'pull' for c in runner.calls))
        with self.assertRaisesRegex(DeploymentError, 'version'):
            updater.rollout(lambda: updater.prepare_version('1.2.1'))
        self.assertFalse(any('stop' in c[0] for c in runner.calls))

    def test_registry_migration_pins_digest_in_correct_package(self):
        updater = self.updater(FakeDocker())
        repo, digest = IMAGE.split('@')
        for version, part, tag, repository in (
                ('2.6.1', 'web', repo + ':v2.6.1-web', repo),
                ('2.7.0', 'web', repo + '-web:v2.7.0', repo + '-web'),
                ('2.10.0', 'caddy', repo + '-caddy:v2.10.0', repo + '-caddy')):
            with patch.object(updater, 'docker', side_effect=[json.dumps({'digest':digest}), '', '[{}]']) as docker:
                ref, _ = updater.pull(version, component=part)
                self.assertIn(tag, docker.call_args_list[0].args)
                self.assertEqual(ref, repository + '@' + digest)
                self.assertEqual(docker.call_args_list[1].args, ('pull',ref))

    def test_manual_refuses_rollback_from_stale_actions_record(self):
        runner = FakeDocker()
        updater = self.updater(runner)
        updater.record(IMAGE, 'sha256:' + 'c' * 64, 'old-backup')
        with self.assertRaisesRegex(DeploymentError, 'No verified'):
            updater.rollout(updater.prepare_rollback, pulling=False)
        self.assertFalse(any('stop' in c[0] for c in runner.calls))

    def test_incomplete_registration_or_revision_mismatch_never_stops_bot(self):
        runner = FakeDocker()
        updater = self.updater(runner, version='2.1.0')
        (self.root / '.env').write_text('VIDIK_ENABLED=true\n')
        with self.assertRaisesRegex(DeploymentError, 'Compose file'):
            updater.rollout(lambda: updater.prepare_version('2.1.0'))
        with patch.object(MiniApp, 'running', return_value={'web':OLD,'caddy':OLD}):
            app = MiniApp(updater, True, {}, {})
        meta = {'Os':'linux', 'Architecture':'amd64', 'Id':OLD, 'Config':{'Labels':{
            'io.vidik.component':'web', 'io.vidik.version':'2.1.0',
            'org.opencontainers.image.revision':'a'*40}}}
        with patch.object(app, 'configure'), patch.object(updater, 'enrolled', return_value=app), \
             patch.object(updater, 'pull', side_effect=[(IMAGE, {'Os':'linux', 'Architecture':'amd64',
                 'Id':'sha256:'+'a'*64, 'Config':{'Labels':{
                     'org.opencontainers.image.source':'https://github.com/angrydish/reels-bot',
                     'org.opencontainers.image.version':'2.1.0',
                     'org.opencontainers.image.revision':'b'*40}}}), (IMAGE,meta)]):
            with self.assertRaisesRegex(DeploymentError, 'web image metadata'):
                updater.rollout(lambda: updater.prepare_version('2.1.0'))
        self.assertFalse(any('stop' in c[0] for c in runner.calls))

    def test_preview_migration_reuses_certificates_and_can_restore_demo(self):
        root = self.root / 'bot'
        root.mkdir()
        (root / 'secrets').mkdir()
        old = self.root / 'vidik-preview'
        (old / 'secrets').mkdir(parents=True)
        secret = old / 'secrets' / 'duckdns'
        secret.write_text('fixture')
        secret.chmod(0o600)
        updater = Updater(root)
        updater.env['BOT_IMAGE'] = IMAGE
        ids = {'web':'b'*64,'caddy':'c'*64}
        def docker(*args, **kwargs):
            if args[0] == 'ps':
                return ids[args[-1].split('=')[-1]]
            if args[0] == 'inspect':
                if 'Mounts' in args[2]:
                    return json.dumps([{'Destination':'/data','Name':'vidik-preview_certificates'},
                                       {'Destination':'/config','Name':'vidik-preview_config'}])
                return str(old)
            return ''
        with patch.object(updater, 'docker', side_effect=docker) as cli:
            app = MiniApp(updater, True, {'BOT_TOKEN':'example','VIDIK_CHAT_IDS':'-123',
                                         'DUCKDNS_NAME':'sample'}, {})
            app.group = os.getegid()
            app.discover_preview()
            app.configure()
            self.assertEqual(updater.env['VIDIK_CERT_VOLUME'],'vidik-preview_certificates')
            self.assertEqual((root / 'secrets/duckdns').read_text(), 'fixture')
            self.assertEqual((root / '.deployment/bot_token').read_text(), 'example')
            app.stop_web()
            app.start(app.current)
            cli.assert_any_call('stop', ids['caddy'], ids['web'])
            cli.assert_any_call('start', ids['web'], ids['caddy'])
            self.assertTrue(secret.exists())

    def test_payload_rejects_mutable_foreign_or_injected_images_without_echoing_token(self):
        good = {'image': IMAGE, 'actor': 'angrydish', 'registry_token': TOKEN}
        self.assertEqual(read_payload(io.BytesIO(json.dumps(good).encode())), (IMAGE, 'angrydish', TOKEN))
        for image in ('ghcr.io/angrydish/reels-bot:latest', IMAGE + ';rm -rf /', 'evil.io/x@sha256:' + 'a' * 64):
            with self.assertRaisesRegex(DeploymentError, '^Invalid deployment request$'):
                read_payload(io.StringIO(json.dumps({**good, 'image': image})))
        with self.assertRaises(DeploymentError):
            read_payload(io.BytesIO(b'x' * 16385))

    def test_image_is_pulled_before_stop_and_backup_includes_wal(self):
        runner = FakeDocker()
        deployer = self.deployer(runner)
        deployer.deploy(IMAGE, 'angrydish', TOKEN)
        commands = [call[0] for call in runner.calls]
        pull = next(i for i, c in enumerate(commands) if c[0] == 'pull')
        stop = next(i for i, c in enumerate(commands) if c[0] == 'compose' and 'stop' in c)
        self.assertLess(pull, stop)
        state = json.loads((self.root / '.deployment' / 'current.json').read_text())
        self.assertEqual(state['image'], IMAGE)
        self.assertEqual(state['previous_image'], OLD)
        self.assertEqual((Path(state['backup']) / 'data' / 'bot.sqlite3-wal').read_bytes(), b'wal')
        self.assertEqual((self.root / '.env').read_text(), 'BOT_TOKEN=not-a-real-token\n')
        login = next(call for call in runner.calls if call[0][0] == 'login')
        self.assertEqual(login[1], TOKEN + '\n')
        self.assertNotIn(TOKEN, ' '.join(login[0]))
        self.assertFalse(Path(login[2]['DOCKER_CONFIG']).exists())
        self.assertNotIn(TOKEN, str(self.log.call_args_list))

    def test_pull_failure_does_not_stop_existing_bot_and_cleans_credentials(self):
        runner = FakeDocker(fail_pull=True)
        deployer = self.deployer(runner)
        with self.assertRaisesRegex(DeploymentError, 'pull'):
            deployer.deploy(IMAGE, 'angrydish', TOKEN)
        self.assertFalse(any('stop' in c[0] or 'up' in c[0] for c in runner.calls))
        self.assertNotIn(TOKEN, str(self.log.call_args_list))
        self.assertFalse(Path(runner.calls[1][2]['DOCKER_CONFIG']).exists())

    def test_unhealthy_image_rolls_back_without_restoring_or_deleting_data(self):
        runner = FakeDocker(healthy=False)
        deployer = self.deployer(runner)
        with self.assertRaisesRegex(DeploymentError, 'previous image restored'):
            deployer.deploy(IMAGE, 'angrydish', TOKEN)
        self.assertEqual(runner.image, OLD)
        self.assertFalse((self.root / '.deployment' / 'current.json').exists())
        self.assertEqual((self.root / 'data' / 'bot.sqlite3').read_bytes(), b'database')
        self.assertFalse(any('prune' in c[0] or 'down' in c[0] for c in runner.calls))

    def test_restart_loop_rolls_back(self):
        runner = FakeDocker()
        runner.restarts = '1'
        with self.assertRaises(DeploymentError):
            self.deployer(runner).deploy(IMAGE, 'angrydish', TOKEN)
        self.assertEqual(runner.image, OLD)

    def test_legacy_image_without_healthcheck_can_be_restored(self):
        runner = FakeDocker(healthy=False, previous_health=False)
        with self.assertRaises(DeploymentError):
            self.deployer(runner).deploy(IMAGE, 'angrydish', TOKEN)
        self.assertEqual(runner.image, OLD)

    def test_first_failed_deployment_stops_failed_bot(self):
        runner = FakeDocker(existing=False, healthy=False)
        with self.assertRaises(DeploymentError):
            self.deployer(runner).deploy(IMAGE, 'angrydish', TOKEN)
        self.assertEqual(runner.calls[-1][0][-4:], ['rm', '--stop', '--force', 'bot'])
        self.assertTrue((self.root / 'data' / 'bot.sqlite3').exists())

    def test_new_image_without_healthcheck_is_rejected_before_stop(self):
        runner = FakeDocker(new_health=False)
        with self.assertRaisesRegex(DeploymentError, 'without a healthcheck'):
            self.deployer(runner).deploy(IMAGE, 'angrydish', TOKEN)
        self.assertFalse(any('stop' in c[0] for c in runner.calls))

    def test_insecure_env_or_symlink_is_rejected_before_docker(self):
        for symlink in (False, True):
            path = self.root / '.env'
            path.unlink()
            if symlink:
                path.symlink_to(self.root / 'compose.prod.yaml')
            else:
                path.write_text('secret')
                path.chmod(0o666)
            runner = FakeDocker()
            with self.assertRaises(DeploymentError):
                self.deployer(runner).deploy(IMAGE, 'angrydish', TOKEN)
            self.assertEqual(runner.calls, [])

    def test_deployment_lock_rejects_parallel_run(self):
        with deployment_lock(self.root):
            with self.assertRaisesRegex(DeploymentError, 'already running'):
                with deployment_lock(self.root):
                    pass

    def test_same_release_retry_preserves_distinct_rollback_image(self):
        state = self.root / '.deployment'
        state.mkdir()
        (state / 'current.json').write_text(json.dumps({'image': IMAGE, 'previous_image': OLD}))
        runner = FakeDocker()
        runner.image = 'sha256:' + 'a' * 64
        self.deployer(runner).deploy(IMAGE, 'angrydish', TOKEN)
        self.assertEqual(json.loads((state / 'current.json').read_text())['previous_image'], OLD)

    def test_failed_rollout_never_runs_cleanup(self):
        deployer = self.deployer(FakeDocker(healthy=False))
        with patch.object(deployer, 'cleanup_images') as cleanup:
            with self.assertRaises(DeploymentError):
                deployer.deploy(IMAGE, 'angrydish', TOKEN)
            cleanup.assert_not_called()

    def test_same_canonical_image_via_another_reference_keeps_rollback_slot(self):
        state = self.root / '.deployment'
        state.mkdir()
        (state / 'current.json').write_text(json.dumps({'image': IMAGE, 'previous_image': OLD}))
        alias = 'ghcr.io/angrydish/reels-bot@sha256:' + 'd' * 64
        current = 'sha256:' + 'a' * 64
        self.assertEqual(self.deployer(FakeDocker()).retained_previous(alias, current, current), OLD)

    def test_cleanup_failure_does_not_rollback_a_healthy_release(self):
        runner = FakeDocker()
        deployer = self.deployer(runner)
        with patch.object(deployer, 'cleanup_images', side_effect=DeploymentError('inventory failed')):
            deployer.deploy(IMAGE, 'angrydish', TOKEN)
        self.assertEqual(runner.image, IMAGE)
        self.assertTrue((self.root / '.deployment/current.json').exists())


class DispatchTests(unittest.TestCase):
    def environment(self):
        return {'VPS_HOST': '192.0.2.10', 'VPS_USER': 'reels-deploy', 'VPS_PORT': '22',
                'VPS_SSH_KEY': 'private-key-for-test', 'VPS_KNOWN_HOSTS': 'pinned-public-host-key',
                'DEPLOY_IMAGE': IMAGE, 'REGISTRY_ACTOR': 'angrydish', 'REGISTRY_TOKEN': TOKEN}

    def test_ssh_key_is_temporary_host_key_pinned_and_token_not_in_arguments(self):
        seen = []
        def run(command, **kwargs):
            seen.append(command)
            key = Path(command[command.index('-i') + 1])
            self.assertEqual(key.stat().st_mode & 0o777, 0o600)
            self.assertIn('StrictHostKeyChecking=yes', command)
            self.assertIn('BatchMode=yes', command)
            self.assertNotIn(TOKEN, ' '.join(command))
            self.assertEqual(json.loads(kwargs['input'])['registry_token'], TOKEN)
            return SimpleNamespace(returncode=0)
        self.assertEqual(dispatch(self.environment(), run=run), 0)
        self.assertFalse(Path(seen[0][seen[0].index('-i') + 1]).exists())

    def test_unconfigured_or_injected_settings_fail_before_ssh(self):
        for key, value in (('VPS_HOST', '-oProxyCommand=bad'), ('VPS_USER', 'user;sh'),
                           ('VPS_PORT', '0'), ('VPS_PORT', '22;sh'), ('VPS_SSH_KEY', ''),
                           ('DEPLOY_IMAGE', 'ghcr.io/angrydish/reels-bot:latest')):
            with self.assertRaises(ValueError):
                configuration({**self.environment(), key: value})


class PackagePrivacyTests(unittest.TestCase):
    def test_public_packages_require_public_source(self):
        def metadata(request, **kwargs):
            value = repo if '/repos/' in request.full_url else packages
            return io.BytesIO(json.dumps({'visibility': value}).encode())
        repo = packages = 'public'
        check_packages(TOKEN, open_url=metadata)
        repo = 'private'
        with self.assertRaisesRegex(ValueError, 'private source'):
            check_packages(TOKEN, open_url=metadata)
        packages = 'private'
        check_packages(TOKEN, open_url=metadata)
        for repo, packages in (('internal', 'public'), ('public', None), (None, 'private')):
            with self.assertRaises(ValueError):
                check_packages(TOKEN, open_url=metadata)

    def test_only_first_publication_can_accept_404(self):
        def missing(request, **kwargs):
            if '/repos/' in request.full_url:
                return io.BytesIO(b'{"visibility":"public"}')
            raise HTTPError('unused', 404, 'missing', {}, None)
        check_packages(TOKEN, allow_missing=True, open_url=missing)
        with self.assertRaises(ValueError):
            check_packages(TOKEN, open_url=missing)

    def test_permission_error_is_not_treated_as_a_new_package(self):
        def forbidden(*args, **kwargs):
            raise HTTPError('unused', 403, TOKEN, {}, None)
        with self.assertRaisesRegex(ValueError, '^Cannot verify package privacy: HTTP 403$'):
            check_packages(TOKEN, allow_missing=True, open_url=forbidden)
