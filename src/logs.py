"""The watchdog's log: a size-capped file in the VM volume, the container's output, and the last lines for the API."""

from __future__ import annotations

import collections
import logging
import logging.handlers
import sys
import time
from pathlib import Path

log = logging.getLogger("investorcity")
RECENT: collections.deque[str] = collections.deque(maxlen=5000)


class _Recent(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        RECENT.append(self.format(record))


def setup(state_dir: Path) -> None:
    fmt = logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S")
    fmt.converter = time.gmtime   # all times in UTC
    state_dir.mkdir(parents=True, exist_ok=True)
    # 5 MB + one older file: a month of hunting is still in there, and the hunt's running totals are on every round anyway
    handlers: list[logging.Handler] = [
        logging.handlers.RotatingFileHandler(state_dir / "watchdog.log", maxBytes=5 * 1024 * 1024, backupCount=1, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
        _Recent(),
    ]
    for h in handlers:
        h.setFormatter(fmt)
        log.addHandler(h)
    log.setLevel(logging.INFO)
    log.propagate = False
