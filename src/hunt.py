"""The hunt, run only when asked for: in every building (or one), each renter below the stars wanted for renters, or
staff member below those wanted for staff, is replaced by an applicant who has them, one at a time, drawing applicants
for as long as that takes; all done, every building is looked at again (a look misses some), until three looks in a row
hire no one. Applicants come to every building at once, each list filling up while away: the buildings that need
someone are visited in turns, one Deny All round at each, drawing on in one only while the next one's list is still
refilling.

Rentals open Tenancy (renters, Evict, "Find Renters"); shops, research facilities and venues open a dashboard (staff,
Fire, "Recruit"). Both lead to Applicants, listed best first, where Deny All draws a new list."""

import logging
import re
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from itertools import pairwise
from statistics import fmean
from typing import Any, NamedTuple

import numpy as np

from .game import ROUTES, Game, StoppedError, TaskError, UnsafeError, close_x, color_patch, screen_name
from .screen import Box, Screen, canon, edit_distance, find_all, has, number, stars

log = logging.getLogger("investorcity")

DENY, DENY_ALL = r"^\W*Den[yguvj]\W*$", r"^\W*De[nmr][yguvj]\W*A[l1I|!]{2}\W*$"
REFILL = 20.0  # seconds for an applicant list to fill again, when the Workers tab is unreadable (inbox 10, every 2 s)
WORKERS = {"Real Estate Agent": r"^\W*(\d+)", "Telemarketer": r"([\d.]+)\s*s\b"}  # inbox size; seconds an applicant
NAME = re.compile(r"^[A-Za-z][A-Za-z'\-]{2,}( [A-Za-z0-9][A-Za-z0-9'\-]*)*$")


class Kind(NamedTuple):
    pane: str  # the building pane's tab with its workers
    dialog: str
    remove: str
    hire: str
    value: str
    base: str


_STAFF = ("RetailShop", "~Fire$", r"\bRec[a-z0-9|]{2,5}t\W*$", r"\+?[\dOoIl|]+\s*/\s*min", "~^Base Production")
_TAB = r"^(\S{1,2}\s*)?%s(\s*\S)?$"  # a tab's label: its icon may read in front ("oProduction"), a "!" badge after
KINDS = (
    Kind(_TAB % "Rent[eo]rs", "Tenancy", "~Evict$", "~^Find Renters$", r"\$[\dOoIl|][\d,.OoIl|]*", "~^Base Rent"),
    Kind(_TAB % "Reta[il1|]{2}", *_STAFF),
    Kind(_TAB % "Product[il1|]on", *_STAFF),
    Kind(_TAB % "Venue", *_STAFF),
)


@dataclass
class Card:
    name: str
    value: float | None
    stars: int | None
    value_box: Box
    button: Box | None = None
    wage: Box | None = None
    key = property(lambda c: f"{canon(c.name)}|{c.value}")

    def same(self, other: "Card", slack: int = 2) -> bool:
        return self.value == other.value and edit_distance(canon(self.name), canon(other.name)) <= slack

    def below(self, wanted: int) -> bool:
        return self.stars is not None and self.stars < wanted


def row_number(screen: Screen, label: str, pattern: str) -> float | None:
    """The number right of a label on its row: 'Base Rent - $330,000'."""
    if not (a := next(iter(find_all(screen, label)), None)):
        return None
    row = sorted((b for b in screen.lines if abs(b.cy - a.cy) <= max(a.h, b.h) and b.right > a.x), key=lambda b: b.x)
    return next(
        (n for b in row for m in re.finditer(pattern, b.text, re.IGNORECASE) if (n := number(m[0])) is not None), None
    )


def slots(screen: Screen) -> tuple[int, int, Box] | None:
    """'Occupancy - 1/1' or '0/3 hired': (taken, places, where)."""
    for b in screen.lines:
        if (m := re.match(r"(?i)^(occupancy\W*)?([\dOoIl|]+)\s*/\s*([\dOoIl|]+)(\s*hired)?$", b.text)) and (
            m[1] or m[4]
        ):
            return int(number(m[2]) or 0), int(number(m[3]) or 0), b
    return None


def cards(screen: Screen, kind: Kind, base: float | None, button: str = "") -> list[Card]:
    """Applicant and renter cards hang off their button (Accept, Evict): the nearest value above it. Staff cards are a
    value with the wage right under it, and Fire under that. A card's name is the line just above its value."""

    def card(value: Box, button: Box | None, wage: Box | None = None) -> Card:
        names = [
            b
            for b in screen.lines
            if 0.4 * value.h < value.cy - b.cy <= 2.5 * value.h
            and min(abs(b.x - value.x), abs(b.right - value.right)) <= 2 * value.h
            and re.search(r"[A-Za-z]{2}", b.text)
            and not re.search(r"\$|/min|\d\s*/\s*\d", b.text)  # not money, not "10/10 hired"
        ]
        name = min(names, key=lambda b: value.cy - b.cy, default=None)
        amount = number(m[0]) if (m := re.search(kind.value, value.text, re.IGNORECASE)) else None
        return Card(name.text.strip() if name else "?", amount, stars(amount, base), value, button, wage)

    values = [b for b in screen.lines if re.search(rf"^\W*{kind.value}\W*$", b.text, re.IGNORECASE)]
    found: list[Card] = []
    if button or kind.dialog == "Tenancy":
        for btn in find_all(screen, button or kind.remove):
            h = max(8, btn.h)
            above = [
                v
                for v in values
                if 0.5 * h < btn.cy - v.cy <= 5 * h and btn.x - 2.5 * btn.w < v.right and v.x < btn.x + 3 * btn.w
            ]
            if (v := min(above, key=lambda v: btn.cy - v.cy, default=None)) and not any(
                c.value_box.overlaps(v) for c in found
            ):
                found.append(card(v, btn))
        return found
    for v in values:
        h = max(8, v.h)
        under = [b for b in screen.lines if 0.6 * h < b.cy - v.cy <= 2.5 * h and abs(b.right - v.right) <= 2 * h]
        if wage := min(
            (b for b in under if re.search(r"^\W*\$[\dOoIl|][\d,.OoIl|]*[KMB]?\W*$", b.text)),
            key=lambda b: b.cy,
            default=None,
        ):
            fires = [
                b
                for b in find_all(screen, kind.remove)
                if 0 < b.cy - wage.cy <= 2.5 * h and v.x - 5 * h < b.right and b.x < v.right + 2 * h
            ]
            found.append(card(v, min(fires, key=lambda b: b.cy, default=None), wage))  # no wage: a dashboard figure
    return found


