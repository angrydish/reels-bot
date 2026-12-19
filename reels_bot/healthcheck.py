"""Cheap local readiness check: a live worker and a recent successful Telegram poll."""
import json
import math
import os
import time
from pathlib import Path

HEALTH_PATH = Path('/tmp/reels-bot-health.json')
MAX_AGE = 60


class HealthMarker:
    def __init__(self, path=HEALTH_PATH):
        self.path = Path(path)

    def clear(self):
        self.path.unlink(missing_ok=True)

    def mark(self):
        temporary = self.path.with_suffix('.tmp')
        temporary.write_text(json.dumps({'pid': os.getpid(), 'last_poll': time.monotonic()}))
        temporary.replace(self.path)

    def ready(self):
        try:
            if self.path.stat().st_size > 512:
                return False
            data = json.loads(self.path.read_text())
            pid = data['pid']
            age = time.monotonic() - float(data['last_poll'])
            if type(pid) is not int or pid <= 0 or not math.isfinite(age) or not 0 <= age <= MAX_AGE:
                return False
            os.kill(pid, 0)
            return True
        except (OSError, ValueError, TypeError, KeyError):
            return False


if __name__ == '__main__':
    raise SystemExit(0 if HealthMarker().ready() else 1)
