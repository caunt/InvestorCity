"""OCR'd text of the Roblox window, and finding targets in it.

A target is a label or a regex. A label starts with '~' and matches a run of words in its canonical form (labels of
7+ characters may differ by one); '~^Label' must start its line, '~Label$' must end it. Anything else is a
case-insensitive regex over whole lines.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import cached_property
from typing import Literal

from PIL import Image

from .errors import AmbiguousTargetError
from .text import canon, edit_distance

Relation = Literal["near", "row", "column", "above"]


@dataclass(slots=True)
class Box:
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

    def contains(self, x: float, y: float, margin: float = 0) -> bool:
        return self.x - margin <= x <= self.right + margin and self.y - margin <= y <= self.bottom + margin

    def overlaps(self, other: "Box") -> bool:
        """Same spot: the overlap covers at least half of the smaller box."""
        w = min(self.right, other.right) - max(self.x, other.x)
        h = min(self.bottom, other.bottom) - max(self.y, other.y)
        return w > 0 and h > 0 and w * h >= 0.5 * min(max(1, self.w * self.h), max(1, other.w * other.h))


def around(boxes: Sequence[Box]) -> Box:
    x, y = min(b.x for b in boxes), min(b.y for b in boxes)
    return Box(x, y, max(b.right for b in boxes) - x, max(b.bottom for b in boxes) - y, " ".join(b.text for b in boxes))


@dataclass(slots=True)
class Line:
    words: list[Box]

    @property
    def text(self) -> str:
        return " ".join(w.text for w in self.words)

    @property
    def box(self) -> Box:
        return around(self.words)


@dataclass(eq=False)
class Screen:
    """Lines in window pixels; left/top place the window on the desktop."""

    lines: list[Line]
    left: int = 0
    top: int = 0
    width: int = 0
    height: int = 0
    image: Image.Image | None = field(default=None, repr=False)

    @cached_property
    def boxes(self) -> list[Box]:
        return [line.box for line in self.lines if line.words]


def merge(lines: Sequence[Line]) -> list[Line]:
    """Several reads of one frame: a line on the spot of one already kept is a duplicate."""
    kept: list[Line] = []
    for line in lines:
        if line.words and not any(k.box.overlaps(line.box) for k in kept):
            kept.append(line)
    return kept


def _label(screen: Screen, label: str) -> list[Box]:
    body = label[1:]
    at_start, at_end = body.startswith("^"), body.endswith("$")
    want = canon(body.strip("^$"))
    slack = 1 if len(want) >= 7 else 0
    found = []
    for line in screen.lines:
        words = [canon(w.text) for w in line.words]
        real = [i for i, w in enumerate(words) if w]  # icons read as punctuation are not words
        if not real:
            continue
        for i in real:
            if at_start and i > real[0]:
                break
            run = ""
            for j in range(i, len(words)):
                run += words[j]
                if len(run) > len(want) + slack:
                    break
                if (
                    (not at_end or j >= real[-1])
                    and len(run) >= len(want) - slack
                    and edit_distance(run, want) <= slack
                ):
                    found.append(around(line.words[i : j + 1]))
                    break
    return found


def _regex(screen: Screen, pattern: str) -> list[Box]:
    found = []
    for line in screen.lines:
        for match in re.finditer(pattern, line.text, re.IGNORECASE):
            pos, hit = 0, []
            for word in line.words:
                if pos + len(word.text) > match.start() and pos < max(match.end(), match.start() + 1):
                    hit.append(word)
                pos += len(word.text) + 1
            if hit:
                found.append(around(hit))
    return found


def find_all(screen: Screen, target: str) -> list[Box]:
    """Every match; one label read twice (same spot, or same text a few px off) counts once."""
    found = _label(screen, target) if target.startswith("~") else _regex(screen, target)
    kept: list[Box] = []
    for b in found:
        if not any(
            k.overlaps(b)
            or (
                canon(k.text) == canon(b.text)
                and abs(k.cx - b.cx) <= 0.5 * max(k.w, b.w)
                and abs(k.cy - b.cy) <= max(k.h, b.h)
            )
            for k in kept
        ):
            kept.append(b)
    return kept


def has(screen: Screen, target: str) -> bool:
    return bool(find_all(screen, target))


def find(
    screen: Screen, target: str, near: str | Sequence[str] | Box | None = None, relation: Relation = "near"
) -> Box | None:
    """Exactly one match, or the one standing in `relation` to an anchor: a box, or the first of some targets that is
    on screen exactly once. Several matches without an anchor are an error, never a guess."""
    matches = find_all(screen, target)
    if not matches:
        return None
    anchor = near if isinstance(near, Box) else None
    if isinstance(near, str | list | tuple):
        ambiguous = []
        for name in [near] if isinstance(near, str) else near:
            hits = find_all(screen, name)
            if len(hits) == 1:
                anchor = hits[0]
                break
            if hits:
                ambiguous.append(f"'{name}' x{len(hits)}")
        if anchor is None:
            if ambiguous:
                raise AmbiguousTargetError(f"anchor on screen more than once: {', '.join(ambiguous)}")
            return None
    if anchor is None:
        if len(matches) > 1:
            raise AmbiguousTargetError(f"'{target}' is on screen {len(matches)} times")
        return matches[0]
    a = anchor
    fits = {
        "near": lambda _: True,
        "row": lambda b: abs(b.cy - a.cy) <= max(b.h, a.h),
        "column": lambda b: abs(b.x - a.x) <= max(b.h, a.h),
        "above": lambda b: b.bottom <= a.y + 2 and a.y - b.bottom <= 3 * a.h and b.x < a.right and b.right > a.x,
    }[relation]
    candidates = [b for b in matches if fits(b) and (b.cx, b.cy) != (a.cx, a.cy)]
    return min(candidates, key=lambda b: (b.cx - a.cx) ** 2 + (b.cy - a.cy) ** 2, default=None)
