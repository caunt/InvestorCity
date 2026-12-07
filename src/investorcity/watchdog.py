"""The watchdog: keeps one Roblox client in the game, unattended.

  * Follows the newest Roblox Player log (through the desktop agent).
  * Disconnected and not back in a game within 3 min -> closes Roblox and starts the experience fresh, which picks any
    live server (clicking Retry can't recover when Roblox shuts a server down: it retries the dead server forever).
  * "Joined from another device" -> closes Roblox and reconnects after 1 min; kicked again within 1 min of
    reconnecting -> waits 1 hour.
  * Roblox not running, stuck joining, or its log silent for 15 min -> restart. Failed restarts back off
    (0, 2, 5, 10, 20, 30 min) so a Roblox outage is not hammered.
  * In-game tasks, each isolated (one failing never skips the next; 3 failures in a row -> Roblox restarted for a clean
    screen, at most once per task every 6 h, else that task rests an hour):
      after each join (25 s, 1 min, 2 min): clear popups;
      every ~10 min: clear popups, use ONE Income Boost from stock, an anti-idle right-click;
      a workers run / the endless hunt, when asked for (through the API).
"""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .config import Settings
from .errors import AgentError, AgentUnavailable, Interrupted, SafetyStop, WatchdogError
from .events import MIN_TIME, GameState, apply_events, now
from .game import Game, Window
from .store import WORKERS_REQUEST, Store
from .vm import Vm
from .workers import Workers

log = logging.getLogger("investorcity")


@dataclass
class Task:
    name: str
    on: str   # Joined, AntiIdle, IdleRetry
    run: Callable[[], None]
    when: Callable[[], bool] = lambda: True
    never_rest: bool = False   # the anti-idle click must never stop
    fails: int = 0
    rest_until: datetime = MIN_TIME
    reset_at: datetime = MIN_TIME


@dataclass
class Placement:
    """The Roblox window as it last was in game (written into Roblox's settings before a launch)."""

    max: bool
    x: int = 0
    y: int = 0
    w: int = 0
    h: int = 0


@dataclass
class Status:
    started: datetime = field(default_factory=now)
    last_loop: datetime | None = None
    vm: str = "starting"
    roblox_pid: int = 0
    last_error: str = ""


