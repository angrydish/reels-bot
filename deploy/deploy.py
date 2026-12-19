#!/usr/bin/python3
"""Root-owned, narrowly scoped SSH deployment entrypoint; no shell interpolation."""
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path('/opt/reels-bot')
IMAGE_REPOSITORY = 'ghcr.io/angrydish/reels-bot'
IMAGE_SOURCE = 'https://github.com/angrydish/reels-bot'
IMAGE_RE = re.compile(r'ghcr\.io/angrydish/reels-bot@sha256:[0-9a-f]{64}\Z')
IMAGE_ID_RE = re.compile(r'sha256:[0-9a-f]{64}\Z')
MIN_FREE_BYTES = 2 * 1024 ** 3


class DeploymentError(Exception):
    pass


def log(message):
    try:
        print(message, flush=True)
    except BrokenPipeError:
        pass  # Finish safely even if the SSH client disconnects.


def read_payload(stream):
    try:
        raw = stream.read(16385)
        if len(raw) > 16384:
            raise ValueError
        data = json.loads(raw)
        image, actor, token = data['image'], data['actor'], data['registry_token']
        if not isinstance(image, str) or not IMAGE_RE.fullmatch(image):
            raise ValueError
        if not isinstance(actor, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,38}(?:\[bot\])?', actor):
            raise ValueError
        if not isinstance(token, str) or not 1 <= len(token) <= 8192 or any(c.isspace() for c in token):
            raise ValueError
        return image, actor, token
    except (ValueError, TypeError, KeyError):
        raise DeploymentError('Invalid deployment request') from None


