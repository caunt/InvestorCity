"""Roblox's log as events, and the game state they drive. No I/O here: the watchdog feeds lines in."""

from __future__ import annotations

import logging
import re
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

log = logging.getLogger("investorcity")

MIN_TIME = datetime.min.replace(tzinfo=UTC)

# Each successful join logs "Connection accepted" within ~2 s of "! Joining game".
EVENT_RX = re.compile(
    r"^(?P<ts>\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z).*?"
    r"(?:(?P<join>! Joining game)|(?P<ok>Connection accepted from)|"
    r"Client has been disconnected with reason: ?(?P<reason>.*)|(?P<code>Disconnect code: \d+))"
)
OTHER_DEVICE_RX = re.compile(r"another device|different device|already playing", re.I)


def now() -> datetime:
    return datetime.now(UTC)


@dataclass
class GameState:
    state: str = "Unknown"   # Unknown, Launching, Joining, InGame, Disconnected, Paused, Waiting
    since: datetime = field(default_factory=now)
    reason: str = ""
    attempt: int = 0
    next_launch: datetime = MIN_TIME
    pause_until: datetime = MIN_TIME
    last_growth: datetime = field(default_factory=now)
    next_anti_idle: datetime = field(default_factory=now)
    log_path: str | None = None
    log_pos: int = 0
    growth: deque[tuple[datetime, int]] = field(default_factory=deque)
    assumed: bool = False
    kick_retry: bool = False
    kick_retry_at: datetime = MIN_TIME
    connected_at: datetime = MIN_TIME
    collect_due: list[datetime] = field(default_factory=list)
    boost_empty_until: datetime = MIN_TIME
    idle_retry_at: datetime | None = None   # the anti-idle click found no clear spot: try it alone again then

    def set(self, state: str, since: datetime, reason: str = "", quiet: bool = False) -> None:
        if not quiet and (self.state != state or self.reason != reason):
            log.info("State: %s%s", state, f" ({reason})" if reason else "")
        self.state, self.since, self.reason = state, since, reason

    def recent_log_bytes(self, minutes: float) -> int:
        """Bytes the Roblox log grew by in the last minutes. In a game it writes ~40 KB/min, on an error screen < 1 KB."""
        cut = now() - timedelta(minutes=minutes)
        return sum(n for t, n in self.growth if t >= cut)

    def grew(self, n: int) -> None:
        t = now()
        self.last_growth = t
        self.growth.append((t, n))
        while self.growth and self.growth[0][0] < t - timedelta(minutes=15):
            self.growth.popleft()


def apply_events(st: GameState, lines: list[str], *, retry_min: float, recheck_sec: float, pause_min: float, quiet: bool = False) -> None:
    for line in lines:
        m = EVENT_RX.match(line)
        if not m:
            continue
        ts = datetime.fromisoformat(m["ts"].replace("Z", "+00:00"))
        t = now()
        if ts > t + timedelta(minutes=2):
            ts = t   # a line written before the VM's clock was set back
        if m["join"]:
            st.set("Joining", ts, quiet=quiet)
        elif m["ok"]:
            st.attempt, st.assumed, st.connected_at = 0, False, ts
            st.collect_due = [t + timedelta(seconds=s) for s in (25, 60, 120)]   # the Offline Earnings popup comes after joining
            st.set("InGame", ts, quiet=quiet)
        elif m["reason"] is not None and OTHER_DEVICE_RX.search(m["reason"]):
            if st.state == "Paused":
                continue   # each kick is logged twice; act on the first line
            # kicked again right after the short retry reconnected (or the retry never got in): long pause
            again = st.kick_retry and (st.connected_at < st.kick_retry_at or (ts - st.connected_at).total_seconds() <= recheck_sec)
            if again:
                st.kick_retry = False
                st.pause_until = ts + timedelta(minutes=pause_min)
                st.set("Paused", ts, f"another device again right after reconnecting; waiting {pause_min:g} min", quiet)
            else:
                st.kick_retry, st.kick_retry_at = True, ts
                st.pause_until = ts + timedelta(minutes=retry_min)
                st.set("Paused", ts, f"account joined from another device; retrying in {retry_min:g} min", quiet)
        elif st.state not in ("Paused", "Disconnected"):
            why = m["reason"].strip() if m["reason"] is not None else m["code"]
            st.set("Disconnected", ts, why, quiet)