def remove_button(screen: Screen, worker: Card) -> Box | None:
    """The card's button, or a Fire button OCR missed: the salmon-red patch under the wage, a whole button's size (a
    card at a list's end shows a sliver of its Fire above the orange Recruit button: the two read as one patch)."""
    if worker.button or not worker.wage:
        return worker.button
    h, v = max(8, worker.value_box.h), worker.value_box
    salmon = lambda c: (c[..., 0] > 220) & (abs(c[..., 1] - 90) <= 35) & (abs(c[..., 2] - 88) <= 33)
    patch = color_patch(screen, Box(v.x - 5 * h, worker.wage.bottom + 1, v.w + 7 * h, 3 * h), salmon)
    return patch if patch and 0.4 * h <= patch.h <= 1.6 * h and patch.w <= 5 * h else None


def find_deny_all(screen: Screen) -> Box | None:
    """OCR's passes read "Deny All" a few px apart: reads close together are one button, far apart are none."""
    hits = find_all(screen, DENY_ALL)
    if hits and all(
        abs(b.cx - hits[0].cx) <= max(b.w, hits[0].w) / 2 and abs(b.cy - hits[0].cy) <= max(b.h, hits[0].h)
        for b in hits
    ):
        return hits[0]
    return None


def held(now: list[tuple[str, float]], before: list[tuple[str, float]], slack: float) -> bool:
    """Whether things held still: most of now's (name, place) are where the same name was (OCR reads one more or
    less; equal names in rows a notch apart would pass for still otherwise)."""
    near = [any(k == key and abs(a - b) <= slack for key, b in before) for k, a in now]
    return 2 * sum(near) > len(near)


def worker(screen: Screen, name: str, pattern: str) -> float | None:
    """A Workers tab card's number: the first under its name that pattern matches."""
    for n in find_all(screen, f"~^{name}$"):
        under = sorted(
            (b for b in screen.lines if 0 < b.cy - n.cy <= 4.5 * n.h and abs(b.x - n.x) <= 3 * n.h), key=lambda b: b.cy
        )
        if (value := number(next((m[1] for b in under if (m := re.search(pattern, b.text))), ""))) is not None:
            return value
    return None


def slot_change(before: tuple[int, int, Box] | None, change: int) -> Callable[[Screen], bool]:
    return lambda s: before is not None and (after := slots(s)) is not None and after[0] == before[0] + change


# ------------------------------------------------------------------ the Manage list of buildings
@dataclass
class Grid:
    """The building list: under the filter row (Profit ... Types), above the bottom bar."""

    left: float
    right: float
    top: float
    bottom: float
    text: float
    band: tuple[float, float] = (0, 0)  # the scroll bar: between the names and the open building's pane
    thumb_x: float | None = None


@dataclass
class Walk:
    """What walking the building list taught, kept for the next walk: each place counted in the whole list (column,
    y), in reading order, and the scroll bar's thumb as the measure of scrolling: where it was at a known offset, and
    the thumb pixels moved for list pixels moved."""

    grid: tuple[float, ...]
    thumb: float | None  # at offset
    offset: float = 0.0
    pitch: float = 0.0
    seen: list[tuple[int, float]] = field(default_factory=list)
    moved: list[float] = field(default_factory=lambda: [0.0, 0.0])
    rate = property(lambda w: w.moved[1] / w.moved[0] if w.moved[0] > 100 and w.moved[1] > 3 else None)

    def next(self) -> tuple[int, float]:
        """Where the next place to count must be: right of the last one counted, or the next row's first."""
        if not self.seen:
            return 0, 0.0
        column, y = self.seen[-1]
        return (1, y) if column == 0 else (0, y + self.pitch)


class Place(NamedTuple):
    box: Box
    column: int
    money: bool


