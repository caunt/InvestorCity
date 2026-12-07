"""Reading OCR text: a forgiving canonical form for labels, numbers as the game shows them, and star ratings."""

from __future__ import annotations

import re

# OCR look-alikes: 1 I l | ! -> 1, 0 O o -> 0; case, spaces and punctuation ignored.
_NOT_CANON = re.compile(r"[^a-z0-9|!]")
_ONES = re.compile(r"[il|!]")


def canon(text: str) -> str:
    return _ONES.sub("1", _NOT_CANON.sub("", text.lower())).replace("o", "0")


def edit_distance(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
        prev = cur
    return prev[len(b)]


# Values on workers' / applicants' cards
RENT_VALUE_RX = r"\$[\dOoIl|][\d,.OoIl|]*"   # small windows read the commas as dots: "$1.750.ooo" at 816x638
PROD_VALUE_RX = r"\+?[\dOoIl|]+\s*/\s*min"
DENY_RX = r"(?i)^\W*Den[yguvj]\W*$"          # a single applicant's Deny (small windows read it "Deng", "Denu")
DENY_ALL_RX = r"(?i)^\W*De[nmr][yguvj]\W*A[l1I|!]{2}\W*$"   # "Deny All" (OCR: "Deng All")
RECRUIT_RX = r"(?i)\bRec[a-z0-9|]{2,5}t\W*$"  # "Recruit", "RecrUit", "Recr1Jit"

_NUMBER = re.compile(r"([0-9OoIl|.]+)([KMBkmb]?)", re.I)
_MULT = {"K": 1e3, "M": 1e6, "B": 1e9}


def ocr_number(text: str) -> float | None:
    """'$1,750,000' -> 1750000, '+12/min' -> 12, '10/ min' -> 10, '$975.2M' -> 975200000, '$1.750.ooo' -> 1750000."""
    t = re.sub(r"(?i)/min$", "", re.sub(r"[\s,$+]", "", text))
    m = _NUMBER.fullmatch(t)
    if not m:
        return None
    mult = _MULT.get(m[2].upper(), 1.0)
    digits = re.sub(r"[Il|]", "1", re.sub(r"[Oo]", "0", m[1], flags=re.I), flags=re.I)
    if mult == 1 and re.fullmatch(r"\d{1,3}(\.\d{3})+", digits):
        digits = digits.replace(".", "")   # "1.750.000": commas read as dots
    try:
        return float(digits) * mult
    except ValueError:
        return None


def ocr_count(text: str) -> int | None:
    """A plain count as OCR shows it: 1-4 digits, look-alikes allowed ('I5' = 15). Never a price: the Robux icon in
    front of a price is read as '@', '0' or '9' ('@359', '0359'), and a count has no leading zero."""
    if not re.fullmatch(r"[0-9OoIl|]{1,4}", text, re.I):
        return None
    d = canon(text)
    if not d.isdigit() or (len(d) > 1 and d[0] == "0"):
        return None
    return int(d)


def star_rating(value: float | None, base: float | None) -> int | None:
    """Stars from a card's value: value / base = 0.5 + 0.5 * stars (measured: 2* = 1.5x, 3* = 2x, 6* = 3.5x).
    A value that doesn't land on a whole star is unknown, and unknown is never acted on."""
    if value is None or base is None or base <= 0 or value <= 0:
        return None
    st = 2 * value / base - 1
    n = round(st)
    if n < 1 or n > 9 or abs(st - n) > 0.2:
        return None
    return n


def format_stars(n: int | None) -> str:
    return "?*" if n is None else f"{n}*"
