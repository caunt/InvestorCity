"""The game as the watchdog sees and drives it: everything found by its text, every click proved by its effect, and
nothing near a purchase ever clicked."""

import logging
import re
import time
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from typing import NamedTuple

import numpy as np

from .screen import Box, Ocr, Screen, find, find_all, has, number
from .vm import Vnc, Windows

log = logging.getLogger("investorcity")

ESC, TAB, PERIOD, LEFT, UP, RIGHT = 0xFF1B, 0xFF09, 0x2E, 0xFF51, 0xFF52, 0xFF53  # VNC keysyms
NET_WORTH = "~NET WORTH"  # the top players board at spawn
BAR = ("~^Manage", "~^Workers$", "~Vehicles$")  # the bottom bar
PURCHASE = r"\bbuy\b|robux|\bR\$|purchase|premium"
DIALOG = r"^(buy|purchase|get robux)\b|\brobux\b|^Choose Player$"  # a purchase, or gifting one
QUESTS = "~Quests$"  # the Quests panel's title, "Sunshine City Quests"
TABS = (r"^\W*Dai\w*", r"^\W*Week\w*", r"^\W*Goal\w*")  # its tabs: a green dot hides a last letter ("Weekl")
NEVER = ("Sell", "Leave", "Respawn", "Delete", "Demolish", "Evict All", "Select")
STILL = 0.03  # the share of pixels that may change between two frames of a still game: its world moves behind


class TaskError(Exception):
    """A task did not work out; it is tried again later."""


class StoppedError(Exception):
    """The task must end: the game disconnected, or a stop was asked for."""


class UnsafeError(Exception):
    """A purchase dialog showed: no clicks for a day, a hunt stopped. A click refused alone is a TaskError: never made,
    tried again later (one OCR misread, '090' by a card, once stopped a hunt for hours)."""


def dialog(screen: Screen) -> bool:
    """A purchase dialog's text; in the Quests panel not a quest's: "Buy" and a number or two words more ("Buy your
    first car", "Buy 30 properties"; not a Buy button, nor "Buy Item")."""
    quests = SCREENS["Quests"](screen)
    quest = re.compile(r"^(?!.*(robux|R\$|[@©®]\s*\d))buy\s*(?!for\b)(\d|\S+\s+\S+)", re.IGNORECASE)
    return any(re.search(DIALOG, b.text, re.IGNORECASE) and not (quests and quest.match(b.text)) for b in screen.lines)


def disconnected(screen: Screen) -> bool:
    return has(screen, "~^Reconnect$") or has(screen, "Error Code")


def _manage(s: Screen) -> bool:
    if has(s, r"\S*Districts\b") and has(s, r"\S*Types\b"):
        return True
    titles = sorted(find_all(s, "~^Manage"), key=lambda b: b.y)  # the panel's big title far above the bar's button
    return len(titles) >= 2 and titles[0].h > 1.2 * titles[-1].h and titles[-1].y - titles[0].y > 8 * titles[-1].h


SCREENS: dict[str, Callable[[Screen], bool]] = {  # dialogs first: they sit on top of the panels
    "Applicants": lambda s: has(s, "~^Applicants") and (has(s, "~^Base Rent") or has(s, "~^Base Production")),
    "Tenancy": lambda s: has(s, "~^Tenancy for"),
    "RetailShop": lambda s: has(s, "~^Dashboard$") and has(s, "~^Staff$"),
    "BoostsTab": lambda s: has(s, "~^Passes$") and has(s, "~^Income Boost$"),
    "Shop": lambda s: has(s, "~^Passes$") and find(s, "~^Boosts$", "~^Passes$", "column") is not None,
    "Workers": lambda s: has(s, r"^.+\sWorkers$"),  # the panel's title: "Sunshine City Workers"
    "Quests": lambda s: has(s, QUESTS) and has(s, TABS[0]) and has(s, TABS[2]),
    "Manage": _manage,
    "Main": lambda s: any(has(s, b) for b in BAR),
}


class Route(NamedTuple):
    source: str
    target: str
    lands: tuple[str, ...]
    reads: int  # arriving by something disappearing takes two reads to be sure
    click: str  # a label, or "x:" and a dialog's title: its red X
    near: tuple[str, ...] = ()
    relation: str = "row"


