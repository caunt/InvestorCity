import pytest

from investorcity.text import canon, edit_distance, ocr_count, ocr_number, star_rating


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("$1,750,000", 1750000),
        ("$1.750.ooo", 1750000),   # small windows read the commas as dots (816x638)
        ("$1.750.000", 1750000),
        ("$500,000", 500000),
        ("$13,995,066", 13995066),
        ("$8.7M", 8700000),
        ("$975.2M", 975200000),
        ("1.5K", 1500),
        ("+12/min", 12),
        ("10/ min", 10),
        ("+I5/min", 15),
        ("abc", None),
        ("$1.2.3", None),
    ],
)
def test_ocr_number(text, value):
    assert ocr_number(text) == value


def test_ocr_count():
    assert ocr_count("5") == 5
    assert ocr_count("I5") == 15
    assert ocr_count("O") == 0
    assert ocr_count("0359") is None   # a price with the Robux icon read as 0
    assert ocr_count("12345") is None


def test_star_rating():
    assert star_rating(1750000, 500000) == 6   # 3.5x
    assert star_rating(12, 4) == 5            # 3.0x
    assert star_rating(6, 4) == 2             # 1.5x
    assert star_rating(5, 4) is None          # 1.25x: not a whole star -> unknown, never acted on
    assert star_rating(None, 4) is None
    assert star_rating(12, None) is None


def test_canon():
    assert canon("Use I") == canon("Use 1")
    assert canon("Manage,") == "manage".replace("o", "0")
    assert edit_distance("kitten", "sitting") == 3
