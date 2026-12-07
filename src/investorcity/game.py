"""The game, as the watchdog sees and drives it: screen reads (QEMU screenshot -> RapidOCR), clicks that are proved by
their effect, Robux safety, the game's screens and the routes between them, popups, the income boost and anti-idle.

Everything is found by its TEXT: no positions are hardcoded, so window size and position don't matter.
"""

from __future__ import annotations

import json
import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
from PIL import Image

from .config import Settings
from .errors import Interrupted, SafetyStop, TaskFailed, WatchdogError
from .events import GameState, now
from .safety import assert_safe_click, gift_dialog, purchase_prompt
from .screen import Box, Relation, Screen, find, find_all, has, point_box
from .store import Store
from .text import ocr_count

if TYPE_CHECKING:
    from .ocr import Ocr
    from .vm import Vm

log = logging.getLogger("investorcity")

KEY_ESC = (0x1B, 0x01)
KEY_PERIOD = (0xBE, 0x34)   # "." toggles the emote wheel
KEY_TAB = (0x09, 0x0F)      # Tab shows / hides Roblox's player list


@dataclass
class Window:
    left: int
    top: int
    right: int
    bottom: int
    iconic: bool = False
    zoomed: bool = False
    foreground: bool = False
    pid: int = 0

    @classmethod
    def from_agent(cls, d: dict[str, Any]) -> Window | None:
        if not d.get("found"):
            return None
        return cls(int(d["left"]), int(d["top"]), int(d["right"]), int(d["bottom"]), bool(d.get("iconic")),
                   bool(d.get("zoomed")), bool(d.get("foreground")), int(d.get("pid") or 0))


@dataclass
class Ctx:
    """A task's view of the game: the latest screen, plus values read along the way."""

    screen: Screen | None = None
    vars: dict[str, Any] = field(default_factory=dict)


@dataclass
class ClickResult:
    point: tuple[float, float]
    screen: Screen


@dataclass
class Route:
    """One verified click from a screen to the next. lands = screens the click may lead to."""

    src: str
    dst: str
    lands: tuple[str, ...]
    confirm: int
    click: str | None = None
    near: Any = None
    relation: Relation = "near"
    close_title: str | None = None   # dialogs close with their red X (icon only: found by colour on the title's row)


@dataclass
class Popup:
    name: str
    showing: Callable[[Screen], bool]
    clear: Callable[[Ctx], Screen]


# The game's bottom bar: Shop | Manage | Vehicles | Workers. Any of these pins its row (OCR misses some at times).
BOTTOM_BAR = ["~^Manage", "~^Workers$", "~Vehicles$"]


def _is_manage(x: Screen) -> bool:
    if has(x, r"(?i)\S*Districts\b") and has(x, r"(?i)\S*Types\b"):
        return True
    m = sorted(find_all(x, "~^Manage"), key=lambda b: b.y)   # the panel's big title far above the bar's button
    return len(m) >= 2 and m[0].h > 1.2 * m[-1].h and m[-1].y - m[0].y > 8 * m[-1].h


# Each screen used, recognised by text only it shows. Checked in this order; dialogs first (they sit on the panels).
SCREENS: dict[str, Callable[[Screen], bool]] = {
    "Applicants": lambda x: has(x, "~^Applicants") and (has(x, "~^Base Rent") or has(x, "~^Base Production")),
    "Tenancy": lambda x: has(x, "~^Tenancy for"),
    "RetailShop": lambda x: has(x, "~^Dashboard$") and has(x, "~^Staff$"),
    "BoostsTab": lambda x: has(x, "~^Passes$") and has(x, "~^Income Boost$"),
    "Shop": lambda x: has(x, "~^Passes$") and find(x, "~^Boosts$", near="~^Passes$", relation="column") is not None,
    "Workers": lambda x: has(x, r"(?i)^.+\sWorkers$") and has(x, "~^Accountant$"),
    "Manage": _is_manage,
    "Main": lambda x: any(find_all(x, b) for b in BOTTOM_BAR),   # the bottom bar, no panel
}