@contextmanager
def deployment_lock(root):
    with (root / '.deploy.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DeploymentError('Another deployment is already running') from None
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


class Deployer:
    def __init__(self, root=ROOT, *, run=subprocess.run, clock=time.monotonic, sleep=time.sleep):
        self.root = Path(root)
        self.compose_file = self.root / 'compose.prod.yaml'
        if not self.compose_file.exists() and not self.compose_file.is_symlink():
            self.compose_file = self.root / 'deploy' / 'compose.prod.yaml'
        self.run = run
        self.clock = clock
        self.sleep = sleep
        self.env = os.environ.copy()
        self.miniapp = None

    @contextmanager
    def registry_config(self):
        previous = self.env.get('DOCKER_CONFIG')
        with tempfile.TemporaryDirectory(prefix='reels-registry-') as config:
            self.env['DOCKER_CONFIG'] = config
            try:
                yield
            finally:
                if previous is None:
                    self.env.pop('DOCKER_CONFIG', None)
                else:
                    self.env['DOCKER_CONFIG'] = previous

    def docker(self, *args, input=None, timeout=60):
        try:
            result = self.run(['docker', *args], input=input, text=True, capture_output=True,
                              check=True, timeout=timeout, env=self.env)
            return result.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            # Do not echo subprocess input/output, .env, or registry credentials.
            raise DeploymentError(f'Docker step failed: {args[0]}') from None

    def compose(self, image, *args):
        self.env['BOT_IMAGE'] = image
        return self.docker('compose', '--project-directory', str(self.root), '--project-name', 'reels-bot',
                           '--file', str(self.compose_file), *args, timeout=90)

    def preflight(self, *, pulling=True):
        if self.root.is_symlink() or not self.root.is_dir():
            raise DeploymentError('Deployment directory must already exist and not be a symlink')
        if self.root.stat().st_uid != os.geteuid() or self.root.stat().st_mode & 0o022:
            raise DeploymentError('Deployment directory must be owned by the operator and not writable by others')
        for name in ('.env', self.compose_file.relative_to(self.root)):
            path = self.root / name
            if path.is_symlink() or not path.is_file():
                raise DeploymentError(f'Missing regular file: {name}')
            if path.stat().st_uid != os.geteuid() or path.stat().st_mode & 0o022:
                raise DeploymentError(f'Insecure file ownership or permissions: {name}')
            if name == '.env' and path.stat().st_mode & 0o077:
                raise DeploymentError('.env must be private to its owner (chmod 600)')
        for name in ('data', 'secrets', 'tmp'):
            path = self.root / name
            if path.is_symlink() or not path.is_dir():
                raise DeploymentError(f'Missing real directory: {name}')
        for name in ('backups', '.deployment', '.deploy.lock'):
            path = self.root / name
            if path.is_symlink() or path.exists() and (path.stat().st_uid != os.geteuid() or path.stat().st_mode & 0o022):
                raise DeploymentError(f'Insecure deployment state: {name}')
        if pulling and shutil.disk_usage(self.root).free < MIN_FREE_BYTES:
            raise DeploymentError('At least 2 GiB free disk space required before pulling an image')
        self.docker('compose', 'version')

    def current_container(self, image):
        containers = self.compose(image, 'ps', '--all', '--quiet', 'bot').split()
        if len(containers) > 1:
            raise DeploymentError('More than one bot container found')
        return containers[0] if containers else None

    def has_healthcheck(self, image):
        value = json.loads(self.docker('image', 'inspect', '--format', '{{json .Config.Healthcheck}}', image))
        return bool(value and value.get('Test') and value['Test'][0] != 'NONE')

    def wait_ready(self, image, *, require_health=True, timeout=150, stable=20):
        deadline, ready_since = self.clock() + timeout, None
        while self.clock() < deadline:
            container = self.current_container(image)
            if container:
                state = self.docker('inspect', '--format',
                    '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} {{.RestartCount}}',
                    container).split()
                if len(state) != 3:
                    raise DeploymentError('Unexpected container state')
                status, health, restarts = state
                if restarts != '0' or status in ('exited', 'dead', 'restarting'):
                    raise DeploymentError('Container exited or restarted during deployment')
                if require_health and health == 'none':
                    raise DeploymentError('New image has no healthcheck')
                ready = status == 'running' and (health == 'healthy' or not require_health and health == 'none')
                if ready:
                    if ready_since is None:
                        ready_since = self.clock()
                    if self.clock() - ready_since >= stable:
                        return
                else:
                    ready_since = None
            self.sleep(2)
        raise DeploymentError('Container did not become stably healthy in time')

    def backup(self, previous):
        backups = self.root / 'backups'
        backups.mkdir(mode=0o700, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')
        destination = Path(tempfile.mkdtemp(prefix=stamp + '-', dir=backups))
        # The old bot is stopped: SQLite, WAL and SHM are copied as one consistent set.
        shutil.copytree(self.root / 'data', destination / 'data', symlinks=True)
        (destination / 'release.json').write_text(json.dumps({'previous_image': previous}))
        return destination

    def record(self, image, previous, backup):
        state = self.root / '.deployment'
        state.mkdir(mode=0o700, exist_ok=True)
        temporary = state / 'current.tmp'
        record = {'image': image, 'previous_image': previous,
                  'backup': str(backup), 'time': datetime.now(timezone.utc).isoformat()}
        if self.miniapp:
            record['miniapp'] = self.miniapp.record()
        temporary.write_text(json.dumps(record))
        temporary.replace(state / 'current.json')

    def retained_previous(self, image, image_id, previous):
        if previous != image_id:
            return previous
        # Retrying the same release must not replace the rollback slot with itself.
        state = self.root / '.deployment' / 'current.json'
        if state.is_symlink():
            raise DeploymentError('Deployment state must not be a symlink')
        if not state.exists():
            return previous
        data = json.loads(state.read_text())
        if data.get('image') != image:
            recorded = data.get('image')
            if not isinstance(recorded, str) or self.docker('image', 'inspect', '--format', '{{.Id}}', recorded) != image_id:
                raise DeploymentError('Cannot safely identify the previous distinct release')
        retained = data.get('previous_image')
        if retained is not None:
            if not isinstance(retained, str) or not IMAGE_ID_RE.fullmatch(retained):
                raise DeploymentError('Invalid recorded rollback image')
            if self.docker('image', 'inspect', '--format', '{{.Id}}', retained) != retained:
                raise DeploymentError('Recorded rollback image is unavailable')
        return retained

    def cleanup_images(self, image, previous):
        # Sandboxes/tests must never inventory or delete production images.
        if self.root != ROOT:
            return 0
        keep = set()
        if self.miniapp:
            keep.update(self.miniapp.current.values())
        for reference in (image, previous):
            if reference:
                identifier = self.docker('image', 'inspect', '--format', '{{.Id}}', reference)
                if not IMAGE_ID_RE.fullmatch(identifier):
                    raise DeploymentError('Invalid retained image ID; cleanup refused')
                keep.add(identifier)
        containers = self.docker('ps', '--all', '--quiet', '--no-trunc').split()
        if any(not re.fullmatch(r'[0-9a-f]{64}', identifier) for identifier in containers):
            raise DeploymentError('Unexpected container ID; cleanup refused')
        if containers:
            used = self.docker('inspect', '--format', '{{.Image}}', *containers).split()
            if len(used) != len(containers) or any(not IMAGE_ID_RE.fullmatch(value) for value in used):
                raise DeploymentError('Cannot identify all container images; cleanup refused')
            keep.update(used)  # Includes stopped containers and other projects.
        rows = self.docker('image', 'ls', '--digests', '--no-trunc', '--format', '{{json .}}',
                           IMAGE_REPOSITORY).splitlines()
        candidates = {}
        for line in rows:
            row = json.loads(line)
            reference = row.get('Repository', '') + '@' + row.get('Digest', '')
            identifier = row.get('ID', '')
            if not IMAGE_RE.fullmatch(reference) or not IMAGE_ID_RE.fullmatch(identifier) or identifier in keep:
                continue
            metadata = json.loads(self.docker('image', 'inspect', identifier))[0]
            labels = metadata.get('Config', {}).get('Labels') or {}
            references = set((metadata.get('RepoTags') or []) + (metadata.get('RepoDigests') or []))
            # Docker 29/containerd can repeat a digest reference in RepoTags.
            # Keep manual tags, cross-repository aliases and ambiguous multi-digest images.
            if metadata.get('Id') != identifier or labels.get('org.opencontainers.image.source') != IMAGE_SOURCE:
                continue
            if references != {reference}:
                continue
            candidates[identifier] = reference
        removed = 0
        for reference in candidates.values():
            try:
                # Exact project reference only. Never --force or any global prune.
                # Docker refuses deleting an image newly claimed by a container.
                self.docker('image', 'rm', '--no-prune', reference, timeout=120)
                removed += 1
                log('Removed obsolete bot image: ' + reference)
            except DeploymentError:
                log('Could not remove obsolete bot image; leaving it for operator review: ' + reference)
        log(f'Image retention: current and previous releases kept; {removed} obsolete images removed')
        return removed

    def deploy(self, image, actor, token):
        def prepare():
            if ((self.root / 'miniapp.path').exists()
                    or re.search(r'(?im)^\s*VIDIK_ENABLED\s*=\s*["\']?true', (self.root / '.env').read_text())
                    or (self.root / '.deployment' / 'bot_token').exists()):
                raise DeploymentError('Combined installations require the manual update.sh command')
            log('Authenticating with a temporary registry credential')
            self.docker('login', 'ghcr.io', '--username', actor, '--password-stdin', input=token + '\n')
            log('Pulling the tested image before stopping the bot')
            self.docker('pull', image, timeout=600)
            return image

        with self.registry_config():
            self.rollout(prepare)

    def rollout(self, prepare, *, pulling=True):
        """Resolve the target under the same lock as backup, switch and rollback."""
        self.preflight(pulling=pulling)
        with deployment_lock(self.root):
            image = prepare()
            if image is None:
                return
            if not self.has_healthcheck(image):
                raise DeploymentError('Refusing to deploy an image without a healthcheck')
            container = self.current_container(image)
            previous = self.docker('inspect', '--format', '{{.Image}}', container) if container else None
            if previous and not IMAGE_ID_RE.fullmatch(previous):
                raise DeploymentError('Unexpected previous image ID')
            image_id = self.docker('image', 'inspect', '--format', '{{.Id}}', image)
            if not IMAGE_ID_RE.fullmatch(image_id):
                raise DeploymentError('Unexpected new image ID')
            retained = (previous if self.miniapp and self.miniapp.current != self.miniapp.target
                        else self.retained_previous(image, image_id, previous))
            previous_health = self.has_healthcheck(previous) if previous else False
            try:
                if self.miniapp:
                    self.miniapp.stop_web()
                self.compose(image, 'stop', 'bot')
                backup = self.backup(previous)
                log('Starting the new bot; waiting for successful Telegram polling')
                self.compose(image, 'up', '-d', '--no-build', '--pull', 'never', '--force-recreate', 'bot')
                self.wait_ready(image)
                if self.miniapp:
                    self.miniapp.start(self.miniapp.target)
                self.record(image, retained, backup)
            except (Exception, KeyboardInterrupt):
                log('Deployment failed; restoring the previous image without reverting user data')
                try:
                    if self.miniapp:
                        try:
                            self.miniapp.stop_web()
                        except DeploymentError:
                            log('Could not stop web during recovery; continuing bot recovery')
                    if previous:
                        self.compose(previous, 'up', '-d', '--no-build', '--pull', 'never', '--force-recreate', 'bot')
                        self.wait_ready(previous, require_health=previous_health)
                        if self.miniapp:
                            self.miniapp.start(self.miniapp.current)
                        log('Previous image restored')
                    else:
                        # A stopped container would be mistaken for an installed
                        # release on the next attempt with the same version.
                        self.compose(image, 'rm', '--stop', '--force', 'bot')
                        if self.miniapp:
                            self.miniapp.start(self.miniapp.current)
                        log('First deployment failed; failed bot stopped, data left intact')
                except (Exception, KeyboardInterrupt):
                    raise DeploymentError('Deployment AND image rollback failed; operator action required') from None
                raise DeploymentError('Deployment failed; previous image restored or failed first start stopped') from None
            log('Deployment succeeded')
            try:
                self.cleanup_images(image, retained)
            except Exception:
                # Retention is best effort and must never roll back a healthy release.
                log('Image cleanup incomplete; deployment succeeded, operator review required')


def main():
    if os.geteuid() != 0 or len(sys.argv) != 1:
        log('Run the installed deployment entrypoint as root, without arguments')
        return 2
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    def interrupted(signum, frame):
        raise DeploymentError('Deployment interrupted')
    signal.signal(signal.SIGTERM, interrupted)
    try:
        image, actor, token = read_payload(sys.stdin.buffer)
        Deployer().deploy(image, actor, token)
    except DeploymentError as exc:
        log(str(exc))
        return 1
    except Exception:
        log('Deployment failed before completion; check the VPS locally')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
