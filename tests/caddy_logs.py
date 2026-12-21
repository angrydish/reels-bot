"""Exercise the image's real log filters offline, including upstream errors."""
import json
import subprocess
import sys


def main(image):
    # Replace only the HTTPS listener and upstream; keep logging from the image.
    script = r'''
    set -eu
    sed -e '/^vidik\./,/^	header /c\:8080 {' \
        -e 's|reverse_proxy web:8000|header Set-Cookie "session=private-marker"\n respond /api/* "data" 206\n reverse_proxy 127.0.0.1:8081|' \
        /etc/caddy/Caddyfile > /tmp/Caddyfile
    caddy start --config /tmp/Caddyfile
    for path in api/posts/-96/media/0 bad; do
        wget -qO/dev/null -U testUA --header='Range: bytes=0-3' \
            --header='X-Telegram-Init-Data: private-marker' \
            --header='Cookie: session=private-marker' --header='Authorization: private-marker' \
            "http://127.0.0.1:8080/$path?secret=private-marker" || true
    done
    killall caddy
    '''
    result = subprocess.run(['docker', 'run', '--rm', '--network', 'none', image,
                             'sh', '-c', script], capture_output=True, text=True,
                            timeout=30, check=True)
    logs = result.stdout + result.stderr
    assert 'private-marker' not in logs, 'Sensitive request or response fields logged'
    records = [json.loads(line) for line in logs.splitlines() if line.startswith('{')]
    access = [row for row in records if row.get('logger') == 'http.log.access']
    assert [row['status'] for row in access] == [206, 502]
    media = access[0]
    assert media['request']['uri'] == '/api/posts/-96/media/0'
    assert media['request']['client_ip'] == '127.0.0.1'
    assert media['range'] == 'bytes=0-3' and media['user_agent'] == 'testUA'
    assert media['size'] == 4 and media['duration'] >= 0
    print('Caddy access logs and redaction: OK')


if __name__ == '__main__':
    main(sys.argv[1])
