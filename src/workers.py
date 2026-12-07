"""Workers: every building's renters / staff, and replacing them with better ones -- one at a time, a good applicant
found BEFORE anyone is let go, never anyone at or above the wanted rating.

Manage (bottom bar) lists every building as a card. A building is
  rental: "Renters" -> Tenancy dialog: "Occupancy - a/b", "Base Rent - $N", a card per renter (rent, Evict);
          "Find Renters" -> Applicants: Base Rent, a card per applicant (rent, Accept, Deny), Deny All
  retail: "Retail" -> shop dashboard: "a/b hired", a card per worker (+N/min, wage, Fire);
          "Recruit" -> Applicants: "Base Production - N/min", cards (+N/min, wage, Accept, Deny), Deny All
  production (Research Facility) and venue (Gaming Resort): like retail.
Stars from the text: stars = 2 * value / base - 1 (see text.star_rating).
"""

from __future__ import annotations

import itertools
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from statistics import fmean
from typing import Any

from .config import Settings
from .errors import Interrupted, SafetyStop, TaskFailed, WatchdogError
from .events import now
from .game import Ctx, Game, red_patch, screen_name
from .screen import Box, Screen, find_all, same_spot
from .store import WORKERS_REPORT, WORKERS_REQUEST, Store
from .text import (
    DENY_ALL_RX,
    DENY_RX,
    PROD_VALUE_RX,
    RECRUIT_RX,
    RENT_VALUE_RX,
    canon,
    edit_distance,
    format_stars,
    ocr_number,
    star_rating,
)

log = logging.getLogger("investorcity")

KIND_NAMES = ("rental", "retail", "production", "venue")


@dataclass(frozen=True)
class Kind:
    pane: str     # its button in the selected building's pane
    dialog: str   # the screen that button opens
    remove: str   # the button on a worker's card
    hire: str     # the button that opens Applicants
    value: str    # a worker's / applicant's value
    base: str     # the base value's label
    base_in: str  # where the base value shows: 'Dialog' or 'Applicants'


KINDS: dict[str, Kind] = {
    "rental": Kind(r"(?i)^(\S{1,2}\s+)?Rent[eo]rs$", "Tenancy", "~Evict$", "~^Find Renters$", RENT_VALUE_RX, "~^Base Rent", "Dialog"),
    "retail": Kind(r"(?i)^(\S{1,2}\s+)?Reta[il1|]{2}$", "RetailShop", "~Fire$", RECRUIT_RX, PROD_VALUE_RX, "~^Base Production", "Applicants"),
    # Research Facility: same dashboard as a shop ("10/10 hired", +12/min, Fire, Recruit; base in Applicants: 4/min)
    "production": Kind(r"(?i)^(\S{1,2}\s+)?Product[il1|]on$", "RetailShop", "~Fire$", RECRUIT_RX, PROD_VALUE_RX, "~^Base Production", "Applicants"),
    # Gaming Resort: same again; its dashboard has Entry Fee / Advertising sliders: nothing ever clicks on that side
    "venue": Kind(r"(?i)^(\S{1,2}\s+)?Venue$", "RetailShop", "~Fire$", RECRUIT_RX, PROD_VALUE_RX, "~^Base Production", "Applicants"),
}


@dataclass
class Card:
    name: str
    value: float | None
    stars: int | None
    button: Box | None
    value_box: Box
    wage_box: Box | None = None


@dataclass
class Slots:
    used: int
    total: int
    box: Box


@dataclass
class WCtx(Ctx):
    game: Game | None = None
    kinds: list[str] = field(default_factory=list)
    search_min: float = 15
    seen: dict[int, int] | None = field(default_factory=dict)   # applicants seen, by rating (how rare the wanted ones are)
    kind_misses: dict[str, int] | None = None   # fruitless searches per kind (None: search every building)
    progress: Callable[[int], None] | None = None   # how far a one-off run got (a restart goes on from there)

    @property
    def g(self) -> Game:
        assert self.game is not None
        return self.game


# ------------------------------------------------------------------ reading cards
def row_number(screen: Screen, label: str, pattern: str) -> float | None:
    """A number on the same row as a label, to its right ("Base Rent - $330,000", "Base Production - 10/ min")."""
    anchors = find_all(screen, label)
    if not anchors:
        return None
    a = anchors[0]
    row = sorted((b for b in screen.boxes if abs(b.cy - a.cy) <= max(a.h, b.h) and b.right > a.x), key=lambda b: b.x)
    for b in row:
        for m in re.finditer(pattern, b.text, re.I):
            v = ocr_number(m.group(0))
            if v is not None:
                return v
    return None


_SLOTS = re.compile(r"^(?:occupancy\W*)?([\dOoIl|]+)\s*/\s*([\dOoIl|]+)(?:\s*hired)?$", re.I)


def slot_count(screen: Screen) -> Slots | None:
    """"Occupancy - 1/1" / "0/3 hired"."""
    for line in screen.lines:
        m = _SLOTS.match(line.text)
        if m and re.search("occupancy|hired", line.text, re.I):
            return Slots(int(ocr_number(m[1]) or 0), int(ocr_number(m[2]) or 0), line.box)
    return None


def _card_name(boxes: list[Box], val: Box) -> Box | None:
    """Just above the value, aligned with it (left on applicant cards, right on renter / staff cards)."""
    fit = [b for b in boxes if b.cy < val.cy - 0.4 * val.h and val.cy - b.cy <= 2.5 * val.h
           and (abs(b.x - val.x) <= 2 * val.h or abs(b.right - val.right) <= 2 * val.h)
           and re.search(r"[A-Za-z]{2}", b.text) and not re.search(r"\$|/min", b.text, re.I)]
    return min(fit, key=lambda b: val.cy - b.cy, default=None)


def _value(val: Box, pattern: str) -> float | None:
    m = re.search(pattern, val.text, re.I)
    return ocr_number(m.group(0)) if m else None


def list_cards(screen: Screen, button: str, value_pattern: str, base: float | None, value_anchored: bool = False) -> list[Card]:
    """Cards of a list, one per button (Accept / Evict / Fire): the value is the nearest number above the button in its
    column (within a card's height), the name the text line above that."""
    boxes = screen.boxes
    if value_anchored:
        return staff_cards(screen, boxes, button, value_pattern, base)
    whole = re.compile(rf"^\W*{value_pattern}\W*$", re.I)
    used: list[Box] = []   # one card per value line (OCR may read a button twice)
    cards = []
    for btn in find_all(screen, button):
        h = max(8.0, btn.h)
        vals = [b for b in boxes if b.cy < btn.cy - 0.5 * h and btn.cy - b.cy <= 5 * h
                and btn.x - 2.5 * btn.w < b.right and b.x < btn.x + 3 * btn.w and whole.search(b.text)]
        val = min(vals, key=lambda b: btn.cy - b.cy, default=None)
        if val is None or any(same_spot(u, val) for u in used):
            continue
        used.append(val)
        value = _value(val, value_pattern)
        name = _card_name(boxes, val)
        cards.append(Card(name.text.strip() if name else "?", value, star_rating(value, base), btn, val))
    return cards


_WAGE = re.compile(r"^\W*\$[\dOoIl|][\d,.OoIl|]*[KMB]?\W*$", re.I)


