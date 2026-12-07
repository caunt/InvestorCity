"""Keeps one Roblox client in the game.

Follows Roblox's log through the desktop agent. Disconnected and not back within 3 min: Roblox restarts and joins any
live server (Retry can't recover a server Roblox shut down). Another device took the account: reconnect after a
minute, or after an hour if it happens again right away. Not running, stuck joining, or silent for 15 min: restart,
backing off 0-30 min between failed launches. In the game: popups after joining; every ~10 min popups, an income
boost and an anti-idle click; and a workers run when one is asked for.
"""

import random
import re
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from .config import Settings
from .errors import AgentError, SafetyStopError, TaskInterruptedError, WatchdogError
from .game import Game, now
from .logs import log
from .vm import Agent
from .workers import Hunter

EVENT = re.compile(
    r"^(?P<time>\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z).*?"
    r"(?:(?P<join>! Joining game)|(?P<joined>Connection accepted from)"
    r"|Client has been disconnected with reason: ?(?P<reason>.*)|(?P<code>Disconnect code: \d+))"
)
OTHER_DEVICE = re.compile(r"another device|different device|already playing", re.IGNORECASE)
NEVER = datetime.min.replace(tzinfo=UTC)


@dataclass
class Task:
    name: str
    run: Callable[[], None]
    when: Callable[[], bool] = lambda: True
    fails: int = 0
    rest_until: datetime = NEVER
    restarted_at: datetime = NEVER


@dataclass
class State:
    name: str = "Unknown"  # Launching, Joining, InGame, Disconnected, Paused, Waiting
    since: datetime = field(default_factory=now)
    reason: str = ""
    attempts: int = 0
    next_launch: datetime = NEVER
    paused_until: datetime = NEVER
    kicked_at: datetime | None = None
    joined_at: datetime = NEVER
    log_path: str = ""
    log_pos: int = 0
    growth: deque[tuple[datetime, int]] = field(default_factory=deque)
    last_growth: datetime = field(default_factory=now)
    popups_due: list[datetime] = field(default_factory=list)
    next_tick: datetime = NEVER
    assumed: bool = False

    def set(self, name: str, reason: str = "", since: datetime | None = None, quiet: bool = False) -> None:
        if not quiet and (name, reason) != (self.name, self.reason):
            log.info("State: %s%s", name, f" ({reason})" if reason else "")
        self.name, self.reason, self.since = name, reason, since or now()

    def log_bytes(self, minutes: float) -> int:
        """In a game Roblox logs ~40 KB a minute, on an error screen under 1 KB."""
        return sum(n for t, n in self.growth if t >= now() - timedelta(minutes=minutes))


