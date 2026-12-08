"""OCR, and finding text the way OCR gets it wrong ('Use I' is 'Use 1')."""

import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

import numpy as np
from PIL import Image
from rapidocr_onnxruntime import RapidOCR


@dataclass(frozen=True)
class Box:
    x: float
    y: float
    w: float
    h: float
    text: str = ""
    right = property(lambda b: b.x + b.w)
    bottom = property(lambda b: b.y + b.h)
    cx = property(lambda b: b.x + b.w / 2)
    cy = property(lambda b: b.y + b.h / 2)

    def near(self, x: float, y: float, margin: float = 0) -> bool:
        return self.x - margin <= x <= self.right + margin and self.y - margin <= y <= self.bottom + margin

    def overlaps(self, o: "Box") -> bool:
        w, h = min(self.right, o.right) - max(self.x, o.x), min(self.bottom, o.bottom) - max(self.y, o.y)
        return w > 0 and h > 0 and w * h >= 0.5 * min(self.w * self.h, o.w * o.h)

    def part(self, start: int, end: int) -> "Box":
        """The part of a line that holds characters start..end."""
        n = len(self.text)
        return Box(self.x + self.w * start / n, self.y, self.w * (end - start) / n, self.h, self.text[start:end])


@dataclass
class Screen:
    """Text lines in window pixels; left and top place the window on the desktop."""

    lines: list[Box]
    image: Image.Image = field(repr=False)
    left: int = 0
    top: int = 0
    width = property(lambda s: s.image.width)
    height = property(lambda s: s.image.height)


class Ocr:
    def __init__(self) -> None:
        self.engine = RapidOCR(intra_op_num_threads=4, inter_op_num_threads=1, rec_batch_num=1)
        self.lock, self.known = threading.Lock(), {}
        recognize = self.engine.text_rec

        def text_rec(crops: list[np.ndarray], word_boxes: bool = False) -> tuple[list, float]:
            """A line seen before, pixel for pixel, is not read again: most of a read is reading lines, and most
            lines stay put. One at a time (batch 1), so a line reads the same whatever is read with it."""
            keys = [(c.shape, hash(c.tobytes())) for c in crops]
            found = [self.known.get(k) for k in keys]
            if new := [i for i, r in enumerate(found) if r is None]:
                for i, r in zip(new, recognize([crops[i] for i in new], word_boxes)[0], strict=True):
                    found[i] = r
                if len(self.known) > 20000:
                    self.known.clear()
                self.known.update((keys[i], found[i]) for i in new)
            return found, 0.0

        self.engine.text_rec = text_rec

    def read(self, image: Image.Image, thorough: bool = False, scale: int = 1) -> list[Box]:
        """Each line once; thorough adds a read twice as large, as small text (a lone digit) reads better enlarged."""
        lines = self._read(image, scale)
        more = self._read(image, 2 * scale) if thorough else []
        return lines + [b for b in more if not any(b.overlaps(a) for a in lines)]

    def _read(self, image: Image.Image, scale: int) -> list[Box]:
        if scale > 1:
            image = image.resize((image.width * scale, image.height * scale), Image.Resampling.LANCZOS)
        with self.lock:
            result, _ = self.engine(np.asarray(image.convert("RGB"))[:, :, ::-1].copy(), use_cls=False)
        boxes = []
        for quad, text, _ in result or []:
            xs, ys = [p[0] / scale for p in quad], [p[1] / scale for p in quad]
            boxes.append(Box(min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys), str(text).strip()))
        return boxes


def canon(text: str) -> str:
    """Lowercase letters and digits, look-alikes merged: 1 I l | ! are 1, O o are 0."""
    return re.sub(r"[il|!]", "1", re.sub(r"[^a-z0-9|!]", "", text.lower())).replace("o", "0")


def edit_distance(a: str, b: str) -> int:
    row = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        previous, row[0] = row[0], i
        for j, cb in enumerate(b, 1):
            previous, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, previous + (ca != cb))
    return row[-1]


