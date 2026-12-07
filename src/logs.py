"""Logging to the container's output, and the recent lines in memory for the API. Nothing is written to disk."""

import logging
import sys
import time
from collections import deque

log = logging.getLogger("investorcity")
recent: deque[str] = deque(maxlen=10_000)


class _Recent(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        recent.append(self.format(record))


def setup() -> None:
    formatter = logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S")
    formatter.converter = time.gmtime
    for handler in (logging.StreamHandler(sys.stdout), _Recent()):
        handler.setFormatter(formatter)
        log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False