_SHOP, _MANAGE = ("~^Shop$", BAR), ("~^Manage", ("~^Workers$", "~Vehicles$"))  # on the bar, not a panel's title
_WORKERS = ("~^Workers$", ("~^Manage", "~Vehicles$"))
ROUTES = (  # bar buttons toggle
    Route("Main", "Shop", ("Shop", "BoostsTab"), 1, *_SHOP),
    Route("Workers", "Shop", ("Shop", "BoostsTab"), 1, *_SHOP),
    Route("Shop", "BoostsTab", ("BoostsTab",), 1, "~^Boosts$", ("~^Passes$",), "column"),
    Route("Shop", "Main", ("Main",), 2, *_SHOP),
    Route("BoostsTab", "Main", ("Main",), 2, *_SHOP),
    Route("Main", "Manage", ("Manage",), 1, *_MANAGE),
    Route("Manage", "Main", ("Main",), 2, *_MANAGE),
    Route("Main", "Workers", ("Workers",), 1, *_WORKERS),
    Route("Workers", "Main", ("Main",), 2, *_WORKERS),
    Route("Main", "Quests", ("Quests",), 1, "~^Quests$"),
    Route("Quests", "Main", ("Main",), 2, f"x:{QUESTS}"),
    Route("Tenancy", "Manage", ("Manage",), 2, "x:~^Tenancy for"),
    Route("RetailShop", "Manage", ("Manage",), 2, "x:above:~^Dashboard$"),
    Route("Applicants", "Tenancy", ("Tenancy", "RetailShop"), 2, "x:~^Applicants"),
    Route("Applicants", "RetailShop", ("Tenancy", "RetailShop"), 2, "x:~^Applicants"),
)
POPUPS = (  # what shows it, and the key or the button that closes it
    ("Roblox menu", ("~Respawn$", "~Leave$"), ESC),
    ("purchase dialog", (dialog,), ESC),
    ("Offline Earnings", ("~^Offline Earnings",), "~^Collect$"),  # not the Workers tab's "...offline earnings cap"
    ("emote wheel", ("~Select an Emote",), PERIOD),
    ("player list", ("~^People$", "~^NetWorth$"), TAB),
)


def screen_name(screen: Screen) -> str:
    for name, test in SCREENS.items():
        with suppress(LookupError):  # an ambiguous anchor mid-animation: not this screen
            if test(screen):
                return name
    return "Unknown"


def shows(screen: Screen, label: str | Callable[[Screen], bool]) -> bool:
    return label(screen) if callable(label) else has(screen, label)


def popup(screen: Screen) -> tuple | None:
    return next((p for p in POPUPS if all(shows(screen, label) for label in p[1])), None)


def first_step(source: str, target: str) -> Route | None:
    """The first route on the shortest way from source to target."""
    first = {r.target: r for r in ROUTES if r.source == source}
    queue = deque(first)
    while queue:
        if (here := queue.popleft()) == target:
            return first[here]
        for r in ROUTES:
            if r.source == here and r.target != source and r.target not in first:
                first[r.target] = first[here]
                queue.append(r.target)
    return None


def label(target: str, near: str | tuple[str, ...] | Box | None = None, relation: str = "near") -> Callable:
    return lambda s: find(s, target, near, relation)


def gone(target: str) -> Callable[[Screen], bool]:
    return lambda s: not has(s, target)


def changed(a: Screen, b: Screen, box: Box | None = None) -> float:
    """The share of pixels (every second one looked at) that changed between two captures, or in a box of them."""
    x, y = np.asarray(a.image, dtype=np.int16), np.asarray(b.image, dtype=np.int16)
    if x.shape != y.shape:
        return 1.0
    if box:
        x0, y0 = max(0, int(box.x)), max(0, int(box.y))
        x, y = (
            x[y0 : int(box.bottom) + 1, x0 : int(box.right) + 1],
            y[y0 : int(box.bottom) + 1, x0 : int(box.right) + 1],
        )
    return float((np.abs(x[::2, ::2] - y[::2, ::2]).max(axis=2) > 24).mean()) if x.size else 1.0


