import pytest

from poe2_advisor.codec import InputError
from poe2_advisor.listing import item_text


def test_socketed_item_keeps_quality_rune_and_tagged_mod_text():
    text = item_text(
        {
            "identified": True,
            "rarity": "Rare",
            "name": "Storm Tread",
            "typeLine": "Laced Boots",
            "properties": [{"name": "[Quality]", "values": [["+12%", 1]]}],
            "sockets": [{"type": "rune"}],
            "socketedItems": [{"socket": 0, "baseType": "Lesser Vision Rune"}],
            "runeMods": [{"description": "8% increased Life and Mana Recovery from [Flask|Flasks]"}],
            "explicitMods": ["+52 to maximum Life"],
        }
    )
    assert "Quality: 12" in text and "Rune: Lesser Vision Rune" in text
    assert "{rune}8% increased Life and Mana Recovery from Flasks" in text
    assert "+52 to maximum Life" in text


def test_unknown_rolls_are_not_evaluated():
    with pytest.raises(InputError):
        item_text({"identified": False, "baseType": "Iron Greaves"})
