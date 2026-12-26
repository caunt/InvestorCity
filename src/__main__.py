"""python -m investorcity: keeps Roblox in Investor City, with an HTTP API on port 8080 inside the container:
GET /status, GET /screenshot, POST /hunt?renters=6&workers=5&building=N (each optional; no building: every one),
DELETE /hunt, GET /leaderboard (the NET WORTH board at spawn, as read at the last join), POST /leaderboard (rejoin
for a fresh read; after a hunt)."""

import io
import logging
import os
import random
import re
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, Response

from .game import Game, StoppedError, TaskError, UnsafeError, disconnected, popup, screen_name
from .hunt import Hunter
from .screen import Ocr, Screen, find_all
from .vm import UnavailableError, Vnc, Windows, monitor

log = logging.getLogger("investorcity")

PLACE = 70476134485723
LINKS = ("roblox://experiences/start?placeId={}", "roblox://placeId={}")  # taken in turns while launches fail
BACKOFF = (0, 2, 5, 10, 20, 30)  # minutes before the next launch, by failed launches in a row
# Seconds Windows does not answer, and what QEMU's monitor is told then. It once hung for 2.5 days, every core spinning,
# and came back as their registers were read; a reset only much later, as an update may take a while.
CURES = ((300, "info registers -a"), (1800, "system_reset"))
OTHER_DEVICE = re.compile(r"another device|different device|already playing", re.IGNORECASE)


class Watchdog:
    """Every 15 s: Roblox running, in the game, popups closed. Disconnected: Reconnect, and a restart after 3 min.
    Another device took the account: Reconnect after a minute, or after an hour when kicked again right after. No
    game screen for 10 min: a restart. Windows frozen: CURES. Every ~10 min the income boost, Quests' rewards and an
    anti-idle click; a hunt once started. Each join first reads the NET WORTH board, while the camera is as the join
    left it."""

    def __init__(self, windows: Windows, game: Game) -> None:
        self.windows, self.game, self.hunter = windows, game, Hunter(game)
        self.state, self.error = "starting", ""
        self.attempts, self.failures = 0, 0
        now = time.monotonic()
        self.next_launch, self.next_tasks, self.seen_at = now, now, now
        self.lost_at: float | None = None  # disconnected since
        self.reconnect_at, self.reconnected_at = 0.0, -1e9  # another device has the account
        self.board: dict[str, Any] = {"read": None, "rows": []}
        self.down_at, self.cured = None, len(CURES)  # no cures before Windows first answered: it may be installing
        self.joined, self.rejoin = False, False  # joined: the board not read since; rejoin: for a fresh read

    def run(self) -> None:
        log.info("Watchdog started for place %d.", PLACE)
        while True:
            down = False
            try:
                self.tick()
                self.error = ""
            except (TaskError, StoppedError, UnsafeError, UnavailableError) as e:
                if str(e) != self.error:
                    log.info("%s", e)
                self.error, down = str(e), isinstance(e, UnavailableError)
            except Exception:
                log.exception("Unexpected error")
            self.cure(down)
            time.sleep(15)

    def cure(self, down: bool) -> None:
        if not down:
            self.down_at, self.cured = None, 0
            return
        self.down_at = self.down_at or time.monotonic()
        seconds = time.monotonic() - self.down_at
        if self.cured < len(CURES) and seconds > CURES[self.cured][0]:
            command, self.cured = CURES[self.cured][1], self.cured + 1
            log.info("Windows has not answered for %.0f min: QEMU's '%s'.", seconds / 60, command)
            with suppress(OSError):
                monitor(command)

    def set_state(self, state: str) -> None:
        if state != self.state:
            log.info("State: %s", state)
        self.state = state

    def tick(self) -> None:
        self.windows.ensure()
        if not self.windows.running():
            self.launch("Roblox is not running")
            return
        try:
            screen = self.game.read()
        except StoppedError:  # Roblox without a window: starting, or stuck in the background
            if time.monotonic() - self.seen_at > 120:
                self.restart("Roblox has no window")
            return
        except TaskError:  # another window in front
            screen = None
        if screen and disconnected(screen):
            self.disconnected(screen)
        elif screen and (screen_name(screen) != "Unknown" or popup(screen)):
            self.in_game(screen)
        elif time.monotonic() - self.seen_at > 600:
            self.restart("no game screen for 10 min")

    def launch(self, why: str) -> None:
        if (now := time.monotonic()) < self.next_launch:
            return
        self.attempts += 1
        self.seen_at, self.lost_at, self.joined = now, None, True
        self.set_state(f"launching ({why}; attempt {self.attempts})")
        self.windows.launch(LINKS[(self.attempts - 1) % 2].format(PLACE))

    def restart(self, why: str) -> None:
        self.set_state(f"restarting: {why}")
        self.windows.stop()
        self.next_launch = time.monotonic() + 60 * BACKOFF[min(self.attempts, len(BACKOFF) - 1)]

    def disconnected(self, screen: Screen) -> None:
        now, message = time.monotonic(), " ".join(b.text for b in screen.lines)[:200]
        if OTHER_DEVICE.search(message):
            if not self.reconnect_at:
                minutes = 60 if now - self.reconnected_at < 150 else 1
                self.reconnect_at = now + 60 * minutes
                self.set_state(f"another device has the account; reconnecting in {minutes} min")
            if now < self.reconnect_at:
                return
            self.reconnect_at, self.reconnected_at, self.lost_at = 0, now, now
        self.lost_at = self.lost_at or now
        reconnect = find_all(screen, "~^Reconnect$")
        if len(reconnect) != 1 or now - self.lost_at > 180:
            self.restart(f"disconnected: {message}")
            return
        self.set_state(f"disconnected, reconnecting: {message}")
        self.game.tap(screen, reconnect[0], "Reconnect")
        self.seen_at, self.joined = now, True

    def in_game(self, screen: Screen) -> None:
        now = time.monotonic()
        self.set_state("in game")
        self.seen_at, self.lost_at, self.reconnect_at, self.attempts = now, None, 0, 0
        self.game.clear_popups(screen)
        if self.joined:
            self.joined = False
            self.read_board()
        if self.rejoin:
            self.rejoin = False
            self.restart("rejoining for a fresh NET WORTH board read")
        elif self.hunter.job:
            self.hunter.run()
        elif now >= self.next_tasks:
            self.next_tasks = now + 600 + random.randint(0, 59)
            for task in (self.game.income_boost, self.game.quests, self.game.anti_idle):
                try:
                    task()
                    self.failures = 0
                except TaskError as e:
                    log.info("%s failed: %s", task.__name__, e)
                    self.failures += 1
            if self.failures >= 6:  # a frozen game fails every click
                self.failures = 0
                self.restart("in-game tasks keep failing")

    def read_board(self) -> None:
        try:
            rows = self.game.leaderboard()
        except TaskError as e:
            rows, why = [], str(e)
        else:
            why = "not in view anywhere around"
        if not rows:
            log.info("NET WORTH board not read: %s", why)
            return
        self.board = {"read": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "rows": rows}
        log.info("NET WORTH board: %d rows read, #1 %s.", len(rows), rows[0]["name"])


