import math
import re
from dataclasses import dataclass, field
from xml.etree.ElementTree import Element

from pydantic import BaseModel, Field

ELEMENTS = ("fire", "cold", "lightning")
KEYSTONES = {"56349": "Chaos Inoculation", "57513": "Eldritch Battery", "45918": "Mind Over Matter"}
STAT_NAMES = {
    "full_dps": "FullDPS",
    "total_ehp": "TotalEHP",
    "life": "Life",
    "energy_shield": "EnergyShield",
    "mana": "Mana",
    "spirit": "Spirit",
    "spirit_unreserved": "SpiritUnreserved",
    "armour": "Armour",
    "evasion": "Evasion",
    "block": "EffectiveBlockChance",
    "movement_speed": "EffectiveMovementSpeedMod",
    "crit_chance": "PreEffectiveCritChance",
    "crit_multi": "CritMultiplier",
}


class ConfigSummary(BaseModel):
    main_skill: str | None
    boss: str | None
    boss_source: str
    charges: dict[str, float | None]
    buffs: dict[str, str]
    inputs: dict[str, bool | float | str]
    enemy_level: int | None = None
    enemy_level_effective: int | None = None
    enemy_level_pinned: bool = False
    enemy_level_capped: bool = False
    defaults_used: list[str] = Field(default_factory=list)


class Stats(BaseModel):
    full_dps: float | None
    total_ehp: float | None
    life: float | None
    energy_shield: float | None
    mana: float | None
    spirit: float | None
    spirit_unreserved: float | None
    armour: float | None
    evasion: float | None
    block: float | None
    movement_speed: float | None
    crit_chance: float | None
    crit_multi: float | None
    resistances: dict[str, float | None]
    max_hit: dict[str, float | None]
    max_hit_by_element: dict[str, float | None]
    config_summary: ConfigSummary


def number(value: str | None) -> float | None:
    try:
        result = float(value) if value is not None else None
    except ValueError:
        return None
    return result if result is not None and math.isfinite(result) else None


def index(value: str | None) -> int | None:
    if value is None or not re.fullmatch(r"[0-9]{1,9}", value):
        return None
    return int(value)


def active(root: Element, section: str, child: str, key: str, warnings: list[str]) -> Element | None:
    parent = root.find(section)
    if parent is None:
        return None
    groups = parent.findall(child)
    if not groups:
        return parent  # Older exports put the entries directly under the section.
    selected = parent.get(key, "1")
    for i, group in enumerate(groups, 1):
        if group.get("id", str(i)) == selected:
            return group
    warnings.append(f"Unknown {section} selection: {selected}")
    return None


def inputs_from(group: Element | None, warnings: list[str]) -> dict:
    inputs = {}
    for entry in group.findall("Input") if group is not None else ():
        name = entry.get("name")
        if not name:
            continue
        if entry.get("boolean") in ("true", "false"):
            inputs[name] = entry.get("boolean") == "true"
        elif (value := number(entry.get("number"))) is not None or (value := entry.get("string")) is not None:
            inputs[name] = value
        else:
            warnings.append(f"Invalid Config input: {name}")
    return inputs


@dataclass
class Build:
    xml: str
    character_class: str | None
    ascendancy: str | None
    level: int | None
    equipment_slots: list[str]
    weapon_set: int
    skill_enabled_in_set: bool | None
    keystones: list[str]
    saved: dict[str, float | None]
    stats: Stats
    warnings: list[str]
    equipped_text: dict[str, str]
    source: str = "pob_saved_stats"
    tree_version: str | None = None
    act: int | None = None
    bonus_points: int | None = None
    bonus_spirit: int | None = None
    gear_template: str | None = None
    weapon_type: str | None = None
    level_band: int | None = None
    gear_customized: bool = False
    enemy_level_pinned: bool = False
    requested_enemy_level: int | None = None
    manual_overrides: dict[int, str] = field(default_factory=dict)
    resolved_overrides: dict[int, tuple[str, bool]] = field(default_factory=dict)
    calc_meta: dict = field(default_factory=dict)