def color_patch(screen: Screen, area: Box, test: Callable[[np.ndarray], np.ndarray]) -> Box | None:
    """Where the pixels in `area` whose RGB passes `test` are (every second one looked at)."""
    x0, y0 = max(0, int(area.x)), max(0, int(area.y))
    ys, xs = np.nonzero(
        test(np.asarray(screen.image)[y0 : int(area.bottom) + 1 : 2, x0 : int(area.right) + 1 : 2].astype(int))
    )
    if len(xs) < 20:
        return None
    return Box(x0 + 2 * xs.min(), y0 + 2 * ys.min(), 2 * (xs.max() - xs.min()), 2 * (ys.max() - ys.min()), "x")


def dot(screen: Screen, box: Box | None) -> bool:
    """A green dot at a label's top right corner: something to claim there."""
    if not box:
        return False
    green = lambda c: (c[..., 1] > 180) & (c[..., 0] < 140) & (c[..., 2] > 60) & (c[..., 2] < 190)
    h = box.h
    patch = color_patch(screen, Box(box.cx, box.y - 2.6 * h, box.w / 2 + 2 * h, 2.6 * h + box.h / 2), green)
    return bool(patch and 0.6 * h <= patch.w <= 2.5 * h and 0.6 * h <= patch.h <= 2.5 * h)


def close_x(screen: Screen, spec: str) -> Box | None:
    """The red X right of a dialog's title: a label, or "above:<label>", the line just above it (a shop's name sits
    above "Dashboard"). An icon, so found by its colour; the nearest one only."""
    title = min(find_all(screen, spec.removeprefix("above:")), key=lambda b: b.y, default=None)
    if title and spec.startswith("above:"):
        ref = title
        above = [b for b in screen.lines if 0.5 * ref.h < ref.cy - b.cy <= 4 * ref.h and ref.x < b.right]
        title = min((b for b in above if b.x < ref.right + 3 * ref.h), key=lambda b: ref.cy - b.cy, default=None)
    if not title:
        return None
    red = lambda c: (c[..., 0] > 200) & (c[..., 1] < 110)
    area = Box(title.right, title.cy - 1.6 * title.h, 12 * title.h, 3.2 * title.h)
    found = color_patch(screen, area, lambda c: red(c) & (c[..., 2] < 110))
    if found and found.w > 2.2 * title.h:  # several red things: the nearest
        found = color_patch(screen, Box(found.x, area.y, 2.2 * title.h, area.h), red)
    return found


