"""Check raw Git identities without printing private addresses in CI."""
import re
import subprocess
import sys

NOREPLY = re.compile(rb'(?:[^@\s<>]+@users\.noreply\.github\.com|noreply@github\.com)', re.I)


def main(revision):
    log = subprocess.check_output([
        'git', 'log', '-z', '--format=%h%x00%ae%x00%ce%x00%B', revision, '--',
    ])
    fields = iter(log.split(b'\0')[:-1])
    failed = False
    for sha, author, committer, message in zip(fields, fields, fields, fields, strict=True):
        coauthors = re.findall(rb'^Co-authored-by:[^\n]*?<([^<> \n]+)>', message, re.I | re.M)
        if not all(NOREPLY.fullmatch(addr) for addr in [author, committer, *coauthors]):
            print(f'{sha.decode()}: use a GitHub noreply address for all commit identities.')
            failed = True
    return int(failed)


if __name__ == '__main__':
    sys.exit(main(sys.argv[1]))
