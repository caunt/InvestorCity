"""The game as the watchdog sees and drives it: screen reads, clicks proved by their effect, Robux safety, the game's
screens and routes, popups, the income boost and anti-idle. Everything is found by its text, never by position."""

import io
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import numpy as np
from PIL import Image

from .errors import SafetyStopError, TaskFailedError, TaskInterruptedError, WatchdogError
from .logs import log
from .safety import check_click, gift_dialog, purchase_prompt
from .screen import Box, Relation, Screen, find, find_all, has
from .text import parse_count

if TYPE_CHECKING:
    from .config import Settings
    from .ocr import Ocr
    from .vm import Agent, Vnc

ESC, PERIOD, TAB = (0x1B, 0x01), (0xBE, 0x34), (0x09, 0x0F)  # virtual key, scan code
BOTTOM_BAR = ("~^Manage", "~^Workers$", "~Vehicles$")


def now() -> datetime:
    return datetime.now(UTC)


@dataclass
class Window:
    left: int
    top: int
    right: int
    bottom: int
    zoomed: bool = False


@dataclass
class Ctx:
    screen: Screen | None = None


@dataclass
class Failure:
    time: datetime
    what: str
    why: str
    png: bytes = field(repr=False)


@dataclass
class Route:
    source: str
    target: str
    lands: tuple[str, ...]
    confirm: int
    click: str = ""
    near: Sequence[str] | str = ()
    relation: Relation = "near"
    close: str = ""  # a dialog closed by the red X on its title's row


def _manage(x: Screen) -> bool:
    if has(x, r"(?i)\S*Districts\b") and has(x, r"(?i)\S*Types\b"):
        return True
    titles = sorted(find_all(x, "~^Manage"), key=lambda b: b.y)  # the panel's big title far above the bar's button
    return len(titles) >= 2 and titles[0].h > 1.2 * titles[-1].h and titles[-1].y - titles[0].y > 8 * titles[-1].h


SCREENS: dict[str, Callable[[Screen], bool]] = {  # dialogs first: they sit on top of the panels
    "Applicants": lambda x: has(x, "~^Applicants") and (has(x, "~^Base Rent") or has(x, "~^Base Production")),
    "Tenancy": lambda x: has(x, "~^Tenancy for"),
    "RetailShop": lambda x: has(x, "~^Dashboard$") and has(x, "~^Staff$"),
    "BoostsTab": lambda x: has(x, "~^Passes$") and has(x, "~^Income Boost$"),
    "Shop": lambda x: has(x, "~^Passes$") and find(x, "~^Boosts$", "~^Passes$", "column") is not None,
    "Workers": lambda x: has(x, r"(?i)^.+\sWorkers$") and has(x, "~^Accountant$"),
    "Manage": _manage,
    "Main": lambda x: any(has(x, b) for b in BOTTOM_BAR),
}

_SHOP = {"click": "~^Shop$", "near": BOTTOM_BAR, "relation": "row"}  # the bar's Shop, not the panel's title
_MANAGE = {"click": "~^Manage", "near": ("~^Workers$", "~Vehicles$"), "relation": "row"}
ROUTES = (  # bar buttons toggle; arriving by something disappearing needs two confirming reads
    Route("Main", "Shop", ("Shop", "BoostsTab"), 1, **_SHOP),
    Route("Workers", "Shop", ("Shop", "BoostsTab"), 1, **_SHOP),
    Route("Shop", "BoostsTab", ("BoostsTab",), 1, click="~^Boosts$", near="~^Passes$", relation="column"),
    Route("Shop", "Main", ("Main",), 2, **_SHOP),
    Route("BoostsTab", "Main", ("Main",), 2, **_SHOP),
    Route("Main", "Manage", ("Manage",), 1, **_MANAGE),
    Route("Manage", "Main", ("Main",), 2, **_MANAGE),
    Route("Tenancy", "Manage", ("Manage",), 2, close="~^Tenancy for"),
    Route("RetailShop", "Manage", ("Manage",), 2, close="above:~^Dashboard$"),
    Route("Applicants", "Tenancy", ("Tenancy", "RetailShop"), 2, close="~^Applicants"),
    Route("Applicants", "RetailShop", ("Tenancy", "RetailShop"), 2, close="~^Applicants"),
)