_SHOP = {"click": "~^Shop$", "near": BOTTOM_BAR, "relation": "row"}   # the bar's Shop, never the Shop panel's big title
_MANAGE = {"click": "~^Manage", "near": ["~^Workers$", "~Vehicles$"], "relation": "row"}
# The bottom-bar buttons toggle their panel; confirm 2 where arriving means something disappeared.
ROUTES = [
    Route("Main", "Shop", ("Shop", "BoostsTab"), 1, **_SHOP),
    Route("Workers", "Shop", ("Shop", "BoostsTab"), 1, **_SHOP),
    Route("Shop", "BoostsTab", ("BoostsTab",), 1, click="~^Boosts$", near="~^Passes$", relation="column"),
    Route("Shop", "Main", ("Main",), 2, **_SHOP),
    Route("BoostsTab", "Main", ("Main",), 2, **_SHOP),
    Route("Main", "Manage", ("Manage",), 1, **_MANAGE),
    Route("Manage", "Main", ("Main",), 2, **_MANAGE),
    Route("Tenancy", "Manage", ("Manage",), 2, close_title="~^Tenancy for"),
    Route("RetailShop", "Manage", ("Manage",), 2, close_title="above:~^Dashboard$"),
    Route("Applicants", "Tenancy", ("Tenancy", "RetailShop"), 2, close_title="~^Applicants"),
    Route("Applicants", "RetailShop", ("Tenancy", "RetailShop"), 2, close_title="~^Applicants"),
]


def screen_name(screen: Screen) -> str:
    """Never raises: a check that can't decide (an ambiguous anchor mid-animation) just doesn't match."""
    for name, test in SCREENS.items():
        try:
            if test(screen):
                return name
        except WatchdogError:
            continue
    return "Unknown"


def route_step(src: str, dst: str) -> Route | None:
    """The first route to take from src towards dst (shortest path), or None."""
    first: dict[str, Route] = {}
    queue: deque[str] = deque()
    for r in ROUTES:
        if r.src == src and r.dst not in first:
            first[r.dst] = r
            queue.append(r.dst)
    while queue:
        n = queue.popleft()
        if n == dst:
            return first[n]
        for r in ROUTES:
            if r.src == n and r.dst != src and r.dst not in first:
                first[r.dst] = first[n]
                queue.append(r.dst)
    return None


def find_dialog_title(screen: Screen, spec: str) -> Box | None:
    """A dialog's title: a label, or 'above:<label>' = the line just above that label (a shop's name above "Dashboard")."""
    if not spec.startswith("above:"):
        return min(find_all(screen, spec), key=lambda b: b.y, default=None)
    ref = min(find_all(screen, spec[6:]), key=lambda b: b.y, default=None)
    if ref is None:
        return None
    fit = [b for b in screen.boxes if b.cy < ref.cy - 0.5 * ref.h and ref.cy - b.cy <= 4 * ref.h and b.x < ref.right + 3 * ref.h and b.right > ref.x]
    return min(fit, key=lambda b: ref.cy - b.cy, default=None)


def red_patch(px: np.ndarray, x0: int, y0: int, x1: int, y1: int, test: Callable[[np.ndarray], np.ndarray], step: int = 2) -> list[tuple[int, int]]:
    """Pixels in a rectangle (every step-th) whose colour passes test(rgb array) -> bool array."""
    h, w = px.shape[:2]
    x0, y0, x1, y1 = max(0, x0), max(0, y0), min(w - 1, x1), min(h - 1, y1)
    if x1 < x0 or y1 < y0:
        return []
    part = px[y0 : y1 + 1 : step, x0 : x1 + 1 : step].astype(int)
    ys, xs = np.nonzero(test(part))
    return [(x0 + int(x) * step, y0 + int(y) * step) for y, x in zip(ys, xs, strict=True)]