def parse_build(xml: str, root: Element, warnings: list[str]) -> Build:
    header = root.find("Build")
    assert header is not None  # Checked by codec.decode.
    saved = {
        node.get("stat"): number(node.get("value"))
        for node in header.findall("PlayerStat")
        if node.get("stat")
    }
    values = {field: saved.get(stat) for field, stat in STAT_NAMES.items()}
    for field, scale, offset in (("movement_speed", 100, -100), ("crit_multi", 100, 0)):
        if values[field] is not None:
            converted = values[field] * scale + offset
            values[field] = round(converted, 10) if math.isfinite(converted) else None
    resistances = {k: saved.get(f"{k.title()}Resist") for k in (*ELEMENTS, "chaos")}
    hits = {k: saved.get(f"{k.title()}MaximumHitTaken") for k in (*ELEMENTS, "physical", "chaos")}
    elemental = {k: hits[k] for k in ELEMENTS}
    # PoB shows a single elemental value only when all three agree.
    shared_hit = hits["fire"] if len(set(elemental.values())) == 1 else None
    if len(set(elemental.values())) > 1:
        warnings.append("Elemental max hits differ or are incomplete. See max_hit_by_element.")
    missing = [key for group in (values, resistances, hits) for key, value in group.items() if value is None]
    if missing:
        warnings.append("Missing or non-finite saved stats: " + ", ".join(missing))

    skills = active(root, "Skills", "SkillSet", "activeSkillSet", warnings)
    groups = [s for s in skills.findall("Skill") if s.get("removed") != "true"] if skills is not None else []
    ix = index(header.get("mainSocketGroup", "1"))
    skill = groups[ix - 1] if ix and ix <= len(groups) else None
    main_skill = None
    if skill is not None and skill.get("mainActiveSkill", "1") in ("1", "nil"):
        gem = skill.find("Gem")
        if gem is not None and gem.get("enabled") != "false":
            main_skill = gem.get("nameSpec") or None
    if main_skill is None:
        warnings.append("Main active skill could not be resolved from the saved group.")
    config = active(root, "Config", "ConfigSet", "activeConfigSet", warnings)
    inputs = inputs_from(config, warnings)
    buffs = header.find("Buffs")
    passive = active(root, "Tree", "Spec", "activeSpec", warnings)
    version = passive.get("treeVersion") if passive is not None else None
    known_tree = version in {"0_1", "0_2", "0_3", "0_4", "0_5"}
    boss = inputs.get("enemyIsBoss")
    boss_source = "pob_saved_config"
    if boss is None:
        # XML omits unchanged inputs. Use the verified 0_5 default only.
        boss = "Pinnacle" if version == "0_5" and config is not None else None
        boss_source = "pob_config_default" if boss else "unavailable"
    raw_enemy_level = inputs.get("enemyLevel")
    enemy_level_val = int(raw_enemy_level) if isinstance(raw_enemy_level, (int, float)) else None
    summary = ConfigSummary(
        main_skill=main_skill,
        boss=str(boss) if boss is not None else None,
        boss_source=boss_source,
        inputs=inputs,
        charges={k: saved.get(k) for k in ("PowerCharges", "FrenzyCharges", "EnduranceCharges")},
        buffs=dict(buffs.attrib) if buffs is not None else {},
        enemy_level=enemy_level_val,
        enemy_level_pinned=enemy_level_val is not None,
    )
    items = active(root, "Items", "ItemSet", "activeItemSet", warnings)
    weapon_set = (
        2
        if items is not None
        and items.get("useSecondWeaponSet", root.find("Items").get("useSecondWeaponSet", "false")) == "true"
        else 1
    )
    detected = set()
    slot_names = []
    equipped_ids = set()
    equipped_slots = {}
    if items is not None:
        for slot in items.findall("Slot"):
            name, item_id = slot.get("name"), slot.get("itemId")
            if not name or not item_id or item_id == "0":
                continue
            slot_names.append(name)
            equipped_slots[name] = item_id
            if name.startswith("Weapon ") and name.endswith(" Swap") != (weapon_set == 2):
                continue
            equipped_ids.add(item_id)
    if passive is not None:
        nodes = set(passive.get("nodes", "").split(","))
        inactive_set = passive.find(f"WeaponSet{3 - weapon_set}")
        if inactive_set is not None:
            nodes.difference_update(inactive_set.get("nodes", "").split(","))
        if known_tree:
            detected.update(KEYSTONES[n] for n in nodes & KEYSTONES.keys())
        else:
            warnings.append("No verified keystone mapping for this tree version.")
        for jewel in passive.findall("Sockets/Socket"):
            if jewel.get("nodeId") in nodes and jewel.get("itemId") not in (None, "0"):
                equipped_ids.add(jewel.get("itemId"))
                equipped_slots["Jewel " + jewel.get("nodeId")] = jewel.get("itemId")
                if "Jewel" not in slot_names:
                    slot_names.append("Jewel")
    items_by_id = {}
    for item in root.findall("Items/Item"):
        items_by_id[item.get("id")] = (item.text or "").strip()
        if item.get("id") in equipped_ids:
            # Match unconditional mod lines only. Names and inactive variants
            # cannot grant keystones by themselves.
            lines = (item.text or "").strip().splitlines()
            for line in lines[2:]:
                name = line.strip().removeprefix("Allocates ")
                if name in KEYSTONES.values():
                    detected.add(name)
    level = index(header.get("level"))
    if not level or not header.get("className"):
        warnings.append("Missing character class or level.")
    enabled = None if skill is None else skill.get(f"set{weapon_set}") != "false"
    return Build(
        xml,
        header.get("className"),
        header.get("ascendClassName"),
        level,
        slot_names,
        weapon_set,
        enabled,
        sorted(detected),
        saved,
        Stats(
            **values,
            resistances=resistances,
            max_hit_by_element=elemental,
            max_hit={"physical": hits["physical"], "elemental": shared_hit, "chaos": hits["chaos"]},
            config_summary=summary,
        ),
        warnings,
        {slot: items_by_id[item_id] for slot, item_id in equipped_slots.items() if item_id in items_by_id},
        tree_version=version,
        enemy_level_pinned=enemy_level_val is not None,
        requested_enemy_level=enemy_level_val,
    )
