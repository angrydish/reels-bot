"""GitHub runner: temporary SSH key, pinned host identity, secrets only via stdin."""
import ipaddress
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path


def configuration(env):
    names = ('VPS_HOST', 'VPS_USER', 'VPS_SSH_KEY', 'VPS_KNOWN_HOSTS', 'DEPLOY_IMAGE',
             'REGISTRY_ACTOR', 'REGISTRY_TOKEN')
    for name in names:
        if not env.get(name):
            raise ValueError(f'Missing setting: {name}')
    host, user, port = env['VPS_HOST'], env['VPS_USER'], env.get('VPS_PORT', '22')
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?', host):
            raise ValueError('Invalid VPS_HOST') from None
    if not re.fullmatch(r'[a-z_][a-z0-9_-]{0,31}', user):
        raise ValueError('Invalid VPS_USER')
    if not port.isascii() or not port.isdigit() or not 1 <= int(port) <= 65535:
        raise ValueError('Invalid VPS_PORT')
    if not re.fullmatch(r'ghcr\.io/angrydish/reels-bot@sha256:[0-9a-f]{64}', env['DEPLOY_IMAGE']):
        raise ValueError('Only a pinned reels-bot image may be deployed')
    if len(env['VPS_SSH_KEY']) > 16384 or len(env['VPS_KNOWN_HOSTS']) > 16384:
        raise ValueError('SSH settings are too large')
    return host, user, port


def dispatch(env=None, run=subprocess.run):
    env = os.environ if env is None else env
    host, user, port = configuration(env)
    payload = json.dumps({'image': env['DEPLOY_IMAGE'], 'actor': env['REGISTRY_ACTOR'],
                          'registry_token': env['REGISTRY_TOKEN']}).encode()
    with tempfile.TemporaryDirectory(prefix='reels-deploy-') as tmp:
        key, known = Path(tmp) / 'key', Path(tmp) / 'known_hosts'
        key.write_text(env['VPS_SSH_KEY'].rstrip() + '\n')
        known.write_text(env['VPS_KNOWN_HOSTS'].rstrip() + '\n')
        key.chmod(0o600)
        known.chmod(0o600)
        command = ['ssh', '-F', '/dev/null', '-T', '-x', '-i', str(key), '-p', port,
                   '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes', '-o', 'ForwardAgent=no',
                   '-o', 'ClearAllForwardings=yes', '-o', 'StrictHostKeyChecking=yes',
                   '-o', 'GlobalKnownHostsFile=/dev/null', '-o', f'UserKnownHostsFile={known}',
                   '-o', 'ConnectTimeout=15', '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=3',
                   f'{user}@{host}', 'sudo -n /usr/local/sbin/reels-bot-deploy']
        result = run(command, input=payload, timeout=1100, check=False)
        return result.returncode


if __name__ == '__main__':
    try:
        code = dispatch()
    except ValueError as exc:
        print(str(exc))
        code = 2
    except (OSError, subprocess.SubprocessError):
        print('SSH deployment failed; check connectivity, the pinned host key and server setup')
        code = 1
    raise SystemExit(code)
