"""OCR with RapidOCR, in the container: better than Windows OCR on the game's small text, and no CPU from the VM."""

import threading

import numpy as np
from PIL import Image
from rapidocr_onnxruntime import RapidOCR

from .screen import Box, Line, merge


def _words(text: str, x: float, y: float, w: float, h: float) -> list[Box]:
    """RapidOCR boxes whole lines; each word gets the share of the box its characters take."""
    words, pos = [], 0
    for token in text.split():
        start = text.index(token, pos)
        pos = start + len(token)
        words.append(Box(x + w * start / len(text), y, w * len(token) / len(text), h, token))
    return words


class Ocr:
    def __init__(self, threads: int) -> None:
        self._engine = RapidOCR(intra_op_num_threads=threads, inter_op_num_threads=1)
        self._lock = threading.Lock()

    def read(self, image: Image.Image, x: float = 0, y: float = 0, scale: float = 1) -> list[Line]:
        """Lines in window pixels: image pixels / scale + (x, y)."""
        if scale != 1:
            image = image.resize((round(image.width * scale), round(image.height * scale)), Image.Resampling.LANCZOS)
        pixels = np.asarray(image.convert("RGB"))[:, :, ::-1].copy()  # BGR, as OpenCV loads images
        with self._lock:
            result, _ = self._engine(pixels)
        lines = []
        for quad, text, _score in result or []:
            xs, ys = [p[0] / scale for p in quad], [p[1] / scale for p in quad]
            words = _words(str(text).strip(), min(xs) + x, min(ys) + y, max(xs) - min(xs), max(ys) - min(ys))
            if words:
                lines.append(Line(words))
        return lines

    def read_thorough(self, image: Image.Image) -> list[Line]:
        """Also enlarged: small text such as a lone digit reads better at 2x."""
        return merge(self.read(image) + self.read(image, scale=2))