def places(screen: Screen, grid: Grid) -> list[Place]:
    """Building names: label-sized, with money just above or aligned with another name (not picture text). A name OCR
    reads as two words ("Gaming", "Resort") is put back together, so its middle holds still."""
    names: list[Box] = []
    for b in sorted(screen.lines, key=lambda b: b.x):
        if (
            grid.left < b.cx < grid.right
            and grid.top < b.cy < grid.bottom
            and grid.text * 0.8 <= b.h <= grid.text * 2.5
        ):
            if (
                i := next(
                    (i for i, o in enumerate(names) if abs(o.cy - b.cy) < 0.5 * b.h and 0 <= b.x - o.right < 1.5 * b.h),
                    None,
                )
            ) is not None:
                o = names[i]
                names[i] = Box(
                    o.x, min(o.y, b.y), b.right - o.x, max(o.bottom, b.bottom) - min(o.y, b.y), f"{o.text} {b.text}"
                )
            else:
                names.append(b)
    names = [n for n in names if NAME.match(n.text.strip())]
    found = []
    for n in names:
        money = any(
            re.search(r"\d", b.text) and 0.6 * n.h < n.cy - b.cy < 3.5 * n.h and n.x - n.h < b.right < n.right + n.h
            for b in screen.lines
        )
        aligned = any(o is not n and abs(o.cx - n.cx) <= grid.text and abs(o.cy - n.cy) > 2 * grid.text for o in names)
        if money or aligned:
            found.append(Place(n, int(n.cx >= (grid.left + grid.right) / 2), money))
    return sorted(found, key=lambda p: (p.box.cy, p.box.cx))


def manage_grid(screen: Screen) -> Grid | None:
    if not (types := min(find_all(screen, r"\S*Types\b"), key=lambda b: b.y, default=None)):
        return None
    row = [b for b in screen.lines if abs(b.cy - types.cy) <= max(b.h, types.h) and b.x < types.x]
    if not (profit := min((b for b in row if re.match(r"(?i)\W*Profit", b.text)), key=lambda b: b.x, default=None)):
        if not (districts := next((b for b in row if re.search(r"(?i)Districts\b", b.text)), None)):
            return None  # the filter buttons scale together: Profit = Districts - 2.27 x (Types - Districts)
        profit = Box(districts.x - 2.27 * (types.x - districts.x), districts.y, districts.w * 0.75, districts.h)
    bar = max(
        (b for n in ("~^Workers$", "~Vehicles$", "~^Manage") for b in find_all(screen, n)),
        key=lambda b: b.y,
        default=None,
    )
    grid = Grid(
        profit.x - 3 * profit.h,
        types.x + 2 * types.w,
        types.bottom,
        bar.y - 10 if bar and bar.y > types.y + 4 * types.h else screen.height,
        profit.h,
    )
    if names := places(screen, grid):
        start = max(p.box.right for p in names) + 4
        pane = [b.x for b in screen.lines if b.x > start + 4 and grid.top < b.cy < grid.bottom]
        grid.band = (start, min(pane) - 4 if pane else start + 6 * grid.text)
    return grid


def on_rows(found: list[Place], pitch: float) -> list[Place]:
    """Only names a whole number of rows from one with money above it."""
    anchors = [p for p in found if p.money] or found
    return [p for p in found if any(abs((r := (p.box.cy - a.box.cy) / pitch) - round(r)) <= 0.12 for a in anchors)]


def row_pitch(found: list[Place]) -> float | None:
    gaps = [b - a for c in (0, 1) for a, b in pairwise(sorted(p.box.cy for p in found if p.column == c)) if b - a > 20]
    return min(gaps, default=None)