class Watchdog:
    def __init__(self, cfg: Settings, store: Store, vm: Vm) -> None:
        self.cfg, self.store, self.vm = cfg, store, vm
        self.st = GameState(next_anti_idle=now() + timedelta(minutes=cfg.anti_idle_min))
        self.game = Game(cfg, vm, store, self.st)
        self.game.in_game_check = self.assert_in_game
        self.workers = Workers(self.game, store, cfg)
        self.placement: Placement | None = None
        self.status = Status()
        self.relaunch_requested: str | None = None
        self._log_checked = 0.0
        self.tasks = [
            Task("Popups", "Joined", self.game.clear_popups_now),
            Task("Popups", "AntiIdle", self.game.clear_popups_now),
            Task("Income boost", "AntiIdle", self.game.income_boost, when=lambda: cfg.use_income_boosts and now() >= self.st.boost_empty_until),
            Task("Anti-idle", "AntiIdle", self.game.anti_idle, never_rest=True),
            Task("Anti-idle", "IdleRetry", self.game.anti_idle, never_rest=True),   # the click alone, again
        ]

    # ------------------------------------------------------------------ the Roblox log
    def _apply(self, lines: list[str], quiet: bool = False) -> None:
        apply_events(self.st, lines, retry_min=self.cfg.other_device_retry_min, recheck_sec=self.cfg.other_device_recheck_sec,
                     pause_min=self.cfg.other_device_pause_min, quiet=quiet)

    def read_log(self) -> None:
        d = self.vm.agent.request("log", path=self.st.log_path or "", pos=self.st.log_pos)
        if not d.get("path"):
            return
        if d["path"] != self.st.log_path:
            log.info("Following %s", d.get("name"))
        self.st.log_path, self.st.log_pos = d["path"], int(d.get("pos") or 0)
        if int(d.get("grown") or 0) > 0:
            self.st.grew(int(d["grown"]))
        if d.get("lines"):
            self._apply(list(d["lines"]))

    def assert_in_game(self) -> None:
        """Between screen reads of a task: if the game was left (kicked, disconnected, server shut down), the task stops
        right there and the main loop's reconnect rules take over. A pause asked for meanwhile stops it too."""
        if time.monotonic() - self._log_checked >= 3:
            self._log_checked = time.monotonic()
            self.read_log()
        if self.st.state != "InGame":
            raise Interrupted(f"the game is now {self.st.state}{f' ({self.st.reason})' if self.st.reason else ''}.")
        paused = self.store.paused_until()
        if paused:
            raise Interrupted(f"in-game tasks were paused (until {paused:%H:%M} UTC).")

    # ------------------------------------------------------------------ Roblox
    def processes(self) -> list[dict[str, Any]]:
        items = self.vm.agent.request("procs").get("items") or []
        return sorted(items, key=lambda p: not p.get("window"))

    def stop_roblox(self) -> None:
        self.vm.agent.request("stop")

    def remember_placement(self) -> None:
        """Roblox saves its window size only when it closes normally; the watchdog closes it by force. So the window's
        placement in game is remembered here (the watchdog never chooses a size: it keeps what the window had)."""
        try:
            win = Window.from_agent(self.vm.agent.request("window"))
        except (AgentError, AgentUnavailable):
            return
        if win is None or win.iconic:
            return   # minimized: keep the last one
        if win.zoomed:
            self.placement = Placement(True)
        elif win.right - win.left >= 300 and win.bottom - win.top >= 200:
            self.placement = Placement(False, win.left, win.top, win.right - win.left, win.bottom - win.top)

    def start_roblox(self, why: str) -> None:
        self.stop_roblox()
        try:
            pl = self.placement
            msg = self.vm.agent.request("settings", fps=self.cfg.roblox_fps_cap, quality=self.cfg.roblox_quality, volume=self.cfg.roblox_volume,
                                        placement=pl.__dict__ if pl else None).get("message")
            if msg:
                log.info(msg)
        except AgentError as e:
            log.info("Could not update Roblox settings: %s", e)
        self.st.attempt += 1
        self.st.last_growth = now()
        self.st.set("Launching", now())   # first: if the launch fails, the join timeout + backoff still apply
        # the documented deep link first; if launches keep failing, alternate with the older form
        forms = ("roblox://experiences/start?placeId={0}", "roblox://placeId={0}")
        uri = forms[(self.st.attempt - 1) % len(forms)].format(self.cfg.place_id)
        if self.st.attempt >= 4:
            log.info("WARNING: several launches in a row did not reach a game. Is Roblox logged in? A Roblox update may have changed its links or logs.")
        exe = self.vm.agent.request("launch", uri=uri).get("exe")
        log.info("Launching Roblox (attempt %d; %s): %s %s", self.st.attempt, why, exe, uri)

    def request_relaunch(self, why: str) -> None:
        self.stop_roblox()
        delay = self.cfg.backoff_min[min(self.st.attempt, len(self.cfg.backoff_min) - 1)]
        self.st.next_launch = now() + timedelta(minutes=delay)
        self.st.set("Waiting", now(), why)
        if delay > 0:
            log.info("Next launch in %g min.", delay)

    # ------------------------------------------------------------------ in-game tasks
    def run_tasks(self, on: str) -> None:
        paused = self.store.paused_until()
        if paused:
            log.info("In-game tasks paused (until %s UTC); skipping this round.", f"{paused:%H:%M}")
            return
        for task in [t for t in self.tasks if t.on == on]:
            if self.st.state != "InGame":
                log.info("In-game tasks stopped: the game is now %s.", self.st.state)
                return
            if now() < task.rest_until or not task.when():
                continue
            try:
                task.run()
                task.fails = 0
            except Interrupted as e:
                log.info("In-game tasks stopped: %s", str(e).removeprefix("INTERRUPTED: "))
                return
            except SafetyStop as e:
                log.info("%s: %s", task.name, e)   # not counted: clicks are already locked
            except WatchdogError as e:
                log.info("%s: %s", task.name, e)
                task.fails += 1
                if task.fails >= 3 and not task.never_rest:
                    task.fails = 0
                    if now() - task.reset_at >= timedelta(hours=6):
                        task.reset_at = now()
                        log.info("%s failed 3 times in a row; restarting Roblox to get a clean screen.", task.name)
                        self.request_relaunch(f"{task.name} kept failing")
                        return
                    task.rest_until = now() + timedelta(hours=1)
                    log.info("%s failed 3 times in a row again after a restart; resting for an hour.", task.name)

    # ------------------------------------------------------------------ the loop
    def connect(self) -> None:
        """Waits for Windows and the desktop agent (minutes, while a fresh Windows installs)."""
        said = 0.0
        while True:
            try:
                self.vm.agent.ensure()
                self.status.vm = "ready"
                return
            except WatchdogError as e:
                self.status.vm = f"waiting: {e}"
                if time.monotonic() - said > 600:
                    log.info("Waiting for Windows / the desktop agent: %s", e)
                    said = time.monotonic()
                time.sleep(15)

    def initialize(self) -> None:
        d = self.vm.agent.request("logtail")
        if d.get("path"):
            self._apply(list(d.get("lines") or []), quiet=True)
            self.st.log_path, self.st.log_pos = d["path"], int(d.get("length") or 0)
            log.info("Current Roblox log %s: last state %s since %s UTC %s", d.get("name"), self.st.state, f"{self.st.since:%Y-%m-%d %H:%M}", self.st.reason)

    def run(self) -> None:
        log.info("Watchdog started (place %d).", self.cfg.place_id)
        self.connect()
        self.initialize()
        while True:
            self.status.last_loop = now()
            try:
                self.tick()
                self.status.last_error = ""
            except (AgentUnavailable, AgentError) as e:
                self.status.last_error = str(e)
                log.info("ERROR: %s", e)
                self.connect()   # Windows restarted, agent died: wait for it, then carry on
            except Exception as e:   # one bad round must not end the watchdog
                self.status.last_error = str(e)
                log.exception("ERROR: %s", e)
            time.sleep(self.cfg.poll_seconds)

    def tick(self) -> None:
        self.read_log()
        t = now()
        procs = self.processes()
        proc = procs[0] if procs else None
        self.status.roblox_pid = int(proc["pid"]) if proc else 0
        st = self.st
        elapsed = (t - st.since).total_seconds() / 60
        silent = (t - st.last_growth).total_seconds() / 60 > self.cfg.log_silence_min
        if st.state == "InGame" and proc:
            self.remember_placement()
        if self.relaunch_requested:
            why, self.relaunch_requested = self.relaunch_requested, None
            self.start_roblox(why)
            return
        match st.state:
            case "Paused":
                if t < st.pause_until:
                    if proc:
                        log.info("Another device is using the account. Roblox closed until %s UTC.", f"{st.pause_until:%H:%M}")
                        self.stop_roblox()
                else:
                    self.start_roblox("pause over")
            case "Waiting":
                if t >= st.next_launch:
                    self.start_roblox(st.reason)
            case "Launching":
                if elapsed > self.cfg.join_timeout_min:
                    self.request_relaunch(f"no game joined within {self.cfg.join_timeout_min:g} min of launch")
            case "Joining":
                if not proc:
                    self.request_relaunch("Roblox closed while joining")
                elif elapsed > self.cfg.join_timeout_min:
                    if st.recent_log_bytes(self.cfg.join_timeout_min) >= 150 * 1024:
                        # logging at in-game volume but no "Connection accepted": Roblox probably reworded its log
                        log.info('WARNING: no "Connection accepted" line, but Roblox is logging like it is in a game. Treating it as in game.')
                        st.assumed = True
                        st.set("InGame", t, "assumed from log activity")
                    else:
                        self.request_relaunch(f"join did not complete within {self.cfg.join_timeout_min:g} min")
            case "Disconnected":
                if not proc:
                    self.request_relaunch(f"Roblox closed after disconnect: {st.reason}")
                elif elapsed > self.cfg.reconnect_grace_min:
                    self.request_relaunch(f"disconnected: {st.reason}")
            case "InGame":
                if not proc:
                    self.request_relaunch("Roblox closed or crashed")
                elif silent:
                    self.request_relaunch(f"Roblox log silent for {self.cfg.log_silence_min:g} min (hung?)")
                elif st.assumed and elapsed > 10 and st.recent_log_bytes(10) < 50 * 1024:
                    self.request_relaunch("log activity dropped to error-screen level")
                elif self.cfg.anti_idle_min > 0 and t >= st.next_anti_idle:
                    self.run_tasks("AntiIdle")   # popups, one Income Boost, the anti-idle click
                    st.next_anti_idle = now() + timedelta(minutes=self.cfg.anti_idle_min, seconds=random.randint(0, 59))
                elif st.idle_retry_at and t >= st.idle_retry_at:
                    st.idle_retry_at = None
                    self.run_tasks("IdleRetry")   # the anti-idle click alone (the tick found no clear spot)
                elif st.collect_due and t >= st.collect_due[0]:
                    st.collect_due.pop(0)
                    self.run_tasks("Joined")   # popups (Offline Earnings) after joining
                elif self.store.exists(WORKERS_REQUEST) and not self.store.paused_until():
                    # last in line, so the tasks above still get their turn between the calls of the endless hunt
                    self.workers.handle()
                    if not self.store.exists(WORKERS_REQUEST):
                        st.next_anti_idle = now()   # a run ended: anti-idle tick right after
            case _:
                if not proc:
                    self.request_relaunch("Roblox not running")
                elif elapsed > self.cfg.join_timeout_min:
                    self.request_relaunch("Roblox running but not in a game")

    # ------------------------------------------------------------------ for the API
    def snapshot(self) -> dict[str, Any]:
        st = self.st
        req = self.store.read(WORKERS_REQUEST)
        paused = self.store.paused_until()
        lock = self.store.click_lock_until()
        return {
            "state": st.state, "since": st.since.isoformat(), "reason": st.reason, "attempt": st.attempt,
            "vm": self.status.vm, "roblox_pid": self.status.roblox_pid, "log": st.log_path,
            "last_loop": self.status.last_loop.isoformat() if self.status.last_loop else None,
            "last_error": self.status.last_error,
            "tasks_paused_until": paused.isoformat() if paused else None,
            "clicks_locked_until": lock.isoformat() if lock else None,
            "next_anti_idle": st.next_anti_idle.isoformat(),
            "placement": self.placement.__dict__ if self.placement else None,
            "workers": req,
        }