def staff_cards(screen: Screen, boxes: list[Box], button: str, value_pattern: str, base: float | None) -> list[Card]:
    """Staff cards found by their text, not their Fire button: the value ("+12/min") with the wage ("$60,000") right
    under it and the name above. In a small or wide window a card is often in view only down to its wage, so the
    button-anchored reading would never see every worker. (Renter dialogs have other money lines that would pass
    for a card without their Evict button: they use list_cards.)"""
    buttons = find_all(screen, button)
    whole = re.compile(rf"^\W*{value_pattern}\W*$", re.I)
    cards = []
    for val in (b for b in boxes if whole.search(b.text)):
        h = max(8.0, val.h)
        wages = [b for b in boxes if b.cy > val.cy + 0.6 * h and b.cy - val.cy <= 2.5 * h and abs(b.right - val.right) <= 2 * h and _WAGE.search(b.text)]
        wage = min(wages, key=lambda b: b.cy - val.cy, default=None)
        if wage is None:
            continue   # a lone "630/min" -- a dashboard figure -- is not a card
        value = _value(val, value_pattern)
        name = _card_name(boxes, val)
        btns = [b for b in buttons if b.cy > wage.cy and b.cy - wage.cy <= 2.5 * h and b.x < val.right + 2 * h and b.right > val.x - 5 * h]
        btn = min(btns, key=lambda b: b.cy - wage.cy, default=None)
        cards.append(Card(name.text.strip() if name else "?", value, star_rating(value, base), btn, val, wage))
    return cards


def find_red_button_below(g: Game, card: Card) -> Box | None:
    """A staff card's Fire button by its colour (salmon red on the dark panel), just under its wage line -- for when
    OCR did not read the word "Fire"."""
    if card.wage_box is None:
        return None
    px = g.pixels()
    h, wb, vb = max(8.0, card.value_box.h), card.wage_box, card.value_box
    hits = red_patch(px, int(vb.x - 5 * h), int(wb.bottom + 1), int(vb.right + 2 * h), int(wb.cy + 3 * h),
                     lambda c: (c[..., 0] > 220) & (c[..., 1] >= 55) & (c[..., 1] <= 125) & (c[..., 2] >= 55) & (c[..., 2] <= 120))
    if len(hits) < 25:
        return None
    xs, ys = [p[0] for p in hits], [p[1] for p in hits]
    if max(ys) - min(ys) > 3 * h or max(xs) - min(xs) > 10 * h:
        return None   # not a button-sized patch
    return Box(min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys), "Fire")


def building_kind(screen: Screen) -> str | None:
    """The selected building's Renters / Retail / ... button (OCR often reads its icon as one more character)."""
    return next((k for k, kd in KINDS.items() if find_all(screen, kd.pane)), None)


def worker_key(card: Card) -> str:
    return f"{canon(card.name)}|{card.value}"


def format_seen(seen: dict[Any, int]) -> str:
    n = sum(seen.values())
    return f"{n} (" + ", ".join(f"{k}*: {seen[k]}" for k in sorted(seen, key=lambda k: int(k))) + ")"


# ------------------------------------------------------------------ the Manage grid
@dataclass
class Grid:
    left: float
    right: float
    top: float
    bottom: float
    text_height: float
    thumb_x0: float | None = None
    thumb_x1: float | None = None
    thumb_x: float | None = None


@dataclass
class GridCard:
    box: Box
    col: int
    has_money: bool


def manage_grid(screen: Screen) -> Grid | None:
    """The area under the filter buttons (Profit ... Types), left of the selected building's pane."""
    types = min(find_all(screen, r"(?i)\S*Types\b"), key=lambda b: b.y, default=None)   # its funnel icon reads as anything
    if types is None:
        return None
    row = [b for b in find_all(screen, "~^Profit") if abs(b.cy - types.cy) <= max(b.h, types.h) and b.x < types.x]
    profit = min(row, key=lambda b: b.x, default=None)
    if profit is None:
        # the filter buttons scale together: Profit sits at Districts - 2.27 x (Types - Districts)
        d = next((b for b in find_all(screen, r"(?i)\S*Districts\b") if abs(b.cy - types.cy) <= max(b.h, types.h) and b.x < types.x), None)
        if d is None:
            return None
        px = d.x - 2.27 * (types.x - d.x)
        profit = Box(px, d.y, d.w * 0.75, d.h)
    bar = max((b for n in ("~^Workers$", "~Vehicles$", "~^Manage") for b in find_all(screen, n)), key=lambda b: b.y, default=None)
    bottom = bar.y - 10 if bar and bar.y > types.y + 4 * types.h else (screen.height or 1e6)
    return Grid(profit.x - 3 * profit.h, types.x + 2 * types.w, types.bottom, bottom, profit.h)


_NAME = re.compile(r"^[A-Za-z][A-Za-z'\-]{2,}( [A-Za-z0-9][A-Za-z0-9'\-]*)*$")


def manage_cards(screen: Screen, grid: Grid | None = None) -> list[GridCard]:
    """Building cards in the grid: their name labels, with their column."""
    g = grid or manage_grid(screen)
    if g is None:
        return []
    boxes = screen.boxes
    names = [b for b in boxes if g.left < b.cx < g.right and g.top < b.cy < g.bottom
             and 0.95 * g.text_height <= b.h <= 2.5 * g.text_height and _NAME.match(b.text.strip())]
    cards = []
    for b in names:
        # placed like a name: the card's money figures just above it, or centred like another name of its column
        money = any(re.search(r"\d", o.text) and b.cy - 3.5 * b.h < o.cy < b.cy - 0.6 * b.h and o.x < b.right + b.h and o.right > b.x - b.h for o in boxes)
        aligned = any(o is not b and abs(o.cx - b.cx) <= g.text_height and abs(o.cy - b.cy) > 2 * g.text_height for o in names)
        if money or aligned:
            cards.append(GridCard(b, 0 if b.cx < (g.left + g.right) / 2 else 1, money))
    return sorted(cards, key=lambda c: (c.box.cy, c.box.cx))


def select_grid_row_cards(cards: list[GridCard], pitch: float | None) -> list[GridCard]:
    """Only names on the grid's rows: a whole number of rows from a name that has its money figures above it (text read
    off a building's picture sits between rows)."""
    anchors = [c for c in cards if c.has_money]
    if not pitch or not anchors:
        return cards
    return [c for c in cards if any(abs((r := (c.box.cy - a.box.cy) / pitch) - round(r)) <= 0.12 for a in anchors)]


def manage_pitch(cards: list[GridCard]) -> float | None:
    """Vertical distance of one grid row (two labels of a column)."""
    d = []
    for col in (0, 1):
        ys = sorted(c.box.cy for c in cards if c.col == col)
        d += [ys[i] - ys[i - 1] for i in range(1, len(ys))]
    d = sorted(x for x in d if x > 20)
    return d[0] if d else None