def find_all(screen: Screen, target: str) -> list[Box]:
    """'~Label' matches whole words in canonical form ('~^' at the line's start, '$' at its end; 7+ characters may be
    one off; without '$', also run into what follows: 'BaseRent-$500,000'); anything else is a case-insensitive regex.
    Each match is the matching part of its line."""
    found = []
    for line in screen.lines:
        if not target.startswith("~"):
            found += [line.part(*m.span()) for m in re.finditer(target, line.text, re.IGNORECASE)]
            continue
        want = canon(target.strip("~^$"))
        slack = int(len(want) >= 7)
        sizes = range(len(want) - slack, len(want) + slack + 1)
        words = [(m.start(), m.end(), w) for m in re.finditer(r"\S+", line.text) if (w := canon(m[0]))]
        for i in range(min(1, len(words)) if target.startswith("~^") else len(words)):
            run = ""
            for j in range(i, len(words)):
                run += words[j][2]
                if len(run) > len(want) + slack:
                    if not target.endswith("$") and min(edit_distance(run[:n], want) for n in sizes) <= slack:
                        found.append(line.part(words[i][0], words[j][1]))
                    break
                if (j == len(words) - 1 or not target.endswith("$")) and edit_distance(run, want) <= slack:
                    found.append(line.part(words[i][0], words[j][1]))
                    break
    return [b for i, b in enumerate(found) if not any(b.overlaps(a) for a in found[:i])]  # one text read twice


def has(screen: Screen, target: str) -> bool:
    return bool(find_all(screen, target))


RELATIONS: dict[str, Callable[[Box, Box], bool]] = {
    "near": lambda _b, _a: True,
    "row": lambda b, a: abs(b.cy - a.cy) <= max(b.h, a.h),
    "column": lambda b, a: abs(b.x - a.x) <= max(b.h, a.h),
    "above": lambda b, a: 0 <= a.y + 2 - b.bottom <= 3 * a.h + 2 and b.x < a.right and b.right > a.x,
}


def find(
    screen: Screen, target: str, near: str | tuple[str, ...] | Box | None = None, relation: str = "near"
) -> Box | None:
    """The one match, or the nearest in `relation` to an anchor: a box, or the first of some labels that is on screen
    exactly once. Several matches and no anchor raise LookupError: never a guess."""
    matches = find_all(screen, target)
    if isinstance(near, str | tuple):
        names = (near,) if isinstance(near, str) else near
        if not (near := next((hits[0] for n in names if len(hits := find_all(screen, n)) == 1), None)):
            return None
    if near is None:
        if len(matches) > 1:
            raise LookupError(f"'{target}' is on screen {len(matches)} times")
        return matches[0] if matches else None
    fits = [b for b in matches if RELATIONS[relation](b, near) and (b.cx, b.cy) != (near.cx, near.cy)]
    return min(fits, key=lambda b: (b.cx - near.cx) ** 2 + (b.cy - near.cy) ** 2, default=None)


def number(text: str) -> float | None:
    """'$1,750,000', '$1.750.ooo' (commas read as dots), '$8.7M', '+12/min' -> a number."""
    match = re.fullmatch(r"([0-9OoIl|.]+)([KMB]?)", re.sub(r"[\s,$+]|/min$", "", text), re.IGNORECASE)
    if not match:
        return None
    digits = re.sub(r"[Il|]", "1", re.sub(r"[Oo]", "0", match[1]))
    if not match[2] and re.fullmatch(r"\d{1,3}(\.\d{3})+", digits):
        digits = digits.replace(".", "")
    try:
        return float(digits) * {"K": 1e3, "M": 1e6, "B": 1e9}.get(match[2].upper(), 1)
    except ValueError:
        return None


def stars(value: float | None, base: float | None) -> int | None:
    """value = base * (0.5 + 0.5 * stars). Off a whole star is unknown, and unknown is never acted on."""
    if not value or not base:
        return None
    exact = 2 * value / base - 1
    return round(exact) if 1 <= round(exact) <= 9 and abs(exact - round(exact)) <= 0.2 else None
