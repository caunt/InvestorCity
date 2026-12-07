"""OCR with RapidOCR (PaddleOCR models on onnxruntime), in the container: it reads Roblox's small UI text better than
Windows OCR did (live comparison 2026-12-07: "$1,750,000" where Windows read "$1.750.ooo"; every building card's
values where Windows read almost none), and it costs the VM no CPU."""

from __future__ import annotations

import logging
import threading

import numpy as np
from PIL import Image

from .screen import Box, Line, merge_lines

log = logging.getLogger("investorcity")


def _words(text: str, x: float, y: float, w: float, h: float) -> list[Box]:
    """RapidOCR gives a box per line: words get the part of it their characters take."""
    n = max(1, len(text))
    words, pos = [], 0
    for token in text.split():
        start = text.index(token, pos)
        pos = start + len(token)
        words.append(Box(x + w * start / n, y, w * len(token) / n, h, token))
    return words


class Ocr:
    def __init__(self, threads: int = 4) -> None:
        from rapidocr_onnxruntime import RapidOCR  # heavy: loaded once, when the first screen is read

        try:
            self._engine = RapidOCR(intra_op_num_threads=threads, inter_op_num_threads=1)
        except TypeError:   # older RapidOCR without these options
            self._engine = RapidOCR()
        self._lock = threading.Lock()

    def read(self, image: Image.Image, off_x: float = 0, off_y: float = 0, scale: float = 1.0) -> list[Line]:
        """Lines of text in window pixels (image pixels / scale + offset)."""
        img = image if scale == 1.0 else image.resize((round(image.width * scale), round(image.height * scale)), Image.LANCZOS)
        arr = np.asarray(img.convert("RGB"))[:, :, ::-1].copy()   # RapidOCR works on BGR arrays (OpenCV's order)
        with self._lock:
            result, _ = self._engine(arr)
        lines = []
        for quad, text, _score in result or []:
            xs = [p[0] for p in quad]
            ys = [p[1] for p in quad]
            x0, y0 = min(xs) / scale + off_x, min(ys) / scale + off_y
            w, h = (max(xs) - min(xs)) / scale, (max(ys) - min(ys)) / scale
            words = _words(str(text).strip(), x0, y0, w, h)
            if words:
                lines.append(Line(words))
        return lines

    def read_thorough(self, image: Image.Image) -> list[Line]:
        """Also at 2x (small text such as a lone stock digit reads better enlarged); the same text read twice counts once."""
        return merge_lines(self.read(image) + self.read(image, scale=2.0))
