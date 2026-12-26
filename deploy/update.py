"""Install and update release images from a checkout or deployment bundle."""
import hashlib
import json
import os
import re
import signal
import shutil
import sys
import tempfile
from pathlib import Path

from .deploy import (Deployer, DeploymentError, IMAGE_ID_RE, IMAGE_RE, IMAGE_REPOSITORY,
                     IMAGE_SOURCE, log)

VERSION = re.compile(r'(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*)){2}', re.ASCII)


class MiniApp:
    """Optional services of the bot's own production Compose project."""
    services = ('web', 'caddy')
    group = 65533 if os.geteuid() == 0 else os.getegid()

    def __init__(self, updater, enabled, config, state):
        self.updater, self.root = updater, updater.root
        updater.env['VIDIK_DATA_GID'] = str(self.group)
        self.enabled, self.config = enabled, config
        self.state = state
        self.keep_rollback = False
        self.preview = {}
        self.restore_preview = {}
        self.adopted = state.get('adopted', False)
        if self.adopted:
            self.use_preview_volumes()
        self.current = self.running()
        self.target = {}

    def settings_digest(self):
        digest = hashlib.sha256()
        for path in (self.root / '.env', self.updater.compose_file, self.root / 'secrets/duckdns'):
            if path.is_file() and not path.is_symlink():
                digest.update(path.read_bytes())
        return digest.hexdigest()

    def use_preview_volumes(self):
        self.updater.env.update(VIDIK_CERT_VOLUME='vidik-preview_certificates',
                                VIDIK_CONFIG_VOLUME='vidik-preview_config', VIDIK_EXTERNAL_VOLUMES='true')
        self.adopted = True

    def compose(self, *args, images=None):
        if images:
            self.updater.env.update(VIDIK_WEB_IMAGE=images['web'], VIDIK_CADDY_IMAGE=images['caddy'])
        return self.updater.compose(self.updater.env['BOT_IMAGE'], '--profile', 'miniapp', *args)

    def running(self):
        images = {}
        for service in self.services:
            ids = self.compose('ps', '--all', '--quiet', service).split()
            if not ids:
                continue
            if len(ids) != 1:
                raise DeploymentError(f'Expected an existing Mini App {service} container')
            template = '{{.Image}} {{index .Config.Labels "com.docker.compose.project.working_dir"}}'
            if service == 'web':
                template += ('{{range .Config.Env}}{{if eq . "VIDIK_MODE=live"}} live{{end}}{{end}}'
                             '{{range .Mounts}}{{if eq .Destination "/data"}} {{.Source}}{{end}}{{end}}')
            result = self.updater.docker('inspect', '--format', template, ids[0])
            image, _, actual = result.partition(' ')
            expected = str(self.root)
            if service == 'web':
                expected += ' live ' + str(self.root / 'data')
            if not IMAGE_ID_RE.fullmatch(image) or actual != expected:
                raise DeploymentError(f'Unexpected Mini App project, mode or data mount: {service}')
            images[service] = image
        if images and len(images) != 2:
            raise DeploymentError('Incomplete Mini App installation')
        return images

    def discover_preview(self):
        """Only adopt the known sibling installation, never an arbitrary Caddy."""
        old = self.root.parent / 'vidik-preview'
        if not old.is_dir() or old.is_symlink():
            return
        for service in self.services:
            ids = self.updater.docker('ps', '--quiet', '--no-trunc',
                '--filter', 'label=com.docker.compose.project=vidik-preview',
                '--filter', 'label=com.docker.compose.service=' + service).split()
            if not ids:
                continue
            if len(ids) != 1 or not re.fullmatch('[a-f0-9]{64}', ids[0]):
                raise DeploymentError('Ambiguous preview containers')
            directory = self.updater.docker('inspect', '--format',
                '{{index .Config.Labels "com.docker.compose.project.working_dir"}}', ids[0])
            if directory != str(old):
                raise DeploymentError('Preview belongs to another installation')
            self.preview[service] = ids[0]
        if not self.preview:
            return
        if len(self.preview) != 2:
            raise DeploymentError('Incomplete preview installation')
        mounts = json.loads(self.updater.docker('inspect', '--format', '{{json .Mounts}}', self.preview['caddy']))
        volumes = {m['Destination']: m.get('Name') for m in mounts}
        if volumes.get('/data') != 'vidik-preview_certificates' or volumes.get('/config') != 'vidik-preview_config':
            raise DeploymentError('Unexpected preview volumes')
        self.use_preview_volumes()

    def configure(self):
        env = self.config
        api_id, api_hash = env.get('VIDIK_API_ID'), env.get('VIDIK_API_HASH')
        if (api_id or api_hash) and not (re.fullmatch('[1-9][0-9]{0,9}', api_id or '')
                                       and re.fullmatch('[a-fA-F0-9]{32}', api_hash or '')):
            raise DeploymentError('Set both VIDIK_API_ID and VIDIK_API_HASH or leave both empty')
        if (not re.fullmatch('[0-3]', env.get('VIDIK_PRELOAD') or '2') or
                not re.fullmatch('[0-9]{1,4}', env.get('VIDIK_CACHE_MB') or '200')):
            raise DeploymentError('Check VIDIK_PRELOAD (0..3) and VIDIK_CACHE_MB (0..9999)')
        if (not re.fullmatch('[a-z0-9-]{1,63}', env.get('DUCKDNS_NAME', ''))
                or not re.fullmatch(r'\s*-\d+(\s*,\s*-\d+)*\s*', env.get('VIDIK_CHAT_IDS', ''))
                or env.get('DATABASE_PATH', 'data/bot.sqlite3') not in ('data/bot.sqlite3', '/app/data/bot.sqlite3')
                or not env.get('BOT_TOKEN') or env['BOT_TOKEN'] == 'PUT_TOKEN_HERE'):
            raise DeploymentError('Check BOT_TOKEN, VIDIK_CHAT_IDS, DUCKDNS_NAME and DATABASE_PATH in .env')
        cache = self.root / 'media-cache'
        cache.mkdir(mode=0o700, exist_ok=True)
        if cache.is_symlink() or cache.stat().st_uid != os.geteuid():
            raise DeploymentError('Invalid media cache directory')
        if cache.stat().st_gid != self.group:
            os.chown(cache, -1, self.group)
        cache.chmod(0o2770)
        secret = self.root / 'secrets' / 'duckdns'
        if self.preview and not secret.exists():
            source = self.root.parent / 'vidik-preview' / 'secrets' / 'duckdns'
            if (source.resolve() != source or not source.is_file() or source.stat().st_uid != os.geteuid()
                    or source.stat().st_mode & 0o077):
                raise DeploymentError('Missing or insecure preview DuckDNS secret')
            with source.open('rb') as src, secret.open('xb') as dst:
                os.fchmod(dst.fileno(), 0o600)
                shutil.copyfileobj(src, dst)
        if (secret.is_symlink() or not secret.is_file() or not secret.stat().st_size
                or secret.stat().st_uid != os.geteuid() or secret.stat().st_mode & 0o077):
            raise DeploymentError('Set secrets/duckdns and chmod 600')
        state = self.root / '.deployment'
        state.mkdir(mode=0o700, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=state, delete=False) as token:
            token.write(env['BOT_TOKEN'].encode())
            os.fchown(token.fileno(), -1, self.group)
            os.fchmod(token.fileno(), 0o440)
        os.replace(token.name, state / 'bot_token')

    def share_database(self):
        data = self.root / 'data'
        for path in (data, *(data / ('bot.sqlite3' + suffix) for suffix in ('', '-wal', '-shm'))):
            if path.is_symlink():
                raise DeploymentError('Refusing symlinked database')
            if path != data and not path.exists():
                continue
            if path.stat().st_gid != self.group:
                os.chown(path, -1, self.group)
            if path.stat().st_uid == os.geteuid():
                path.chmod((path.stat().st_mode & 0o700) | (0o2070 if path == data else 0o060))

    def prepare(self, version, revision):
        if not self.current:
            self.discover_preview()
        if not self.enabled:
            return
        for service in self.services:
            _, info = self.updater.pull(version, component=service)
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
        self.configure()

    def restore_target(self, state):
        if state.get('current', {}) != self.current:
            raise DeploymentError('Mini App does not match the recorded release')
        previous = state.get('previous') or {}
        self.restore_preview = state.get('previous_preview', {})
        for cid in self.restore_preview.values():
            if not re.fullmatch('[a-f0-9]{64}', cid):
                raise DeploymentError('Invalid recorded preview container')
            directory = self.updater.docker('inspect', '--format',
                '{{index .Config.Labels "com.docker.compose.project.working_dir"}}', cid)
            if directory != str(self.root.parent / 'vidik-preview'):
                raise DeploymentError('Preview rollback container unavailable')
        if not previous:
            return
        for service in self.services:
            image = previous.get(service)
            if (not isinstance(image, str) or not IMAGE_ID_RE.fullmatch(image)
                    or self.updater.docker('image', 'inspect', '--format', '{{.Id}}', image) != image):
                raise DeploymentError('Missing Mini App rollback image')
            self.target[service] = image

    def record(self):
        return {'current': self.target, 'adopted': self.adopted, 'settings': self.settings_digest(),
                'previous': self.state.get('previous', {}) if self.keep_rollback else self.current,
                'previous_preview': self.state.get('previous_preview', {}) if self.keep_rollback else self.preview}

    def stop_web(self):
        if self.preview:
            self.updater.docker('stop', self.preview['caddy'], self.preview['web'])
        self.compose('stop', 'caddy', 'web')

    def start(self, images):
        if not images:
            self.compose('rm', '--stop', '--force', 'caddy', 'web')
            preview = self.preview if images is self.current else self.restore_preview
            if preview:
                self.updater.docker('start', preview['web'], preview['caddy'])
            return
        self.share_database()
        log('Starting Mini App; waiting for web and Caddy')
        self.compose('up', '-d', '--no-build', '--pull', 'never', '--force-recreate', '--wait', '--wait-timeout', '70',
                     'web', 'caddy', images=images)
        if self.running() != images:
            raise DeploymentError('Unexpected running Mini App images')
        self.compose('exec', '-T', 'web', 'python', '-c',
                     "import json,urllib.request; data=json.load(urllib.request.urlopen("
                     "'http://127.0.0.1:8000/health',timeout=3)); "
                     "raise SystemExit(int(data.get('mode')!='live'))", images=images)


