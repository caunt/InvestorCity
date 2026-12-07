import pytest
from conftest import screen_of

from investorcity.errors import AmbiguousTarget, SafetyStop
from investorcity.game import screen_name
from investorcity.safety import assert_safe_click
from investorcity.screen import Box, find, find_all, has
from investorcity.workers import list_cards, slot_count


def test_labels_tolerate_ocr_slips():
    s = screen_of((100, 100, "Use I"), (100, 200, ": Renters"), (100, 300, "Manage, Vehicles"))
    assert has(s, "~^Use 1$")
    assert has(s, "~^Renters$")          # an icon read as punctuation doesn't count for ^
    assert has(s, "~^Manage")            # a run of words inside a line
    assert not has(s, "~^Vehicles")      # not at the line's start


def test_one_target_needs_an_anchor_when_twice_on_screen():
    s = screen_of((100, 50, "Shop"), (100, 500, "Shop"), (200, 500, "Manage"), (300, 500, "Workers"))
    with pytest.raises(AmbiguousTarget):
        find(s, "~^Shop$")
    bar = find(s, "~^Shop$", near=["~^Manage", "~^Workers$"], relation="row")
    assert bar is not None and bar.y == 500


def test_screen_names():
    assert screen_name(screen_of((300, 550, "Shop"), (400, 550, "Manage"), (500, 550, "Vehicles"), (600, 550, "Workers"))) == "Main"
    assert screen_name(screen_of((100, 50, "Tenancy for Trade Center"), (300, 550, "Manage"))) == "Tenancy"


def test_renter_cards_and_slots():
    s = screen_of(
        (100, 80, "Tenancy for Trade Center"),
        (100, 120, "Occupancy - 1/1"),
        (100, 150, "Base Rent - $500,000"),
        (400, 250, "Frost Snow"),
        (400, 270, "$1.750.ooo"),
        (400, 300, "Evict"),
    )
    cards = list_cards(s, "~Evict$", r"\$[\dOoIl|][\d,.OoIl|]*", 500000)
    assert [(c.name, c.value, c.stars) for c in cards] == [("Frost Snow", 1750000, 6)]
    slots = slot_count(s)
    assert slots and (slots.used, slots.total) == (1, 1)


def test_safety_refuses_prices_purchase_text_and_never_click_buttons():
    s = screen_of((100, 300, "Income Boost"), (100, 340, "@359 Use 1"), (100, 400, "Sell"))
    use = find_all(s, "~^Use 1$")
    assert not use   # "Use 1" is not the line's start here...
    use = find_all(s, "~Use 1$")[0]
    assert_safe_click(s, use, "Use 1", None)   # the button itself is fine
    with pytest.raises(SafetyStop):
        assert_safe_click(s, Box(100, 340, 40, 16, "@359"), "price", None)
    with pytest.raises(SafetyStop):
        assert_safe_click(s, Box(105, 402, 10, 10, ""), "next to Sell", None)
    prompt = screen_of((300, 200, "Buy Income Boost"), (300, 260, "Buy for 359 Robux"), (100, 340, "Use 1"))
    with pytest.raises(SafetyStop):   # any purchase prompt on screen: nothing is clicked at all
        assert_safe_click(prompt, find_all(prompt, "~^Use 1$")[0], "Use 1", None)
