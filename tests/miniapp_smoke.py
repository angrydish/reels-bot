"""Exercise a real paired deployment without registry, credentials or public ports."""
import json
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy.deploy import DeploymentError, IMAGE_SOURCE
from deploy.update import Updater


def main(image):
    prefix = 'vidik-test-' + uuid.uuid4().hex[:12]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name in ('data', 'secrets', 'tmp'):
            (root / name).mkdir()
        (root / '.env').touch(mode=0o600)
        settings = 'BOT_TOKEN=smoke-only\nVIDIK_CHAT_IDS=-101\nDUCKDNS_NAME=test\nVIDIK_ENABLED='
        (root / '.env').write_text(settings+'true\n')
        (root / 'secrets/duckdns').write_text('smoke-only')
        (root / 'secrets/duckdns').chmod(0o600)
        (root / 'data' / 'sentinel').write_text('preserved')
        # Distinct local IDs sharing all filesystem layers.
        tags = [prefix + ':' + name for name in ('bot','web','caddy','bad')]
        # Override the bot image's long startup grace period for the sandbox services.
        common = {'network_mode': 'none', 'init': True, 'command': ['sleep','300'], 'stop_grace_period': '1s',
                  'healthcheck': {'test': ['CMD','true'], 'interval': '500ms', 'retries': 2,
                                  'start_period': '1s', 'start_interval': '500ms'}}
        bot = dict(common, image='${BOT_IMAGE}', env_file='.env', environment={'VIDIK_ENABLED':'${VIDIK_ENABLED}'})
        server = ("from http.server import BaseHTTPRequestHandler,HTTPServer\n"
                  "assert open('/run/secrets/bot_token').read()=='smoke-only'\n"
                  "open('/data/write-test','w').close()\n"
                  "class Handler(BaseHTTPRequestHandler):\n"
                  " def do_GET(self):\n"
                  "  self.send_response(200);self.end_headers();self.wfile.write(b'{\"mode\":\"live\"}')\n"
                  "HTTPServer(('127.0.0.1',8000),Handler).serve_forever()")
        web = dict(common, image='${VIDIK_WEB_IMAGE:-' + image + '}', command=['python','-c',server],
                   volumes=[f'{root}/data:/data'], environment={'VIDIK_MODE':'live'},
                   user='65534:${VIDIK_DATA_GID:-65533}', secrets=['bot_token'], profiles=['miniapp'], read_only=True)
        caddy = dict(common, image='${VIDIK_CADDY_IMAGE:-' + image + '}', profiles=['miniapp'])
        (root / 'compose.prod.yaml').write_text(json.dumps({'services':{'bot':bot,'web':web,'caddy':caddy},
                'secrets':{'bot_token':{'file':'./.deployment/bot_token'}}}))

        class Sandbox(Updater):
            bad = True

            def pull(self, version, expected=None, *, component=''):
                part = component
                tag = {'':tags[0], 'web':tags[3 if self.bad else 1], 'caddy':tags[2]}[part]
                ref = image_id(tag)
                return ref, {'Id':ref, 'Os':'linux', 'Architecture':'amd64', 'Config':{'Labels':{
                    'io.vidik.component':part, 'io.vidik.version':'2.2.0',
                    'org.opencontainers.image.source':IMAGE_SOURCE,
                    'org.opencontainers.image.version':'2.2.0', 'org.opencontainers.image.revision':'a'*40}}}

            def compose(self, selected, *args):
                self.env['BOT_IMAGE'] = selected
                return self.docker('compose','--project-directory',str(root),'-p',prefix,
                                   '-f',str(root / 'compose.prod.yaml'),*args)

            def wait_ready(self, selected, **kwargs):
                super().wait_ready(selected, stable=1, timeout=30, **kwargs)

            def backup(self, previous):
                assert not self.miniapp.compose('ps','--quiet','web')
                return super().backup(previous)

        updater = Sandbox(root, sleep=lambda _: time.sleep(0.25))
        def image_id(ref):
            return updater.docker('image','inspect','--format','{{.Id}}',ref)

        def prepare():
            return updater.prepare_version('2.2.0')

        try:
            for tag in tags:
                # The bad image reports healthy but never starts the web listener.
                recipe = 'FROM ' + image + '\nLABEL test=' + tag + '\n'
                if tag == tags[3]:
                    recipe += 'ENTRYPOINT ["sh","-c","sleep 300"]\n'
                subprocess.run(['docker','build','--quiet','--network=none','-t',tag,'-'],
                               input=recipe,text=True,check=True)
            updater.compose(image,'up','-d','--pull','never','--wait')
            old = updater.enrolled().current
            assert not old
            try:
                updater.rollout(prepare, pulling=False)
            except DeploymentError as exc:
                assert 'previous image restored' in str(exc), exc
            else:
                raise AssertionError('The invalid web deployment should fail')
            assert updater.enrolled().current == old and updater.active()[1] == image_id(image)
            updater.bad = False
            updater.rollout(prepare, pulling=False)
            assert updater.enrolled().current == {'web':image_id(tags[1]),'caddy':image_id(tags[2])}
            (root / '.env').write_text(settings.replace('-101','-102')+'true\n')
            updater.rollout(prepare, pulling=False)
            assert updater.compose(image, 'exec','-T','bot','printenv','VIDIK_CHAT_IDS') == '-102'
            assert prepare() is None
            updater.rollout(updater.prepare_rollback, pulling=False)
            assert updater.enrolled().current == old and updater.active()[1] == image_id(image)
            updater.rollout(updater.prepare_rollback, pulling=False)
            (root / '.env').write_text(settings+'false\n')
            updater.rollout(prepare, pulling=False)
            assert not updater.enrolled().current
            (root / '.env').write_text(settings+'true\n')
            updater.rollout(prepare, pulling=False)
            assert updater.enrolled().current['web'] == image_id(tags[1])
            assert (root / 'data' / 'sentinel').read_text() == 'preserved'
            print('Combined deployment, failure recovery and offline rollback: OK')
        finally:
            updater.compose(image,'--profile','miniapp','down')
            subprocess.run(['docker','image','rm',*tags],capture_output=True)


if __name__ == '__main__':
    main(sys.argv[1])
