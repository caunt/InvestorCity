"""Robux safety: nothing the watchdog does may ever buy anything.

Purchase text, prices, the title bar and destructive buttons are never clicked, nor anything right next to them.
Nothing is clicked while a purchase prompt is open; a prompt after one of our clicks locks all clicks for a day.
"""

import re
from datetime import datetime

from .errors import SafetyStopError
from .screen import Box, Screen, find_all, has
from .text import canon

PURCHASE_TEXT = re.compile(r"\bbuy\b|robux|\bR\$|purchase|premium", re.IGNORECASE)
PURCHASE_PROMPT = r"(?i)^(buy|purchase|get robux|buy robux)\b|\brobux\b"
GIFT_DIALOG = "~^Choose Player$"
NEVER_CLICK = ("Sell", "Leave", "Respawn", "Delete", "Demolish", "Evict All", "Select")
TITLE_BAR = 40


def purchase_prompt(screen: Screen) -> bool:
    return has(screen, PURCHASE_PROMPT)


def gift_dialog(screen: Screen) -> bool:
    """Gifting a pass costs Robux; its Select button starts the purchase."""
    return has(screen, GIFT_DIALOG)


def prices(screen: Screen) -> list[Box]:
    """Numbers with the Robux icon read in front ('@359', '0359'), and any number left of a 'Use' button."""
    uses = find_all(screen, "~^Use")
    found = []
    for word in (w for line in screen.lines for w in line.words):
        icon = re.match(r"^[@©®]\s*\d|^0[\dOo]{2,}", word.text) or PURCHASE_TEXT.search(word.text)
        beside_use = re.fullmatch(r"[\d,.]+[KMBT]?", word.text, re.IGNORECASE) and any(
            abs(u.cy - word.cy) <= u.h and word.right <= u.x for u in uses
        )
        if icon or beside_use:
            found.append(word)
    return found


def check_click(screen: Screen, box: Box, what: str, locked_until: datetime | None) -> None:
    """Raise SafetyStopError unless clicking the centre of `box` is safe."""
    reason = None
    if locked_until:
        reason = f"clicks are locked until {locked_until:%Y-%m-%d %H:%M} UTC"
    elif PURCHASE_TEXT.search(box.text):
        reason = f"'{box.text}' is purchase text"
    elif purchase_prompt(screen):
        reason = "a purchase prompt is on screen"
    elif gift_dialog(screen) and what != "close X of Choose Player":
        reason = "the gift dialog is open; only its X may be clicked"
    elif box.cy < TITLE_BAR:
        reason = f"'{what}' is in the title bar"
    elif any(box.text and canon(box.text) == canon(word) for word in NEVER_CLICK):
        reason = f"'{box.text}' is never clicked"
    else:
        dangers = [(b, 10) for word in NEVER_CLICK for b in find_all(screen, f"~{word}$")] + [
            (b, 6) for b in prices(screen)
        ]
        near = next((b for b, margin in dangers if b.contains(box.cx, box.cy, max(margin, b.h))), None)
        if near:
            reason = f"'{what}' is on or next to '{near.text}'"
    if reason:
        raise SafetyStopError(reason)
