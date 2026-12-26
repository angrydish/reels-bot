"""Opt-in real Docker rollout/rollback test, in an isolated disposable Compose project.

Run on a Docker host, NOT inside the bot: python3 tests/deploy_smoke.py reels-bot:ci
No registry, SSH, Telegram token, production directories or production project are used.
"""
import json
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy.deploy import Deployer, DeploymentError


def main(image):
    project = 'reels-smoke-' + uuid.uuid4().hex[:12]
    bad_tag = project + ':bad'
    subprocess.run(['docker', 'image', 'tag', image, bad_tag], check=True)
    with tempfile.TemporaryDirectory(prefix='reels-smoke-') as tmp:
        root = Path(tmp)
        for name in ('data', 'secrets', 'tmp'):
            (root / name).mkdir()
        # This is a disposable test bind mount, not the production /opt directory.
        (root / 'tmp').chmod(0o777)
        (root / '.env').write_text('SMOKE_ONLY=true\n')
        (root / '.env').chmod(0o600)
        (root / 'data' / 'sentinel').write_text('preserve user data')
        loop = ('import os,time\nfrom reels_bot.healthcheck import HealthMarker\n'
                'marker=HealthMarker();marker.clear()\n'
                'if os.environ.get("SMOKE_FAIL")=="1": raise SystemExit(2)\n'
                'while True:\n marker.mark()\n time.sleep(1)\n')
        compose = {'services': {'bot': {
            'image': '${BOT_IMAGE:?required}', 'pull_policy': 'never', 'restart': 'unless-stopped',
            'network_mode': 'none', 'init': True, 'stop_grace_period': '1s',
            # Keep the image's real health command, shorten only its test schedule.
            'healthcheck': {'interval': '500ms', 'start_period': '1s', 'start_interval': '500ms'},
            'command': ['python', '-c', loop], 'environment': {'SMOKE_FAIL': '${SMOKE_FAIL:-0}'},
            'volumes': [f'{root / "tmp"}:/tmp'], 'read_only': True,
            'cap_drop': ['ALL'], 'security_opt': ['no-new-privileges:true'],
            'mem_limit': '384m', 'cpus': 1, 'pids_limit': 64,
        }}}
        (root / 'compose.prod.yaml').write_text(json.dumps(compose))

        class Sandbox(Deployer):
            def cleanup_images(self, selected, previous):
                return 0  # Never inventory or delete host/production images in a smoke test.

            def docker(self, *args, **kwargs):
                if args[0] in ('login', 'pull'):
                    return ''  # Only prebuilt local images, never contact a registry.
                return super().docker(*args, **kwargs)

            def compose(self, selected, *args):
                self.env.update(BOT_IMAGE=selected, SMOKE_FAIL='1' if selected == bad_tag else '0')
                if args and args[0] == 'up':
                    self.started_images.append(selected)
                return self.docker('compose', '--project-directory', str(root), '--project-name', project,
                    '--file', str(root / 'compose.prod.yaml'), *args, timeout=60)

            def wait_ready(self, selected, *, require_health=True, **kwargs):
                return super().wait_ready(selected, require_health=require_health, timeout=60, stable=1)

        deployer = Sandbox(root, sleep=lambda _: time.sleep(0.25))
        deployer.started_images = []
        try:
            deployer.deploy(image, 'smoke-test', 'not-a-real-token')
            container = deployer.current_container(image)
            previous = deployer.docker('inspect', '--format', '{{.Image}}', container)
            try:
                deployer.deploy(bad_tag, 'smoke-test', 'not-a-real-token')
            except DeploymentError:
                pass
            else:
                raise AssertionError('A crashing image must not be accepted')
            assert bad_tag in deployer.started_images, 'Failure must exercise the real rollout, not stop in preflight'
            container = deployer.current_container(previous)
            assert deployer.docker('inspect', '--format', '{{.Image}}', container) == previous
            assert (root / 'data' / 'sentinel').read_text() == 'preserve user data'
            assert json.loads((root / '.deployment' / 'current.json').read_text())['image'] == image
            print('Real Docker health, rollout and image-ID rollback: OK')
        finally:
            deployer.compose(image, 'down', '--volumes')  # Only this unique smoke-test project.
            subprocess.run(['docker', 'image', 'rm', bad_tag], check=False, capture_output=True)


if __name__ == '__main__':
    main(sys.argv[1] if len(sys.argv) > 1 else 'reels-bot:ci')
