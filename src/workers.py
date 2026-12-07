"""The hunt: every building's renters and staff replaced by better ones, round and round the building list.

A good applicant is found before anyone is let go, one worker at a time, and nobody at or above the wanted rating
is ever touched. Rentals open Tenancy (renters, Evict, "Find Renters"); shops, research facilities and venues open
a dashboard (staff, Fire, "Recruit"). Both lead to Applicants, listed best first, where Deny All draws a new list.
"""

import re
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from statistics import fmean
from typing import Any

from .errors import SafetyStopError, TaskFailedError, TaskInterruptedError, WatchdogError
from .game import Ctx, Game, color_patch, screen_name
from .logs import log
from .screen import Box, Screen, find_all
from .text import (
    DENY,
    DENY_ALL,
    PROD_VALUE,
    RECRUIT,
    RENT_VALUE,
    canon,
    edit_distance,
    format_stars,
    parse_number,
    stars,
)

WAGE = re.compile(r"^\W*\$[\dOoIl|][\d,.OoIl|]*[KMB]?\W*$", re.IGNORECASE)
NAME = re.compile(r"^[A-Za-z][A-Za-z'\-]{2,}( [A-Za-z0-9][A-Za-z0-9'\-]*)*$")


@dataclass(frozen=True)
class Kind:
    pane: str
    dialog: str
    remove: str
    hire: str
    value: str
    base: str


_STAFF = ("RetailShop", "~Fire$", RECRUIT, PROD_VALUE, "~^Base Production")
KINDS = {
    "rental": Kind(
        r"(?i)^(\S{1,2}\s+)?Rent[eo]rs$", "Tenancy", "~Evict$", "~^Find Renters$", RENT_VALUE, "~^Base Rent"
    ),
    "retail": Kind(r"(?i)^(\S{1,2}\s+)?Reta[il1|]{2}$", *_STAFF),
    "production": Kind(r"(?i)^(\S{1,2}\s+)?Product[il1|]on$", *_STAFF),
    "venue": Kind(r"(?i)^(\S{1,2}\s+)?Venue$", *_STAFF),
}


@dataclass
class Card:
    name: str
    value: float | None
    stars: int | None
    button: Box | None
    value_box: Box
    wage: Box | None = None

    @property
    def key(self) -> str:
        return f"{canon(self.name)}|{self.value}"

    def same(self, other: "Card", slack: int = 2) -> bool:
        return self.value == other.value and edit_distance(canon(self.name), canon(other.name)) <= slack

    def below(self, wanted: int) -> bool:
        return self.stars is not None and self.stars < wanted


@dataclass
class Hunt(Ctx):
    game: Game | None = None
    stars: int = 6
    minutes: float = 30
    seen: dict[int, int] = field(default_factory=dict)
    report: list[str] = field(default_factory=list)


# ------------------------------------------------------------------ cards
def row_number(screen: Screen, label: str, pattern: str) -> float | None:
    """The number right of a label on its row: 'Base Rent - $330,000'."""
    anchor = next(iter(find_all(screen, label)), None)
    if not anchor:
        return None
    row = [b for b in screen.boxes if abs(b.cy - anchor.cy) <= max(anchor.h, b.h) and b.right > anchor.x]
    matches = (m[0] for b in sorted(row, key=lambda b: b.x) for m in re.finditer(pattern, b.text, re.IGNORECASE))
    numbers = map(parse_number, matches)
    return next((n for n in numbers if n is not None), None)


def slots(screen: Screen) -> tuple[int, int, Box] | None:
    """'Occupancy - 1/1' or '0/3 hired': (used, total, box)."""
    for line in screen.lines:
        match = re.match(r"(?i)^(?:occupancy\W*)?([\dOoIl|]+)\s*/\s*([\dOoIl|]+)(?:\s*hired)?$", line.text)
        if match and re.search("occupancy|hired", line.text, re.IGNORECASE):
            return int(parse_number(match[1]) or 0), int(parse_number(match[2]) or 0), line.box
    return None


def _card(
    screen: Screen, value: Box, pattern: str, base: float | None, button: Box | None, wage: Box | None = None
) -> Card:
    """The card around a value: its name is the line just above it, aligned with it."""
    names = [
        b
        for b in screen.boxes
        if 0.4 * value.h < value.cy - b.cy <= 2.5 * value.h
        and min(abs(b.x - value.x), abs(b.right - value.right)) <= 2 * value.h
        and re.search(r"[A-Za-z]{2}", b.text)
        and not re.search(r"\$|/min", b.text)
    ]
    name = min(names, key=lambda b: value.cy - b.cy, default=None)
    match = re.search(pattern, value.text, re.IGNORECASE)
    amount = parse_number(match[0]) if match else None
    return Card(name.text.strip() if name else "?", amount, stars(amount, base), button, value, wage)


