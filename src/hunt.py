"""The hunt, run only when asked for: in every building (or one), each renter or staff member below the wanted stars is
replaced by an applicant who has them, one at a time, drawing applicants for as long as that takes. Applicants come
slowly, but to every building at once: the buildings that need someone are visited in turns, one round drawn at each.

Rentals open Tenancy (renters, Evict, "Find Renters"); shops, research facilities and venues open a dashboard (staff,
Fire, "Recruit"). Both lead to Applicants, listed best first, where Deny All draws a new list."""

import logging
import re
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from itertools import pairwise
from statistics import fmean
from typing import Any, NamedTuple

import numpy as np

from .game import Game, StoppedError, TaskError, UnsafeError, color_patch, screen_name
from .screen import Box, Screen, canon, edit_distance, find_all, number, stars

log = logging.getLogger("investorcity")

DENY, DENY_ALL = r"^\W*Den[yguvj]\W*$", r"^\W*De[nmr][yguvj]\W*A[l1I|!]{2}\W*$"
NAME = re.compile(r"^[A-Za-z][A-Za-z'\-]{2,}( [A-Za-z0-9][A-Za-z0-9'\-]*)*$")


class Kind(NamedTuple):
    pane: str  # the building pane's tab with its workers
    dialog: str
    remove: str
    hire: str
    value: str
    base: str