def screen_name(screen: Screen) -> str:
    for name, test in SCREENS.items():
        try:
            if test(screen):
                return name
        except WatchdogError:  # an ambiguous anchor mid-animation: not this screen
            continue
    return "Unknown"


def first_step(source: str, target: str) -> Route | None:
    """The first route of the shortest path from source to target."""
    first = {r.target: r for r in ROUTES if r.source == source}
    queue = deque(first)
    while queue:
        here = queue.popleft()
        if here == target:
            return first[here]
        for r in ROUTES:
            if r.source == here and r.target != source and r.target not in first:
                first[r.target] = first[here]
                queue.append(r.target)
    return None


def dialog_title(screen: Screen, spec: str) -> Box | None:
    """A label, or 'above:<label>': the line just above it (a shop's name sits above "Dashboard")."""
    if not spec.startswith("above:"):
        return min(find_all(screen, spec), key=lambda b: b.y, default=None)
    ref = min(find_all(screen, spec.removeprefix("above:")), key=lambda b: b.y, default=None)
    if not ref:
        return None
    above = [b for b in screen.boxes if 0.5 * ref.h < ref.cy - b.cy <= 4 * ref.h and b.x < ref.right + 3 * ref.h and b.right > ref.x]
    return min(above, key=lambda b: ref.cy - b.cy, default=None)


def color_patch(pixels: np.ndarray, area: Box, test: Callable[[np.ndarray], np.ndarray]) -> Box | None:
    """The bounding box of pixels in `area` whose RGB passes `test` (every second pixel looked at)."""
    x0, y0 = max(0, int(area.x)), max(0, int(area.y))
    part = pixels[y0 : int(area.bottom) + 1 : 2, x0 : int(area.right) + 1 : 2].astype(int)
    ys, xs = np.nonzero(test(part))
    if len(xs) < 20:
        return None
    return Box(x0 + 2 * xs.min(), y0 + 2 * ys.min(), 2 * (xs.max() - xs.min()), 2 * (ys.max() - ys.min()), "x")


