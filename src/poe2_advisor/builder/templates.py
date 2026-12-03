"""Externalized PoE2 leveling gear templates (weapon_type x level_band)."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Literal

from ..codec import InputError

GearTemplateName = Literal["act_white", "act_rare", "none"]
TEMPLATE_PATH = Path(__file__).with_name("gear_templates.json")


@lru_cache(maxsize=1)
def load_template_catalog() -> dict:
    return json.loads(TEMPLATE_PATH.read_text(encoding="utf-8"))


def select_level_band(level: int, explicit: int | None = None) -> int:
    catalog = load_template_catalog()
    bands: list[int] = [int(b) for b in catalog["level_bands"]]
    if explicit is not None:
        if explicit not in bands:
            raise InputError(
                "invalid_gear_template",
                f"Unsupported level_band {explicit}.",
                f"Choose one of: {', '.join(str(b) for b in bands)}.",
            )
        return explicit
    eligible = [b for b in bands if b <= level]
    return eligible[-1] if eligible else bands[0]


def resolve_weapon_type(class_name: str | None, weapon_type: str | None) -> str:
    catalog = load_template_catalog()
    weapons: dict = catalog["weapons"]
    if weapon_type:
        key = weapon_type.strip().lower().replace(" ", "_").replace("-", "_")
        if key not in weapons:
            supported = ", ".join(sorted(weapons))
            raise InputError(
                "invalid_gear_template",
                f"Unknown weapon_type {weapon_type!r}.",
                f"Choose one of: {supported}.",
            )
        return key
    defaults: dict[str, str] = catalog["class_default_weapon"]
    if class_name and class_name in defaults:
        return defaults[class_name]
    raise InputError(
        "invalid_gear_template",
        f"Cannot infer weapon_type for class {class_name!r}.",
        "Supply weapon_type explicitly.",
    )


def _format_item(rarity: str, base_type: str, mods: list[str], title: str | None = None) -> str:
    lines = [f"Rarity: {rarity}"]
    if rarity == "Rare":
        lines.append(title or f"Template {base_type}")
    lines.append(base_type)
    lines.extend(mods)
    return "\n".join(lines) + "\n"


def render_template_items(
    gear_template: GearTemplateName,
    weapon_type: str | None,
    level_band: int,
    class_name: str | None = None,
) -> tuple[dict[str, str], str | None, int | None]:
    """Return ({equip_slot: raw_item_text}, resolved_weapon_type, resolved_level_band)."""
    if gear_template == "none":
        return {}, weapon_type, None
    catalog = load_template_catalog()
    if gear_template not in ("act_white", "act_rare"):
        raise InputError(
            "invalid_gear_template",
            f"Unknown gear_template {gear_template!r}.",
            "Use 'act_white', 'act_rare', or 'none'.",
        )
    resolved_weapon = resolve_weapon_type(class_name, weapon_type)
    band_key = str(level_band)
    weapon_entry = catalog["weapons"][resolved_weapon]
    band_weapons = weapon_entry[band_key]
    style = weapon_entry["style"]
    mod_spec = catalog["mods"][gear_template]

    items: dict[str, str] = {}
    weapon_rarity = mod_spec["weapon_rarity"]
    weapon_mods: list[str] = []
    if gear_template == "act_rare":
        weapon_mods = list(mod_spec[f"{style}_weapon"][band_key])

    items["Weapon 1"] = _format_item(
        weapon_rarity, band_weapons["main_hand"], weapon_mods, title=f"Act {band_key} {band_weapons['main_hand']}"
    )
    if "off_hand" in band_weapons:
        off_mods = list(mod_spec["off_hand"][band_key]) if gear_template == "act_rare" else []
        off_rarity = mod_spec["armour_rarity"] if gear_template == "act_rare" else "Normal"
        items["Weapon 2"] = _format_item(
            off_rarity, band_weapons["off_hand"], off_mods, title=f"Act {band_key} {band_weapons['off_hand']}"
        )

    armour_bases = catalog["armour_bases"][band_key]
    armour_mods_by_slot: dict[str, list[str]] = mod_spec[band_key]
    armour_rarity = mod_spec["armour_rarity"]
    for slot_name, mods in armour_mods_by_slot.items():
        base_type = armour_bases[slot_name]
        items[slot_name] = _format_item(
            armour_rarity, base_type, list(mods), title=f"Act {band_key} {slot_name}"
        )

    return items, resolved_weapon, level_band