class Game:
    def __init__(self, cfg: Settings, vm: Vm, store: Store, state: GameState) -> None:
        self.cfg, self.vm, self.store, self.state = cfg, vm, store, state
        self._ocr: Ocr | None = None
        self.in_game_check: Callable[[], None] = lambda: None   # set by the watchdog: the log is followed between reads
        self.last_screen: Screen | None = None
        self.read_region: tuple[int, int, int, int] | None = None   # x0, y0, x1, y1 while one dialog is worked fast
        self.region_reads = 0
        self.window: Window | None = None
        self.evidence_dir = cfg.state_dir / "failures"

    @property
    def ocr(self) -> Ocr:
        if self._ocr is None:
            from .ocr import Ocr

            self._ocr = Ocr(self.cfg.ocr_threads)
        return self._ocr

    # ------------------------------------------------------------------ seeing the game
    def front(self) -> Window:
        """Roblox restored, fully on screen and in front."""
        d = self.vm.agent.request("front")
        if d.get("note"):
            log.info(d["note"])
        win = Window.from_agent(d)
        if win is None:
            raise TaskFailed("Roblox has no window.")
        if not win.foreground:
            raise TaskFailed("Could not bring Roblox to the front.")
        self.window = win
        return win

    def capture(self, win: Window) -> tuple[Image.Image, int, int]:
        """The window's pixels from QEMU's screenshot, and where they start on the desktop."""
        desk = self.vm.monitor.screendump()
        x0, y0 = max(0, win.left), max(0, win.top)
        x1, y1 = min(desk.width, win.right), min(desk.height, win.bottom)
        if x1 - x0 < 100 or y1 - y0 < 100:
            raise TaskFailed("The Roblox window is too small to read.")
        return desk.crop((x0, y0, x1, y1)), x0, y0

    def pixels(self) -> np.ndarray:
        """Fresh pixels of the window as last placed (rows x columns x RGB), for colour checks."""
        win = self.window or self.front()
        img, _, _ = self.capture(win)
        return np.asarray(img)

    def screen(self, thorough: bool = False) -> Screen:
        """Fresh text of the Roblox window. While one dialog is worked through fast (read_region), quick reads OCR just
        that part -- but every 5th read, and every thorough one, is the whole window, so a purchase prompt or the gift
        dialog anywhere is still seen."""
        self.in_game_check()
        win = self.front()
        img, left, top = self.capture(win)
        rg = self.read_region
        if rg and not thorough and self.region_reads % 5 != 4 and rg[2] <= img.width and rg[3] <= img.height:
            self.region_reads += 1
            lines = self.ocr.read(img.crop(rg), rg[0], rg[1])
        else:
            if rg and not thorough:
                self.region_reads += 1
            lines = self.ocr.read_thorough(img) if thorough else self.ocr.read(img)
        return Screen(lines, left, top, img.width, img.height, img)

    # ------------------------------------------------------------------ input (desktop pixels)
    def click_at(self, x: float, y: float, right: bool = False) -> None:
        self.vm.agent.request("click", x=round(x), y=round(y), right=right)

    def move_cursor(self, x: float, y: float) -> None:
        self.vm.agent.request("move", x=round(x), y=round(y))

    def wheel(self, x: float, y: float, delta: int, screen: Screen | None = None) -> None:
        if screen and not (screen.left + 20 <= x <= screen.left + screen.width - 20 and screen.top + 40 <= y <= screen.top + screen.height - 20):
            raise TaskFailed(f"wheel point {x:.0f},{y:.0f} is not inside the game window")
        self.vm.agent.request("wheel", x=round(x), y=round(y), delta=delta)

    def key(self, key: tuple[int, int]) -> None:
        self.vm.agent.request("key", vk=key[0], scan=key[1])

    def park_cursor(self, screen: Screen) -> None:
        """Off the button, on the title bar: a cursor left on a button hides its label from OCR."""
        if screen.width:
            self.move_cursor(screen.left + screen.width / 2, screen.top + 12)

    # ------------------------------------------------------------------ waiting for the game (no fixed sleeps)
    def wait_screen(self, until: Callable[[Screen], bool], need: int = 1, timeout: float | None = None,
                    watch: Callable[[Screen], None] | None = None) -> Screen | None:
        """Reads the screen until `until` holds for `need` reads in a row, or the time is up (and at least 3 reads were
        made). Every other read is thorough, and so is every read after a first success or once time is up, so a label
        OCR skipped in one frame is not taken for "gone". `watch` sees each read first (it may raise)."""
        deadline = time.monotonic() + (self.cfg.click_timeout_sec if timeout is None else timeout)
        streak = reads = 0
        while True:
            late = time.monotonic() >= deadline
            reads += 1
            seen = self.screen(thorough=late or streak > 0 or reads % 2 == 0)
            self.last_screen = seen
            if watch:
                watch(seen)
            if until(seen):
                streak += 1
                if streak >= need:
                    return seen
            elif late and reads >= 3:
                return None
            else:
                streak = 0
                time.sleep(0.5)

    def read_value(self, ctx: Ctx, value_of: Callable[[Screen], Any], need: int = 2, reads: int = 6) -> Any:
        """A value read until `need` reads in a row agree (the first is ctx.screen; from the third on, thorough)."""
        last, run = None, 0
        for i in range(reads):
            if i > 0:
                ctx.screen = self.screen(thorough=i >= 2)
            self.last_screen = ctx.screen
            v = value_of(ctx.screen)
            if v is None:
                run, last = 0, None
                continue
            if run > 0 and v == last:
                run += 1
            else:
                run, last = 1, v
            if run >= need:
                return v
        return None

    # ------------------------------------------------------------------ Robux safety
    def assert_safe_click(self, screen: Screen, box: Box, what: str) -> None:
        assert_safe_click(screen, box, what, self.store.click_lock_until())

    def close_purchase_prompt(self) -> bool:
        """Esc closes it (no mouse near its Buy button). True when it is gone."""
        self.front()
        self.key(KEY_ESC)
        gone = self.wait_screen(lambda x: not purchase_prompt(x), need=2, timeout=8) is not None
        log.info("SAFETY: purchase prompt %s.", "closed with Esc" if gone else "is STILL OPEN after Esc; left alone, nothing will be clicked")
        return gone

    def stop_after_purchase_prompt(self, what: str) -> None:
        until = self.store.lock_clicks(self.cfg.click_lock_hours)
        log.info("SAFETY: a purchase prompt appeared after clicking '%s'. All scripted clicks are off until %s UTC.", what, f"{until:%Y-%m-%d %H:%M}")
        self.save_evidence(f"SAFETY purchase prompt after {what}", "purchase prompt on screen right after our click (captured before closing it)")
        self.close_purchase_prompt()
        raise SafetyStop(f"purchase prompt after clicking '{what}'; scripted clicks stopped for {self.cfg.click_lock_hours:g} h.")

    def close_gift_dialog(self, ctx: Ctx) -> Screen:
        """Never Select anyone: its red X closes it."""
        r = self.click("close X of Choose Player", screen=ctx.screen, attempts=2, confirm=2,
                       find_fn=lambda s: self.find_close_button(find(s, "~^Choose Player$")),
                       verify=lambda a, b: not gift_dialog(a))
        log.info("Closed the game's gift dialog (Choose Player) with its X; nobody selected.")
        return r.screen

    def stop_after_gift_dialog(self, what: str) -> None:
        self.save_evidence(f"SAFETY gift dialog after {what}", "the game's gift dialog (Choose Player) opened right after our click")
        try:
            self.close_gift_dialog(Ctx(self.screen()))
        except WatchdogError as e:
            log.info("SAFETY: could not close the gift dialog: %s", e)
        self.store.lock_clicks(self.cfg.click_lock_hours)
        log.info("SAFETY: the gift dialog opened after clicking '%s'. All scripted clicks are off for %g h.", what, self.cfg.click_lock_hours)
        raise SafetyStop(f"gift dialog after clicking '{what}'; scripted clicks stopped for {self.cfg.click_lock_hours:g} h.")

    # ------------------------------------------------------------------ clicking by screen text
    def click(self, text: str, *, screen: Screen | None = None, near: Any = None, near_point: tuple[float, float] | None = None,
              relation: Relation = "near", find_fn: Callable[[Screen], Box | None] | None = None,
              verify: Callable[[Screen, Screen], bool] | None = None, verify_gone: str | None = None,
              verify_shown: str | None = None, confirm: int = 1, right: bool = False, optional: bool = False,
              attempts: int = 2, safe_to_retry: Callable[[Screen], bool] | None = None, timeout: float | None = None,
              settle_px: float = 6) -> ClickResult | None:
        """Clicks a target and proves the click took effect.
        Before the click the target must be found twice in a row at the same spot (the UI stopped moving) and pass the
        Robux safety checks; after it the screen is polled until the expected result shows (verify / verify_gone /
        verify_shown; 'gone' must be seen twice: one OCR miss looks exactly like gone). A further attempt needs
        safe_to_retry to prove, on two reads, that the last click did nothing. Raises TaskFailed when the target is
        missing, never holds still, or the click is not confirmed."""
        if not (verify or verify_gone or verify_shown):
            raise ValueError(f"click '{text}': give verify, verify_gone or verify_shown")
        if screen is None:
            screen = self.screen()
        before = screen
        need = max(2, confirm) if verify_gone else confirm

        def check(s: Screen) -> bool:
            if verify:
                return bool(verify(s, before))
            if verify_gone:
                return not has(s, verify_gone)
            return has(s, verify_shown or "")

        def watch(s: Screen) -> None:
            if purchase_prompt(s):
                self.stop_after_purchase_prompt(text)
            if gift_dialog(s) and not gift_dialog(before):
                self.stop_after_gift_dialog(text)

        def locate(s: Screen) -> Box | None:
            return find_fn(s) if find_fn else find(s, text, near, near_point, relation)

        for i in range(1, attempts + 1):
            if i > 1 and safe_to_retry:
                proof = self.wait_screen(lambda x: bool(safe_to_retry(x)), need=2, timeout=0, watch=watch)
                if proof is None:
                    raise TaskFailed(f"Click on '{text}' was not confirmed, and it can't be proved it did nothing; not clicking again.")
                screen = proof
            box = locate(screen)
            if box is None:   # OCR skips things in busy frames: look again, harder
                screen = self.screen(thorough=True)
                box = locate(screen)
            if box is None:
                if i > 1:
                    break   # target gone, yet not verified
                if optional:
                    return None
                raise TaskFailed(f"'{text}' is not on screen.")
            settled = False
            for _ in range(3):
                s2 = self.screen()
                b2 = locate(s2)
                if b2 is None:
                    s2 = self.screen(thorough=True)
                    b2 = locate(s2)
                if b2 is None:
                    continue
                settled = abs(b2.cx - box.cx) <= settle_px and abs(b2.cy - box.cy) <= settle_px
                screen, box = s2, b2
                if settled:
                    break
            if not settled:
                raise TaskFailed(f"'{text}' did not hold still on screen (still moving, or OCR keeps losing it).")
            self.assert_safe_click(screen, box, text)
            self.click_at(screen.left + box.cx, screen.top + box.cy, right=right)
            self.park_cursor(screen)
            after = self.wait_screen(check, need=need, timeout=timeout, watch=watch)
            if after is not None:
                return ClickResult((box.cx, box.cy), after)
            screen = self.last_screen or screen
        raise TaskFailed(f"Click on '{text}' was not confirmed after {attempts} attempt(s).")

    def find_close_button(self, title: Box | None) -> Box | None:
        """The red X on a dialog title's row, right of the title. Icon only (OCR rarely reads it), so found by colour."""
        if title is None:
            return None
        px = self.pixels()
        red = red_patch(px, int(title.right), int(title.cy - 1.6 * title.h), int(title.right + 12 * title.h), int(title.cy + 1.6 * title.h),
                        lambda c: (c[..., 0] > 200) & (c[..., 1] < 110) & (c[..., 2] < 110))
        if len(red) < 20:
            return None
        min_x = min(p[0] for p in red)
        near = [p for p in red if p[0] <= min_x + 2.2 * title.h]   # the nearest button only
        xs, ys = [p[0] for p in near], [p[1] for p in near]
        return Box(min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys), "x")

    # ------------------------------------------------------------------ popups (things that can cover any screen)
    def _close_with_key(self, ctx: Ctx, key: tuple[int, int], still: str, what: str) -> Screen:
        self.key(key)
        after = self.wait_screen(lambda x: not has(x, still), need=2)
        if after is None:
            raise TaskFailed(f"it did not close with {what}")
        return after

    def _collect_offline_earnings(self, ctx: Ctx) -> Screen:
        amount = next((ln.text for ln in ctx.screen.lines if ln.text.startswith("+$")), "")
        r = self.click("~^Collect$", screen=ctx.screen, near="~Offline Earnings", verify_gone="~Offline Earnings")
        log.info("Collected offline earnings %s.", amount)
        return r.screen

    def popups(self) -> list[Popup]:
        def closed_prompt(ctx: Ctx) -> Screen:
            if not self.close_purchase_prompt():
                raise TaskFailed("it did not close with Esc; nothing will be clicked while it is open")
            return self.screen()

        return [
            # Roblox's own menu (Esc): People, Settings, Shop (the avatar shop!), Buy Robux, ..., Leave, Respawn. Nothing
            # in it is ever clicked; Esc closes it.
            Popup("Roblox menu", lambda x: has(x, "~Respawn$") and has(x, "~Leave$"),
                  lambda ctx: self._close_with_key(ctx, KEY_ESC, "~Respawn$", "Esc")),
            Popup("Purchase prompt", purchase_prompt, closed_prompt),
            Popup("Gift dialog", gift_dialog, self.close_gift_dialog),
            Popup("Offline Earnings", lambda x: self.cfg.collect_offline_earnings and has(x, "~Offline Earnings"), self._collect_offline_earnings),
            Popup("Emote wheel", lambda x: has(x, "~Select an Emote"), lambda ctx: self._close_with_key(ctx, KEY_PERIOD, "~Select an Emote", '"."')),
            # Roblox's player list covers the Shop in a narrow window (at 816x638 it hid the Income Boost stock)
            Popup("Player list", lambda x: has(x, "~^People$") and has(x, "~^NetWorth$"),
                  lambda ctx: self._close_with_key(ctx, KEY_TAB, "~^NetWorth$", "Tab")),
        ]

    def clear_popups(self, ctx: Ctx) -> None:
        """Deals with every popup showing, one at a time, re-reading the screen after each."""
        for _ in range(4):
            popup = next((p for p in self.popups() if p.showing(ctx.screen)), None)
            if popup is None:
                return
            log.info("Popup: %s.", popup.name)
            try:
                ctx.screen = popup.clear(ctx)
            except (TaskFailed, SafetyStop) as e:
                raise TaskFailed(f"Popup '{popup.name}': {e}") from e
        raise TaskFailed("Popups keep coming back.")

    def clear_popups_now(self) -> None:
        """After joining and at every anti-idle tick. Saves evidence and raises if one won't go."""
        try:
            self.clear_popups(Ctx(self.screen()))
        except Interrupted:
            raise
        except WatchdogError as e:
            self.save_evidence("Popups", str(e))
            raise

    # ------------------------------------------------------------------ navigation
    def enter_screen(self, ctx: Ctx, target: str) -> None:
        """From whatever screen shows to target, one verified click per hop. The bottom-bar buttons toggle, so a move
        is never blindly clicked twice: each gets one attempt, and when it isn't confirmed the screen is read again and
        the next move decided from what actually shows. Two unconfirmed moves in a row, a screen that stays
        unrecognisable, or a SAFETY / INTERRUPTED stop end it."""
        sure, misses = False, 0
        for _ in range(6):
            if ctx.screen is None:
                ctx.screen = self.screen()
            self.clear_popups(ctx)
            if not sure:
                ctx.screen = self.screen(thorough=True)   # about to act on it: be sure
            at = screen_name(ctx.screen)
            if at == "Unknown":   # often just a panel mid-animation
                seen = self.wait_screen(lambda x: screen_name(x) != "Unknown")
                if seen is None:
                    raise TaskFailed(f"Can't tell which game screen is showing (wanted '{target}').")
                ctx.screen, at = seen, screen_name(seen)
            if at == target:
                return
            route = route_step(at, target)
            if route is None:
                raise TaskFailed(f"No known way from '{at}' to '{target}'.")
            how = "close X" if route.close_title else f"click '{route.click.strip('~^$')}'"
            log.info("Screen: %s -> %s (%s).", at, route.dst, how)
            verify = lambda after, _b, r=route: screen_name(after) in r.lands
            try:
                if route.close_title:
                    res = self.click(f"close X of {at}", screen=ctx.screen, confirm=route.confirm, attempts=1, verify=verify,
                                     find_fn=lambda s, r=route: self.find_close_button(find_dialog_title(s, r.close_title)))
                else:
                    res = self.click(route.click, screen=ctx.screen, near=route.near, relation=route.relation,
                                     confirm=route.confirm, attempts=1, verify=verify)
                ctx.screen, sure, misses = res.screen, True, 0
            except (SafetyStop, Interrupted):
                raise   # not a missed click: stop
            except TaskFailed as e:
                misses += 1
                seen_name = screen_name(self.last_screen) if self.last_screen else "nothing"
                if misses >= 2:
                    raise TaskFailed(f"{e} (going {at} -> {route.dst}, twice; last seen: {seen_name})") from e
                log.info("Screen: %s -> %s failed: %s (last seen: %s); looking again before the next move.", at, route.dst, e, seen_name)
                sure = False
        raise TaskFailed(f"Did not reach '{target}' within 6 moves.")

    # ------------------------------------------------------------------ the income boost
    @staticmethod
    def find_income_boost_use(screen: Screen) -> Box | None:
        """The "Use 1" on the Income Boost card: boost cards are stacked, each "Use 1" below its own card's title."""
        mine = find_all(screen, "~^Income Boost$")
        if len(mine) != 1:
            return None
        titles = find_all(screen, "~Boost$")
        hits = []
        for u in find_all(screen, "~^Use 1$"):
            owner = min((t for t in titles if t.cy < u.cy), key=lambda t: u.cy - t.cy, default=None)
            if owner and abs(owner.cy - mine[0].cy) <= mine[0].h / 2:
                hits.append(u)
        return hits[0] if len(hits) == 1 else None

    def income_boost_stock(self, screen: Screen) -> int | None:
        """The count directly above the card's "Use 1" (Robux prices sit on the button's row, to its left: never them)."""
        use = self.find_income_boost_use(screen)
        if use is None:
            return None
        n = find(screen, r"^[0-9OoIl|]{1,4}$", near=use, relation="above")
        if n is not None:
            return ocr_count(n.text)
        return self.read_lone_number(screen, Box(use.x - 0.2 * use.w, use.y - 2.2 * use.h, 1.4 * use.w, 1.5 * use.h))

    def read_lone_number(self, screen: Screen, box: Box) -> int | None:
        """A lone digit OCR missed in the whole-window read: that spot alone, enlarged. None when unsure."""
        if screen.image is None:
            return None
        x0, y0 = max(0, int(box.x)), max(0, int(box.y))
        x1, y1 = min(screen.width, int(box.right)), min(screen.height, int(box.bottom))
        if x1 - x0 < 4 or y1 - y0 < 4:
            return None
        part = screen.image.crop((x0, y0, x1, y1))
        tokens = [w.text.strip(".,:;'\"") for ln in self.ocr.read(part, scale=max(2.0, 60.0 / part.height)) for w in ln.words]
        counts = [c for c in (ocr_count(t) for t in tokens) if c is not None]
        return counts[0] if len(counts) == 1 and len(tokens) == 1 else None

    def income_boost(self) -> None:
        """Shop > Boosts > "Use 1" on the Income Boost card, verified by its stock dropping by one; then back to Main."""
        ctx = Ctx(self.screen())
        failed = interrupted = False
        try:
            self.enter_screen(ctx, "BoostsTab")
            stock = self.read_value(ctx, self.income_boost_stock)
            if stock is None:
                raise TaskFailed("can't read the Income Boost stock (two reads in a row must agree)")
            if stock <= 0:
                self.state.boost_empty_until = now() + timedelta(minutes=30)
                log.info("Income Boost: none left in stock.")
                return
            # a second click only when two reads show the stock still at its old number: the first did nothing
            r = self.click('Income Boost "Use 1"', screen=ctx.screen, find_fn=self.find_income_boost_use, confirm=2, attempts=2,
                           verify=lambda a, _b: self.income_boost_stock(a) == stock - 1,
                           safe_to_retry=lambda s: self.income_boost_stock(s) == stock)
            ctx.screen = r.screen
            log.info("Income Boost: used 1, %d left in stock.", stock - 1)
        except Interrupted:
            interrupted = True
            raise
        except WatchdogError as e:
            failed = True
            self.save_evidence("Income boost", str(e))
            raise TaskFailed(f"Income boost: {e}") from e
        finally:
            if ctx.screen is not None and not interrupted:
                try:
                    self.enter_screen(ctx, "Main")
                except WatchdogError as e:
                    log.info("Income boost: clean-up (go to Main) failed: %s", e)
                    if not failed and not isinstance(e, Interrupted):
                        self.save_evidence("Income boost - clean-up", str(e))

    # ------------------------------------------------------------------ anti-idle
    def find_idle_spot(self, screen: Screen) -> Box | None:
        """Open game world only, never blind: the spot must have no text near it and pass the click safety checks."""
        boxes = screen.boxes
        m = max(30.0, 0.065 * min(screen.width, 1.4 * screen.height))
        grid = sorted(((gx, gy) for gy in (0.3, 0.4, 0.5, 0.6, 0.7) for gx in (0.25, 0.35, 0.45, 0.55, 0.65, 0.75)),
                      key=lambda p: abs(p[0] - 0.5) + abs(p[1] - 0.5))
        tries = [(0.5, 0.5), (0.5, 0.32), (0.3, 0.4), (0.7, 0.4), (0.35, 0.62), (0.65, 0.62), *grid]
        for fx, fy in tries:
            x, y = screen.width * fx, screen.height * fy
            if any(b.x - m < x < b.right + m and b.y - m < y < b.bottom + m for b in boxes):
                continue
            spot = point_box(x, y, "game world")
            try:
                self.assert_safe_click(screen, spot, "anti-idle right-click")
                return spot
            except SafetyStop:
                continue
        return None

    def anti_idle(self) -> None:
        """A right-click on open game world, so Roblox's 20-minute idle kick never fires. No clear spot: a few re-reads,
        then the click alone again a minute later (not the whole tick: that would use another boost)."""
        spot, scr = None, None
        for look in range(3):
            if look:
                time.sleep(3)
            scr = self.screen()
            spot = self.find_idle_spot(scr)
            if spot:
                break
        if spot is None or scr is None:
            self.state.idle_retry_at = now() + timedelta(minutes=1)
            log.info("Anti-idle: no clear spot of game world on screen (UI everywhere); no click now, trying again in a minute.")
            return
        self.state.idle_retry_at = None
        self.click_at(scr.left + spot.cx, scr.top + spot.cy, right=True)
        self.park_cursor(scr)
        log.info("Anti-idle: right-clicked open game world at %.0f,%.0f.", spot.cx, spot.cy)

    # ------------------------------------------------------------------ failure evidence
    def save_evidence(self, what: str, why: str, keep: int = 20) -> None:
        """What the game looked like when a task failed: <time>-<what>.png (the window), .txt (why, and the text of the
        last screen read before the failure and of the screen now) and .json (lines, for replaying in tests)."""
        try:
            self.evidence_dir.mkdir(parents=True, exist_ok=True)
            safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in what).strip("_")
            base = self.evidence_dir / f"{now():%Y%m%d-%H%M%S}-{safe}"
            txt = [what, f"Why: {why}", f"Time: {now().isoformat()}"]
            shot: Screen | None = None
            try:
                shot = self.screen(thorough=True)
                if shot.image is not None:
                    shot.image.save(base.with_suffix(".png"))
            except WatchdogError as e:
                txt.append(f"(could not read the screen now: {e})")
            for title, scr in (("Last screen read before the failure", self.last_screen), ("Screen now", shot)):
                if scr is None:
                    continue
                txt.append(f"--- {title}")
                txt += [f"  [{ln.box.x:.0f},{ln.box.y:.0f}] {ln.text}" for ln in scr.lines]
            base.with_suffix(".txt").write_text("\n".join(txt), encoding="utf-8")
            keep_screen = shot or self.last_screen
            if keep_screen:
                lines = [[{"text": w.text, "x": w.x, "y": w.y, "w": w.w, "h": w.h} for w in ln.words] for ln in keep_screen.lines]
                base.with_suffix(".json").write_text(json.dumps({"width": keep_screen.width, "height": keep_screen.height, "lines": lines}))
            files = sorted((p for p in self.evidence_dir.iterdir() if p.is_file()), key=lambda p: p.stat().st_mtime, reverse=True)
            for old in files[3 * keep :]:
                old.unlink(missing_ok=True)
            log.info("Saved what the game looked like: %s.png/.txt/.json", base)
        except (OSError, WatchdogError) as e:
            log.info("Could not save failure evidence: %s", e)


def load_screen(path: Path) -> Screen:
    """A screen saved as evidence (.json), for tests."""
    from .screen import Line

    data = json.loads(path.read_text())
    lines = [Line([Box(w["x"], w["y"], w["w"], w["h"], w["text"]) for w in ln]) for ln in data["lines"]]
    return Screen(lines, 0, 0, data.get("width", 0), data.get("height", 0))
