"""Reading game text: a forgiving canonical form for labels, numbers as the game shows them, star ratings."""

import re

RENT_VALUE = r"\$[\dOoIl|][\d,.OoIl|]*"
PROD_VALUE = r"\+?[\dOoIl|]+\s*/\s*min"
DENY = r"(?i)^\W*Den[yguvj]\W*$"
DENY_ALL = r"(?i)^\W*De[nmr][yguvj]\W*A[l1I|!]{2}\W*$"
RECRUIT = r"(?i)\bRec[a-z0-9|]{2,5}t\W*$"

_NUMBER = re.compile(r"([0-9OoIl|.]+)([KMB]?)", re.IGNORECASE)
_MULTIPLIER = {"K": 1e3, "M": 1e6, "B": 1e9}


def canon(text: str) -> str:
    """Lowercase alphanumerics with OCR look-alikes merged: 'Use I' == 'Use 1', 'Manage,' == 'Manage'."""
    text = re.sub(r"[^a-z0-9|!]", "", text.lower())
    return re.sub(r"[il|!]", "1", text).replace("o", "0")


def edit_distance(a: str, b: str) -> int:
    row = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        prev, row[0] = row[0], i
        for j, cb in enumerate(b, 1):
            prev, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, prev + (ca != cb))
    return row[-1]


def parse_number(text: str) -> float | None:
    """'$1,750,000', '$1.750.ooo' (commas read as dots), '$8.7M', '+12/min' -> a number."""
    text = re.sub(r"(?i)/min$", "", re.sub(r"[\s,$+]", "", text))
    match = _NUMBER.fullmatch(text)
    if not match:
        return None
    digits = re.sub(r"[Il|]", "1", re.sub(r"[Oo]", "0", match[1], flags=re.IGNORECASE), flags=re.IGNORECASE)
    multiplier = _MULTIPLIER.get(match[2].upper(), 1.0)
    if multiplier == 1 and re.fullmatch(r"\d{1,3}(\.\d{3})+", digits):
        digits = digits.replace(".", "")
    try:
        return float(digits) * multiplier
    except ValueError:
        return None


def parse_count(text: str) -> int | None:
    """A 1-4 digit count. A leading zero means a price whose Robux icon was read as '0'."""
    if not re.fullmatch(r"[0-9OoIl|]{1,4}", text, re.IGNORECASE):
        return None
    digits = canon(text)
    return int(digits) if digits.isdigit() and (len(digits) == 1 or digits[0] != "0") else None


def stars(value: float | None, base: float | None) -> int | None:
    """value / base = 0.5 + 0.5 * stars. Anything off a whole star is unknown, and unknown is never acted on."""
    if not value or not base or value <= 0 or base <= 0:
        return None
    exact = 2 * value / base - 1
    rounded = round(exact)
    return rounded if 1 <= rounded <= 9 and abs(exact - rounded) <= 0.2 else None


def format_stars(n: int | None) -> str:
    return f"{n}*" if n is not None else "?*"