def cards(screen: Screen, kind: str, base: float | None, button: str = "") -> list[Card]:
    """Applicant and renter cards hang off their button (Accept, Evict): the nearest value above it. Staff cards are
    found by a value with the wage right under it: a small window often shows them only down to the wage."""
    k = KINDS[kind]
    whole = re.compile(rf"^\W*{k.value}\W*$", re.IGNORECASE)
    values = [b for b in screen.boxes if whole.search(b.text)]
    found: list[Card] = []
    if button or kind == "rental":
        for btn in find_all(screen, button or k.remove):
            h = max(8, btn.h)
            column = [v for v in values if v.right > btn.x - 2.5 * btn.w and v.x < btn.x + 3 * btn.w]
            value = min(
                (v for v in column if 0.5 * h < btn.cy - v.cy <= 5 * h), key=lambda v: btn.cy - v.cy, default=None
            )
            if value and not any(c.value_box.overlaps(value) for c in found):
                found.append(_card(screen, value, k.value, base, btn))
        return found
    fires = find_all(screen, k.remove)
    for value in values:
        h = max(8, value.h)
        under = [
            b for b in screen.boxes if 0.6 * h < b.cy - value.cy <= 2.5 * h and abs(b.right - value.right) <= 2 * h
        ]
        wage = min((b for b in under if WAGE.search(b.text)), key=lambda b: b.cy, default=None)
        if wage:  # a value without a wage is a dashboard figure, not a card
            near = [
                b
                for b in fires
                if 0 < b.cy - wage.cy <= 2.5 * h and value.x - 5 * h < b.right and b.x < value.right + 2 * h
            ]
            found.append(_card(screen, value, k.value, base, min(near, key=lambda b: b.cy, default=None), wage))
    return found


def fire_button(game: Game, card: Card) -> Box | None:
    """The card's button, or a Fire button OCR missed: the salmon-red patch under the wage."""
    if card.button or not card.wage:
        return card.button
    h, wage = max(8, card.value_box.h), card.wage
    area = Box(card.value_box.x - 5 * h, wage.bottom + 1, card.value_box.w + 7 * h, 3 * h)
    salmon = color_patch(
        game.pixels(), area, lambda c: (c[..., 0] > 220) & (abs(c[..., 1] - 90) <= 35) & (abs(c[..., 2] - 88) <= 33)
    )
    return salmon if salmon and salmon.h <= 3 * h and salmon.w <= 10 * h else None


def building_kind(screen: Screen) -> str | None:
    return next((name for name, kind in KINDS.items() if find_all(screen, kind.pane)), None)


def format_seen(seen: dict[Any, int]) -> str:
    return f"{sum(seen.values())} (" + ", ".join(f"{k}*: {seen[k]}" for k in sorted(seen, key=int)) + ")"


# ------------------------------------------------------------------ scrolling lists
def wheel_to_end(game: Game, x: float, y: float, delta: int, screen: Screen, probe: Callable[[], Any]) -> None:
    """One notch at a time until two move nothing. The game stores scroll past an end and swallows the next notches,
    so until the list has moved once, it takes 8 still notches to be sure."""
    last, still, moved = probe(), 0, False
    for _ in range(80):
        if still >= (2 if moved else 8):
            return
        game.wheel(x, y, delta, screen)
        current = probe()
        still, moved = (still + 1, moved) if current == last else (0, True)
        last = current


@dataclass
class Grid:
    """The Manage list's area: under the filter row (Profit ... Types), above the bottom bar."""

    left: float
    right: float
    top: float
    bottom: float
    text: float
    band: tuple[float, float] = (0, 0)  # where the scroll bar is: between the names and the selected building
    thumb_x: float | None = None


@dataclass
class Place:
    box: Box
    column: int
    has_money: bool