def scroll_shift(before: list[Place], after: list[Place]) -> float | None:
    """How far the list moved up: the median shift of same-named labels in the same column."""
    shifts = []
    for a in after:
        same = [b.box.cy - a.box.cy for b in before if (b.column, canon(b.box.text)) == (a.column, canon(a.box.text))]
        shifts += [min(d for d in same if d >= -3)] if any(d >= -3 for d in same) else []
    return sorted(shifts)[(len(shifts) - 1) // 2] if shifts else None


def scroll_thumb(screen: Screen, grid: Grid) -> float | None:
    """The scroll bar's thumb, a small dark square: the true measure of how far the list moved (rows of one building
    look alike, and a notch moves anything from 25 to 200+ px)."""
    brightness = np.asarray(screen.image).astype(int).sum(axis=2)
    y0, y1 = int(max(0, grid.top - 3 * grid.text)), int(grid.bottom - 2 * grid.text)
    hits = []
    for x in range(int(grid.band[0]), int(min(brightness.shape[1], grid.band[1])), 2):
        column = brightness[y0:y1, x]
        background, start = sorted(column)[len(column) // 2], None
        for i, dark in enumerate([*(background - 80 < v < background - 20 for v in column), False]):
            if dark and start is None:
                start = i
            elif not dark and start is not None:
                if min(8, 0.6 * grid.text) <= i - start <= max(20, 1.2 * grid.text):
                    hits.append((x, y0 + (start + i) / 2))
                start = None
    squares = [
        g
        for g in ([h for h in hits if abs(h[1] - y) <= 2] for _, y in hits)
        if len(g) >= 3
        and max(h[0] for h in g) - min(h[0] for h in g) <= max(14, 0.9 * grid.text)  # not a bar
        and (grid.thumb_x is None or abs(fmean(h[0] for h in g) - grid.thumb_x) <= 5)  # it stays in its column
    ]
    if not (square := max(squares, key=len, default=None)):
        return None
    grid.thumb_x = fmean(h[0] for h in square)
    return fmean(h[1] for h in square)


class Hunter:
    """Runs only when started, until complete or stopped. All it knows is in memory: the building to look at next
    (None once all were), and the ones that need someone, in turn order."""

    def __init__(self, game: Game) -> None:
        self.game, self.job, self.screen, self.stars = game, None, None, 6  # stars: wanted in the building at hand
        self.walk: Walk | None = None

    def start(self, renters: int = 6, workers: int = 5, building: int | None = None) -> dict[str, Any]:
        self.job = {
            "renters": renters,
            "workers": workers,
            "only": building,
            "building": building or 1,
            "todo": {},
            "hired": 0,
            "quiet": 0,  # looks at every building in a row that hired no one
            "last": 0,  # hired as of the last of them
            "failing": 0,
            "applicants": {},
            "started": time.time(),
        }
        self.walk = None  # buildings may have been bought or sold since
        where = f"building #{building}" if building else "every building"
        log.info("Hunt for %d* renters and %d* workers started (%s).", renters, workers, where)
        return self.job

    def stop(self) -> None:
        if self.job:
            log.info("Hunt stopped (%d buildings in turns): %s.", len(self.job["todo"]), self.summary())
        self.job = None

    def run(self) -> None:
        """A look at each building, then turns until all are done, then looks again, three in a row hiring no one
        ending it: one round of applicants at each, drawing on while the next one's list is still refilling (all along
        when it is the last). Leaving the game ends this call; the next one carries on. Visits failing in a row (a
        mouse held by the camera, a stuck screen) restart Roblox."""

        def check() -> None:
            if not self.job:
                raise StoppedError("the hunt was stopped")

        self.game.check = check
        try:
            if self.job and "refill" not in self.job:
                self.job["refill"] = self.refill()
            while job := self.job:
                todo, number = job["todo"], job["building"]
                if number is None:
                    if not todo:  # a roster read short, a worker's stars misread: looked at again, some need someone
                        job["quiet"], job["last"] = job["quiet"] + 1 if job["hired"] == job["last"] else 0, job["hired"]
                        if job["quiet"] >= 3:
                            log.info(
                                "Hunt complete, 3 looks at every building in a row hired no one: %s.", self.summary()
                            )
                            self.job = None
                            return
                        log.info("Hunt: every building done, %s; looking at each again.", self.summary())
                        job["building"] = job["only"] or 1
                        continue
                    number = next(iter(todo))
                entry = todo.get(number) or {"since": time.time(), "drawn": 0, "check": True, "fails": 0, "seen": 0.0}
                after = next((e for n, e in todo.items() if n != number), None)  # the next in turn
                until = 0.0 if job["building"] is not None else after["seen"] + job["refill"] if after else float("inf")
                try:
                    done = self.visit(number, entry, until)
                    entry["fails"] = job["failing"] = 0
                except TaskError as e:
                    log.info("Hunt: building #%d: %s", number, e)
                    entry["fails"], job["failing"] = entry["fails"] + 1, job["failing"] + 1
                    if done := entry["fails"] >= 3:
                        log.info("Hunt: building #%d skipped after 3 failures in a row.", number)
                    if job["failing"] >= 8:
                        log.info("Hunt: 8 visits in a row failed: restarting Roblox.")
                        job["failing"] = 0
                        self.game.windows.stop()
                if job["building"] is not None and (done or not entry["fails"]):  # a first look failed: again
                    job["building"] = None if done is None or job["only"] else number + 1
                todo.pop(number, None)
                if done is False:
                    todo[number] = entry  # to the back of the turns
        except UnsafeError as e:
            log.warning("SAFETY: hunt stopped: %s", e)
            self.job = None
        finally:
            self.game.check = lambda: None
            with suppress(TaskError, StoppedError):
                self.game.go("Main")

    def refill(self) -> float:
        """Seconds an applicant list takes to fill: the Workers tab's inbox size (Real Estate Agent) times the seconds
        an applicant takes (Telemarketer), each the first number under its name (on "8->10", now's)."""
        game, found = self.game, {}
        with suppress(TaskError):
            s = game.go("Workers")
            if title := min(find_all(s, r"^.+\sWorkers$"), key=lambda b: b.y, default=None):
                x, y = s.left + title.cx, s.top + title.cy + 8 * title.h  # on its list
                up = True  # it stays scrolled where it was left: up to its top (Accountant), then down
                for _ in range(10):
                    found |= {k: v for k, p in WORKERS.items() if k not in found and (v := worker(s, k, p)) is not None}
                    if len(found) == len(WORKERS):
                        break
                    up = up and not has(s, "~^Accountant$")
                    game.vnc.wheel(x, y, up)
                    s = game.screen(settle=True)
            self.screen = game.go("Main", s)
        if len(found) < len(WORKERS) or not all(found.values()):
            log.info("Hunt: the Workers tab is unreadable (%s): a list refills in %.0f s, say.", found, REFILL)
            return REFILL
        inbox, every = found["Real Estate Agent"], found["Telemarketer"]
        log.info("Hunt: inbox %d, an applicant every %g s: a list refills in %.0f s.", inbox, every, inbox * every)
        return inbox * every

    def summary(self) -> str:
        job = self.job
        seen = ", ".join(f"{k}*: {v}" for k, v in sorted(job["applicants"].items())) or "none"
        return f"{job['hired']} hired in {(time.time() - job['started']) / 3600:.1f} h; applicants seen {seen}"

    def wheel_to_end(
        self, x: float, y: float, up: bool, probe: Callable[[], list[tuple[str, float]]], slack: float = 40
    ) -> None:
        """One notch at a time until two in a row move nothing (what probe measures, within slack: past an end a notch
        still stretches the list a little). Notches past an end are owed: as many back get swallowed, so no more."""
        last, still, blind = probe(), 0, 0
        for _ in range(80):
            if still >= 2 or blind > 4:
                return
            self.game.vnc.wheel(x, y, up)
            if (current := probe()) and last:
                still, blind = (still + 1 if held(current, last, slack) else 0), 0
            else:  # nothing measured proves nothing
                blind += 1
            last = current or last

    def settled(self, grid: Grid) -> Screen:
        """The list glides on after a notch: read until two reads agree."""
        previous = self.game.screen()
        for _ in range(6):
            moved = scroll_shift(places(previous, grid), places(current := self.game.screen(), grid))
            if moved is not None and abs(moved) <= 2:
                return current
            previous = current
        return previous

    def thumb(self, grid: Grid) -> float | None:
        """The scroll bar's thumb once the list stops gliding: two looks in a row agree. None when three in a row miss
        it (one miss is a frame mid-change)."""
        last, misses = None, 0
        for _ in range(12):
            if (now := scroll_thumb(self.game.capture(), grid)) is None:
                if (misses := misses + 1) >= 3:
                    return None
            elif last is not None and abs(now - last) < 0.5:
                return now
            else:
                last, misses = now, 0
            time.sleep(0.1)
        return last

    def open_building(self, number: int) -> str:
        """Scroll Manage to building #number and open it; its name, or "" past the end of the list. Equal names are
        told apart by their place, counted from the top in reading order, each only where the last one counted says
        it must be. Places stay known with the thumb as the measure of scrolling, so a known building (or the last
        known, to count on from) is scrolled to without reading on the way."""
        game = self.game
        self.screen = game.go("Manage", self.screen)  # the last visit ended there: no fresh thorough read
        if not (grid := manage_grid(self.screen)):
            self.screen = game.screen(thorough=True)
            if not (grid := manage_grid(self.screen)):
                raise TaskError("the building list is unreadable")
        x, y = self.screen.left + (grid.left + grid.right) / 2, self.screen.top + (grid.top + grid.bottom) / 2
        key, t, walk = (grid.left, grid.top, grid.right, grid.bottom), self.thumb(grid), self.walk
        if (
            not walk
            or not walk.seen
            or any(abs(a - b) > 6 for a, b in zip(walk.grid, key, strict=True))
            or None in (t, walk.thumb)
            or (abs(t - walk.thumb) > 1 and not walk.rate)
        ):
            if t is not None:
                self.wheel_to_end(x, y, True, lambda: [("", t)] if (t := self.thumb(grid)) is not None else [], 2)
            else:
                self.wheel_to_end(x, y, True, lambda: [("", p.box.cy) for p in places(game.screen(), grid)])
            walk = self.walk = Walk(key, t := self.thumb(grid))
        offset = walk.offset + ((t - walk.thumb) / walk.rate if walk.rate and None not in (t, walk.thumb) else 0)
        self.screen = game.screen(settle=True) if t is not None else self.settled(grid)
        visible, misses, still, down, nudges = places(self.screen, grid), 0, 0, False, 0
        for _ in range(200):
            if visible is not None:
                if screen_name(self.screen) != "Manage":  # never a notch on the game world: it zooms the camera
                    raise TaskError("the building list closed")
                if not (pitch := walk.pitch or row_pitch(visible)):
                    raise TaskError("the building grid is unreadable")
                walk.pitch, found = pitch, None
                for p in on_rows(visible, pitch):
                    if p.box.cy > grid.bottom - 0.25 * pitch:
                        continue  # at the edge OCR keeps losing it; the next notch brings it in
                    at, (column, expected) = p.box.cy + offset, walk.next()
                    same = (i for i, (c, y0) in enumerate(walk.seen) if c == p.column and abs(y0 - at) < 0.4 * pitch)
                    if (i := next(same, None)) is not None:
                        offset = walk.seen[i][1] - p.box.cy  # re-anchored: small errors don't add up
                    elif p.column == column and (
                        abs(at - expected) < 0.4 * pitch if walk.seen else p.box.cy < grid.top + 1.5 * pitch
                    ):  # the first is on the top row: the list was just wheeled to its top
                        walk.seen.append((p.column, at))
                        i = len(walk.seen) - 1
                    found = p if i == number - 1 else found
                walk.thumb, walk.offset = t, offset
                if found and found.box.cy > grid.top + 0.3 * pitch:
                    return self.open_card(grid, found, pitch)
            known, pitch = number <= len(walk.seen), walk.pitch
            view = (walk.seen[number - 1][1] if known else walk.next()[1]) - offset if walk.seen else grid.top
            toward = None  # a notch toward the middle, for a place in view that won't read (at an edge, a "!" badge)
            if not walk.seen or grid.top + 0.3 * pitch <= view <= grid.bottom - 0.25 * pitch:
                if (misses := misses + 1) <= 2:  # in view, yet not read there: again, thoroughly
                    self.screen = game.screen(thorough=True)
                    visible = places(self.screen, grid)
                    continue
                if known or not walk.seen or any(p.box.cy > view + 0.5 * pitch for p in visible):
                    if (nudges := nudges + 1) > 2:
                        self.walk = None
                        raise TaskError("lost its place in the building list")
                    toward = view < (grid.top + grid.bottom) / 2
                # else nothing there or after it: the list's end, if it no longer moves down
            up, before = view < grid.top + 0.3 * pitch if toward is None else toward, t
            far = walk.rate is not None and t is not None and not grid.top - pitch < view < grid.bottom + pitch
            game.vnc.wheel(x, y, up, pause=0.1)
            t = self.thumb(grid)
            turned, misses = (t - before if t is not None and before is not None else None), 0
            if turned is not None and abs(turned) < 0.3:  # nothing moved (a notch past an end): nothing to read
                moved = False
            elif far and turned is not None:  # nothing to read on the way
                offset, visible, moved = offset + turned / walk.rate, None, abs(turned) > 1.5
            else:
                self.screen = game.screen(settle=True) if t is not None else self.settled(grid)
                now = places(self.screen, grid)
                shift = scroll_shift(visible, now) if visible is not None and not up else None
                if shift is not None and turned is not None:
                    if walk.rate:  # whole rows the labels can't see
                        shift += max(0, round((turned / walk.rate - shift) / pitch)) * pitch
                    if shift > 20 and turned > 1:
                        walk.moved[0] += shift
                        walk.moved[1] += turned
                move = shift if shift is not None else turned / walk.rate if turned is not None and walk.rate else 0
                moved, visible = abs(move) >= 3 or abs(turned or 0) > 1.5, now
                offset += move if moved else 0
            if not known and not up:  # counting on: the list's end is where it stops moving
                still, down = (0, True) if moved else (still + 1, down)
                if still >= (4 if down else 10):
                    return ""
            elif known:  # wheeling for a known place, the list at an end: its measure is off; count anew
                still = 0 if moved else still + 1
                if still >= 3:
                    self.walk = None
                    raise TaskError("the building list stopped short of a known place")
        raise TaskError(f"building #{number} not reached")

    def open_card(self, grid: Grid, place: Place, pitch: float) -> str:
        """Click the building card's picture (or, cut off by the list's top, its part above the name)."""
        name = place.box.text.strip()

        def picture(s: Screen) -> Box | None:
            same = (
                p.box
                for p in places(s, grid)
                if p.column == place.column and abs(p.box.cy - place.box.cy) < 0.3 * pitch
            )
            if not (name_box := next(same, None)):
                return None
            y = min(max(name_box.cy - 0.38 * pitch, grid.top + 0.1 * pitch), name_box.cy - 1.2 * name_box.h)
            return Box(name_box.x, y - 2, name_box.w, 4, name_box.text) if y > grid.top else None

        def opened(s: Screen) -> bool:  # its pane, titled with its name: maybe on two lines ("Research / Facility")
            pane = "".join(
                canon(b.text) for b in sorted(s.lines, key=lambda b: (round(b.cy / 10), b.x)) if b.cx > grid.right
            )
            return any(find_all(s, k.pane) for k in KINDS) and canon(name) in pane

        # OCR reads "Toy Store" or "yStore": the spot under the name drifts with it
        self.screen = self.game.click(f"{name} card", picture, opened, self.screen, settle=24)
        return name

    # ------------------------------------------------------------------ a building's workers
    def visit(self, number: int, entry: dict[str, Any], until: float) -> bool | None:
        """Building #number: None past the end of the list, True once it needs no one. The first look counts the hires
        it needs (workers below the wanted stars, empty places); then applicants are drawn, a round and on until
        `until`, each one with the stars filling an empty place or replacing a worker."""
        game, job = self.game, self.job
        if not (name := self.open_building(number)):
            return None
        if not (kind := next((k for k in KINDS if find_all(self.screen, k.pane)), None)):
            raise TaskError("the building's kind is unreadable")
        self.stars = job["renters"] if kind is KINDS[0] else job["workers"]
        self.screen = game.click(  # the lowest: the tab, not a title above it; its icon read or not moves it a little
            kind.pane,
            lambda s: max(find_all(s, kind.pane), key=lambda b: b.cy, default=None),
            lambda s: screen_name(s) == kind.dialog,
            self.screen,
            settle=24,
        )
        title = next(r.click[2:] for r in ROUTES if (r.source, r.target) == (kind.dialog, "Manage"))
        shut = close_x(self.screen, title)

        def count(roster: list[Card], base: float, taken: tuple[int, int, Box] | None) -> None:
            """The hires it needs: workers read below the stars, and empty places (one not read is not counted:
            Ocean Crest's six renters, all on the same rent, read three)."""
            below = sum(1 for c in roster if (n := stars(c.value, base)) is not None and n < self.stars)
            entry["need"], entry["check"] = below + (max(0, taken[1] - taken[0]) if taken else 0), False

        try:
            if entry["check"]:  # a first look: who works there
                roster, taken = self.roster(kind)
                if base := row_number(self.screen, kind.base, kind.value):  # a rental shows it here already
                    count(roster, base, taken)
            if entry["check"] or entry["need"] > 0:
                if screen_name(self.screen) != "Applicants":
                    self.open_applicants(kind)
                if not (base := row_number(self.screen, kind.base, kind.value)):  # staff's shows only here
                    raise TaskError("the base value is unreadable")
                if entry["check"]:
                    count(roster, base, slots(self.screen) or taken)
            while entry["need"] > 0:
                drawn = sum(job["applicants"].values())
                good = self.find_applicant(kind, base, until)
                entry["drawn"] += sum(job["applicants"].values()) - drawn
                entry["seen"] = time.time()  # its list cleared: full again in job["refill"] s
                if not good:
                    return False
                entry["check"] = True  # a swap broken off halfway: a fresh look next time
                if not self.replace(kind, base, good, f"{name} #{number}", entry):
                    break
                entry["check"], entry["need"] = False, entry["need"] - 1
            log.info("Hunt: %s #%d is done.", name, number)
            return True
        finally:
            with suppress(TaskError):
                self.leave(shut)

    def leave(self, shut: Box | None) -> None:
        """Back to the building list; from Applicants in one click, on the building's X still in view beside it."""
        red = lambda c: (c[..., 0] > 90) & (c[..., 0] > 1.8 * c[..., 1]) & (c[..., 0] > 1.8 * c[..., 2])  # dimmed
        if shut and screen_name(self.screen) == "Applicants":
            with suppress(TaskError):
                x, there = (lambda s: shut if color_patch(s, shut, red) else None), lambda s: screen_name(s) == "Manage"
                self.screen = self.game.click("the building's X", x, there, self.screen, 2)
                return
        self.screen = self.game.go("Manage", self.screen)

    def replace(self, kind: Kind, base: float, good: Card, where: str, entry: dict[str, Any]) -> bool:
        """The applicant found fills an empty place (accepted right in Applicants, "1/2 hired"), or replaces the first
        worker below the wanted stars, let go only now: one at a time. False when no one is below the stars."""
        game = self.game
        if (taken := slots(self.screen)) is None or taken[0] >= taken[1]:
            self.screen = game.go(kind.dialog, self.screen)
            if (taken := slots(self.screen)) is None or taken[0] >= taken[1]:
                if not (bad := self.first_below(kind, base)):
                    return False
                self.remove(kind, base, bad, where)
            self.open_applicants(kind)
        accept = lambda s: next((c.button for c in cards(s, kind, None, "~^Accept$") if c.same(good, 1)), None)
        self.screen = game.screen(thorough=True)
        self.screen = game.click(f"Accept {good.name}", accept, slot_change(slots(self.screen), 1), self.screen, 2)
        self.job["hired"] += 1
        hours, drawn = (time.time() - entry["since"]) / 3600, entry["drawn"]
        log.info("Hunt: %s: hired %s (%s*) after %.1f h and %d applicants.", where, good.name, good.stars, hours, drawn)
        entry["since"], entry["drawn"] = time.time(), 0
        return True

    def remove(self, kind: Kind, base: float, bad: Card, where: str) -> None:
        def button(s: Screen) -> Box | None:
            same = [c for c in cards(s, kind, base) if c.value == bad.value and c.below(self.stars)]
            worker = min(same, key=lambda c: edit_distance(canon(c.name), canon(bad.name)), default=None)
            return remove_button(s, worker) if worker else None

        self.screen = self.game.click(f"remove {bad.name}", button, slot_change(slots(self.screen), -1), self.screen, 2)
        log.info("Hunt: %s: removed %s (%s*).", where, bad.name, bad.stars)

    def open_applicants(self, kind: Kind) -> None:
        hire = lambda s: next(iter(find_all(s, kind.hire)), None)
        self.screen = self.game.click(kind.hire, hire, lambda s: screen_name(s) == "Applicants", self.screen)

    def roster(self, kind: Kind) -> tuple[list[Card], tuple[int, int, Box] | None]:
        """Who works there (values: stars need the base, read off Applicants after) and the places taken: the list
        walked down, then up, only until as many were seen as are taken."""
        game, seen = self.game, []
        signature = lambda s: [(canon(c.name), c.value_box.cy) for c in cards(s, kind, None)]

        def look(last: list[Card]) -> list[Card]:
            """Cards in view; new ones are added to seen. One misread is still known by where it moved to: the
            same value where a notch moved the last read's (by how far its names that match moved)."""
            self.screen = game.screen()
            if any(c.value is None for c in cards(self.screen, kind, None)):
                self.screen = game.screen(thorough=True)
            shown = [c for c in cards(self.screen, kind, None) if c.value and c.name != "?"]
            moves = sorted(o.value_box.cy - c.value_box.cy for c in shown for o in last if c.same(o))
            d = moves[len(moves) // 2] if moves else None
            seen.extend(
                c
                for c in shown
                if not any(c.same(o) for o in seen)
                and not (
                    d is not None
                    and any(o.value == c.value and abs(o.value_box.cy - d - c.value_box.cy) < 8 for o in last)
                )
            )
            return shown

        shown, taken = look([]), slots(self.screen)
        if not shown or (taken and len(seen) >= taken[0]):
            return seen, taken
        x = self.screen.left + fmean(c.value_box.cx for c in shown)
        y = self.screen.top + fmean(c.value_box.cy for c in shown)
        for up in (False, True):
            still = 0
            for _ in range(15):
                if still >= 2 or (taken and len(seen) >= taken[0]):
                    break
                before = signature(self.screen)
                game.vnc.wheel(x, y, up)
                shown = look(shown)
                still = still + 1 if held(signature(self.screen), before, 3) else 0
        return seen, taken

    def first_below(self, kind: Kind, base: float) -> Card | None:
        """The first worker below the wanted stars with its remove button in view, the list walked from the top."""
        game = self.game

        def bad() -> Card | None:  # read thoroughly only when a worker's stars are unreadable
            self.screen = game.screen()
            if any(c.stars is None for c in cards(self.screen, kind, base)):
                self.screen = game.screen(thorough=True)
            return next(
                (c for c in cards(self.screen, kind, base) if c.below(self.stars) and remove_button(self.screen, c)),
                None,
            )

        if found := bad():
            return found
        in_view, taken = [c for c in cards(self.screen, kind, base) if c.name != "?"], slots(self.screen)
        if (taken and taken[0] <= len(in_view)) or (not taken and not in_view):
            return None  # everyone is in view
        signature = lambda s: [(canon(c.name), c.value_box.cy) for c in cards(s, kind, base)]
        x, y = (
            (fmean(c.value_box.cx for c in in_view), fmean(c.value_box.cy for c in in_view))
            if in_view
            else (taken[2].cx, taken[2].cy + 4 * taken[2].h)
        )
        x, y = self.screen.left + x, self.screen.top + y
        self.wheel_to_end(x, y, True, lambda: signature(game.screen()))
        moved, still = False, 0  # the notches owed past the top get swallowed first
        for _ in range(40):
            if still >= (3 if moved else 5):
                break
            if found := bad():
                return found
            sign = signature(self.screen)
            game.vnc.wheel(x, y, False)
            moved, still = (moved, still + 1) if held(signature(game.screen()), sign, 3) else (True, 0)
        return None

    # ------------------------------------------------------------------ applicants
    def find_applicant(self, kind: Kind, base: float, until: float) -> Card | None:
        """An applicant with the wanted stars, seen on two reads. They are listed best first; while the first is below
        the bar Deny All clears the list, but it keeps those as good as the worst staff, denied one by one. Past
        `until` (time.time()), None once a round is through: the list empty, cleared, or rid of the ones Deny All
        kept (newer ones are the next round's); a minute past it at most."""
        game, job = self.game, self.job
        applicants = lambda s: sorted(cards(s, kind, base, "~^Accept$"), key=lambda c: c.value_box.cy)
        good = lambda c: c.stars is not None and c.stars >= self.stars
        counted: set[str] = set()
        kept, fails, away, left = None, 0, 0, None  # left: what the last Deny All kept, as listed after it
        late, deadline = lambda: time.time() >= until, max(until, time.time()) + 60
        while time.time() < deadline:
            away = 0 if screen_name(self.screen) == "Applicants" else away + 1
            if away > 4:
                raise TaskError("the applicants list closed")
            listed = applicants(self.screen)
            for c in (c for c in listed if c.stars and c.key not in counted):
                counted.add(c.key)
                job["applicants"][c.stars] = job["applicants"].get(c.stars, 0) + 1
            if len(counted) > 1000:
                counted = set()
            if any(map(good, listed)):
                self.screen = game.screen(thorough=True)
                if best := max(filter(good, applicants(self.screen)), key=lambda c: c.stars, default=None):
                    return best
                continue
            if late() and (not listed or (left is not None and not any(c.key in left for c in listed))):
                return None
            try:
                if (
                    listed
                    and listed[0].below(self.stars)
                    and not (kept and listed[0].same(kept))
                    and find_deny_all(self.screen)
                ):
                    if not (still := self.deny_all(applicants)) and late():
                        return None
                    if not still:
                        time.sleep(1)  # the new list comes 2-4 s later
                        self.screen = game.screen()
                    kept, left = still or kept, {c.key for c in applicants(self.screen)} if still else set()
                elif bad := next((c for c in listed if c.below(self.stars)), None):
                    self.deny(applicants, bad)
                else:  # the list is refilling, or OCR missed: look again
                    time.sleep(0.7)
                    self.screen = game.screen()
                fails = 0
            except TaskError as e:
                if (fails := fails + 1) >= 5:
                    raise TaskError(f"denying keeps failing: {e}") from e
                self.screen = game.screen(thorough=True)
        return None

    def deny_all(self, applicants: Callable[[Screen], list[Card]]) -> Card | None:
        """Deny All while everyone listed is below the bar: the list must change. It keeps those as good as the worst
        worker; the first one kept is returned, to be denied by itself."""
        shown: list[Card] = []

        def button(s: Screen) -> Box | None:
            if not (now := applicants(s)) or not all(c.below(self.stars) for c in now):
                return None
            shown[:] = now
            return find_deny_all(s)

        changed = lambda s: [c.key for c in applicants(s)] != [c.key for c in shown]
        self.screen = self.game.click("Deny All", button, changed, self.screen, settle=16)
        if any(c.same(shown[0]) for c in applicants(self.screen)):
            log.info("Hunt: Deny All keeps %s (%s*); denying it by itself.", shown[0].name, shown[0].stars)
            return shown[0]
        return None

    def deny(self, applicants: Callable[[Screen], list[Card]], bad: Card) -> None:
        """Deny one applicant; again only once two reads show the same one still there."""
        there = lambda s: any(c.key == bad.key for c in applicants(s))

        def button(s: Screen) -> Box | None:
            if not (c := next((c for c in applicants(s) if c.key == bad.key and c.below(self.stars)), None)):
                return None
            row = [
                d for d in find_all(s, DENY) if abs(d.cy - c.button.cy) <= max(10, c.button.h) and d.cx > c.button.cx
            ]
            return min(row, key=lambda d: d.cx, default=None)

        self.screen = self.game.click(f"Deny {bad.name}", button, lambda s: not there(s), self.screen, undone=there)