_STAFF = ("RetailShop", "~Fire$", r"\bRec[a-z0-9|]{2,5}t\W*$", r"\+?[\dOoIl|]+\s*/\s*min", "~^Base Production")
KINDS = (
    Kind(
        r"^(\S{1,2}\s+)?Rent[eo]rs$", "Tenancy", "~Evict$", "~^Find Renters$", r"\$[\dOoIl|][\d,.OoIl|]*", "~^Base Rent"
    ),
    Kind(r"^(\S{1,2}\s+)?Reta[il1|]{2}$", *_STAFF),
    Kind(r"^(\S{1,2}\s+)?Product[il1|]on$", *_STAFF),
    Kind(r"^(\S{1,2}\s+)?Venue$", *_STAFF),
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
            and not re.search(r"\$|/min", b.text)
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
    """The card's button, or a Fire button OCR missed: the salmon-red patch under the wage."""
    if worker.button or not worker.wage:
        return worker.button
    h, v = max(8, worker.value_box.h), worker.value_box
    salmon = lambda c: (c[..., 0] > 220) & (abs(c[..., 1] - 90) <= 35) & (abs(c[..., 2] - 88) <= 33)
    patch = color_patch(screen, Box(v.x - 5 * h, worker.wage.bottom + 1, v.w + 7 * h, 3 * h), salmon)
    return patch if patch and patch.h <= 3 * h and patch.w <= 10 * h else None


def find_deny_all(screen: Screen) -> Box | None:
    """OCR's passes read "Deny All" a few px apart: reads close together are one button, far apart are none."""
    hits = find_all(screen, DENY_ALL)
    if hits and all(
        abs(b.cx - hits[0].cx) <= max(b.w, hits[0].w) / 2 and abs(b.cy - hits[0].cy) <= max(b.h, hits[0].h)
        for b in hits
    ):
        return hits[0]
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


class Place(NamedTuple):
    box: Box
    column: int
    money: bool


def places(screen: Screen, grid: Grid) -> list[Place]:
    """Building names: label-sized, with money just above or aligned with another name (not picture text)."""
    names = [
        b
        for b in screen.lines
        if grid.left < b.cx < grid.right and grid.top < b.cy < grid.bottom
        if grid.text * 0.95 <= b.h <= grid.text * 2.5 and NAME.match(b.text.strip())
    ]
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
    square = max(([h for h in hits if abs(h[1] - y) <= 2] for _, y in hits), key=len, default=[])
    if len(square) < 3 or max(h[0] for h in square) - min(h[0] for h in square) > max(14, 0.9 * grid.text):
        return None
    if grid.thumb_x is not None and abs(fmean(h[0] for h in square) - grid.thumb_x) > 5:
        return None  # the thumb stays in its column
    grid.thumb_x = fmean(h[0] for h in square)
    return fmean(h[1] for h in square)


class Hunter:
    """Runs only when started, until every building is done or it is stopped. All it knows is in memory: the building
    to look at next (None once all were), and the ones that need someone, in turn order."""

    def __init__(self, game: Game) -> None:
        self.game, self.job, self.screen, self.stars = game, None, None, 6

    def start(self, stars: int = 6, building: int | None = None) -> dict[str, Any]:
        self.stars, self.job = (
            stars,
            {
                "stars": stars,
                "only": building,
                "building": building or 1,
                "todo": {},
                "hired": 0,
                "applicants": {},
                "started": time.time(),
            },
        )
        log.info("Hunt for %d* workers started (%s).", stars, f"building #{building}" if building else "every building")
        return self.job

    def stop(self) -> None:
        if self.job:
            log.info("Hunt stopped (%d buildings in turns).", len(self.job["todo"]))
        self.job = None

    def run(self) -> None:
        """A first look at each building, then turns until all are done or a stop. Leaving the game ends this call;
        the next one carries on."""

        def check() -> None:
            if not self.job:
                raise StoppedError("the hunt was stopped")

        self.game.check = check
        try:
            while job := self.job:
                todo, number = job["todo"], job["building"]
                if number is None:
                    if not todo:
                        self.finish("every building done")
                        return
                    number = next(iter(todo))
                entry = todo.get(number) or {"since": time.time(), "drawn": 0, "check": True, "fails": 0}
                try:  # one round of applicants unless no other building waits
                    done = self.visit(number, entry, job["building"] is not None or any(n != number for n in todo))
                    entry["fails"] = 0
                except TaskError as e:
                    log.info("Hunt: building #%d: %s", number, e)
                    entry["fails"] += 1
                    if done := entry["fails"] >= 3:
                        log.info("Hunt: building #%d skipped after 3 failures in a row.", number)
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

    def finish(self, why: str) -> None:
        job, self.job = self.job, None
        seen = ", ".join(f"{k}*: {v}" for k, v in sorted(job["applicants"].items())) or "none"
        log.info(
            "Hunt finished, %s: %d hired in %.1f h; applicants seen %s.",
            why,
            job["hired"],
            (time.time() - job["started"]) / 3600,
            seen,
        )

    def wheel_to_end(self, x: float, y: float, up: bool, probe: Callable[[], Any]) -> None:
        """One notch at a time until two move nothing. The game keeps scroll past an end and swallows the next notches,
        so until the list has moved once, it takes 8 still notches to be sure."""
        last, still, moved = probe(), 0, False
        for _ in range(80):
            if still >= (2 if moved else 8):
                return
            self.game.vnc.wheel(x, y, up)
            still, moved = (still + 1, moved) if (current := probe()) == last else (0, True)
            last = current

    def settled(self, grid: Grid) -> Screen:
        """The list glides on after a notch: read until two reads agree."""
        previous = self.game.screen()
        for _ in range(6):
            moved = scroll_shift(places(previous, grid), places(current := self.game.screen(), grid))
            if moved is not None and abs(moved) <= 2:
                return current
            previous = current
        return previous

    def open_building(self, number: int) -> str:
        """Scroll Manage to building #number from the top (equal names told apart by their place) and open it. Its
        name, or "" past the end of the list."""
        game = self.game
        self.screen = game.go("Manage")
        if not (grid := manage_grid(self.screen)):
            self.screen = game.screen(thorough=True)
            if not (grid := manage_grid(self.screen)):
                raise TaskError("the building list is unreadable")
        x, y = self.screen.left + (grid.left + grid.right) / 2, self.screen.top + (grid.top + grid.bottom) / 2
        thumb = lambda: scroll_thumb(game.capture(), grid)
        probe = (
            lambda: f"{t:.0f}" if (t := thumb()) is not None else [round(p.box.cy) for p in places(game.screen(), grid)]
        )
        self.wheel_to_end(x, y, True, probe)
        self.screen = self.settled(grid)
        seen: list[tuple[int, float]] = []  # (column, place in the whole list)
        offset, pitch, still, per_row, moved_px, moved_thumb = 0.0, None, 0, None, 0.0, 0.0
        while still < 4:
            if not (pitch := pitch or row_pitch(visible := places(self.screen, grid))):
                raise TaskError("the building grid is unreadable")
            for p in on_rows(visible, pitch):
                if p.box.cy > grid.bottom - 0.25 * pitch:
                    continue  # at the edge OCR keeps losing it; the next notch brings it in
                if known := next(
                    (s for s in seen if s[0] == p.column and abs(s[1] - p.box.cy - offset) < 0.4 * pitch), None
                ):
                    offset = known[1] - p.box.cy  # re-anchored: small errors don't add up
                    continue
                seen.append((p.column, p.box.cy + offset))
                if len(seen) == number:
                    return self.open_card(grid, p, pitch)
            before = thumb()
            game.vnc.wheel(x, y, False)
            self.screen = self.settled(grid)
            shift, after = scroll_shift(visible, places(self.screen, grid)), thumb()
            thumb_moved = after - before if before is not None and after is not None else None
            if thumb_moved is not None and shift is not None:
                if per_row:  # whole rows the labels can't see
                    shift += max(0, round((thumb_moved / per_row * pitch - shift) / pitch)) * pitch
                if shift > 20 and thumb_moved > 1:
                    moved_px, moved_thumb = moved_px + shift, moved_thumb + thumb_moved
                    per_row = moved_thumb / moved_px * pitch
            moved = (shift or 0) >= 3 or (thumb_moved or 0) > 1.5
            still = 0 if moved else still + 1
            offset += shift if moved and shift else 0
        return ""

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

        opened = lambda s: any(find_all(s, k.pane) for k in KINDS) and any(
            t.cx > grid.right for t in find_all(s, f"~^{name}$")
        )
        self.screen = self.game.click(f"{name} card", picture, opened, self.screen)
        return name

    # ------------------------------------------------------------------ a building's workers
    def visit(self, number: int, entry: dict[str, Any], once: bool) -> bool | None:
        """Building #number: None past the end of the list. Its workers are looked at when entry says so (first, and
        after a hire): True when none is below the wanted stars and no place is empty. Then applicants are drawn, one
        round (once) or until one has the stars, who fills an empty place or replaces a worker."""
        game, job = self.game, self.job
        if not (name := self.open_building(number)):
            return None
        if not (kind := next((k for k in KINDS if find_all(self.screen, k.pane)), None)):
            raise TaskError("the building's kind is unreadable")
        self.screen = game.click(
            kind.pane,
            lambda s: next(iter(find_all(s, kind.pane)), None),
            lambda s: screen_name(s) == kind.dialog,
            self.screen,
        )
        try:
            if not (base := row_number(self.screen, kind.base, kind.value)):  # staff's shows only in Applicants
                self.open_applicants(kind)
                if not (base := row_number(self.screen, kind.base, kind.value)):
                    raise TaskError("the base value is unreadable")
            if entry["check"]:
                self.screen = game.go(kind.dialog, self.screen)
                bad, taken = self.first_below(kind, base), slots(self.screen)
                if not bad and not (taken and taken[0] < taken[1]):
                    log.info("Hunt: %s #%d is done.", name, number)
                    return True
                entry["check"] = False
            if screen_name(self.screen) != "Applicants":
                self.open_applicants(kind)
            drawn = sum(job["applicants"].values())
            good = self.find_applicant(kind, base, once)
            entry["drawn"] += sum(job["applicants"].values()) - drawn
            if good:
                entry["check"] = True  # looked at again next time, whatever happens now
                self.replace(kind, base, good, f"{name} #{number}", entry)
            return False
        finally:
            with suppress(TaskError):
                self.screen = game.go("Manage", self.screen)

    def replace(self, kind: Kind, base: float, good: Card, where: str, entry: dict[str, Any]) -> None:
        """The applicant found fills an empty place, or replaces the first worker below the wanted stars, let go only
        now: one at a time."""
        game = self.game
        self.screen = game.go(kind.dialog, self.screen)
        if (taken := slots(self.screen)) is None or taken[0] >= taken[1]:
            if not (bad := self.first_below(kind, base)):
                raise TaskError("no worker to replace")

            def remove(s: Screen) -> Box | None:
                same = [c for c in cards(s, kind, base) if c.value == bad.value and c.below(self.stars)]
                worker = min(same, key=lambda c: edit_distance(canon(c.name), canon(bad.name)), default=None)
                return remove_button(s, worker) if worker else None

            self.screen = game.click(f"remove {bad.name}", remove, slot_change(slots(self.screen), -1), self.screen, 2)
            log.info("Hunt: %s: removed %s (%s*).", where, bad.name, bad.stars)
        self.open_applicants(kind)
        accept = lambda s: next((c.button for c in cards(s, kind, None, "~^Accept$") if c.same(good, 1)), None)
        self.screen = game.screen(thorough=True)
        self.screen = game.click(f"Accept {good.name}", accept, slot_change(slots(self.screen), 1), self.screen, 2)
        self.job["hired"] += 1
        hours, drawn = (time.time() - entry["since"]) / 3600, entry["drawn"]
        log.info("Hunt: %s: hired %s (%s*) after %.1f h and %d applicants.", where, good.name, good.stars, hours, drawn)
        entry["since"], entry["drawn"] = time.time(), 0

    def open_applicants(self, kind: Kind) -> None:
        hire = lambda s: next(iter(find_all(s, kind.hire)), None)
        self.screen = self.game.click(kind.hire, hire, lambda s: screen_name(s) == "Applicants", self.screen)

    def first_below(self, kind: Kind, base: float) -> Card | None:
        """The first worker below the wanted stars with its remove button in view, the list walked from the top."""
        game = self.game

        def bad() -> Card | None:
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
        values = re.compile(kind.value, re.IGNORECASE)
        signature = lambda s: ",".join(f"{b.text}@{b.cy:.0f}" for b in s.lines if values.search(b.text))
        x, y = (
            (fmean(c.value_box.cx for c in in_view), fmean(c.value_box.cy for c in in_view))
            if in_view
            else (taken[2].cx, taken[2].cy + 4 * taken[2].h)
        )
        x, y = self.screen.left + x, self.screen.top + y
        self.wheel_to_end(x, y, True, lambda: signature(game.screen()))
        moved, still = False, 0  # past an end, the first notches are swallowed
        while still < (3 if moved else 10):
            if found := bad():
                return found
            sign = signature(self.screen)
            game.vnc.wheel(x, y, False)
            moved, still = (True, 0) if signature(game.screen()) != sign else (moved, still + 1)
        return None

    # ------------------------------------------------------------------ applicants
    def find_applicant(self, kind: Kind, base: float, once: bool) -> Card | None:
        """An applicant with the wanted stars, seen on two reads. They are listed best first; while the first is below
        the bar Deny All clears the list, but it keeps those as good as the worst staff, denied one by one. Once: one
        round, None when the list is cleared or empty (a minute at most); otherwise no time limit."""
        game, job = self.game, self.job
        applicants = lambda s: sorted(cards(s, kind, base, "~^Accept$"), key=lambda c: c.value_box.cy)
        good = lambda c: c.stars is not None and c.stars >= self.stars
        counted: set[str] = set()
        kept, fails = None, 0
        self.screen = game.screen(thorough=True)
        deadline = time.monotonic() + (60 if once else float("inf"))
        while time.monotonic() < deadline:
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
            if once and not listed:
                return None
            try:
                if (
                    listed
                    and listed[0].below(self.stars)
                    and not (kept and listed[0].same(kept))
                    and find_deny_all(self.screen)
                ):
                    if not (left := self.deny_all(applicants)) and once:
                        return None
                    kept = left or kept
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
        """Deny All while everyone listed is below the bar. The first one must be gone after; one it keeps is returned,
        to be denied by itself."""
        first: list[Card] = []

        def button(s: Screen) -> Box | None:
            if not (shown := applicants(s)) or not all(c.below(self.stars) for c in shown):
                return None
            first[:] = shown[:1]
            return find_deny_all(s)

        cleared = lambda s: not any(c.same(first[0]) for c in applicants(s))
        try:
            self.screen = self.game.click("Deny All", button, cleared, self.screen, settle=16)
        except TaskError:
            self.screen = self.game.screen(thorough=True)
            if not first or cleared(self.screen):
                raise
            log.info("Hunt: Deny All keeps %s (%s*); denying it by itself.", first[0].name, first[0].stars)
            return first[0]
        time.sleep(1)  # the new list comes 2-4 s later
        self.screen = self.game.screen()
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