def find_grid_thumb(g: Game, grid: Grid | None) -> float | None:
    """The grid's scroll bar thumb (a small dark square right of the cards) tells how far the list really moved --
    labels can't: rows of the same building look the same, and one wheel notch moves anything from 25 to 200+ px."""
    if grid is None:
        return None
    px = g.pixels().astype(int)
    hgt, wid = px.shape[:2]
    if grid.thumb_x0 is not None and grid.thumb_x1 is not None:
        x0, x1 = int(grid.thumb_x0), int(min(wid - 1, grid.thumb_x1))
    else:
        x0, x1 = int(grid.right + 2), int(min(wid - 1, grid.right + max(30, 2.2 * grid.text_height)))
    # not down to the grid's bottom: the panel's lower edge there is a dark band too
    y0, y1 = int(max(0, grid.top - 3 * grid.text_height)), int(min(hgt - 1, grid.bottom - 2 * grid.text_height))
    if x1 < x0 or y1 <= y0:
        return None
    hits = []
    for x in range(max(0, x0), x1 + 1, 2):
        sums = px[y0 : y1 + 1, x].sum(axis=1)
        bg = sorted(sums)[round(len(sums) / 2)] if len(sums) else 0   # the panel's colour
        dark = (sums < bg - 20) & (sums > bg - 80)
        start = -1
        for i in range(len(sums) + 1):
            d = i < len(sums) and bool(dark[i])
            if d and start < 0:
                start = i
            if not d and start >= 0:
                n = i - start
                if min(8, 0.6 * grid.text_height) <= n <= max(20, 1.2 * grid.text_height):
                    hits.append((x, y0 + start + n / 2))
                start = -1
    # the thumb: a square -- the same run at the same height in several neighbouring columns, and only one such
    best, best_n = None, 0
    for _, hy in hits:
        same = [p for p in hits if abs(p[1] - hy) <= 2]
        span = max(p[0] for p in same) - min(p[0] for p in same)
        if len(same) >= 3 and span <= max(14, 0.9 * grid.text_height) and len(same) > best_n:
            best, best_n = same, len(same)
    if not best:
        return None
    cx = fmean(p[0] for p in best)
    if grid.thumb_x is not None:   # the thumb stays in its column: a square anywhere else is not it
        if abs(cx - grid.thumb_x) > 5:
            return None
    else:
        grid.thumb_x = cx
    return fmean(p[1] for p in best)


def set_grid_thumb_band(grid: Grid, screen: Screen, cards: list[GridCard]) -> None:
    """Where the scroll bar can be: right of the cards' names, left of the selected building's pane text."""
    if not cards:
        return
    x0 = max(c.box.right for c in cards) + 4
    pane = [b.x for b in screen.boxes if b.x > x0 + 4 and grid.top < b.cy < grid.bottom]
    grid.thumb_x0, grid.thumb_x1 = x0, (min(pane) - 4 if pane else x0 + 6 * grid.text_height)


