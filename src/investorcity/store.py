"""State that must survive restarts, as small JSON files in the state directory (the VM volume)."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

WORKERS_REQUEST = "request-workers.json"
PAUSE = "pause.json"
SAFETY = "safety.json"
WORKERS_REPORT = "workers-report.txt"


def now() -> datetime:
    return datetime.now(UTC)


class Store:
    def __init__(self, directory: Path) -> None:
        self.dir = directory
        self.dir.mkdir(parents=True, exist_ok=True)

    def path(self, name: str) -> Path:
        return self.dir / name

    def read(self, name: str) -> dict[str, Any] | None:
        try:
            return json.loads(self.path(name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def write(self, name: str, data: dict[str, Any]) -> None:
        tmp = self.path(name + ".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, self.path(name))   # atomic: a reader never sees half a file

    def delete(self, name: str) -> None:
        self.path(name).unlink(missing_ok=True)

    def exists(self, name: str) -> bool:
        return self.path(name).exists()

    # In-game tasks paused while someone drives the game by hand. Ends by itself (at most an hour).
    def paused_until(self) -> datetime | None:
        data = self.read(PAUSE)
        if not data:
            return None
        try:
            until = datetime.fromisoformat(data["until"])
        except (KeyError, ValueError):
            return None
        return until if now() < until < now() + timedelta(minutes=61) else None

    def pause(self, minutes: float) -> datetime:
        until = now() + timedelta(minutes=min(60.0, max(0.0, minutes)))
        self.write(PAUSE, {"until": until.isoformat()})
        return until

    def resume(self) -> None:
        self.delete(PAUSE)

    # The Robux safety lock: kept across restarts, so a restart can't lift it early.
    def click_lock_until(self) -> datetime | None:
        data = self.read(SAFETY)
        try:
            until = datetime.fromisoformat(data["click_lock_until"]) if data else None
        except (KeyError, ValueError):
            return None
        return until if until and until > now() else None

    def lock_clicks(self, hours: float) -> datetime:
        until = now() + timedelta(hours=hours)
        self.write(SAFETY, {"click_lock_until": until.isoformat()})
        return until
