"""What OCR read off the Roblox window, and finding text in it, tolerant of OCR mistakes.

A target is written one of two ways:
  '~Use 1'  a LABEL. Compared in a forgiving form (see text.canon): OCR's "Use I" is "Use 1", "Manage," is "Manage".
            Labels of 7+ such characters may also differ by one character. It matches a run of consecutive words in
            an OCR line ("Manage" inside "Manage, Vehicles"). '~^Label' must start its line, '~Label$' must end it.
  'regex'   anything else: a case-insensitive regular expression matched against whole OCR lines.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import cached_property
from typing import Literal

from PIL import Image

from .errors import AmbiguousTarget
from .text import canon, edit_distance

Relation = Literal["near", "row", "column", "above"]


@dataclass(slots=True)
class Box:
    """A box in window pixels, with the text read there."""

    x: float
    y: float
    w: float
    h: float
    text: str = ""

    @property
    def cx(self) -> float:
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        return self.y + self.h / 2

    @property
    def right(self) -> float:
        return self.x + self.w

    @property
    def bottom(self) -> float:
        return self.y + self.h


def box_around(words: Sequence[Box]) -> Box:
    x1 = min(w.x for w in words)
    y1 = min(w.y for w in words)
    x2 = max(w.right for w in words)
    y2 = max(w.bottom for w in words)
    return Box(x1, y1, x2 - x1, y2 - y1, " ".join(w.text for w in words))


def point_box(x: float, y: float, text: str = "") -> Box:
    return Box(x, y, 0, 0, text)


def same_spot(a: Box, b: Box) -> bool:
    """Two boxes cover the same spot: their overlap is at least half the smaller one."""
    w = min(a.right, b.right) - max(a.x, b.x)
    h = min(a.bottom, b.bottom) - max(a.y, b.y)
    if w <= 0 or h <= 0:
        return False
    return w * h >= 0.5 * min(max(1.0, a.w * a.h), max(1.0, b.w * b.h))


@dataclass(slots=True)
class Line:
    """One OCR line: its words (each a Box). The line's text is its words joined by single spaces."""

    words: list[Box]

    @property
    def text(self) -> str:
        return " ".join(w.text for w in self.words)

    @property
    def box(self) -> Box:
        return box_around(self.words)


@dataclass(eq=False)
class Screen:
    """Text read off the Roblox window. left/top: the window's place on the desktop (desktop pixels)."""

    lines: list[Line]
    left: int = 0
    top: int = 0
    width: int = 0
    height: int = 0
    image: Image.Image | None = field(default=None, repr=False)

    @cached_property
    def boxes(self) -> list[Box]:
        return [line.box for line in self.lines if line.words]


def merge_lines(lines: Sequence[Line]) -> list[Line]:
    """Several reads of one frame: a later line on the spot of one already kept is the same text read twice."""
    kept: list[Line] = []
    boxes: list[Box] = []
    for line in lines:
        if not line.words:
            continue
        b = line.box
        if any(abs(k.cy - b.cy) <= k.h + b.h and same_spot(k, b) for k in boxes):
            continue
        boxes.append(b)
        kept.append(line)
    return kept


def find_label_boxes(screen: Screen, label: str) -> list[Box]:
    body = label[1:]
    at_start, at_end = body.startswith("^"), body.endswith("$")
    want = canon(body.lstrip("^").rstrip("$"))
    if not want:
        raise ValueError(f"empty label {label!r}")
    slack = 1 if len(want) >= 7 else 0
    found: list[Box] = []
    for line in screen.lines:
        words = line.words
        n = len(words)
        cn = [canon(w.text) for w in words]
        # icons next to a label are often read as punctuation (": Renters"): such "words" don't count for ^ and $
        first = 0
        while first < n and not cn[first]:
            first += 1
        last = n - 1
        while last >= 0 and not cn[last]:
            last -= 1
        for i in range(n):
            if at_start and i > first:
                break
            if not cn[i]:
                continue   # a run starts on a real word
            run = ""
            for j in range(i, n):
                run += cn[j]
                if len(run) > len(want) + slack:
                    break
                if at_end and j < last:
                    continue
                if len(run) >= len(want) - slack and edit_distance(run, want) <= slack:
                    found.append(box_around(words[i : j + 1]))
                    break
    return found


def find_all(screen: Screen, pattern: str) -> list[Box]:
    """Every place a target is on screen. Matches on the same spot (one label read twice) count once."""
    if pattern.startswith("~"):
        found = find_label_boxes(screen, pattern)
    else:
        rx = re.compile(pattern, re.I)
        found = []
        for line in screen.lines:
            words = line.words
            if not words:
                continue
            for m in rx.finditer(line.text):
                pos, hit = 0, []
                for w in words:
                    end = pos + len(w.text)
                    if end > m.start() and pos < m.start() + max(1, m.end() - m.start()):
                        hit.append(w)
                    pos = end + 1
                if hit:
                    found.append(box_around(hit))
    kept: list[Box] = []
    for b in found:
        twin = any(
            same_spot(k, b)
            or (canon(k.text) == canon(b.text) and abs(k.cx - b.cx) <= 0.5 * max(k.w, b.w) and abs(k.cy - b.cy) <= max(k.h, b.h))
            for k in kept
        )
        if not twin:
            kept.append(b)
    return kept


def has(screen: Screen, pattern: str) -> bool:
    return bool(find_all(screen, pattern))


def find(
    screen: Screen,
    pattern: str,
    near: str | Sequence[str] | Box | None = None,
    near_point: tuple[float, float] | None = None,
    relation: Relation = "near",
) -> Box | None:
    """One target. Without an anchor there must be exactly one match: several are an error, never a guess.
    near: a box, or a target that must be on screen exactly once, or a list of such targets tried in turn (OCR may
    miss one). relation: near = closest; row = on the anchor's row; column = left-aligned with it; above = directly
    above it (overlapping horizontally, at most 3 anchor heights higher). None when not on screen / nothing fits."""
    every = find_all(screen, pattern)
    if not every:
        return None
    anchor: Box | None = None
    names = [n for n in ([near] if isinstance(near, str) else near if isinstance(near, (list, tuple)) else []) if n]
    if names:
        ambiguous = []
        for n in names:   # the first anchor that is on screen exactly once; an ambiguous one is skipped
            anchors = find_all(screen, n)
            if len(anchors) == 1:
                anchor = anchors[0]
                break
            if len(anchors) > 1:
                ambiguous.append(f"'{n}' {len(anchors)} times")
        if anchor is None:
            if ambiguous:
                raise AmbiguousTarget(f"Anchor on screen more than once: {', '.join(ambiguous)}.")
            return None
    elif isinstance(near, Box):
        anchor = near
    elif near_point is not None:
        anchor = point_box(*near_point)
    if anchor is None:
        if len(every) > 1:
            raise AmbiguousTarget(f"'{pattern}' is on screen {len(every)} times; say which one.")
        return every[0]
    a = anchor
    if relation == "row":
        fit = [b for b in every if abs(b.cy - a.cy) <= max(b.h, a.h)]
    elif relation == "column":
        fit = [b for b in every if abs(b.x - a.x) <= max(b.h, a.h)]
    elif relation == "above":
        fit = [b for b in every if b.bottom <= a.y + 2 and a.y - b.bottom <= 3 * a.h and b.x < a.right and b.right > a.x]
    else:
        fit = every
    fit = [b for b in fit if b.cx != a.cx or b.cy != a.cy]
    return min(fit, key=lambda b: (b.cx - a.cx) ** 2 + (b.cy - a.cy) ** 2, default=None)