def scroll_shift(before: list[GridCard], after: list[GridCard]) -> float | None:
    """How far the grid moved up between two reads (labels of the same name and column)."""
    shifts = []
    for a in after:
        cands = [b for b in before if b.col == a.col and canon(b.box.text) == canon(a.box.text) and b.box.cy >= a.box.cy - 3]
        best = min(cands, key=lambda b: b.box.cy - a.box.cy, default=None)
        if best:
            shifts.append(best.box.cy - a.box.cy)
    shifts.sort()
    return shifts[(len(shifts) - 1) // 2] if shifts else None


def wait_grid_still(g: Game, grid: Grid, screen: Screen) -> Screen:
    """After a wheel turn the grid glides on for a moment: reads until two in a row show the cards at the same place."""
    prev = screen
    for _ in range(6):
        cur = g.screen()
        moved = scroll_shift(manage_cards(prev, grid), manage_cards(cur, grid))
        if moved is not None and abs(moved) <= 2:
            return cur
        prev = cur
    return prev


def wheel_to_end(g: Game, x: float, y: float, delta: int, screen: Screen, probe: Callable[[], Any], limit: int = 80) -> None:
    """To the top (or bottom) ONE NOTCH AT A TIME until two notches in a row move nothing. Never big wheel turns: the
    game stores extra scroll past the end and swallows the next notches the other way. Overshoot stored the other way
    (a walk that just reached the bottom) swallows the first notches too: until the list has moved once, only 8 still
    notches mean "already at the end"."""
    last, still, moved = probe(), 0, False
    for _ in range(limit):
        if still >= (2 if moved else 8):
            break
        g.wheel(x, y, delta, screen)
        cur = probe()
        if str(cur) == str(last):
            still += 1
        else:
            still, moved = 0, True
        last = cur


# ------------------------------------------------------------------ a building's list
def read_list_view(w: WCtx, kind: str, base: float | None, quick: bool = False) -> list[Card]:
    k = KINDS[kind]
    w.screen = w.g.screen(thorough=not quick)
    cards = list_cards(w.screen, k.remove, k.value, base, value_anchored=kind != "rental")
    return [c for c in cards if c.name != "?"]   # a card cut at the edge has no name


def read_worker_list(w: WCtx, kind: str, base: float | None, want: Card | None = None) -> list[Card] | bool:
    """Walks the worker list from its top (it scrolls when it holds more cards than fit). With want (a card), stops as
    soon as that worker (same name and value) is in view and returns True / False; without, returns every worker once.
    Cards are known by name + value, not position; the end is a notch that shows nothing new."""
    g, kd = w.g, KINDS[kind]
    cards = read_list_view(w, kind, base)

    def wanted(c: Card) -> bool:   # same value and rating -- AND its button in view (a card seen only to its wage can't be clicked)
        return want is not None and c.value == want.value and c.stars == want.stars and (
            c.button is not None or (kind != "rental" and find_red_button_below(g, c) is not None))

    if want is not None and any(wanted(c) for c in cards):
        return True
    slots = slot_count(w.screen)
    if (slots and slots.used <= len(cards)) or (not slots and not cards):
        return False if want is not None else cards   # all in view
    value_rx = re.compile(kd.value, re.I)

    def sig_of(scr: Screen) -> str:   # moving or not, told by the value lines (visible even when no card is whole)
        return ",".join(f"{ln.text}@{round(ln.box.cy)}" for ln in scr.lines if value_rx.search(ln.text))

    if cards:
        wx = w.screen.left + fmean(c.value_box.cx for c in cards)
        wy = w.screen.top + fmean(c.value_box.cy for c in cards)
    else:   # just under the "a/b hired" line (always right above the list)
        assert slots is not None
        wx, wy = w.screen.left + slots.box.cx, w.screen.top + slots.box.cy + 4 * slots.box.h
    sig0 = sig_of(w.screen)
    wheel_to_end(g, wx, wy, 120, w.screen, lambda: sig_of(g.screen()), 40)
    found: list[Card] = []
    cards = read_list_view(w, kind, base)
    sig = sig_of(w.screen)
    log.info("Workers: list walk from the top (wheel at %.0f,%.0f; values before [%s], at the top [%s]; %d whole cards)", wx, wy, sig0, sig, len(cards))
    # down to the end; then, if fewer workers were read than "a/b hired" says (or the wanted one wasn't seen), back up:
    # cards stop at other places on the way up, so ones never whole in view going down are read then
    for direction in (-120, 120):
        if direction > 0 and want is None and not (slots and len(found) < slots.used):
            break
        still = pre_still = 0
        ever_moved = False
        for step in range(60):
            if still >= (5 if slots and len(found) < slots.used else 3):
                break
            for c in cards:
                if wanted(c):
                    return True
                cn = canon(c.name)
                if not any(f.value == c.value and edit_distance(canon(f.name), cn) <= 2 for f in found):
                    found.append(c)
            g.wheel(wx, wy, direction, w.screen)
            nxt = read_list_view(w, kind, base)
            next_sig = sig_of(w.screen)
            if next_sig == sig:   # the notch moved nothing
                if ever_moved:
                    still += 1
                else:
                    pre_still += 1
                    if pre_still >= 30:
                        still = 99
                wy += 6 if (still + pre_still) % 2 else -6   # nudge the wheel point a little
            else:
                still, ever_moved = 0, True
            log.info("Workers: list step %s%d: %s -> [%s], %d whole cards, %d found", "v" if direction < 0 else "^", step,
                     "still" if next_sig == sig else "moved", next_sig, len(nxt), len(found))
            cards, sig = nxt, next_sig
    return False if want is not None else found


# ------------------------------------------------------------------ applicants
def applicants_region(screen: Screen) -> tuple[int, int, int, int] | None:
    """The part of the window the Applicants dialog covers (title down to Deny All, with a margin): read there, fast."""
    title = min(find_all(screen, "~^Applicants"), key=lambda b: b.y, default=None)
    deny_all = find_deny_all(screen)
    acc, den = find_all(screen, "~^Accept$"), find_all(screen, DENY_RX)
    if title is None or deny_all is None or not acc or not den:
        return None
    m = 2 * title.h
    x0 = max(0.0, min(title.x, min(b.x for b in acc)) - m)
    x1 = min(float(screen.width), max(title.right, max(b.right for b in den)) + m)
    y0 = max(0.0, title.y - title.h)
    y1 = min(float(screen.height), deny_all.bottom + title.h)
    if x1 - x0 < 100 or y1 - y0 < 100:
        return None
    return int(x0), int(y0), int(x1), int(y1)


def find_deny_all(screen: Screen) -> Box | None:
    """Two OCR passes may read "Deny All" differently and a few pixels apart: reads within half a button's width and
    one button's height are one button. Reads in different places: None."""
    hits = find_all(screen, DENY_ALL_RX)
    if not hits:
        return None
    a = hits[0]
    for b in hits:
        if abs(b.cx - a.cx) > 0.5 * max(b.w, a.w) or abs(b.cy - a.cy) > max(b.h, a.h):
            return None
    return a


def find_good_applicant(w: WCtx, kind: str, min_stars: int, timeout_min: float, staff_min: int = -1) -> Card | None:
    """Draws applicants until one has at least min_stars, or time runs out. The Applicants dialog must be open.
    The game lists applicants best first: when the top one is below the bar, everyone is, and "Deny All" clears the
    list for a fresh one -- many applicants per click. Deny All keeps applicants as good as the building's worst staff
    (staff_min), so such a top one gets its own Deny. Never denies one that is good enough; a good one must be read
    the same on a thorough second look before anyone is fired or hired for it. Returns its card, or None."""
    g, kd = w.g, KINDS[kind]
    t0 = time.monotonic()
    deadline = t0 + timeout_min * 60
    denied = deny_fails = looks = batches = ignored = 0
    seen_keys: set[str] = set()
    unsorted = False
    kept_name: str | None = None
    kept_value: float | None = None
    scr: Screen | None = None
    base = None
    for _ in range(3):   # the base value doesn't change while the dialog is open: read once (closely)
        scr = g.screen(thorough=True)
        base = row_number(scr, kd.base, kd.value)
        if base:
            break
    w.screen = scr
    if not base or scr is None:
        raise TaskFailed("the base value was not read in Applicants")
    g.read_region, g.region_reads = applicants_region(scr), 0
    accept = "~^Accept$"
    minutes = lambda: (time.monotonic() - t0) / 60
    try:
        while True:
            cards = list_cards(scr, accept, kd.value, base)
            for c in cards:   # each applicant counted once, by rating
                if c.stars is not None and w.seen is not None and (key := worker_key(c)) not in seen_keys:
                    seen_keys.add(key)
                    w.seen[c.stars] = w.seen.get(c.stars, 0) + 1
            good = max((c for c in cards if c.stars is not None and c.stars >= min_stars), key=lambda c: c.stars or 0, default=None)
            if good:
                chk = g.screen(thorough=True)
                w.screen = chk
                gn = canon(good.name)
                same = next((c for c in list_cards(chk, accept, kd.value, base) if c.value == good.value and c.stars is not None
                             and c.stars >= min_stars and edit_distance(canon(c.name), gn) <= 2), None)
                if same:
                    log.info("Workers: applicant %s (%s) after %d lists + %d denied in %.0f min.",
                             same.name, format_stars(same.stars), batches, denied, minutes())
                    return same
                log.info("Workers: %s read as %s once, not on a closer look; looking again.", good.name, format_stars(good.stars))
                scr = chk
                continue
            if time.monotonic() >= deadline:
                break
            in_view = sorted(cards, key=lambda c: c.value_box.cy)
            for o in range(1, len(in_view)):
                a, b = in_view[o - 1].value, in_view[o].value
                if a is not None and b is not None and b > a and not unsorted:
                    unsorted = True
                    log.info("Workers: applicants here are not listed best first; denying them one at a time.")
            top = in_view[0] if in_view else None
            top_kept = top is not None and kept_name is not None and top.value == kept_value and edit_distance(canon(top.name), kept_name) <= 2
            if not unsorted and not top_kept and top and top.stars is not None and top.stars < min_stars and find_deny_all(scr):
                # The top may change before the click (applicants keep arriving, ~1 per 3-5 s, each in its place): a new
                # top below the bar is fine. Only a good one (or one whose rating isn't read) on screen stops the click.
                at_click: dict[str, Any] = {"top": top, "miss": ""}

                def is_top(c: Card, at_click: dict[str, Any] = at_click) -> bool:
                    t = at_click["top"]
                    return c.value == t.value and edit_distance(canon(c.name), canon(t.name)) <= 2

                def top_gone(x: Screen, is_top: Callable[[Card], bool] = is_top) -> bool:
                    return not any(is_top(c) for c in list_cards(x, accept, kd.value, base))

                def locate_deny_all(x: Screen, at_click: dict[str, Any] = at_click) -> Box | None:
                    cs = sorted(list_cards(x, accept, kd.value, base), key=lambda c: c.value_box.cy)
                    da = find_deny_all(x)
                    if not cs:
                        at_click["miss"] = "no applicant read"
                    elif any(c.stars is None or c.stars >= min_stars for c in cs):
                        at_click["miss"] = "an applicant of unknown or wanted rating in view"
                    elif da is None:
                        at_click["miss"] = f"Deny All not read once ({len(find_all(x, DENY_ALL_RX))} reads)"
                    else:
                        at_click["miss"] = ""
                        at_click["top"] = cs[0]
                        return da
                    return None

                try:
                    # settle_px 16: OCR's passes read this button a few px apart, in either order -- it does not move
                    g.click("Deny All", screen=scr, attempts=1, settle_px=16, find_fn=locate_deny_all, verify=lambda a, _b: top_gone(a))
                    batches += 1
                    deny_fails = ignored = 0
                    time.sleep(1)   # the new list comes in ~2-4 s after Deny All
                    scr = g.screen()
                    w.screen = scr
                    if batches % 25 == 0:
                        log.info("Workers: looking for %d* or more: %d lists denied in %.0f min; seen so far: %s.", min_stars, batches,
                                 minutes(), format_seen(w.seen) if w.seen is not None else "?")
                except (SafetyStop, Interrupted):
                    raise
                except TaskFailed as e:
                    scr = g.screen(thorough=True)
                    w.screen = scr
                    t = at_click["top"]
                    if not top_gone(scr):   # still on top after the click
                        if staff_min >= 0 and t.stars is not None and t.stars < staff_min and ignored + 1 < 3:
                            # worse than every worker here, so Deny All should have taken it: the game let that click pass
                            # (it does now and then) -- a moment, then Deny All again
                            ignored += 1
                            time.sleep(2)
                            scr = g.screen()
                            w.screen = scr
                        else:   # as good as the staff (or Deny All ignored 3 times): this one goes by itself
                            kept_name, kept_value, ignored = canon(t.name), t.value, 0
                            log.info("Workers: Deny All leaves %s (%s) in place; denying it by itself.", t.name, format_stars(t.stars))
                    else:
                        deny_fails += 1
                        miss = f"; last look: {at_click['miss']}" if at_click["miss"] else ""
                        log.info("Workers: Deny All did not go through (%s%s); looking again.", e, miss)
                        if deny_fails >= 5:
                            raise TaskFailed(f"Deny All keeps failing ({deny_fails} times in a row)") from e
                continue
            # the first applicant whose rating is known and below the bar: its own Deny button (same row, right of Accept)
            bad = next((c for c in cards if c.stars is not None and c.stars < min_stars), None)
            if bad is None:   # nothing to act on (the list refilling, OCR missed): look again, every 5th time closely
                time.sleep(0.7)
                looks += 1
                scr = g.screen(thorough=looks % 5 == 0)
                w.screen = scr
                continue
            # Deny sometimes does nothing on the first click: click again, but only once two reads prove this same
            # applicant (name + value, below the bar) is still there -- never anyone else
            bad_key = worker_key(bad)
            still_there = lambda x, k=bad_key: any(worker_key(c) == k for c in list_cards(x, accept, kd.value, base))

            def locate_deny(x: Screen, k: str = bad_key) -> Box | None:
                c = next((c for c in list_cards(x, accept, kd.value, base) if worker_key(c) == k and c.stars is not None and c.stars < min_stars), None)
                if c is None or c.button is None:
                    return None
                b = c.button
                cands = [d for d in find_all(x, DENY_RX) if abs(d.cy - b.cy) <= max(10.0, b.h) and d.cx > b.cx]
                return min(cands, key=lambda d: d.cx - b.cx, default=None)

            try:
                r = g.click(f"Deny {bad.name}", screen=scr, attempts=3, safe_to_retry=still_there, find_fn=locate_deny,
                            verify=lambda a, _b, f=still_there: not f(a))
                scr = r.screen
                w.screen = scr
                denied += 1
                deny_fails = 0
                if denied % 25 == 0:
                    log.info("Workers: looking for %d* or more: %d denied in %.0f min; seen so far %s.", min_stars, denied, minutes(),
                             format_seen(w.seen) if w.seen is not None else "?")
            except (SafetyStop, Interrupted):
                raise
            except TaskFailed as e:
                deny_fails += 1
                log.info("Workers: Deny %s did not go through (%s); looking again.", bad.name, e)
                if deny_fails >= 5:
                    raise TaskFailed(f"Deny keeps failing ({deny_fails} times in a row)") from e
                time.sleep(2)
                scr = g.screen(thorough=True)
                w.screen = scr
    finally:
        g.read_region = None
    log.info("Workers: no applicant with %d* or more in %g min (%d lists denied with Deny All, %d one by one).", min_stars, timeout_min, batches, denied)
    return None


def approve_applicant(w: WCtx, kind: str, applicant: Card) -> None:
    """Accepts this applicant (same name and value; it must still be in the list), verified by the used slots going up."""
    g = w.g
    scr = g.screen(thorough=True)
    w.screen = scr
    slots0 = slot_count(scr)
    pattern, want, want_value = KINDS[kind].value, canon(applicant.name), applicant.value

    def locate(x: Screen) -> Box | None:
        c = next((c for c in list_cards(x, "~^Accept$", pattern, None) if c.value == want_value and edit_distance(canon(c.name), want) <= 1), None)
        return c.button if c else None

    def took(a: Screen, _b: Screen) -> bool:
        n = slot_count(a)
        return n is not None and slots0 is not None and n.used == slots0.used + 1

    r = g.click(f"Accept {applicant.name}", screen=scr, attempts=1, confirm=2, find_fn=locate, verify=took)
    w.screen = r.screen


def remove_worker(w: WCtx, kind: str, worker: Card, base: float | None, min_stars: int) -> None:
    """Evicts / fires ONE worker: the card with this name AND value whose rating, read again right before the click, is
    known and below min_stars (two renters can share a name; a better one is never touched). Verified by the used slots
    going down by exactly one."""
    if worker.stars is None or worker.stars >= min_stars:
        raise SafetyStop(f"refusing to remove {worker.name} ({format_stars(worker.stars)}).")
    if read_worker_list(w, kind, base, worker) is not True:
        raise TaskFailed(f"{worker.name} ({format_stars(worker.stars)}) is no longer in the list")
    g = w.g
    scr = w.screen
    slots0 = slot_count(scr)
    k = KINDS[kind]
    want, want_value = canon(worker.name), worker.value

    def locate(x: Screen) -> Box | None:
        cs = [c for c in list_cards(x, k.remove, k.value, base, value_anchored=kind != "rental")
              if c.value == want_value and c.stars is not None and c.stars < min_stars]
        c = min(cs, key=lambda c: edit_distance(canon(c.name), want), default=None)
        if c is None:
            return None
        if c.button is not None:
            return c.button
        return find_red_button_below(g, c) if kind != "rental" else None

    def gone(a: Screen, _b: Screen) -> bool:
        n = slot_count(a)
        return n is not None and slots0 is not None and n.used == slots0.used - 1

    r = g.click(f"{k.remove.strip('~$')} {worker.name}", screen=scr, attempts=1, confirm=2, find_fn=locate, verify=gone)
    w.screen = r.screen


def open_applicants(w: WCtx, kind: str) -> None:
    r = w.g.click(KINDS[kind].hire, screen=w.screen, attempts=1, verify=lambda a, _b: screen_name(a) == "Applicants")
    w.screen = r.screen


def building_workers(w: WCtx, building: str, min_stars: int, audit: bool, report: list[str], cfg: Settings) -> None:
    """One building (its card already selected): read its renters / staff; unless audit, replace every one below
    min_stars and fill empty places, ONE AT A TIME, finding the replacement before removing anyone."""
    g = w.g
    kind = building_kind(w.screen)
    for _ in range(3):
        if kind:
            break
        w.screen = g.screen(thorough=True)
        kind = building_kind(w.screen)
    if not kind:
        raise TaskFailed("the selected building's Renters / Retail button was not read")   # every building has one
    if w.kinds and kind not in w.kinds:
        report.append(f"{building} ({kind}): not asked for")
        return
    k = KINDS[kind]
    r = g.click(k.pane, screen=w.screen, attempts=1, verify=lambda a, _b: screen_name(a) == k.dialog)
    w.screen = r.screen
    try:
        if k.base_in == "Dialog":
            base = row_number(w.screen, k.base, k.value)
        else:   # e.g. a shop's base production is only shown in its Applicants dialog
            open_applicants(w, kind)
            base = row_number(w.screen, k.base, k.value)
            g.enter_screen(w, k.dialog)   # closes Applicants: back on the building's dialog
        for rnd in range(12):
            workers = read_worker_list(w, kind, base)
            assert isinstance(workers, list)
            slots = slot_count(w.screen)
            names = ", ".join(f"{c.name} {format_stars(c.stars)}" for c in workers) or "none"
            line = f"{building} ({kind}): {slots.used if slots else '?'}/{slots.total if slots else '?'} - {names}"
            if slots and len(workers) < slots.used:
                line += f" (only {len(workers)} of {slots.used} readable)"
            if rnd == 0:
                report.append(line)
                log.info("Workers: %s", line)
            if audit or not base:
                if not base:
                    report.append("  base value unreadable: nothing changed")
                return
            # two buildings of this kind drew applicants the whole time without a good one: their pool doesn't seem to
            # have such (e.g. no 6* staff outside events) -- don't spend the time again (unless every building is wanted)
            if w.kind_misses is not None and w.kind_misses.get(kind, 0) >= 2:
                if rnd == 0 and any(c.stars is not None and c.stars < min_stars for c in workers):
                    report.append(f"  not tried: no {kind} applicant with {min_stars}* or more turned up in 2 buildings")
                return
            bad = min((c for c in workers if c.stars is not None and c.stars < min_stars), key=lambda c: c.stars or 0, default=None)
            empty = slots is not None and slots.used < slots.total
            if bad is None and not empty:
                return
            open_applicants(w, kind)
            search_min = w.search_min or cfg.workers_hire_timeout_min
            known = [c.stars for c in workers if c.stars is not None]
            good = find_good_applicant(w, kind, min_stars, search_min, min(known) if known else -1)
            if good is None:
                if w.kind_misses is not None:
                    w.kind_misses[kind] = w.kind_misses.get(kind, 0) + 1
                kept = f"{bad.name} {format_stars(bad.stars)}" if bad else "the place empty"
                report.append(f"  no applicant with {min_stars}* or more within {search_min:g} min: kept {kept}")
                g.enter_screen(w, k.dialog)
                return
            if not empty:   # swap: only now remove the worse worker, then take the applicant
                assert bad is not None
                g.enter_screen(w, k.dialog)
                remove_worker(w, kind, bad, base, min_stars)
                report.append(f"  removed {bad.name} {format_stars(bad.stars)}")
                open_applicants(w, kind)
            try:
                approve_applicant(w, kind, good)
                report.append(f"  hired {good.name} {format_stars(good.stars)}")
            except (SafetyStop, Interrupted):
                raise
            except TaskFailed as e:
                report.append(f"  could not accept {good.name} ({e}); looking again")   # the place stays empty: next round fills it
            g.enter_screen(w, k.dialog)
    except Interrupted:
        raise
    except WatchdogError as e:
        g.save_evidence(f"Workers {building}", str(e))   # the screen as it was at the failure, before the dialogs close
        raise
    finally:
        try:
            g.enter_screen(w, "Manage")
        except (SafetyStop, Interrupted):
            raise
        except WatchdogError:
            pass


# ------------------------------------------------------------------ the whole list
def workers_pass(w: WCtx, min_stars: int, audit: bool, report: list[str], cfg: Settings, only: int = 0, limit: int = 0, resume: int = 0) -> int:
    """One pass over the Manage grid, top to bottom (equal names told apart by their place in the list). Returns how
    many workers were hired. resume: start after building #N; limit: stop after building #N; only: just #N."""
    g = w.g
    grid: Grid | None = None
    for opened in itertools.count(1):
        g.enter_screen(w, "Manage")
        grid = manage_grid(w.screen)
        for i in range(4):   # the panel may still be sliding in; small text OCR may miss a read
            if grid:
                break
            time.sleep(0.5)
            w.screen = g.screen(thorough=i % 2 == 0)
            grid = manage_grid(w.screen)
        if grid is None:
            raise TaskFailed("Workers: can't find the building list.")
        gr = grid
        wx, wy = w.screen.left + (gr.left + gr.right) / 2, w.screen.top + (gr.top + gr.bottom) / 2
        set_grid_thumb_band(gr, w.screen, manage_cards(w.screen, gr))

        def grid_probe(gr: Grid = gr) -> str:   # the thumb springs back for a moment at an end: read until two reads agree
            t = find_grid_thumb(g, gr)
            for _ in range(3):
                if t is None:
                    break
                time.sleep(0.5)
                t2 = find_grid_thumb(g, gr)
                if t2 is not None and abs(t2 - t) <= 1:
                    break
                t = t2
            if t is not None:
                return str(round(t))
            return ",".join(str(round(c.box.cy)) for c in manage_cards(g.screen(), gr))

        # at the top when 3 more notches up move nothing (the thumb's top position differs with the window's shape)
        for _ in range(3):
            wheel_to_end(g, wx, wy, 120, w.screen, grid_probe)
            p1 = grid_probe()
            for _ in range(3):
                g.wheel(wx, wy, 120, w.screen)
            if p1 == grid_probe():
                break
            log.info("Workers: not at the top of the list yet; going on up.")
        # "nothing moves" is also what a list the wheel doesn't reach looks like (a restarted run once took a middle row
        # for the top and numbered every building wrong): the wheel must move it a notch or two down, then back up
        works = False
        for _ in range(4):
            if works:
                break
            q1 = grid_probe()
            g.wheel(wx, wy, -120, w.screen)
            works = q1 != grid_probe()
        if works:
            wheel_to_end(g, wx, wy, 120, w.screen, grid_probe)
            break
        if opened >= 3:
            raise TaskFailed("Workers: the building list does not move with the mouse wheel.")
        log.info("Workers: the building list did not move with the wheel; closing Manage and opening it again.")
        g.enter_screen(w, "Main")
    assert grid is not None
    w.screen = wait_grid_still(g, grid, g.screen())

    @dataclass
    class Done:
        col: int
        abs_y: float

    done: list[Done] = []
    offset, pitch, still, buildings, ever_moved, pre_still = 0.0, None, 0, 0, False, 0
    thumb = find_grid_thumb(g, grid)
    row_thumb: float | None = None   # thumb px per row, learnt from the moves so far
    move_sum = thumb_sum = 0.0
    thumb_ok, thumb_odd = True, 0
    hired_before = sum(1 for r in report if r.startswith("  hired "))
    # (4 still notches = the end: reaching the top stores ~2 notches of overshoot that the first notches down undo silently)
    for _step in range(400):
        if still >= 4 or (limit and buildings >= limit):
            break
        cards = manage_cards(w.screen, grid)
        pitch = pitch or manage_pitch(cards)
        if not pitch:
            raise TaskFailed("Workers: can't make out the building grid.")
        for c in select_grid_row_cards(cards, pitch):
            if c.box.cy > grid.bottom - 0.25 * pitch:
                continue   # its label at the edge: OCR keeps losing it; a scroll brings it in
            # seen before? (same column, same place in the list) -- re-anchoring on it keeps small errors from adding up
            prev = next((d for d in done if d.col == c.col and abs(d.abs_y - (c.box.cy + offset)) < 0.4 * pitch), None)
            if prev:
                offset = prev.abs_y - c.box.cy
                continue
            if limit and buildings >= limit:
                break
            done.append(Done(c.col, c.box.cy + offset))
            buildings += 1
            name = c.box.text.strip()
            log.info("Workers: #%d '%s': column %d, row %d of the list", buildings, name, c.col + 1, round((c.box.cy + offset - done[0].abs_y) / pitch) + 1)
            if (only and buildings != only) or buildings <= resume:
                continue
            seen_cards: list[GridCard] | None = None
            seen_thumb: float | None = None
            for attempt in range(1, 4):   # every building opens: a failure here is ours. Recover and try again.
                try:
                    def card_spot(x: Screen, c: GridCard = c, pitch: float = pitch) -> Box | None:
                        cc = next((k for k in manage_cards(x, grid) if k.col == c.col and abs(k.box.cy - c.box.cy) < 0.3 * pitch), None)
                        if cc is None:
                            return None
                        # the card's picture, or (cut off by the list's top) its visible part above the name
                        ty = min(max(cc.box.cy - 0.38 * pitch, grid.top + 0.1 * pitch), cc.box.cy - 1.2 * cc.box.h)
                        return Box(cc.box.x, ty - 2, cc.box.w, 4, cc.box.text) if ty > grid.top else None

                    sel = g.click(f"{name} card", screen=w.screen, attempts=2, find_fn=card_spot,
                                  verify=lambda a, _b, n=name: building_kind(a) is not None and any(t.cx > grid.right for t in find_all(a, f"~^{n}$")))
                    w.screen = sel.screen
                    seen_cards, seen_thumb = manage_cards(w.screen, grid), find_grid_thumb(g, grid)
                    building_workers(w, f"{name} #{buildings}", min_stars, audit, report, cfg)
                    break
                except (SafetyStop, Interrupted):
                    raise   # a safety stop or a kick ends the run
                except TaskFailed as e:
                    log.info("Workers: %s #%d, try %d of 3 failed: %s", name, buildings, attempt, e)
                    w.screen = g.screen()
                    g.enter_screen(w, "Manage")   # closes whatever dialog is open
                    w.screen = wait_grid_still(g, grid, w.screen)
                    if attempt == 3:
                        report.append(f"{name} #{buildings} : NOT CHECKED - the watchdog failed 3 times ({e}); evidence saved")
            if w.progress and not only:
                w.progress(buildings)
            # the grid must be where it was (dialogs closed over it); if it moved, place it again (thumb, else labels)
            now_thumb = find_grid_thumb(g, grid) if seen_cards and thumb_ok else None
            moved: float | None = None
            if seen_thumb is not None and now_thumb is not None and row_thumb:
                moved = (now_thumb - seen_thumb) / row_thumb * pitch if abs(now_thumb - seen_thumb) > 1.5 else 0
            elif seen_cards:
                moved = scroll_shift(seen_cards, manage_cards(w.screen, grid))
            if now_thumb is not None:
                thumb = now_thumb
            if moved is not None and abs(moved) > 3:
                offset += moved
                log.info("Workers: the list moved by %.0f px meanwhile.", moved)
        if limit and buildings >= limit:
            break
        before = manage_cards(w.screen, grid)
        if thumb is None and thumb_ok:
            thumb = find_grid_thumb(g, grid)
        g.wheel(wx, wy, -120, w.screen)
        w.screen = wait_grid_still(g, grid, g.screen())
        shift = scroll_shift(before, manage_cards(w.screen, grid))   # where a row landed, within one row (mod pitch)
        thumb2 = find_grid_thumb(g, grid) if thumb_ok else None
        d_t = thumb2 - thumb if thumb is not None and thumb2 is not None else None
        # one notch down can't move the thumb up, nor more than ~1.5 rows: such a reading is not the thumb
        if d_t is not None and (d_t < -1.5 or (row_thumb and d_t > 1.6 * row_thumb)):
            log.info("Workers: scroll bar reading %.0f px not believable for one notch; going by the labels.", d_t)
            d_t = thumb2 = None
            thumb_odd += 1
            if thumb_odd >= 2:
                thumb_ok = False
        if d_t is not None and shift is not None and shift >= 20 and abs(d_t) <= 1.5:
            # labels moved clearly, the "thumb" did not: what was found is not the thumb -- don't trust it this run
            thumb_ok, d_t, thumb2 = False, None, None
            log.info("Workers: the scroll bar reading disagrees with the labels; going by the labels.")
        if d_t is not None and shift is not None:
            # whole rows the labels can't see: from the thumb (its px per row learnt from the moves so far)
            k = max(0, round((d_t / row_thumb * pitch - shift) / pitch)) if row_thumb else 0
            shift += k * pitch
            if shift > 20 and d_t > 1:
                move_sum += shift
                thumb_sum += d_t
                row_thumb = thumb_sum / move_sum * pitch
        elif d_t is not None and shift is None and row_thumb and d_t > 1.5:
            shift = d_t / row_thumb * pitch   # no shared label: thumb only
        thumb = thumb2
        log.info("Workers: scrolled %s px (thumb %s; %d -> %d names in view)", "?" if shift is None else round(shift),
                 "not seen" if d_t is None else f"+{round(d_t)}", len(before), len(manage_cards(w.screen, grid)))
        # moved? labels that moved are proof; the thumb (when trusted) catches whole-row moves labels can't see
        moved_now = (shift is not None and shift >= 3) or (d_t is not None and d_t > 1.5)
        if not moved_now:
            # before the list has moved at all, notches that move nothing are scroll stored past the top being used up
            if ever_moved or thumb is None:
                still += 1
            else:
                pre_still += 1
                if pre_still >= 40:
                    still = 99
        else:
            still, ever_moved = 0, True
            if shift is not None:
                offset += shift
    report.append(f"{buildings} buildings checked.")
    return sum(1 for r in report if r.startswith("  hired ")) - hired_before


# ------------------------------------------------------------------ runs asked for through the API
def _iso(t: datetime | None) -> str | None:
    return t.isoformat() if t else None


def _when(s: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(s) if s else None
    except ValueError:
        return None


class Workers:
    """Runs a workers request (one-off, or the endless hunt) between the main loop's other tasks."""

    def __init__(self, game: Game, store: Store, cfg: Settings) -> None:
        self.game, self.store, self.cfg = game, store, cfg

    def request(self, min_stars: int, audit: bool = False, kinds: list[str] | None = None, resume_after: int = 0,
                search_min: float | None = None, no_skip: bool = False, forever: bool = False) -> dict[str, Any]:
        if not 1 <= min_stars <= 9:
            raise ValueError("min_stars must be 1..9")
        kinds = [k.strip().lower() for k in kinds or [] if k.strip()]
        if unknown := [k for k in kinds if k not in KIND_NAMES]:
            raise ValueError(f"unknown kinds {unknown} (known: {', '.join(KIND_NAMES)})")
        if forever and audit:
            raise ValueError("forever and audit do not go together")
        req = {"min_stars": min_stars, "audit": audit, "kinds": kinds, "done": max(0, resume_after), "at": now().isoformat(),
               "search_min": max(1.0, search_min if search_min else (30.0 if forever else 15.0)),
               "no_skip": no_skip or forever, "forever": forever}
        self.store.write(WORKERS_REQUEST, req)
        log.info("Workers run requested (min %d*%s); it starts within a minute.", min_stars,
                 ", audit only" if audit else ", forever: round and round every building" if forever else "")
        return req

    def stop(self) -> bool:
        had = self.store.exists(WORKERS_REQUEST)
        self.store.delete(WORKERS_REQUEST)
        if had:
            log.info("Workers run stopped (a building in progress is finished first).")
        return had

    def handle(self) -> None:
        """Called by the main loop when a request is waiting (in game, tasks not paused)."""
        req = self.store.read(WORKERS_REQUEST)
        if not req:
            self.store.delete(WORKERS_REQUEST)
            return
        if req.get("forever"):
            self.hunt_slice(req)
        else:
            self.one_off(req)

    def _ctx(self, req: dict[str, Any]) -> WCtx:
        return WCtx(screen=self.game.screen(), game=self.game, kinds=list(req.get("kinds") or []),
                    search_min=float(req.get("search_min") or self.cfg.workers_hire_timeout_min),
                    kind_misses=None if req.get("no_skip") else {})

    def one_off(self, req: dict[str, Any]) -> None:
        resume, min_stars, audit = int(req.get("done") or 0), int(req["min_stars"]), bool(req.get("audit"))
        log.info("Workers run started (min %d*%s%s%s; %g min per place%s).", min_stars, ", audit only" if audit else "",
                 f", only {', '.join(req['kinds'])}" if req.get("kinds") else "", f", resuming after building #{resume}" if resume else "",
                 req.get("search_min", 15), ", every building" if req.get("no_skip") else "")

        def progress(done: int) -> None:
            cur = self.store.read(WORKERS_REQUEST)
            if cur and cur.get("at") == req.get("at"):
                cur["done"] = done
                self.store.write(WORKERS_REQUEST, cur)

        try:
            w = self._ctx(req)
            w.progress = progress
            report = [f"Workers run {now():%Y-%m-%d %H:%M} UTC: " + ("audit only" if audit else f"replace below {min_stars}*, one at a time")]
            for p in (1, 2):   # the list is sorted by profit, so a replacement can move a building: a changed pass gets one more
                if p > 1:
                    report.append(f"Pass {p} (the first one changed something):")
                if not workers_pass(w, min_stars, audit, report, self.cfg, resume=resume if p == 1 else 0):
                    break
            if w.seen:
                report.append(f"Applicants seen: {format_seen(w.seen)}")
            self.game.enter_screen(w, "Main")
            self.store.path(WORKERS_REPORT).write_text("\n".join(report) + "\n", encoding="utf-8")
            self.store.delete(WORKERS_REQUEST)
            log.info("Workers run finished: %s Report: %s", report[-1], self.store.path(WORKERS_REPORT))
        except Interrupted as e:
            log.info("Workers run interrupted (%s); it starts again after reconnecting.", e)
        except WatchdogError as e:
            self.store.delete(WORKERS_REQUEST)
            log.info("Workers run failed: %s", e)
            self.game.save_evidence("Workers run", str(e))
            try:
                self.game.enter_screen(Ctx(self.game.screen()), "Main")
            except WatchdogError:
                pass

    def hunt_slice(self, req: dict[str, Any]) -> None:
        """The endless hunt (asked for 2026-12-07: 6* workers in every building, for as long as it takes -- they are
        about 1 in 1000 applicants). One building per call, round and round the list: up to search_min minutes of
        applicants per place each time (a building keeps its turn while good ones keep turning up). Between calls the
        main loop does its own tasks. Progress and running totals live in the request file (restarts, kicks and updates
        lose nothing), and every call logs the totals: the newest "hunt totals" line covers the whole hunt."""
        t0 = now()
        nxt = _when(req.get("next_try"))
        if nxt and nxt > t0:
            return   # resting (after failures, a safety stop, or a round with nothing to do)
        req.setdefault("started", t0.isoformat())
        done, rnd, min_stars = int(req.get("done") or 0), int(req.get("rounds") or 0) + 1, int(req["min_stars"])
        if done == 0 and "round_from_top" not in req:
            req["round_from_top"] = True
        search_min = float(req.get("search_min") or 30)
        log.info("%d* hunt: building #%d, round %d of the list (up to %g min of applicants per place).", min_stars, done + 1, rnd, search_min)
        report: list[str] = []
        w = WCtx(game=self.game, kinds=list(req.get("kinds") or []), search_min=search_min, kind_misses=None)
        end = "ok"
        try:
            w.screen = self.game.screen()
            workers_pass(w, min_stars, False, report, self.cfg, limit=done + 1, resume=done)
            self.game.enter_screen(w, "Main")
        except WatchdogError as e:
            end = "interrupted" if isinstance(e, Interrupted) else "safety" if isinstance(e, SafetyStop) else "failed"
            log.info("%d* hunt: building #%d %s (%s).", min_stars, done + 1, end, e)
            if end == "failed":
                self.game.save_evidence(f"{min_stars}* hunt", str(e))
            if end != "interrupted":
                try:
                    self.game.enter_screen(Ctx(self.game.screen()), "Main")
                except WatchdogError:
                    pass
        # the totals
        req["hunt_min"] = float(req.get("hunt_min") or 0) + (now() - t0).total_seconds() / 60
        seen = {str(k): int(v) for k, v in (req.get("seen") or {}).items()}
        for k, v in (w.seen or {}).items():
            seen[str(k)] = seen.get(str(k), 0) + v
        req["seen"] = seen
        bline = next((r for r in report if re.search(r" \((rental|retail|production|venue)\): ", r)), None)
        m = re.match(r"^(.+?) \((rental|retail|production|venue)\): ", bline) if bline else None
        bname = m[1] if m else f"building #{done + 1}"
        hires = 0
        for line in report:
            if line.startswith("  hired "):
                hires += 1
                log.info("%d* hunt: %s: %s -- after %.1f h of hunting in all.", min_stars, bname, line.strip(), req["hunt_min"] / 60)
            elif line.startswith("  ") or "NOT CHECKED" in line:
                log.info("%d* hunt: %s: %s", min_stars, bname, line.strip())
        req["hired"] = int(req.get("hired") or 0) + hires
        work = any(r.startswith("  ") or "NOT CHECKED" in r for r in report)
        # where next
        checked = 0
        if report and (m := re.match(r"^(\d+) buildings checked", report[-1])):
            checked = int(m[1])
        if end == "ok":
            req["fails"] = 0
            if checked <= done:   # the list ended before building #done+1: a round is complete
                nothing = not req.get("round_work") and bool(req.get("round_from_top"))
                req.update(rounds=rnd, done=0, round_work=False, round_from_top=True)
                log.info("%d* hunt: round %d of the list done (%d buildings).%s", min_stars, rnd, checked,
                         f" Every building is full of {min_stars}* or better: looking again in 6 h." if nothing else "")
                if nothing:
                    req["next_try"] = _iso(t0 + timedelta(hours=6))
            else:
                req["done"] = done + 1
                if work:
                    req["round_work"] = True
        elif end == "failed":
            req["fails"] = int(req.get("fails") or 0) + 1
            if req["fails"] >= 3:
                req["fails"] = 0
                req["next_try"] = _iso(t0 + timedelta(minutes=30))
                log.info("%d* hunt: 3 failures in a row; resting 30 min.", min_stars)
        elif end == "safety":
            req["next_try"] = _iso(t0 + timedelta(hours=24))
            log.info("%d* hunt: safety stop; resting 24 h.", min_stars)
        start = _when(req["started"]) or t0
        log.info("%d* hunt totals since %s UTC: %.1f h hunting over %.1f days, %d hired at %d* or better, %d rounds of the list, "
                 "next: building #%d; applicants seen %s.", min_stars, f"{start:%Y-%m-%d %H:%M}", req["hunt_min"] / 60,
                 (now() - start).total_seconds() / 86400, req["hired"], min_stars, int(req.get("rounds") or 0), int(req["done"]) + 1, format_seen(seen))
        self.save(req)

    def save(self, req: dict[str, Any]) -> None:
        """Writes a hunt's progress back, unless it was stopped or replaced by a new request meanwhile."""
        cur = self.store.read(WORKERS_REQUEST)
        if cur is None:
            log.info("Workers run: stopped.")
            return
        if cur.get("at") != req.get("at"):
            return
        self.store.write(WORKERS_REQUEST, req)