class Watchdog:
    def __init__(self, cfg: Settings, agent: Agent, game: Game) -> None:
        self.cfg, self.agent, self.game = cfg, agent, game
        self.state = State(next_tick=now() + timedelta(minutes=cfg.anti_idle_min))
        self.hunter = Hunter(game)
        self.tasks_paused_until: datetime | None = None
        self.placement: dict[str, Any] | None = None
        self.relaunch: str | None = None
        self._log_read = 0.0
        game.check_in_game = self.check_in_game
        popups = Task("popups", game.clear_popups_now)
        self.tasks = {
            "joined": [popups],
            "tick": [
                popups,
                Task(
                    "income boost", game.income_boost, lambda: cfg.use_income_boosts and now() >= game.boost_empty_until
                ),
                Task("anti-idle", game.anti_idle),
            ],
            "idle": [Task("anti-idle", game.anti_idle)],
        }

    # ------------------------------------------------------------------ Roblox's log
    def apply(self, lines: list[str], quiet: bool = False) -> None:
        st, cfg = self.state, self.cfg
        for line in lines:
            event = EVENT.match(line)
            if not event:
                continue
            at = min(datetime.fromisoformat(event["time"].replace("Z", "+00:00")), now())
            if event["join"]:
                st.set("Joining", since=at, quiet=quiet)
            elif event["joined"]:
                st.attempts, st.assumed, st.joined_at = 0, False, at
                st.popups_due = [
                    now() + timedelta(seconds=s) for s in (25, 60, 120)
                ]  # Offline Earnings comes after joining
                st.set("InGame", since=at, quiet=quiet)
            elif event["reason"] is not None and OTHER_DEVICE.search(event["reason"]):
                if st.name == "Paused":
                    continue  # each kick is logged twice
                again = st.kicked_at and (
                    st.joined_at < st.kicked_at or (at - st.joined_at).total_seconds() <= cfg.other_device_recheck_sec
                )
                wait = cfg.other_device_pause_min if again else cfg.other_device_retry_min
                st.kicked_at = None if again else at
                st.paused_until = at + timedelta(minutes=wait)
                st.set("Paused", f"another device has the account; back in {wait:g} min", at, quiet)
            elif st.name not in {"Paused", "Disconnected"}:
                st.set(
                    "Disconnected", (event["code"] if event["reason"] is None else event["reason"]).strip(), at, quiet
                )

    def read_log(self) -> None:
        entry = self.agent("log", path=self.state.log_path, pos=self.state.log_pos)
        if not entry.get("path"):
            return
        if entry["path"] != self.state.log_path:
            log.info("Following %s", entry["name"])
        self.state.log_path, self.state.log_pos = entry["path"], entry["pos"]
        if entry["grown"]:
            self.state.last_growth = now()
            self.state.growth.append((now(), entry["grown"]))
            while self.state.growth[0][0] < now() - timedelta(minutes=self.cfg.log_silence_min):
                self.state.growth.popleft()
        self.apply(entry["lines"])

    def check_in_game(self) -> None:
        """Between a task's reads: leaving the game or a pause stops the task at once."""
        if time.monotonic() - self._log_read >= 3:
            self._log_read = time.monotonic()
            self.read_log()
        if self.state.name != "InGame":
            raise TaskInterruptedError(f"the game is now {self.state.name}")
        if self.tasks_paused_until and self.tasks_paused_until > now():
            raise TaskInterruptedError("in-game tasks were paused")

    # ------------------------------------------------------------------ Roblox
    def launch(self, why: str) -> None:
        self.agent("stop")
        settings = self.agent("settings", **self.cfg.roblox, placement=self.placement).get("message")
        if settings:
            log.info(settings)
        self.state.attempts += 1
        self.state.growth.clear()
        self.state.last_growth = now()
        self.state.set("Launching")
        link = ("roblox://experiences/start?placeId={}", "roblox://placeId={}")[
            (self.state.attempts - 1) % 2
        ]  # alternate if failing
        if self.state.attempts >= 4:
            log.info("WARNING: launches keep failing. Is Roblox signed in?")
        log.info("Launching Roblox (attempt %d; %s).", self.state.attempts, why)
        self.agent("launch", uri=link.format(self.cfg.place_id))

    def restart(self, why: str) -> None:
        self.agent("stop")
        delay = self.cfg.backoff_min[min(self.state.attempts, len(self.cfg.backoff_min) - 1)]
        self.state.next_launch = now() + timedelta(minutes=delay)
        self.state.set("Waiting", why)

    def remember_window(self) -> None:
        """Roblox saves its window size only when closed normally: keep it for the next launch."""
        window = self.agent("window")
        if window.get("found") and not window["iconic"]:
            width, height = window["right"] - window["left"], window["bottom"] - window["top"]
            self.placement = {"max": window["zoomed"], "x": window["left"], "y": window["top"], "w": width, "h": height}

    # ------------------------------------------------------------------ in-game tasks
    def run_tasks(self, when: str) -> None:
        """Each task on its own: one failing never skips the next. Three failures in a row restart Roblox for a clean
        screen (at most every 6 h per task), else the task rests an hour."""
        if self.tasks_paused_until and self.tasks_paused_until > now():
            return
        for task in self.tasks[when]:
            if self.state.name != "InGame":
                return
            if now() < task.rest_until or not task.when():
                continue
            try:
                task.run()
                task.fails = 0
            except TaskInterruptedError as e:
                log.info("Tasks stopped: %s", e)
                return
            except SafetyStopError as e:
                log.info("%s: %s", task.name, e)
            except WatchdogError as e:
                log.info("%s failed: %s", task.name, e)
                task.fails += 1
                if task.fails >= 3 and task.name != "anti-idle":
                    task.fails = 0
                    if now() - task.restarted_at >= timedelta(hours=6):
                        task.restarted_at = now()
                        self.restart(f"{task.name} kept failing")
                        return
                    task.rest_until = now() + timedelta(hours=1)

    # ------------------------------------------------------------------ the loop
    def connect(self) -> None:
        while True:
            try:
                self.agent.ensure()
            except WatchdogError as e:
                log.info("Waiting for Windows: %s", e)
                time.sleep(30)
            else:
                return

    def run(self) -> None:
        log.info("Watchdog started for place %d.", self.cfg.place_id)
        self.connect()
        tail = self.agent("logtail")
        if tail.get("path"):
            self.apply(tail["lines"], quiet=True)
            self.state.log_path, self.state.log_pos = tail["path"], tail["length"]
            log.info("Roblox log %s: %s since %s.", tail["name"], self.state.name, f"{self.state.since:%Y-%m-%d %H:%M}")
        while True:
            try:
                self.tick()
            except AgentError as e:
                log.info("ERROR: %s", e)
                self.connect()
            except Exception:
                log.exception("ERROR")
            time.sleep(self.cfg.poll_seconds)

    def tick(self) -> None:
        self.read_log()
        st, cfg, t = self.state, self.cfg, now()
        running = self.agent("running")["count"] > 0
        minutes = (t - st.since).total_seconds() / 60
        if self.relaunch:
            why, self.relaunch = self.relaunch, None
            self.launch(why)
        elif st.name == "Paused":
            if t >= st.paused_until:
                self.launch("pause over")
            elif running:
                self.agent("stop")
        elif st.name == "Waiting":
            if t >= st.next_launch:
                self.launch(st.reason)
        elif st.name == "Launching":
            if minutes > cfg.join_timeout_min:
                self.restart("no game joined after launch")
        elif st.name == "Joining":
            if not running:
                self.restart("Roblox closed while joining")
            elif minutes > cfg.join_timeout_min and st.log_bytes(cfg.join_timeout_min) >= 150_000:
                st.assumed = True  # logging like a game, but no "Connection accepted": Roblox reworded its log
                st.set("InGame", "assumed from log volume")
            elif minutes > cfg.join_timeout_min:
                self.restart("joining did not finish")
        elif st.name == "Disconnected":
            if not running or minutes > cfg.reconnect_grace_min:
                self.restart(f"disconnected: {st.reason}")
        elif st.name == "InGame":
            self.in_game(running, minutes)
        elif not running or minutes > cfg.join_timeout_min:
            self.restart("Roblox not in a game")

    def in_game(self, running: bool, minutes: float) -> None:
        st, t = self.state, now()
        if not running:
            self.restart("Roblox closed")
        elif t - st.last_growth > timedelta(minutes=self.cfg.log_silence_min):
            self.restart("Roblox's log went silent (hung?)")
        elif st.assumed and minutes > 10 and st.log_bytes(10) < 50_000:
            self.restart("log activity at error-screen level")
        else:
            self.remember_window()
            if self.cfg.anti_idle_min and t >= st.next_tick:
                self.run_tasks("tick")
                st.next_tick = now() + timedelta(minutes=self.cfg.anti_idle_min, seconds=random.randint(0, 59))
            elif self.game.idle_retry_at and t >= self.game.idle_retry_at:
                self.run_tasks("idle")
            elif st.popups_due and t >= st.popups_due[0]:
                st.popups_due.pop(0)
                self.run_tasks("joined")
            elif self.hunter.due() and not (self.tasks_paused_until and self.tasks_paused_until > t):
                self.hunter.step()  # last, so the tasks above get their turn between buildings