def api(dog: Watchdog) -> FastAPI:
    app = FastAPI(title="InvestorCity")

    @app.get("/status")
    def status() -> dict[str, Any]:
        return {"state": dog.state, "error": dog.error, "hunt": dog.hunter.job}

    @app.get("/screenshot")
    def screenshot() -> Response:
        png = io.BytesIO()
        dog.game.vnc.screenshot().save(png, "PNG")
        return Response(png.getvalue(), media_type="image/png")

    @app.get("/leaderboard")
    def leaderboard() -> dict[str, Any]:
        return dog.board

    @app.post("/leaderboard")
    def reread() -> None:
        dog.rejoin = True

    @app.post("/hunt")
    def hunt(renters: int = 6, workers: int = 5, building: int | None = None) -> dict[str, Any]:
        return dog.hunter.start(renters, workers, building)

    @app.delete("/hunt")
    def stop() -> None:
        dog.hunter.stop()

    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    logging.getLogger("paramiko").setLevel(logging.WARNING)
    ip = Path("/run/shm/qemu.ip")  # written by dockur
    host = ip.read_text().strip() if ip.exists() else "172.30.0.2"
    windows = Windows(host, os.environ.get("USERNAME") or "Docker", os.environ.get("PASSWORD") or "admin")
    dog = Watchdog(windows, Game(Vnc(), windows, Ocr()))
    server = {"host": "0.0.0.0", "port": 8080, "log_level": "warning"}  # noqa: S104 -- the port is not published
    threading.Thread(target=uvicorn.run, args=(api(dog),), kwargs=server, daemon=True).start()
    dog.run()


if __name__ == "__main__":
    main()
