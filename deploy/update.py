"""Operator CLI for an existing production Compose installation."""
import json
import os
import re
import signal
import sys
from pathlib import Path

from .deploy import (Deployer, DeploymentError, IMAGE_ID_RE, IMAGE_RE, IMAGE_REPOSITORY,
                     IMAGE_SOURCE, log)

VERSION = re.compile(r'(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*)){2}', re.ASCII)


class MiniApp:
    """Explicitly enrolled live installation, never an adjacent demo project."""
    services = ('web', 'caddy')
    project = 'vidik-preview'

    @staticmethod
    def trusted(path, *, private=False):
        if (path.is_symlink() or not path.is_file() or path.stat().st_uid != os.geteuid()
                or path.stat().st_mode & (0o077 if private else 0o022)):
            raise DeploymentError(f'Missing or insecure Mini App file: {path.name}')

    def __init__(self, updater, marker):
        self.updater = updater
        self.trusted(marker)
        root = Path(marker.read_text().strip())
        if (not root.is_absolute() or root.resolve() != root or not root.is_dir()
                or root.stat().st_uid != os.geteuid() or root.stat().st_mode & 0o022):
            raise DeploymentError('Invalid Mini App directory')
        self.root = root
        self.trusted(root / '.env', private=True)
        for name in ('compose.preview.yaml', 'compose.live.yaml'):
            self.trusted(root / name)
        services = json.loads(self.compose('config', '--format', 'json'))['services']
        web = services['web']
        if (web['environment'].get('VIDIK_MODE') != 'live'
                or not any(m.get('target') == '/data' and m.get('source') == str(updater.root / 'data')
                           for m in web.get('volumes', []))):
            raise DeploymentError('Mini App configuration must use live mode and the bot data directory')
        self.current = self.running()
        self.target = {}

    def compose(self, *args, images=None):
        root = self.root
        env = self.updater.env
        saved = env.copy()
        try:
            for service in self.services:
                key = f'VIDIK_{service.upper()}_IMAGE'
                if images:
                    env[key] = images[service]
                else:
                    env.pop(key, None)
            return self.updater.docker(
                'compose', '--project-directory', str(root), '--project-name', self.project,
                '--env-file', str(root / '.env'), '--file', str(root / 'compose.preview.yaml'),
                '--file', str(root / 'compose.live.yaml'), '--profile', 'miniapp', *args, timeout=150)
        finally:
            env.clear()
            env.update(saved)

    def running(self):
        images = {}
        for service in self.services:
            ids = self.compose('ps', '--all', '--quiet', service).split()
            if len(ids) != 1:
                raise DeploymentError(f'Expected an existing Mini App {service} container')
            # Ask Docker for only the fields we need, not the secrets or full environment.
            template = '{{.Image}} {{index .Config.Labels "com.docker.compose.project.working_dir"}}'
            if service == 'web':
                template += ('{{range .Config.Env}}{{if eq . "VIDIK_MODE=live"}} live{{end}}{{end}}'
                             '{{range .Mounts}}{{if eq .Destination "/data"}} {{.Source}}{{end}}{{end}}')
            result = self.updater.docker('inspect', '--format', template, ids[0])
            image, _, actual = result.partition(' ')
            expected = str(self.root)
            if service == 'web':
                expected += ' live ' + str(self.updater.root / 'data')
            if not IMAGE_ID_RE.fullmatch(image) or actual != expected:
                raise DeploymentError(f'Unexpected Mini App project, mode or data mount: {service}')
            images[service] = image
        return images

    def prepare(self, version, revision):
        for service in self.services:
            _, info = self.updater.pull(version + '-' + service)
            labels = info['Config'].get('Labels') or {}
            if (info['Os'] != 'linux' or info['Architecture'] != 'amd64'
                    or labels.get('org.opencontainers.image.revision') != revision
                    or not IMAGE_ID_RE.fullmatch(info['Id'])
                    or version != '2.0.0' and (labels.get('io.vidik.component') != service
                                               or labels.get('io.vidik.version') != version)):
                raise DeploymentError(f'Unexpected {service} image metadata')
            self.target[service] = info['Id']
        if len(set(self.target.values())) != 2:
            raise DeploymentError('Mini App images must be distinct')

    def restore_target(self, state):
        if state.get('current') != self.current:
            raise DeploymentError('Mini App does not match the recorded release')
        previous = state.get('previous') or {}
        for service in self.services:
            image = previous.get(service)
            if (not isinstance(image, str) or not IMAGE_ID_RE.fullmatch(image)
                    or self.updater.docker('image', 'inspect', '--format', '{{.Id}}', image) != image):
                raise DeploymentError('Missing Mini App rollback image')
            self.target[service] = image

    def record(self):
        return {'current': self.target, 'previous': self.current}

    def stop_web(self):
        self.compose('stop', 'web')

    def start(self, images):
        log('Starting Mini App; waiting for web and Caddy')
        self.compose('up', '-d', '--no-build', '--pull', 'never', '--wait', '--wait-timeout', '100',
                     'web', 'caddy', images=images)
        if self.running() != images:
            raise DeploymentError('Unexpected running Mini App images')
        self.compose('exec', '-T', 'web', 'python', '-c',
                     "import json,urllib.request; data=json.load(urllib.request.urlopen("
                     "'http://127.0.0.1:8000/health',timeout=3)); "
                     "raise SystemExit(int(data.get('mode')!='live'))", images=images)


