"""Robux safety: nothing the watchdog does may ever buy anything.

  1. Purchase text (Buy, Robux, R$, Purchase, Premium) is never a click target.
  2. No click lands on or next to a price, or in the window's title bar (Roblox's close button is there).
     A price is a number with the Robux icon read in front ("@359", "0359"), or any number on a "Use" button's row to its
     left: that is where the Robux buy buttons sit, and OCR reads their icon as anything ("949").
  3. While a purchase prompt is on screen nothing is clicked. If one shows up after one of OUR clicks, it is closed with
     Esc (no mouse near its Buy button) and all scripted clicks stop for a day. Reconnecting and anti-idle carry on.
  4. Destructive or paid buttons (Sell, Leave, Respawn, Delete, Demolish, Evict All, Select = gift a pass) are never
     clicked, nor anything right next to them.
"""

from __future__ import annotations

import re
from datetime import datetime

from .errors import SafetyStop
from .screen import Box, Screen, box_around, find_all, has
from .text import canon

PURCHASE_TEXT_RX = re.compile(r"\bbuy\b|robux|\bR\$|purchase|premium", re.I)
PURCHASE_PROMPT_RX = r"(?i)^(buy|purchase|get robux|buy robux)\b|\brobux\b"
GIFT_DIALOG = "~^Choose Player$"
TITLE_BAR_PX = 40
NEVER_CLICK = ("Sell", "Leave", "Respawn", "Delete", "Demolish", "Evict All", "Select")


def purchase_prompt(screen: Screen) -> bool:
    return has(screen, PURCHASE_PROMPT_RX)


def gift_dialog(screen: Screen) -> bool:
    """The game's gift dialog: a pass bought with Robux for another player; Select starts the purchase."""
    return has(screen, GIFT_DIALOG)


def price_boxes(screen: Screen) -> list[Box]:
    uses = find_all(screen, "~^Use")
    prices = []
    for line in screen.lines:
        for w in line.words:
            t = w.text
            price = bool(re.match(r"^[@©®]\s*\d", t) or re.match(r"^0[\dOo]{2,}", t, re.I) or PURCHASE_TEXT_RX.search(t))
            if not price and re.fullmatch(r"[\d,.]+[KMBT]?", t, re.I):
                price = any(abs(u.cy - w.cy) <= u.h and w.right <= u.x for u in uses)
            if price:
                prices.append(box_around([w]))
    return prices


def assert_safe_click(screen: Screen, box: Box, what: str, click_lock_until: datetime | None) -> None:
    """Raises SafetyStop unless clicking the centre of box is safe."""
    if click_lock_until:
        raise SafetyStop(f"scripted clicks are off until {click_lock_until:%Y-%m-%d %H:%M} UTC (a purchase prompt appeared after a click).")
    if box.text and PURCHASE_TEXT_RX.search(box.text):
        raise SafetyStop(f"refusing to click purchase text '{box.text}'.")
    if purchase_prompt(screen):
        raise SafetyStop("a purchase prompt is on screen; not clicking anything.")
    if gift_dialog(screen) and what != "close X of Choose Player":
        raise SafetyStop("the game's gift dialog is open; only its X may be clicked.")
    if box.cy < TITLE_BAR_PX:
        raise SafetyStop(f"'{what}' is in the window's title bar; not clicking.")
    for d in NEVER_CLICK:
        if box.text and canon(box.text) == canon(d):
            raise SafetyStop(f"refusing to click '{box.text}'.")
        for p in find_all(screen, f"~{d}$"):
            m = max(10.0, p.h)
            if p.x - m <= box.cx <= p.right + m and p.y - m <= box.cy <= p.bottom + m:
                raise SafetyStop(f"'{what}' at ({box.cx:.0f},{box.cy:.0f}) is on or next to '{p.text}'; not clicking.")
    for p in price_boxes(screen):
        m = max(6.0, p.h)
        if p.x - m <= box.cx <= p.right + m and p.y - m <= box.cy <= p.bottom + m:
            raise SafetyStop(f"'{what}' at ({box.cx:.0f},{box.cy:.0f}) is on or next to a price ('{p.text}'); not clicking.")