class Game:
    def __init__(self, cfg: "Settings", vnc: "Vnc", agent: "Agent", ocr: "Ocr") -> None:
        self.cfg, self.vnc, self.agent, self.ocr = cfg, vnc, agent, ocr
        self.check_in_game: Callable[[], None] = lambda: None
        self.clicks_locked_until: datetime | None = None
        self.boost_empty_until = datetime.min.replace(tzinfo=UTC)
        self.idle_retry_at: datetime | None = None
        self.failures: deque[Failure] = deque(maxlen=10)
        self.window: Window | None = None
        self.last_screen: Screen | None = None
        self.region: tuple[int, int, int, int] | None = None  # read only this part, except every 5th read
        self._region_reads = 0

    # ------------------------------------------------------------------ seeing
    def show(self) -> Window:
        """Roblox restored, fully on screen and in front."""
        info = self.agent("show")
        if info.get("note"):
            log.info(info["note"])
        if not info.get("foreground"):
            raise TaskFailedError("could not bring Roblox to the front")
        self.window = Window(info["left"], info["top"], info["right"], info["bottom"], info["zoomed"])
        return self.window

    def capture(self) -> tuple[Image.Image, int, int]:
        win = self.show()
        desktop = self.vnc.screenshot()
        left, top = max(0, win.left), max(0, win.top)
        image = desktop.crop((left, top, min(desktop.width, win.right), min(desktop.height, win.bottom)))
        if min(image.size) < 100:
            raise TaskFailedError("the Roblox window is too small to read")
        return image, left, top

    def pixels(self) -> np.ndarray:
        return np.asarray(self.capture()[0])

    def screen(self, thorough: bool = False) -> Screen:
        self.check_in_game()
        image, left, top = self.capture()
        region = self.region if not thorough and self.region and self._region_reads % 5 != 4 else None
        if self.region and not thorough:
            self._region_reads += 1
        if region:
            lines = self.ocr.read(image.crop(region), region[0], region[1])
        else:
            lines = self.ocr.read_thorough(image) if thorough else self.ocr.read(image)
        self.last_screen = Screen(lines, left, top, image.width, image.height, image)
        return self.last_screen

    # ------------------------------------------------------------------ input, in desktop pixels
    def click_at(self, x: float, y: float, right: bool = False) -> None:
        self.agent("click", x=round(x), y=round(y), right=right)

    def park_cursor(self, screen: Screen) -> None:
        """On the title bar: a cursor left on a button hides its label from OCR."""
        self.agent("move", x=round(screen.left + screen.width / 2), y=screen.top + 12)

    def wheel(self, x: float, y: float, delta: int, screen: Screen) -> None:
        if not Box(screen.left + 20, screen.top + 40, screen.width - 40, screen.height - 60).contains(x, y):
            raise TaskFailedError(f"wheel point {x:.0f},{y:.0f} is outside the game")
        self.agent("wheel", x=round(x), y=round(y), delta=delta)

    def key(self, key: tuple[int, int]) -> None:
        self.agent("key", vk=key[0], scan=key[1])

    # ------------------------------------------------------------------ waiting
    def wait(self, until: Callable[[Screen], bool], need: int = 1, timeout: float | None = None,
             watch: Callable[[Screen], None] | None = None) -> Screen | None:
        """Read until `until` holds `need` reads in a row, or the time is up after at least 3 reads. Every other read,
        and every read after a success or past the deadline, is thorough: one OCR miss must not look like 'gone'."""
        deadline = time.monotonic() + (self.cfg.click_timeout_sec if timeout is None else timeout)
        streak = reads = 0
        while True:
            late = time.monotonic() >= deadline
            reads += 1
            seen = self.screen(thorough=late or streak > 0 or reads % 2 == 0)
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
        """A value that `need` reads in a row agree on."""
        last, run = None, 0
        for i in range(reads):
            if i:
                ctx.screen = self.screen(thorough=i >= 2)
            value = value_of(ctx.screen)
            run = run + 1 if value is not None and value == last else int(value is not None)
            last = value
            if run >= need:
                return value
        return None

    # ------------------------------------------------------------------ Robux safety
    def close_purchase_prompt(self) -> bool:
        self.key(ESC)  # never the mouse near its Buy button
        gone = self.wait(lambda x: not purchase_prompt(x), need=2, timeout=8) is not None
        log.info("SAFETY: purchase prompt %s.", "closed with Esc" if gone else "still open; nothing will be clicked")
        return gone

    def _lock_clicks(self, what: str, why: str) -> None:
        self.clicks_locked_until = now() + timedelta(hours=self.cfg.click_lock_hours)
        self.record_failure(f"SAFETY {why} after {what}", why)
        log.info("SAFETY: %s after clicking '%s'; all clicks off for %g h.", why, what, self.cfg.click_lock_hours)

    def close_gift_dialog(self, ctx: Ctx) -> Screen:
        """Never Select anyone: its red X closes it."""
        result = self.click("close X of Choose Player", screen=ctx.screen, confirm=2,
                            locate=lambda s: self.close_button(find(s, "~^Choose Player$")), verify=lambda a: not gift_dialog(a))
        log.info("Closed the gift dialog with its X.")
        return result

    # ------------------------------------------------------------------ clicking
    def click(self, target: str, *, screen: Screen | None = None, near: Sequence[str] | str | Box | None = None,
              relation: Relation = "near", locate: Callable[[Screen], Box | None] | None = None,
              verify: Callable[[Screen], bool] | None = None, gone: str | None = None, confirm: int = 1,
              attempts: int = 2, safe_to_retry: Callable[[Screen], bool] | None = None, settle: float = 6,
              optional: bool = False) -> Screen | None:
        """Click a target and prove it worked: found twice at the same spot first (the UI stopped moving), passed by
        the safety checks, then the screen polled until `verify` holds (or `gone` disappears, seen twice). A second
        attempt needs `safe_to_retry` to prove on two reads that the first click did nothing."""
        screen = screen or self.screen()
        before = screen
        need = max(2, confirm) if gone else confirm
        verify = verify or (lambda s: not has(s, gone))
        locate = locate or (lambda s: find(s, target, near, relation))

        def watch(s: Screen) -> None:
            if purchase_prompt(s):
                self._lock_clicks(target, "purchase prompt")
                self.close_purchase_prompt()
                raise SafetyStopError(f"purchase prompt after clicking '{target}'")
            if gift_dialog(s) and not gift_dialog(before):
                self._lock_clicks(target, "gift dialog")
                self.close_gift_dialog(Ctx(s))
                raise SafetyStopError(f"gift dialog after clicking '{target}'")

        for attempt in range(1, attempts + 1):
            if attempt > 1 and safe_to_retry:
                screen = self.wait(safe_to_retry, need=2, timeout=0, watch=watch)
                if not screen:
                    raise TaskFailedError(f"'{target}' not confirmed, and not provably undone: not clicking again")
            box = locate(screen) or locate(screen := self.screen(thorough=True))
            if not box:
                if optional and attempt == 1:
                    return None
                raise TaskFailedError(f"'{target}' is not on screen")
            for _ in range(3):
                again = locate(next_screen := self.screen()) or locate(next_screen := self.screen(thorough=True))
                if again:
                    settled = abs(again.cx - box.cx) <= settle and abs(again.cy - box.cy) <= settle
                    screen, box = next_screen, again
                    if settled:
                        break
            else:
                raise TaskFailedError(f"'{target}' did not hold still")
            check_click(screen, box, target, self.clicks_locked_until)
            self.click_at(screen.left + box.cx, screen.top + box.cy)
            self.park_cursor(screen)
            after = self.wait(verify, need=need, watch=watch)
            if after:
                return after
            screen = self.last_screen
        raise TaskFailedError(f"click on '{target}' not confirmed after {attempts} attempt(s)")

    def close_button(self, title: Box | None) -> Box | None:
        """The red X right of a dialog's title (an icon: found by colour)."""
        if not title:
            return None
        area = Box(title.right, title.cy - 1.6 * title.h, 12 * title.h, 3.2 * title.h)
        red = color_patch(self.pixels(), area, lambda c: (c[..., 0] > 200) & (c[..., 1] < 110) & (c[..., 2] < 110))
        if red and red.w > 2.2 * title.h:  # several red things: the nearest button only
            red = color_patch(self.pixels(), Box(red.x, area.y, 2.2 * title.h, area.h), lambda c: (c[..., 0] > 200) & (c[..., 1] < 110))
        return red

    # ------------------------------------------------------------------ popups and navigation
    def _close_with_key(self, key: tuple[int, int], showing: str) -> Screen:
        self.key(key)
        screen = self.wait(lambda x: not has(x, showing), need=2)
        if not screen:
            raise TaskFailedError(f"'{showing}' did not close")
        return screen

    def _collect(self, ctx: Ctx) -> Screen:
        amount = next((line.text for line in ctx.screen.lines if line.text.startswith("+$")), "")
        screen = self.click("~^Collect$", screen=ctx.screen, near="~Offline Earnings", gone="~Offline Earnings")
        log.info("Collected offline earnings %s.", amount)
        return screen

    def _purchase_prompt(self, _: Ctx) -> Screen:
        if not self.close_purchase_prompt():
            raise TaskFailedError("a purchase prompt does not close")
        return self.screen()

    def clear_popups(self, ctx: Ctx) -> None:
        """Deal with whatever covers the game, one popup at a time."""
        popups: tuple[tuple[str, Callable[[Screen], bool], Callable[[Ctx], Screen]], ...] = (
            ("Roblox menu", lambda x: has(x, "~Respawn$") and has(x, "~Leave$"), lambda _: self._close_with_key(ESC, "~Respawn$")),
            ("purchase prompt", purchase_prompt, self._purchase_prompt),
            ("gift dialog", gift_dialog, self.close_gift_dialog),
            ("Offline Earnings", lambda x: has(x, "~Offline Earnings"), self._collect),
            ("emote wheel", lambda x: has(x, "~Select an Emote"), lambda _: self._close_with_key(PERIOD, "~Select an Emote")),
            ("player list", lambda x: has(x, "~^People$") and has(x, "~^NetWorth$"), lambda _: self._close_with_key(TAB, "~^NetWorth$")),
        )
        for _ in range(4):
            popup = next((p for p in popups if p[1](ctx.screen)), None)
            if not popup:
                return
            log.info("Popup: %s.", popup[0])
            ctx.screen = popup[2](ctx)
        raise TaskFailedError("popups keep coming back")

    def clear_popups_now(self) -> None:
        try:
            self.clear_popups(Ctx(self.screen()))
        except TaskInterruptedError:
            raise
        except WatchdogError as e:
            self.record_failure("popups", str(e))
            raise

    def go(self, ctx: Ctx, target: str) -> None:
        """Walk to a screen, one verified click per hop. Bar buttons toggle, so a move is never clicked blindly twice:
        an unconfirmed move is decided again from what the screen actually shows."""
        sure, misses = False, 0
        for _ in range(6):
            ctx.screen = ctx.screen or self.screen()
            self.clear_popups(ctx)
            if not sure:
                ctx.screen = self.screen(thorough=True)
            here = screen_name(ctx.screen)
            if here == "Unknown":  # often a panel mid-animation
                ctx.screen = self.wait(lambda x: screen_name(x) != "Unknown")
                if not ctx.screen:
                    raise TaskFailedError(f"unknown game screen (going to {target})")
                here = screen_name(ctx.screen)
            if here == target:
                return
            step = first_step(here, target)
            if not step:
                raise TaskFailedError(f"no way from {here} to {target}")
            log.info("Screen: %s -> %s.", here, step.target)
            arrived = lambda s, step=step: screen_name(s) in step.lands
            try:
                if step.close:
                    locate = lambda s, step=step: self.close_button(dialog_title(s, step.close))
                    ctx.screen = self.click(f"close X of {here}", screen=ctx.screen, locate=locate, verify=arrived,
                                            confirm=step.confirm, attempts=1)
                else:
                    ctx.screen = self.click(step.click, screen=ctx.screen, near=step.near, relation=step.relation,
                                            verify=arrived, confirm=step.confirm, attempts=1)
                sure, misses = True, 0
            except (SafetyStopError, TaskInterruptedError):
                raise
            except TaskFailedError as e:
                misses += 1
                if misses == 2:
                    raise TaskFailedError(f"{e} (going {here} -> {step.target}, twice)") from e
                log.info("Screen: %s -> %s failed (%s); looking again.", here, step.target, e)
                sure = False
        raise TaskFailedError(f"{target} not reached in 6 moves")

    # ------------------------------------------------------------------ the income boost
    @staticmethod
    def boost_use(screen: Screen) -> Box | None:
        """The "Use 1" under the Income Boost card's title (boost cards are stacked)."""
        mine = find_all(screen, "~^Income Boost$")
        if len(mine) != 1:
            return None
        titles = find_all(screen, "~Boost$")
        hits = [u for u in find_all(screen, "~^Use 1$")
                if (owner := min((t for t in titles if t.cy < u.cy), key=lambda t: u.cy - t.cy, default=None))
                and abs(owner.cy - mine[0].cy) <= mine[0].h / 2]
        return hits[0] if len(hits) == 1 else None

    def boost_stock(self, screen: Screen) -> int | None:
        """The count above "Use 1"; prices sit on its row, to the left, so they never qualify."""
        use = self.boost_use(screen)
        if not use:
            return None
        count = find(screen, r"^[0-9OoIl|]{1,4}$", use, "above")
        if count:
            return parse_count(count.text)
        spot = (use.x - 0.2 * use.w, use.y - 2.2 * use.h, use.right + 0.2 * use.w, use.y - 0.7 * use.h)
        part = screen.image.crop(tuple(map(int, spot)))  # a lone digit missed in the whole read: that spot alone
        words = [w.text.strip(".,:;") for line in self.ocr.read(part, scale=max(2, 60 / part.height)) for w in line.words]
        return parse_count(words[0]) if len(words) == 1 else None

    def income_boost(self) -> None:
        """Shop > Boosts > "Use 1" on the Income Boost card, proved by the stock dropping by one."""
        ctx = Ctx(self.screen())
        try:
            self.go(ctx, "BoostsTab")
            stock = self.read_value(ctx, self.boost_stock)
            if stock is None:
                raise TaskFailedError("the Income Boost stock is unreadable")
            if stock == 0:
                self.boost_empty_until = now() + timedelta(minutes=30)
                log.info("Income Boost: none left.")
            else:
                ctx.screen = self.click('Income Boost "Use 1"', screen=ctx.screen, locate=self.boost_use, confirm=2,
                                        verify=lambda a: self.boost_stock(a) == stock - 1,
                                        safe_to_retry=lambda s: self.boost_stock(s) == stock)
                log.info("Income Boost: used one, %d left.", stock - 1)
        except TaskInterruptedError:
            raise
        except WatchdogError as e:
            self.record_failure("income boost", str(e))
            raise
        finally:
            try:
                self.go(ctx, "Main")
            except WatchdogError as e:
                log.info("Income boost: back to Main failed: %s", e)

    # ------------------------------------------------------------------ anti-idle
    def idle_spot(self, screen: Screen) -> Box | None:
        """Open game world: no text near it, safe to click."""
        margin = max(30, 0.065 * min(screen.width, 1.4 * screen.height))
        grid = sorted(((x, y) for y in (0.3, 0.4, 0.5, 0.6, 0.7) for x in (0.25, 0.35, 0.45, 0.55, 0.65, 0.75)),
                      key=lambda p: abs(p[0] - 0.5) + abs(p[1] - 0.5))
        for fx, fy in [(0.5, 0.5), (0.5, 0.32), (0.3, 0.4), (0.7, 0.4), (0.35, 0.62), (0.65, 0.62), *grid]:
            spot = Box(screen.width * fx, screen.height * fy, 0, 0, "game world")
            if any(b.contains(spot.x, spot.y, margin) for b in screen.boxes):
                continue
            try:
                check_click(screen, spot, "anti-idle", self.clicks_locked_until)
            except SafetyStopError:
                continue
            return spot
        return None

    def anti_idle(self) -> None:
        """A right-click on open game world, so Roblox's 20-minute idle kick never fires."""
        for look in range(3):
            if look:
                time.sleep(3)
            screen = self.screen()
            spot = self.idle_spot(screen)
            if spot:
                self.idle_retry_at = None
                self.click_at(screen.left + spot.x, screen.top + spot.y, right=True)
                self.park_cursor(screen)
                log.info("Anti-idle: right-clicked game world at %.0f,%.0f.", spot.x, spot.y)
                return
        self.idle_retry_at = now() + timedelta(minutes=1)
        log.info("Anti-idle: no open game world on screen; trying again in a minute.")

    # ------------------------------------------------------------------ failures
    def record_failure(self, what: str, why: str) -> None:
        """What the game looked like when a task failed, kept in memory for the API."""
        png = io.BytesIO()
        try:
            self.capture()[0].save(png, "PNG")
        except WatchdogError:
            pass
        self.failures.append(Failure(now(), what, why, png.getvalue()))