class Updater(Deployer):
    def enrolled(self):
        marker = self.root / 'miniapp.path'
        return MiniApp(self, marker) if marker.exists() or marker.is_symlink() else None

    def active(self):
        container = self.current_container(IMAGE_REPOSITORY + ':status')
        if not container:
            raise DeploymentError('No existing reels-bot container')
        current = self.docker('inspect', '--format', '{{.Image}}', container)
        if not IMAGE_ID_RE.fullmatch(current):
            raise DeploymentError('Invalid running image ID')
        return container, current

    def previous(self, current):
        # A manual Compose install can leave the old Actions state behind.
        path = self.root / '.deployment' / 'current.json'
        if not path.is_file() or path.is_symlink():
            return None
        state = json.loads(path.read_text())
        ref, old = state.get('image'), state.get('previous_image')
        if not (isinstance(ref, str) and (IMAGE_RE.fullmatch(ref) or IMAGE_ID_RE.fullmatch(ref))
                and isinstance(old, str) and IMAGE_ID_RE.fullmatch(old) and old != current):
            return None
        try:
            if (self.docker('image', 'inspect', '--format', '{{.Id}}', ref) == current
                    and self.docker('image', 'inspect', '--format', '{{.Id}}', old) == old):
                return old
        except DeploymentError:
            pass
        return None

    def status(self):
        container, current = self.active()
        log(self.docker('inspect', '--format',
                        '{{.Config.Image}}  {{.State.Status}}  {{if .State.Health}}{{.State.Health.Status}}{{end}}'
                        '  restarts={{.RestartCount}}', container))
        log('Version: ' + self.docker('image', 'inspect', '--format',
                                    '{{index .Config.Labels "org.opencontainers.image.version"}}', current))
        previous = self.previous(current)
        app = self.enrolled()
        if app:
            for service, image in app.current.items():
                log(f'Mini App {service}: {image}')
            if previous:
                try:
                    app.restore_target(self.app_state())
                except DeploymentError:
                    previous = None
        log('Rollback: ' + (previous or 'no matching local record'))

    def app_state(self):
        path = self.root / '.deployment' / 'current.json'
        if not path.is_file() or path.is_symlink():
            return {}
        return json.loads(path.read_text()).get('miniapp', {})

    def pull(self, version, expected=None):
        tag = IMAGE_REPOSITORY + ':v' + version
        manifest = self.docker('buildx', 'imagetools', 'inspect', tag, '--format', '{{json .Manifest}}')
        image = IMAGE_REPOSITORY + '@' + json.loads(manifest)['digest']
        if not IMAGE_RE.fullmatch(image) or (expected and image != expected):
            raise DeploymentError('Unexpected registry digest')
        log('Pulling ' + image)
        self.docker('pull', image, timeout=600)
        info = json.loads(self.docker('image', 'inspect', image))[0]
        return image, info

    def prepare_version(self, version, expected=None):
        _, current = self.active()
        self.miniapp = self.enrolled()
        image, info = self.pull(version, expected)
        labels = info['Config'].get('Labels') or {}
        if (info['Os'] != 'linux' or info['Architecture'] != 'amd64'
                or labels.get('org.opencontainers.image.source') != IMAGE_SOURCE
                or labels.get('org.opencontainers.image.version') != version
                or not re.fullmatch('[a-f0-9]{40}', labels.get('org.opencontainers.image.revision', ''))):
            raise DeploymentError('Unexpected image platform, source, version or revision')
        if self.miniapp:
            self.miniapp.prepare(version, labels['org.opencontainers.image.revision'])
        if info['Id'] == current:
            if self.miniapp and self.miniapp.current != self.miniapp.target:
                raise DeploymentError('Bot already installed but Mini App differs; reconcile the live installation first')
            log('Already installed; keeping the rollback image')
            self.status()
            return None
        return image

    def prepare_rollback(self):
        _, current = self.active()
        old = self.previous(current)
        if not old:
            raise DeploymentError('No verified local rollback for the current container')
        self.miniapp = self.enrolled()
        if self.miniapp:
            self.miniapp.restore_target(self.app_state())
        log('Restoring local image ' + old)
        return old


def main(args):
    updater = Updater()
    if args == ['status']:
        updater.status()
        return
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    if args == ['rollback']:
        updater.rollout(updater.prepare_rollback, pulling=False)
    elif (len(args) in (1, 2) and VERSION.fullmatch(args[0])
          and (len(args) == 1 or IMAGE_RE.fullmatch(args[1]))):
        updater.rollout(lambda: updater.prepare_version(*args))
    else:
        raise DeploymentError('Usage: ./update.sh status | rollback | X.Y.Z [ghcr.io/angrydish/reels-bot@sha256:…]')


if __name__ == '__main__':
    try:
        main(sys.argv[1:])
    except DeploymentError as exc:
        sys.exit(str(exc))
    except (OSError, ValueError, TypeError, KeyError, IndexError):
        sys.exit('Could not read Docker metadata or deployment state')
