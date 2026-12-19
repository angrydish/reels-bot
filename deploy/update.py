"""Operator CLI for an existing production Compose installation."""
import json
import re
import signal
import sys

from .deploy import (Deployer, DeploymentError, IMAGE_ID_RE, IMAGE_RE, IMAGE_REPOSITORY,
                     IMAGE_SOURCE, log)

VERSION = re.compile(r'(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*)){2}', re.ASCII)


class Updater(Deployer):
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
        log('Rollback: ' + (self.previous(current) or 'no matching local record'))

    def prepare_version(self, version, expected=None):
        _, current = self.active()
        tag = IMAGE_REPOSITORY + ':v' + version
        manifest = self.docker('buildx', 'imagetools', 'inspect', tag, '--format', '{{json .Manifest}}')
        image = IMAGE_REPOSITORY + '@' + json.loads(manifest)['digest']
        if not IMAGE_RE.fullmatch(image) or (expected and image != expected):
            raise DeploymentError('Unexpected registry digest')
        log('Pulling ' + image)
        self.docker('pull', image, timeout=600)
        info = json.loads(self.docker('image', 'inspect', image))[0]
        labels = info['Config'].get('Labels') or {}
        if (info['Os'] != 'linux' or info['Architecture'] != 'amd64'
                or labels.get('org.opencontainers.image.source') != IMAGE_SOURCE
                or labels.get('org.opencontainers.image.version') != version
                or not re.fullmatch('[a-f0-9]{40}', labels.get('org.opencontainers.image.revision', ''))):
            raise DeploymentError('Unexpected image platform, source, version or revision')
        if info['Id'] == current:
            log('Already installed; keeping the rollback image')
            self.status()
            return None
        return image

    def prepare_rollback(self):
        _, current = self.active()
        old = self.previous(current)
        if not old:
            raise DeploymentError('No verified local rollback for the current container')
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