class Game:
    def __init__(self, vnc: Vnc, windows: Windows, ocr: Ocr) -> None:
        self.vnc, self.windows, self.ocr = vnc, windows, ocr
        self.check: Callable[[], None] = lambda: None  # raises StoppedError when a stop was asked for
        self.locked_until = self.boost_empty_until = 0.0  # locked: a purchase dialog came after a click
        self.last: Screen | None = None

    def capture(self) -> Screen:
        """The Roblox window, in front, not read yet."""
        if not (w := self.windows.window()):
            raise StoppedError("Roblox has no window")
        if not w["front"]:
            raise TaskError("Roblox is not in front")
        desktop = self.vnc.screenshot()
        left, top = max(0, w["x"]), max(0, w["y"])
        image = desktop.crop((left, top, min(desktop.width, w["x"] + w["w"]), min(desktop.height, w["y"] + w["h"])))
        return Screen([], image, left, top)

    def settle(self, timeout: float = 2.5) -> Screen:
        """A capture once the window stops changing (animations take a frame or two), not read yet."""
        last, deadline = self.capture(), time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(0.1)
            if changed(last, now := self.capture()) < STILL:
                return now
            last = now
        return last

    def read(self, thorough: bool = False, capture: Screen | None = None) -> Screen:
        self.last = capture or self.capture()
        self.last.lines = self.ocr.read(self.last.image, thorough)
        return self.last

    def screen(self, thorough: bool = False, settle: bool = False) -> Screen:
        """A read inside a task: a disconnect or a stop ends the task at once."""
        if disconnected(screen := self.read(thorough, self.settle() if settle else None)):
            raise StoppedError("disconnected")
        self.check()
        return screen

    def wait(self, until: Callable[[Screen], bool], reads: int = 1, timeout: float = 12) -> Screen | None:
        """Read the still window until `until` holds `reads` times in a row, or the time is up after 3 reads. A read
        after one that did not hold is thorough: one OCR miss must not look like something gone."""
        deadline, streak, n = time.monotonic() + timeout, 0, 0
        while True:
            n += 1
            late = time.monotonic() >= deadline
            if until(screen := self.screen(thorough=late or (n > 1 and not streak), settle=True)):
                if (streak := streak + 1) >= reads:
                    return screen
            elif late and n >= 3:
                return None
            else:
                streak = 0
                time.sleep(0.3)

    def unsafe(self, screen: Screen, box: Box) -> str | None:
        """Why clicking the middle of `box` could spend Robux or break something, if it could."""
        if time.monotonic() < self.locked_until:
            return "clicks are off for a day after a purchase dialog"
        if re.search(PURCHASE, box.text, re.IGNORECASE) or dialog(screen):
            return "purchase text or a purchase dialog"
        if box.cy < 40:
            return "the title bar"
        uses = find_all(screen, "~^Use")
        dangers = [
            b
            for b in screen.lines
            if re.search(PURCHASE, b.text, re.IGNORECASE)
            or re.match(r"^[@©®]\s*\d|^0[\dOo]{2,}", b.text)  # a price, the Robux icon read in front of it
            or (number(b.text) and any(abs(u.cy - b.cy) <= u.h and b.right <= u.x for u in uses))
        ] + [b for word in NEVER for b in find_all(screen, f"~{word}$")]
        near = next((b for b in dangers if b.near(box.cx, box.cy, max(8, b.h))), None)
        return f"next to '{near.text}'" if near else None

    def tap(self, screen: Screen, box: Box, what: str, right: bool = False) -> None:
        if reason := self.unsafe(screen, box):
            error = UnsafeError if time.monotonic() < self.locked_until else TaskError
            raise error(f"not clicking '{what}': {reason}")
        self.vnc.click(screen.left + box.cx, screen.top + box.cy, right)
        self.vnc.pointer(screen.left + screen.width / 2, screen.top + 12)  # a cursor on a button hides its label

    def click(
        self,
        what: str,
        locate: Callable[[Screen], Box | None],
        verify: Callable[[Screen], bool],
        screen: Screen | None = None,
        reads: int = 1,
        undone: Callable[[Screen], bool] | None = None,
        settle: float = 6,
    ) -> Screen:
        """Click what `locate` finds once it holds still, then read until `verify` holds `reads` times. Up to two more
        clicks, only when `undone` shows on two reads that the last one did nothing."""

        def where(s: Screen) -> Box | None:
            with suppress(LookupError):  # on screen several times: as good as not there
                return locate(s)
            return None

        screen = screen or self.screen()
        for attempt in range(3 if undone else 1):
            if attempt and not (screen := self.wait(undone, 2, timeout=0)):
                raise TaskError(f"'{what}' not confirmed, and not provably undone")
            if not (box := where(screen) or where(screen := self.screen(thorough=True))):
                raise TaskError(f"'{what}' is not on screen")
            for _ in range(3):
                time.sleep(0.2)
                frame = self.capture()  # around it unchanged since the read: still, and the read still holds
                if (
                    changed(screen, frame) < STILL
                    and changed(screen, frame, Box(box.cx - 60, box.cy - 60, 120, 120)) < 0.005
                ):
                    break
                if again := where(seen := self.screen()) or where(seen := self.screen(thorough=True)):
                    still = abs(again.cx - box.cx) <= settle and abs(again.cy - box.cy) <= settle
                    screen, box = seen, again
                    if still:
                        break
                elif (
                    changed(screen, seen) < STILL
                    and changed(screen, seen, Box(box.cx - 60, box.cy - 60, 120, 120)) < 0.15
                ):
                    break  # unread now, but only a little moves by it: a blinking "!" badge
            else:
                raise TaskError(f"'{what}' did not hold still")
            self.tap(screen, box, what)
            began, near = time.monotonic(), Box(box.cx - 60, box.cy - 60, 120, 120)
            while time.monotonic() - began < 1.5:  # a read before the click shows makes the next one thorough
                if changed(screen, frame := self.capture()) >= STILL or changed(screen, frame, near) >= 0.02:
                    break
                time.sleep(0.1)
            if after := self.wait(lambda s: dialog(s) or verify(s), reads):
                if dialog(after):  # refused before the click, so it came from it
                    self.locked_until = time.monotonic() + 24 * 3600
                    self.vnc.key(ESC)  # never the mouse near its Buy button
                    raise UnsafeError(f"a purchase dialog after clicking '{what}': Esc pressed, no clicks for 24 h")
                return after
            screen = self.last
        raise TaskError(f"click on '{what}' not confirmed")

    def clear_popups(self, screen: Screen | None = None) -> Screen:
        screen = screen or self.screen()
        for _ in range(4):
            if not (shown := popup(screen)):
                return screen
            name, labels, action = shown
            log.info("Popup: %s.", name)
            if isinstance(action, int):
                self.vnc.key(action)
                if not (screen := self.wait(lambda s, shown=labels[0]: not shows(s, shown), 2)):
                    raise TaskError(f"the {name} did not close")
            else:
                amount = next((b.text for b in screen.lines if b.text.startswith("+$")), "")
                undone = lambda s, shown=labels[0]: has(s, shown)
                screen = self.click(action, label(action, labels[0]), gone(labels[0]), screen, 2, undone)
                log.info("Collected offline earnings %s.", amount)
        raise TaskError("popups keep coming back")

    def go(self, target: str, screen: Screen | None = None) -> Screen:
        """Walk to a screen, one proved click at a time. Bar buttons toggle, so a move not confirmed is decided again
        from what the screen shows, never clicked twice blindly."""
        misses = 0
        for _ in range(6):
            screen = self.clear_popups(screen or self.screen(thorough=True))
            if (here := screen_name(screen)) == "Unknown":  # often a panel mid-animation
                if not (screen := self.wait(lambda s: screen_name(s) != "Unknown")):
                    raise TaskError(f"unknown game screen (going to {target})")
                here = screen_name(screen)
            if here == target:
                return screen
            if not (step := first_step(here, target)):
                raise TaskError(f"no way from {here} to {target}")
            log.info("Screen: %s -> %s.", here, step.target)
            if step.click.startswith("x:"):
                locate = lambda s, title=step.click[2:]: close_x(s, title)
            else:
                locate = label(step.click, step.near or None, step.relation)
            try:
                screen = self.click(
                    step.click, locate, lambda s, step=step: screen_name(s) in step.lands, screen, step.reads
                )
                misses = 0
            except TaskError as e:
                if (misses := misses + 1) == 2:
                    raise TaskError(f"{e} (going {here} -> {step.target}, twice)") from e
                screen = None
        raise TaskError(f"{target} not reached in 6 moves")

    def boost_stock(self, screen: Screen) -> tuple[Box | None, int | None]:
        """The Income Boost card's "Use 1" (cards are stacked; titles may read "IncomeBoost") and the count above it,
        a lone digit missed in the whole read read again alone. Prices sit left of "Use 1", so they never qualify."""
        titles, mine = find_all(screen, "boost$"), find_all(screen, "~^Income Boost$")
        owner = lambda u: min((t for t in titles if t.cy < u.cy), key=lambda t: u.cy - t.cy, default=None)
        uses = [
            u
            for u in find_all(screen, "~^Use 1$")
            if len(mine) == 1 and (t := owner(u)) and abs(t.cy - mine[0].cy) <= mine[0].h / 2
        ]
        if len(uses) != 1:
            return None, None
        if not (count := find(screen, r"^[0-9OoIl|]{1,4}$", use := uses[0], "above")):
            spot = (use.x - 0.2 * use.w, use.y - 1.5 * use.h, use.right + 0.2 * use.w, use.y - 0.1 * use.h)
            words = self.ocr.read(screen.image.crop(tuple(map(int, spot))), thorough=True, scale=2)
            count = words[0] if len(words) == 1 else None
        value = number(count.text.strip(".,:;")) if count else None
        return use, None if value is None else int(value)

    def income_boost(self) -> None:
        """Shop > Boosts > "Use 1" on the Income Boost card, proved by its stock dropping by one."""
        if time.monotonic() < self.boost_empty_until:
            return
        screen = self.go("BoostsTab")
        try:
            stock = self.boost_stock(screen := self.screen(thorough=True))[1]
            if stock is None or stock != self.boost_stock(screen := self.screen(thorough=True))[1]:
                raise TaskError("the Income Boost stock is unreadable")
            if stock == 0:
                self.boost_empty_until = time.monotonic() + 1800
                log.info("Income Boost: none left.")
                return
            left = lambda n: lambda s: self.boost_stock(s)[1] == n
            self.click(
                'Income Boost "Use 1"', lambda s: self.boost_stock(s)[0], left(stock - 1), screen, 2, left(stock)
            )
            log.info("Income Boost: used one, %d left.", stock - 1)
        finally:
            self.go("Main")

    def quests(self) -> None:
        """Quests' rewards, whenever its button shows a green dot: on each tab with a dot, every Claim, its list
        scrolled down to find them (Goals is long; claimed ones go to its end)."""
        claims = lambda s: sorted(find_all(s, "~^Claim$"), key=lambda b: b.y)
        names = lambda s: [b.text for b in s.lines if re.search("[a-z]{3}", b.text, re.IGNORECASE)]

        def claim(screen: Screen) -> Screen:
            button, n = claims(screen)[0], len(claims(screen))
            row = [b for b in screen.lines if abs(b.cy - button.cy) <= 2 * b.h and b.right < button.x]
            quest = next(
                (b.text for b in sorted(row, key=lambda b: b.y) if re.search("[a-z]{3}", b.text, re.IGNORECASE)), "?"
            )
            fewer, same = lambda s: len(claims(s)) < n, lambda s: len(claims(s)) >= n
            screen = self.click(f"Claim '{quest}'", lambda s: next(iter(claims(s)), None), fewer, screen, 2, same)
            log.info("Quests: claimed '%s'.", quest)
            return screen

        screen = self.go("Main")
        with suppress(LookupError):
            if not dot(screen, find(screen, "~^Quests$")):
                return
        screen = self.go("Quests", screen)
        try:
            dots = 0
            for tab in TABS:
                button = None
                with suppress(LookupError):
                    button = find(screen, tab)
                if not dot(screen, button):
                    continue
                dots += 1
                self.tap(screen, button, button.text)  # proved by the Claims it shows
                time.sleep(1)
                screen = self.screen(thorough=True)
                if not (title := min(find_all(screen, QUESTS), key=lambda b: b.y, default=None)):
                    raise TaskError("the Quests panel closed")
                x, y, still = screen.left + title.cx, screen.top + title.cy + 7 * title.h, 0
                for _ in range(30):  # down the list, claiming
                    if claims(screen):
                        screen, still = claim(screen), 0
                        continue
                    if still >= 2:
                        raise TaskError(f"Quests' {button.text} shows a dot, and no Claim")
                    before = names(screen)
                    self.vnc.wheel(x, y, False)
                    screen = self.screen(settle=True)
                    still = still + 1 if names(screen) == before else 0
            if not dots:
                raise TaskError("the Quests button shows a dot, and none of its tabs does")
        finally:
            self.go("Main")

    def anti_idle(self) -> None:
        """A right-click on open game world, away from all text, so Roblox's 20-minute idle kick never comes, and the
        camera zoomed out there: in first person Roblox holds the mouse in the middle, and no click lands."""
        screen = self.screen()
        margin = max(30, 0.065 * min(screen.width, 1.4 * screen.height))
        spots = [(x / 10, y / 10) for x in range(2, 9) for y in range(3, 8)]  # the middle first
        for fx, fy in sorted(spots, key=lambda f: (f[0] - 0.5) ** 2 + (f[1] - 0.5) ** 2):
            spot = Box(screen.width * fx, screen.height * fy, 0, 0)
            if not any(b.near(spot.x, spot.y, margin) for b in screen.lines) and not self.unsafe(screen, spot):
                self.tap(screen, spot, "anti-idle", right=True)
                for _ in range(10):
                    self.vnc.wheel(screen.left + spot.x, screen.top + spot.y, False, pause=0.1)
                self.vnc.pointer(screen.left + screen.width / 2, screen.top + 12)
                log.info("Anti-idle: right-clicked the game world at %.0f,%.0f.", spot.x, spot.y)
                return
        raise TaskError("no open game world on screen for the anti-idle click")

    def leaderboard(self) -> list[dict[str, int | str | None]]:
        """The NET WORTH board at spawn, read from close by, with the camera as a join leaves it: turned (arrow keys)
        until the board's title shows, the board brought straight ahead and below the top bar (clear of the chat, top
        left), and the player (an engine skin the camera follows) walked up to it until its title is large; the board
        under the title then read at 4x. A read that misses the title is retried."""
        title = lambda s: min(find_all(s, NET_WORTH), key=lambda b: b.y, default=None)
        screen = self.go("Main")
        for _ in range(24):  # 0.3 s of an arrow turns ~36 degrees (0.1 s may not register): two turns
            if board := title(screen := self.screen(thorough=True)):
                break
            self.vnc.key(RIGHT, 0.3)
        else:
            return []
        misses = 0
        x, y = screen.left + screen.width / 2, screen.top + screen.height * 0.6
        for _ in range(30):
            if board.y < 0.14 * screen.height:  # under the top bar: a right-drag up tilts the camera up
                self.vnc.pointer(x, y)
                time.sleep(0.2)
                for dy in range(0, -24, -4):
                    self.vnc.pointer(x, y + dy, 4)
                    time.sleep(0.05)
                self.vnc.pointer(x, y - 20)
            elif (off := board.cx - screen.width / 2) and abs(off) > 0.1 * screen.width:  # ~700 px of turn a second
                self.vnc.key(LEFT if off < 0 else RIGHT, min(0.25, max(0.15, abs(off) / 900)))
            elif board.h < 0.03 * screen.height:
                self.vnc.key(UP, 0.4)
            else:
                break
            while not (found := title(screen := self.screen(thorough=True))) and misses < 3:
                misses += 1
            if not (board := found):
                return []
        area = (board.cx - 1.6 * board.w, board.y - board.h, board.cx + 1.6 * board.w, board.bottom + 20 * board.h)
        crop = screen.image.crop(tuple(max(0, int(v)) for v in area))
        return board_rows(Screen(self.ocr.read(crop, scale=4), crop))


