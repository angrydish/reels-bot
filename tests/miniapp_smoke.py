"""Exercise a real paired deployment without registry, credentials or public ports."""
import json
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy.deploy import DeploymentError
from deploy.update import MiniApp, Updater


def main(image):
    prefix = 'vidik-test-' + uuid.uuid4().hex[:12]
    MiniApp.project = prefix + '-web'
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        app = root / 'app'
        for name in ('app', 'data', 'secrets', 'tmp'):
            (root / name).mkdir()
        for path in (root, app):
            (path / '.env').touch(mode=0o600)
        (root / 'miniapp.path').write_text(str(app))
        (root / 'data' / 'sentinel').write_text('preserved')
        # Distinct local IDs sharing all filesystem layers.
        tags = [prefix + ':' + name for name in ('bot','web','caddy','bad')]
        common = {'network_mode': 'none', 'command': ['sleep','300'], 'stop_grace_period': '1s',
                  'healthcheck': {'test': ['CMD','true'], 'interval': '1s', 'retries': 2}}
        bot = dict(common, image='${BOT_IMAGE}')
        (root / 'compose.prod.yaml').write_text(json.dumps({'services':{'bot':bot}}))
        server = ("from http.server import BaseHTTPRequestHandler,HTTPServer\n"
                  "class Handler(BaseHTTPRequestHandler):\n"
                  " def do_GET(self):\n"
                  "  self.send_response(200);self.end_headers();self.wfile.write(b'{\"mode\":\"live\"}')\n"
                  "HTTPServer(('127.0.0.1',8000),Handler).serve_forever()")
        web = dict(common, image='${VIDIK_WEB_IMAGE:-' + image + '}', command=['python','-c',server],
                   volumes=[f'{root}/data:/data'], environment={'VIDIK_MODE':'live'})
        caddy = dict(common, image='${VIDIK_CADDY_IMAGE:-' + image + '}')
        (app / 'compose.preview.yaml').write_text(json.dumps({'services':{'web':web,'caddy':caddy}}))
        (app / 'compose.live.yaml').write_text('services: {}\n')

        class Sandbox(Updater):
            def compose(self, selected, *args):
                self.env['BOT_IMAGE'] = selected
                return self.docker('compose','--project-directory',str(root),'-p',prefix,
                                   '-f',str(root / 'compose.prod.yaml'),*args)

            def wait_ready(self, selected, **kwargs):
                super().wait_ready(selected, stable=1, timeout=30, **kwargs)

            def backup(self, previous):
                assert not self.miniapp.compose('ps','--quiet','web')
                return super().backup(previous)

        updater = Sandbox(root)
        def image_id(ref):
            return updater.docker('image','inspect','--format','{{.Id}}',ref)

        def prepare(bad=False):
            updater.miniapp = updater.enrolled()
            updater.miniapp.target = {'web':image_id(tags[3 if bad else 1]), 'caddy':image_id(tags[2])}
            return image_id(tags[0])

        def app_compose(*args):
            return updater.docker('compose','--project-directory',str(app),'-p',MiniApp.project,
                                  '-f',str(app / 'compose.preview.yaml'), *args)
        try:
            for tag in tags:
                # The bad image reports healthy but never starts the web listener.
                recipe = 'FROM ' + image + '\nLABEL test=' + tag + '\n'
                if tag == tags[3]:
                    recipe += 'ENTRYPOINT ["sh","-c","sleep 300"]\n'
                subprocess.run(['docker','build','--quiet','--network=none','-t',tag,'-'],
                               input=recipe,text=True,check=True)
            updater.compose(image,'up','-d','--pull','never','--wait')
            app_compose('up','-d','--pull','never','--wait')
            old = updater.enrolled().current
            try:
                updater.rollout(lambda: prepare(True), pulling=False)
            except DeploymentError as exc:
                assert 'previous image restored' in str(exc), exc
            else:
                raise AssertionError('The invalid web deployment should fail')
            assert updater.enrolled().current == old and updater.active()[1] == image_id(image)
            updater.rollout(prepare, pulling=False)
            assert updater.enrolled().current == {'web':image_id(tags[1]),'caddy':image_id(tags[2])}
            updater.rollout(updater.prepare_rollback, pulling=False)
            assert updater.enrolled().current == old and updater.active()[1] == image_id(image)
            assert (root / 'data' / 'sentinel').read_text() == 'preserved'
            print('Combined deployment, failure recovery and offline rollback: OK')
        finally:
            app_compose('down')
            updater.compose(image,'down')
            subprocess.run(['docker','image','rm',*tags],capture_output=True)


if __name__ == '__main__':
    main(sys.argv[1])