def manage_grid(screen: Screen) -> Grid | None:
    types = min(find_all(screen, r"(?i)\S*Types\b"), key=lambda b: b.y, default=None)
    if not types:
        return None
    on_row = [b for b in screen.boxes if abs(b.cy - types.cy) <= max(b.h, types.h) and b.x < types.x]
    profit = min((b for b in on_row if re.match(r"(?i)\W*Profit", b.text)), key=lambda b: b.x, default=None)
    if not profit:  # the filter buttons scale together: Profit = Districts - 2.27 x (Types - Districts)
        districts = next((b for b in on_row if re.search(r"(?i)Districts\b", b.text)), None)
        if not districts:
            return None
        profit = Box(districts.x - 2.27 * (types.x - districts.x), districts.y, districts.w * 0.75, districts.h)
    bar = max(
        (b for n in ("~^Workers$", "~Vehicles$", "~^Manage") for b in find_all(screen, n)),
        key=lambda b: b.y,
        default=None,
    )
    bottom = bar.y - 10 if bar and bar.y > types.y + 4 * types.h else screen.height
    grid = Grid(profit.x - 3 * profit.h, types.x + 2 * types.w, types.bottom, bottom, profit.h)
    names = places(screen, grid)
    if names:
        start = max(p.box.right for p in names) + 4
        pane = [b.x for b in screen.boxes if b.x > start + 4 and grid.top < b.cy < grid.bottom]
        grid.band = (start, min(pane) - 4 if pane else start + 6 * grid.text)
    return grid


def places(screen: Screen, grid: Grid) -> list[Place]:
    """Building names: label-sized, with money figures just above or aligned with another name (not picture text)."""
    names = [
        b
        for b in screen.boxes
        if grid.left < b.cx < grid.right
        and grid.top < b.cy < grid.bottom
        and grid.text * 0.95 <= b.h <= grid.text * 2.5
        and NAME.match(b.text.strip())
    ]
    found = []
    for n in names:
        money = any(
            re.search(r"\d", b.text) and 0.6 * n.h < n.cy - b.cy < 3.5 * n.h and n.x - n.h < b.right < n.right + n.h
            for b in screen.boxes
        )
        aligned = any(o is not n and abs(o.cx - n.cx) <= grid.text and abs(o.cy - n.cy) > 2 * grid.text for o in names)
        if money or aligned:
            found.append(Place(n, int(n.cx >= (grid.left + grid.right) / 2), money))
    return sorted(found, key=lambda p: (p.box.cy, p.box.cx))


def on_rows(found: list[Place], pitch: float) -> list[Place]:
    """Only names a whole number of rows from one with money above it."""
    anchors = [p for p in found if p.has_money] or found
    return [p for p in found if any(abs((r := (p.box.cy - a.box.cy) / pitch) - round(r)) <= 0.12 for a in anchors)]


def row_pitch(found: list[Place]) -> float | None:
    gaps = []
    for column in (0, 1):
        ys = sorted(p.box.cy for p in found if p.column == column)
        gaps += [b - a for a, b in pairwise(ys) if b - a > 20]
    return min(gaps, default=None)