class Updater(Deployer):
    def bootstrap(self):
        """Only create missing directories; never replace the operator's settings."""
        env = self.root / '.env'
        if (env.is_symlink() or not env.is_file() or env.stat().st_uid != os.geteuid()
                or env.stat().st_nlink != 1):
            raise DeploymentError('Create a private .env from .env.example first')
        env.chmod(0o600)
        for name in ('data', 'secrets', 'tmp', 'media-cache'):
            directory = self.root / name
            if directory.is_symlink():
                raise DeploymentError(f'Refusing symlinked {name}')
            directory.mkdir(mode=0o700, exist_ok=True)
        services = json.loads(self.compose(IMAGE_REPOSITORY + ':status', 'config', '--format', 'json'))['services']
        token = services['bot']['environment'].get('BOT_TOKEN')
        if not token or token == 'PUT_TOKEN_HERE':
            raise DeploymentError('Set BOT_TOKEN in .env')

    def check_project(self):
        for directory in self.docker('ps', '--all', '--filter', 'label=com.docker.compose.project=reels-bot',
                '--format', '{{.Label "com.docker.compose.project.working_dir"}}').splitlines():
            if directory != str(self.root):
                raise DeploymentError('Another reels-bot installation exists; run update.sh in its directory')

    def enrolled(self):
        state = self.app_state()
        legacy = (self.root / 'miniapp.path').exists()
        if (legacy or state and 'adopted' not in state) and 'VIDIK_ENABLED' not in (self.root / '.env').read_text():
            raise DeploymentError('Set VIDIK_ENABLED explicitly before migrating the existing Mini App')
        if not state and 'VIDIK_ENABLED' not in (self.root / '.env').read_text():
            return None
        if 'VIDIK_ENABLED' not in self.compose_file.read_text():
            raise DeploymentError('Install the production Compose file (compose.prod.yaml) from the target release')
        config = json.loads(self.compose(self.env['BOT_IMAGE'], '--profile', 'miniapp', 'config', '--format', 'json'))
        services = config['services']
        env = services['bot']['environment']
        flag = env.get('VIDIK_ENABLED', 'false').lower()
        if flag not in ('true', 'false'):
            raise DeploymentError('VIDIK_ENABLED must be true or false')
        if not state and flag == 'false' and not legacy:
            return None
        if not all(name in services for name in MiniApp.services):
            raise DeploymentError('Install the production Compose file (compose.prod.yaml) from the target release')
        if 'adopted' not in state:
            state = {}
        return MiniApp(self, flag == 'true', env, state)

    def active(self, *, allow_missing=False):
        container = self.current_container(IMAGE_REPOSITORY + ':status')
        if not container:
            if allow_missing:
                return None, None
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
                and isinstance(old, str) and IMAGE_ID_RE.fullmatch(old)
                and (old != current or state.get('miniapp', {}).get('current') != state.get('miniapp', {}).get('previous'))):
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
            log('Mini App: ' + ('installed' if app.current else 'not installed')
                + (' (enabled in .env)' if app.enabled else ' (disabled in .env)'))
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

    def pull(self, version, expected=None, *, component=''):
        if not VERSION.fullmatch(version) or component not in ('', 'web', 'caddy'):
            raise DeploymentError('Invalid release or component')
        repo = IMAGE_REPOSITORY
        if component:
            if tuple(map(int, version.split('.'))) >= (2, 7, 0):
                repo += '-' + component
            else:
                version += '-' + component
        tag = repo + ':v' + version
        manifest = self.docker('buildx', 'imagetools', 'inspect', tag, '--format', '{{json .Manifest}}')
        digest = json.loads(manifest)['digest']
        image = repo + '@' + digest
        if not re.fullmatch('sha256:[0-9a-f]{64}', digest) or (expected and image != expected):
            raise DeploymentError('Unexpected registry digest')
        log('Pulling ' + image)
        self.docker('pull', image, timeout=600)
        info = json.loads(self.docker('image', 'inspect', image))[0]
        return image, info

    def prepare_version(self, version, expected=None):
        _, current = self.active(allow_missing=True)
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
                return image
            if self.miniapp and self.miniapp.settings_digest() != self.miniapp.state.get('settings'):
                self.miniapp.keep_rollback = True
                return image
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
            if not self.miniapp.current:
                self.miniapp.discover_preview()
            self.miniapp.restore_target(self.app_state())
            if self.miniapp.target:
                self.miniapp.configure()
        log('Restoring local image ' + old)
        return old


def main(args):
    updater = Updater(Path(__file__).resolve().parents[1])
    if os.geteuid():
        updater.env['VIDIK_BOT_USER'] = f'{os.geteuid()}:{os.getegid()}'
    updater.check_project()
    if args == ['status']:
        updater.status()
        return
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    if args == ['rollback']:
        updater.rollout(updater.prepare_rollback, pulling=False)
    elif (len(args) in (1, 2) and VERSION.fullmatch(args[0])
          and (len(args) == 1 or IMAGE_RE.fullmatch(args[1]))):
        updater.bootstrap()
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