def board_rows(screen: Screen) -> list[dict[str, int | str | None]]:
    """Rows under the board's title: '#1', and right of it the name over the net worth ('$75,405,009,117,741').
    Net worths out of order with their ranks are misreads: the longest run in order is kept."""
    if not (title := min(find_all(screen, NET_WORTH), key=lambda b: b.y, default=None)):
        return []
    near = [b for b in screen.lines if b.y > title.bottom and abs(b.cx - title.cx) < 3 * title.w]
    rows = {}
    for rank in near:
        if not (m := re.fullmatch(r"#\s*(\d{1,3})", rank.text)):
            continue
        right = [b for b in near if b.x > rank.right - 2 and abs(b.cy - rank.cy) <= 2 * max(rank.h, 8)]
        money = [b for b in right if re.fullmatch(r"\$[\dOoIl|][\d.,OoIl|]{4,}", b.text)]
        if not (worth := min(money, key=lambda b: abs(b.cy - rank.cy), default=None)):
            continue
        names = [b for b in right if b.cy < worth.cy - 0.3 * worth.h and not b.text.startswith("$")]
        name = min(names, key=lambda b: worth.cy - b.cy, default=None)
        digits = re.sub(r"\D", "", worth.text.translate(str.maketrans("OoIl|", "00111")))
        rows[int(m[1])] = {"rank": int(m[1]), "name": name.text if name else None, "net_worth": int(digits)}
    runs: list[list[dict[str, int | str | None]]] = []
    for row in (rows[k] for k in sorted(rows)):
        before = max((r for r in runs if r[-1]["net_worth"] >= row["net_worth"]), key=len, default=[])
        runs.append([*before, row])
    return max(runs, key=len, default=[])