def scroll_thumb(game: Game, grid: Grid) -> float | None:
    """The scroll bar's thumb, a small dark square: the only true measure of how far the list moved (rows of one
    building look alike, and a notch moves anything from 25 to 200+ px)."""
    brightness = game.pixels().astype(int).sum(axis=2)
    y0, y1 = int(max(0, grid.top - 3 * grid.text)), int(grid.bottom - 2 * grid.text)
    hits = []
    for x in range(int(grid.band[0]), int(min(brightness.shape[1], grid.band[1])), 2):
        column = brightness[y0:y1, x]
        background = sorted(column)[len(column) // 2]
        start = None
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
    x = fmean(h[0] for h in square)
    if grid.thumb_x is not None and abs(x - grid.thumb_x) > 5:
        return None  # the thumb stays in its column
    grid.thumb_x = x
    return fmean(h[1] for h in square)


def scroll_shift(before: list[Place], after: list[Place]) -> float | None:
    """How far the list moved up: the median shift of same-named labels in the same column."""
    shifts = []
    for a in after:
        same = [b.box.cy - a.box.cy for b in before if (b.column, canon(b.box.text)) == (a.column, canon(a.box.text))]
        shifts += [min(d for d in same if d >= -3)] if any(d >= -3 for d in same) else []
    return sorted(shifts)[(len(shifts) - 1) // 2] if shifts else None


def settled(game: Game, grid: Grid) -> Screen:
    """The list glides on after a notch: read until two reads agree."""
    previous = game.screen()
    for _ in range(6):
        current = game.screen()
        moved = scroll_shift(places(previous, grid), places(current, grid))
        if moved is not None and abs(moved) <= 2:
            return current
        previous = current
    return previous


def open_building(h: Hunt, number: int) -> str:
    """Scroll Manage to building #number from the top (equal names told apart by their place) and open it.
    Returns its name, or "" past the end of the list."""
    game = h.game
    game.go(h, "Manage")
    grid = manage_grid(h.screen)
    if not grid:
        h.screen = game.screen(thorough=True)
        grid = manage_grid(h.screen)
    if not grid:
        raise TaskFailedError("the building list is unreadable")
    x, y = h.screen.left + (grid.left + grid.right) / 2, h.screen.top + (grid.top + grid.bottom) / 2

    def probe() -> str:
        thumb = scroll_thumb(game, grid)
        return f"{thumb:.0f}" if thumb is not None else ",".join(f"{p.box.cy:.0f}" for p in places(game.screen(), grid))

    wheel_to_end(game, x, y, 120, h.screen, probe)
    h.screen = settled(game, grid)
    seen: list[tuple[int, float]] = []  # (column, place in the whole list)
    offset, pitch, still, per_row, moved_px, moved_thumb = 0.0, None, 0, None, 0.0, 0.0
    while still < 4:
        visible = places(h.screen, grid)
        pitch = pitch or row_pitch(visible)
        if not pitch:
            raise TaskFailedError("the building grid is unreadable")
        for p in on_rows(visible, pitch):
            if p.box.cy > grid.bottom - 0.25 * pitch:
                continue  # at the edge OCR keeps losing it; the next notch brings it in
            known = next((s for s in seen if s[0] == p.column and abs(s[1] - p.box.cy - offset) < 0.4 * pitch), None)
            if known:
                offset = known[1] - p.box.cy  # re-anchor: small errors don't add up
                continue
            seen.append((p.column, p.box.cy + offset))
            if len(seen) == number:
                return _open(h, grid, p, pitch)
        before, thumb = visible, scroll_thumb(game, grid)
        game.wheel(x, y, -120, h.screen)
        h.screen = settled(game, grid)
        shift, after = scroll_shift(before, places(h.screen, grid)), scroll_thumb(game, grid)
        thumb_moved = after - thumb if thumb is not None and after is not None else None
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


def _open(h: Hunt, grid: Grid, place: Place, pitch: float) -> str:
    """Click the building card's picture (or, cut off by the list's top, its visible part above the name)."""
    name = place.box.text.strip()

    def picture(s: Screen) -> Box | None:
        label = next(
            (p.box for p in places(s, grid) if p.column == place.column and abs(p.box.cy - place.box.cy) < 0.3 * pitch),
            None,
        )
        if not label:
            return None
        y = min(max(label.cy - 0.38 * pitch, grid.top + 0.1 * pitch), label.cy - 1.2 * label.h)
        return Box(label.x, y - 2, label.w, 4, label.text) if y > grid.top else None

    opened = lambda s: building_kind(s) is not None and any(t.cx > grid.right for t in find_all(s, f"~^{name}$"))
    h.screen = h.game.click(f"{name} card", screen=h.screen, locate=picture, verify=opened)
    return name


# ------------------------------------------------------------------ a building's workers
def staff(h: Hunt, kind: str, base: float, want: Card | None = None) -> list[Card] | bool:
    """Every worker once, walking the list down (and up, if some were never whole in view). With `want`: True as soon
    as that worker is in view with its button. Workers are known by name and value; the end shows nothing new."""
    game = h.game

    def read() -> list[Card]:
        h.screen = game.screen(thorough=True)
        return [c for c in cards(h.screen, kind, base) if c.name != "?"]  # cut at the edge: no name

    in_view = read()
    wanted = lambda c: want and c.value == want.value and c.stars == want.stars and fire_button(game, c)
    if any(map(wanted, in_view)):
        return True
    count = slots(h.screen)
    if (count and count[0] <= len(in_view)) or (not count and not in_view):
        return False if want else in_view
    value = re.compile(KINDS[kind].value, re.IGNORECASE)
    signature = lambda s: ",".join(f"{line.text}@{line.box.cy:.0f}" for line in s.lines if value.search(line.text))
    if in_view:
        x, y = (
            h.screen.left + fmean(c.value_box.cx for c in in_view),
            h.screen.top + fmean(c.value_box.cy for c in in_view),
        )
    else:  # just under the "a/b hired" line, right above the list
        x, y = h.screen.left + count[2].cx, h.screen.top + count[2].cy + 4 * count[2].h
    wheel_to_end(game, x, y, 120, h.screen, lambda: signature(game.screen()))
    found: list[Card] = []
    in_view, sign = read(), signature(h.screen)
    for direction in (-120, 120):
        if direction > 0 and not want and not (count and len(found) < count[0]):
            break
        still = waited = 0  # waited < 0: the list has moved
        while still < (5 if count and len(found) < count[0] else 3) and waited < 30:
            for card in in_view:
                if wanted(card):
                    return True
                if not any(card.same(f) for f in found):
                    found.append(card)
            game.wheel(x, y, direction, h.screen)
            in_view, previous, sign = read(), sign, signature(h.screen)
            if sign != previous:
                still, waited = 0, -1
            elif waited < 0:
                still += 1
            else:
                waited += 1
                y += 6 if waited % 2 else -6  # nudge the wheel point
    return False if want else found


def find_deny_all(screen: Screen) -> Box | None:
    """OCR's passes read "Deny All" a few px apart: reads close together are one button, far apart are none."""
    hits = find_all(screen, DENY_ALL)
    a = hits[0] if hits else None
    if a and all(abs(b.cx - a.cx) <= 0.5 * max(b.w, a.w) and abs(b.cy - a.cy) <= max(b.h, a.h) for b in hits):
        return a
    return None


def dialog_region(screen: Screen) -> tuple[int, int, int, int] | None:
    """The Applicants dialog's part of the window, read alone: fast."""
    title = min(find_all(screen, "~^Applicants"), key=lambda b: b.y, default=None)
    end, left, right = find_deny_all(screen), find_all(screen, "~^Accept$"), find_all(screen, DENY)
    if not (title and end and left and right):
        return None
    m = 2 * title.h
    x0, x1 = min(title.x, *(b.x for b in left)) - m, max(title.right, *(b.right for b in right)) + m
    return (
        int(max(0, x0)),
        int(max(0, title.y - title.h)),
        int(min(screen.width, x1)),
        int(min(screen.height, end.bottom + title.h)),
    )


def find_applicant(h: Hunt, kind: str, staff_min: int) -> Card | None:
    """Draw applicants until one is good enough, confirmed by a second thorough read. While the best (they are listed
    best first) is below the bar, Deny All clears the list; it keeps those as good as the worst staff, which are then
    denied one by one. Applicants come every 3-5 s: that, not reading, is what limits the hunt."""
    game, k = h.game, KINDS[kind]
    base = None
    for _ in range(3):
        h.screen = game.screen(thorough=True)
        if base := row_number(h.screen, k.base, k.value):
            break
    if not base:
        raise TaskFailedError("the base value is unreadable")
    applicants = lambda s: cards(s, kind, base, "~^Accept$")
    deadline, counted, kept = time.monotonic() + h.minutes * 60, set(), None
    lists = denied = fails = ignored = 0
    game.region, game.region_reads = dialog_region(h.screen), 0
    try:
        while True:
            listed = sorted(applicants(h.screen), key=lambda c: c.value_box.cy)
            for c in (c for c in listed if c.stars and c.key not in counted):
                counted.add(c.key)
                h.seen[c.stars] = h.seen.get(c.stars, 0) + 1
            good = max((c for c in listed if c.stars and c.stars >= h.stars), key=lambda c: c.stars, default=None)
            if good:
                h.screen = game.screen(thorough=True)
                if same := next(
                    (c for c in applicants(h.screen) if c.same(good) and c.stars and c.stars >= h.stars), None
                ):
                    log.info(
                        "Hunt: %s (%s) after %d lists and %d denied.",
                        same.name,
                        format_stars(same.stars),
                        lists,
                        denied,
                    )
                    return same
                continue
            if time.monotonic() > deadline:
                break
            top = listed[0] if listed else None
            try:
                if top and top.below(h.stars) and not (kept and top.same(kept)) and find_deny_all(h.screen):
                    kept, ignored = _deny_all(h, applicants, staff_min, kept, ignored)
                    lists += 1
                elif bad := next((c for c in listed if c.below(h.stars)), None):
                    _deny(h, applicants, bad)
                    denied += 1
                else:  # the list is refilling, or OCR missed: look again
                    time.sleep(0.7)
                    h.screen = game.screen()
                fails = 0
            except TaskFailedError as e:
                fails += 1
                if fails >= 5:
                    raise TaskFailedError(f"denying keeps failing: {e}") from e
                h.screen = game.screen(thorough=True)
    finally:
        game.region = None
    log.info("Hunt: no %d* applicant in %g min (%d lists, %d denied one by one).", h.stars, h.minutes, lists, denied)
    return None


def _deny_all(
    h: Hunt, applicants: Callable[[Screen], list[Card]], staff_min: int, kept: Card | None, ignored: int
) -> tuple[Card | None, int]:
    """Deny All while everyone in view is known to be below the bar; the top one at the click must be gone after."""
    top: list[Card] = []

    def button(s: Screen) -> Box | None:
        shown = sorted(applicants(s), key=lambda c: c.value_box.cy)
        if not shown or not all(c.below(h.stars) for c in shown):
            return None
        top[:] = shown[:1]
        return find_deny_all(s)

    gone = lambda s: not any(c.same(top[0]) for c in applicants(s))
    try:
        h.screen = h.game.click("Deny All", screen=h.screen, locate=button, verify=gone, attempts=1, settle=16)
    except TaskFailedError:
        h.screen = h.game.screen(thorough=True)
        if not top or gone(h.screen):
            raise
        if staff_min >= 0 and top[0].below(staff_min) and ignored < 2:
            return kept, ignored + 1  # the game let the click pass: once more
        log.info("Hunt: Deny All keeps %s (%s); denying it by itself.", top[0].name, format_stars(top[0].stars))
        return top[0], 0
    time.sleep(1)  # the new list comes 2-4 s later
    h.screen = h.game.screen()
    return kept, 0


def _deny(h: Hunt, applicants: Callable[[Screen], list[Card]], bad: Card) -> None:
    """Deny one applicant; a second click only once two reads show the same one still there."""
    there = lambda s: any(c.key == bad.key for c in applicants(s))

    def button(s: Screen) -> Box | None:
        card = next((c for c in applicants(s) if c.key == bad.key and c.below(h.stars)), None)
        row = [
            d
            for d in find_all(s, DENY)
            if card and abs(d.cy - card.button.cy) <= max(10, card.button.h) and d.cx > card.button.cx
        ]
        return min(row, key=lambda d: d.cx, default=None)

    h.screen = h.game.click(
        f"Deny {bad.name}",
        screen=h.screen,
        locate=button,
        verify=lambda s: not there(s),
        attempts=3,
        safe_to_retry=there,
    )


def _used(before: tuple[int, int, Box] | None, change: int) -> Callable[[Screen], bool]:
    return lambda s: before is not None and (after := slots(s)) is not None and after[0] == before[0] + change


def building(h: Hunt, name: str) -> None:
    """The opened building: replace workers below the wanted stars, and fill empty places, one at a time."""
    game = h.game
    kind = building_kind(h.screen) or building_kind(game.screen(thorough=True))
    if not kind:
        raise TaskFailedError("the building's kind is unreadable")
    k = KINDS[kind]
    h.screen = game.click(k.pane, screen=game.last_screen, verify=lambda s: screen_name(s) == k.dialog, attempts=1)

    def open_applicants() -> None:
        h.screen = game.click(k.hire, screen=h.screen, verify=lambda s: screen_name(s) == "Applicants", attempts=1)

    def remove_button(s: Screen, worker: Card) -> Box | None:
        matches = [c for c in cards(s, kind, base) if c.value == worker.value and c.below(h.stars)]
        card = min(matches, key=lambda c: edit_distance(canon(c.name), canon(worker.name)), default=None)
        return fire_button(game, card) if card else None

    try:
        if kind != "rental":  # staff's base value only shows in Applicants
            open_applicants()
        base = row_number(h.screen, k.base, k.value)
        if kind != "rental":
            game.go(h, k.dialog)
        if not base:
            raise TaskFailedError("the base value is unreadable")
        for round_ in range(12):
            workers = staff(h, kind, base)
            used = slots(h.screen)
            if round_ == 0:
                listed = ", ".join(f"{c.name} {format_stars(c.stars)}" for c in workers) or "none"
                h.report.append(f"{name} ({kind}): {used[0] if used else '?'}/{used[1] if used else '?'} - {listed}")
                log.info("Hunt: %s", h.report[-1])
            bad = min((c for c in workers if c.below(h.stars)), key=lambda c: c.stars, default=None)
            empty = used is not None and used[0] < used[1]
            if not bad and not empty:
                return
            open_applicants()
            good = find_applicant(h, kind, min((c.stars for c in workers if c.stars), default=-1))
            if not good:
                h.report.append(f"  no {h.stars}* applicant in {h.minutes:g} min")
                return
            if not empty:
                game.go(h, k.dialog)
                if staff(h, kind, base, bad) is not True:
                    raise TaskFailedError(f"{bad.name} is no longer in the list")
                remove = lambda s, bad=bad: remove_button(s, bad)
                h.screen = game.click(
                    f"remove {bad.name}",
                    screen=h.screen,
                    locate=remove,
                    verify=_used(slots(h.screen), -1),
                    attempts=1,
                    confirm=2,
                )
                h.report.append(f"  removed {bad.name} {format_stars(bad.stars)}")
                open_applicants()
            h.screen = game.screen(thorough=True)
            accept = lambda s, good=good: next(
                (c.button for c in cards(s, kind, None, "~^Accept$") if c.same(good, 1)), None
            )
            h.screen = game.click(
                f"Accept {good.name}",
                screen=h.screen,
                locate=accept,
                verify=_used(slots(h.screen), 1),
                attempts=1,
                confirm=2,
            )
            h.report.append(f"  hired {good.name} {format_stars(good.stars)}")
            game.go(h, k.dialog)
    finally:
        with suppress(TaskFailedError):
            game.go(h, "Manage")


class Hunter:
    """The endless hunt, one building per call between the watchdog's other tasks. All state is in memory."""

    def __init__(self, game: Game) -> None:
        self.game = game
        self.hunt: dict[str, Any] | None = None

    def start(self, stars: int = 6, minutes: float = 30) -> dict[str, Any]:
        self.hunt = {
            "stars": stars,
            "minutes": minutes,
            "next": 1,
            "rounds": 0,
            "hours": 0.0,
            "hired": 0,
            "seen": {},
            "since": datetime.now(UTC),
        }
        log.info("Hunt for %d* workers started.", stars)
        return self.hunt

    def stop(self) -> None:
        self.hunt = None
        log.info("Hunt stopped.")

    def due(self) -> bool:
        return bool(self.hunt) and self.hunt.get("rest_until", datetime.min.replace(tzinfo=UTC)) <= datetime.now(UTC)

    def step(self) -> None:
        hunt, started = self.hunt, time.monotonic()
        h = Hunt(game=self.game, stars=hunt["stars"], minutes=hunt["minutes"])
        try:
            if name := open_building(h, hunt["next"]):
                building(h, f"{name} #{hunt['next']}")
                hunt["next"] += 1
                hunt["work"] = hunt.get("work") or len(h.report) > 1
            else:  # past the end: a round is done; a round with nothing to do rests 6 h
                idle = not hunt.get("work")
                hunt.update(next=1, rounds=hunt["rounds"] + 1, work=False)
                if idle:
                    hunt["rest_until"] = datetime.now(UTC) + timedelta(hours=6)
            self.game.go(h, "Main")
            hunt["fails"] = 0
        except TaskInterruptedError as e:
            log.info("Hunt interrupted: %s", e)
        except SafetyStopError as e:
            hunt["rest_until"] = datetime.now(UTC) + timedelta(hours=24)
            log.info("Hunt resting a day: %s", e)
        except WatchdogError as e:
            hunt["fails"] = hunt.get("fails", 0) + 1
            if hunt["fails"] >= 3:
                hunt.update(fails=0, rest_until=datetime.now(UTC) + timedelta(minutes=30))
            log.info("Hunt: %s", e)
        hunt["hours"] += (time.monotonic() - started) / 3600
        hunt["hired"] += sum(line.startswith("  hired") for line in h.report)
        for line in h.report[1:]:
            log.info("Hunt: %s%s", line.strip(), f" after {hunt['hours']:.1f} h of hunting" if "hired" in line else "")
        for count, seen in h.seen.items():
            hunt["seen"][count] = hunt["seen"].get(count, 0) + seen
        since = f"{hunt['since']:%Y-%m-%d %H:%M}"
        log.info(
            "Hunt totals since %s: %.1f h, %d hired, %d rounds, applicants %s.",
            since,
            hunt["hours"],
            hunt["hired"],
            hunt["rounds"],
            format_seen(hunt["seen"]),
        )
