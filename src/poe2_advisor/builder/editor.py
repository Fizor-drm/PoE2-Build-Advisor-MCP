"""Copy-on-write XML builders and patchers for PoB2 builds."""

from __future__ import annotations

import re
from xml.etree import ElementTree as ET

from ..build import active
from ..codec import InputError, parse_xml
from .index import AscendancyInfo, AttrName, ClassInfo, GameIndex

BOSS_ALIASES = {
    "none": "None",
    "normal": "None",
    "no": "None",
    "boss": "Boss",
    "standard": "Boss",
    "standard boss": "Boss",
    "pinnacle": "Pinnacle",
    "guardian": "Pinnacle",
    "uber": "Uber",
    "uber pinnacle": "Uber",
}

BOOL_CONFIG_ALIASES = {
    "shocked": "conditionEnemyShocked",
    "enemy_shocked": "conditionEnemyShocked",
    "bleeding": "conditionEnemyBleeding",
    "enemy_bleeding": "conditionEnemyBleeding",
    "ignited": "conditionEnemyIgnited",
    "enemy_ignited": "conditionEnemyIgnited",
    "chilled": "conditionEnemyChilled",
    "enemy_chilled": "conditionEnemyChilled",
    "frozen": "conditionEnemyFrozen",
    "enemy_frozen": "conditionEnemyFrozen",
    "poisoned": "conditionEnemyPoisoned",
    "enemy_poisoned": "conditionEnemyPoisoned",
    "onslaught": "buffOnslaught",
    "arcane_surge": "buffArcaneSurge",
    "unholy_might": "buffUnholyMight",
    "adrenaline": "buffAdrenaline",
    "low_life": "conditionLowLife",
    "full_life": "conditionFullLife",
}

TAILWIND_MAX_STACKS = 10

TEMPLATE_ARMOUR_SLOTS = (
    "Body Armour",
    "Helmet",
    "Gloves",
    "Boots",
    "Amulet",
    "Ring 1",
    "Ring 2",
    "Belt",
)

CHARGE_CONFIG_ALIASES = {
    "power_charges": ("usePowerCharges", "overridePowerCharges"),
    "frenzy_charges": ("useFrenzyCharges", "overrideFrenzyCharges"),
    "endurance_charges": ("useEnduranceCharges", "overrideEnduranceCharges"),
}

SPIRIT_CUSTOM_RE = re.compile(r"^\+\d+ to Spirit$")


def serialize_xml(root: ET.Element) -> str:
    # PoB2's xml.lua keeps literal newlines in attributes and strips XML numeric entities like &#10;.
    return ET.tostring(root, encoding="unicode").replace("&#10;", "\n")


def ensure_pinned_enemy_level_xml(xml_str: str, enemy_level: int) -> str:
    """Re-insert explicit <Input name='enemyLevel'> if PoB2 SaveDB omitted it (e.g. enemyLevel == level)."""
    root = parse_xml(xml_str)
    config_set = _ensure_active_child(
        root, "Config", "ConfigSet", "activeConfigSet", {"id": "1", "title": "Default"}
    )
    existing = next((el for el in config_set.findall("Input") if el.get("name") == "enemyLevel"), None)
    if existing is not None and existing.get("number") == str(enemy_level):
        return xml_str
    _set_input(config_set, "enemyLevel", enemy_level)
    return serialize_xml(root)


def _set_input(config_set: ET.Element, name: str, value: bool | int | float | str | None) -> None:
    existing = next((el for el in config_set.findall("Input") if el.get("name") == name), None)
    if value is None:
        if existing is not None:
            config_set.remove(existing)
        return
    if existing is None:
        existing = ET.SubElement(config_set, "Input", {"name": name})
    else:
        for key in ("boolean", "number", "string"):
            existing.attrib.pop(key, None)
    if isinstance(value, bool):
        existing.set("boolean", "true" if value else "false")
    elif isinstance(value, (int, float)):
        num_str = str(int(value)) if isinstance(value, int) or value.is_integer() else str(value)
        existing.set("number", num_str)
    else:
        existing.set("string", str(value))


LEGACY_CHILD_TAGS: dict[str, tuple[str, ...]] = {
    "ConfigSet": ("Input", "Placeholder"),
    "SkillSet": ("Skill",),
    "ItemSet": ("Slot",),
}


def _ensure_active_child(
    root: ET.Element, section: str, child_tag: str, active_attr: str, default_attrib: dict[str, str] | None = None
) -> ET.Element:
    parent = root.find(section)
    if parent is None:
        parent = ET.SubElement(root, section, {active_attr: "1"})
    target = active(root, section, child_tag, active_attr, [])
    if target is None or target is parent:
        legacy_tags = LEGACY_CHILD_TAGS.get(child_tag, ())
        legacy_children = (
            [el for el in list(parent) if el.tag in legacy_tags]
            if target is parent and legacy_tags
            else []
        )
        attrs = dict(default_attrib or {})
        attrs.setdefault("id", "1")
        target = ET.SubElement(parent, child_tag, attrs)
        parent.set(active_attr, attrs["id"])
        for el in legacy_children:
            parent.remove(el)
            target.append(el)
    return target


def apply_quest_and_spirit_config(
    config_set: ET.Element,
    index: GameIndex,
    *,
    act: int | None = None,
    bonus_spirit: int | None = None,
) -> None:
    """Apply act-scoped quest rewards and optional bonus_spirit override to ConfigSet XML."""
    if act is not None:
        for quest in index.stat_quest_rewards():
            assert quest.config_key is not None
            _set_input(config_set, quest.config_key, quest.act <= act)

    if bonus_spirit is not None:
        # Disable quest spirit checkboxes so customMods provides the exact bonus_spirit total.
        for quest in index.spirit_quest_rewards():
            assert quest.config_key is not None
            _set_input(config_set, quest.config_key, False)
        existing_el = next((el for el in config_set.findall("Input") if el.get("name") == "customMods"), None)
        raw_lines = (existing_el.get("string") or "").splitlines() if existing_el is not None else []
        existing_lines = [
            line for line in raw_lines if line.strip() and not SPIRIT_CUSTOM_RE.match(line.strip())
        ]
        if bonus_spirit > 0:
            existing_lines.append(f"+{bonus_spirit} to Spirit")
        cleaned = "\n".join(existing_lines)
        _set_input(config_set, "customMods", cleaned if cleaned else None)


def build_empty_xml(
    *,
    index: GameIndex,
    class_info: ClassInfo,
    ascendancy: AscendancyInfo | None,
    level: int,
    name: str | None = None,
    act: int | None = None,
    bonus_spirit: int | None = None,
) -> ET.Element:
    asc_name = ascendancy.name if ascendancy else "None"
    asc_id = str(ascendancy.id if ascendancy else 0)
    asc_internal = ascendancy.internal_id if ascendancy else ""

    root = ET.Element("PathOfBuilding2")
    ET.SubElement(
        root,
        "Build",
        {
            "targetVersion": index.target_version,
            "viewMode": "TREE",
            "level": str(level),
            "className": class_info.name,
            "ascendClassName": asc_name,
            "mainSocketGroup": "1",
            "characterLevelAutoMode": "false",
        },
    )
    tree_el = ET.SubElement(root, "Tree", {"activeSpec": "1"})
    spec_el = ET.SubElement(
        tree_el,
        "Spec",
        {
            "title": name or "Default",
            "treeVersion": index.tree_version,
            "classId": str(class_info.id),
            "ascendClassId": asc_id,
            "classInternalId": str(class_info.integer_id),
            "ascendancyInternalId": asc_internal,
            "secondaryAscendClassId": "0",
            "nodes": str(class_info.start_node_id),
            "masteryEffects": "",
        },
    )
    ET.SubElement(spec_el, "Sockets")
    overrides_el = ET.SubElement(spec_el, "Overrides")
    ET.SubElement(overrides_el, "AttributeOverride", {"strNodes": "", "dexNodes": "", "intNodes": ""})

    skills_el = ET.SubElement(root, "Skills", {"activeSkillSet": "1"})
    ET.SubElement(skills_el, "SkillSet", {"id": "1"})

    items_el = ET.SubElement(root, "Items", {"activeItemSet": "1", "useSecondWeaponSet": "false"})
    ET.SubElement(items_el, "ItemSet", {"id": "1", "useSecondWeaponSet": "false"})

    config_el = ET.SubElement(root, "Config", {"activeConfigSet": "1"})
    config_set = ET.SubElement(config_el, "ConfigSet", {"id": "1", "title": "Default"})
    # Default: normal enemy so enemy level tracks character level (capped at 85 by PoB2).
    _set_input(config_set, "enemyIsBoss", "None")
    apply_quest_and_spirit_config(config_set, index, act=act, bonus_spirit=bonus_spirit)
    return root


def apply_gear_xml(root: ET.Element, items_by_slot: dict[str, str]) -> dict[str, str]:
    """Replace template-managed slots in the active ItemSet & active weapon set.

    Preserves inactive weapon-set slots/items, flasks/charms, unequipped items,
    jewel sockets, and all other ItemSets. Returns {actual_slot_name: raw_item_text}.
    """
    items_el = root.find("Items")
    if items_el is None:
        items_el = ET.SubElement(root, "Items", {"activeItemSet": "1", "useSecondWeaponSet": "false"})
    parent_use_second = items_el.get("useSecondWeaponSet", "false")
    active_set = _ensure_active_child(
        root, "Items", "ItemSet", "activeItemSet", {"id": "1", "useSecondWeaponSet": parent_use_second}
    )
    use_second = (
        active_set.get("useSecondWeaponSet", items_el.get("useSecondWeaponSet", "false")) == "true"
    )
    w1_slot = "Weapon 1 Swap" if use_second else "Weapon 1"
    w2_slot = "Weapon 2 Swap" if use_second else "Weapon 2"
    managed_slots = {w1_slot, w2_slot, *TEMPLATE_ARMOUR_SLOTS}

    mapped_items: dict[str, str] = {}
    for slot_name, raw_text in items_by_slot.items():
        if slot_name == "Weapon 1":
            mapped_items[w1_slot] = raw_text
        elif slot_name == "Weapon 2":
            mapped_items[w2_slot] = raw_text
        else:
            mapped_items[slot_name] = raw_text

    # Collect item IDs currently bound ONLY to the replaced managed slots, vs items referenced elsewhere.
    replaced_ids: set[str] = set()
    kept_referenced_ids: set[str] = set()
    for item_set in items_el.findall("ItemSet"):
        for slot in item_set.findall("Slot"):
            iid = slot.get("itemId")
            if not iid or iid == "0":
                continue
            if item_set is active_set and slot.get("name") in managed_slots:
                replaced_ids.add(iid)
            else:
                kept_referenced_ids.add(iid)
    for slot in items_el.findall("Slot"):
        iid = slot.get("itemId")
        if not iid or iid == "0":
            continue
        if slot.get("name") in managed_slots:
            replaced_ids.add(iid)
        else:
            kept_referenced_ids.add(iid)
    for sock in root.findall("Tree/Spec/Sockets/Socket"):
        iid = sock.get("itemId")
        if iid and iid != "0":
            kept_referenced_ids.add(iid)

    # Remove ONLY items that were exclusively bound to the replaced managed slots (preserves unequipped items).
    removable_ids = replaced_ids - kept_referenced_ids
    max_id = 0
    for item_el in list(items_el.findall("Item")):
        iid = item_el.get("id") or ""
        if iid.isdigit():
            max_id = max(max_id, int(iid))
        if iid in removable_ids:
            items_el.remove(item_el)

    # Clear ONLY the managed slots on the active ItemSet (and legacy top-level Slots if present).
    for slot_el in list(active_set.findall("Slot")):
        if slot_el.get("name") in managed_slots:
            active_set.remove(slot_el)
    for slot_el in list(items_el.findall("Slot")):
        if slot_el.get("name") in managed_slots:
            items_el.remove(slot_el)

    insert_pos = 0
    for i, child in enumerate(list(items_el)):
        if child.tag == "Item":
            insert_pos = i + 1

    for slot_name, raw_text in mapped_items.items():
        max_id += 1
        item_id = str(max_id)
        item_el = ET.Element("Item", {"id": item_id})
        item_el.text = "\n" + raw_text.strip() + "\n"
        items_el.insert(insert_pos, item_el)
        insert_pos += 1
        ET.SubElement(active_set, "Slot", {"name": slot_name, "itemId": item_id})
    return mapped_items


def _expected_base_from_raw(raw_text: str) -> str:
    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    if len(lines) < 2:
        return ""
    rarity = lines[0].partition(":")[2].strip().lower()
    if rarity == "rare" and len(lines) >= 3:
        return lines[2]
    return lines[1]


def verify_gear_template_applied(
    saved_equipped_text: dict[str, str], expected_slot_items: dict[str, str]
) -> None:
    """Verify PoB2 retained every requested template slot and its item base type after recalculation."""
    for slot_name, raw_text in expected_slot_items.items():
        expected_base = _expected_base_from_raw(raw_text)
        saved_text = saved_equipped_text.get(slot_name)
        if not saved_text or (expected_base and expected_base not in saved_text):
            raise InputError(
                "invalid_gear_template",
                f"PoB2 rejected or dropped template item {expected_base!r} for slot {slot_name!r}.",
                "Check gear_templates.json base type names and slot compatibility.",
            )


def apply_config_xml(
    root: ET.Element,
    patch: dict[str, object],
    index: GameIndex,
    *,
    currently_pinned: bool,
) -> tuple[bool, int | None, list[str]]:
    """Patch active ConfigSet. Returns (enemy_level_pinned, requested_enemy_level, warnings)."""
    config_set = _ensure_active_child(
        root, "Config", "ConfigSet", "activeConfigSet", {"id": "1", "title": "Default"}
    )
    pinned = currently_pinned
    requested_enemy_level: int | None = None
    warnings: list[str] = []

    existing_el = next((el for el in config_set.findall("Input") if el.get("name") == "enemyLevel"), None)
    if existing_el is not None and existing_el.get("number"):
        try:
            requested_enemy_level = int(float(existing_el.get("number") or "0"))
        except ValueError:
            requested_enemy_level = None

    def _apply_one(key: str, val: object) -> None:
        nonlocal pinned, requested_enemy_level
        low = key.strip().lower()

        if low == "enemy_level_pinned":
            if val is False:
                pinned = False
                requested_enemy_level = None
                _set_input(config_set, "enemyLevel", None)
            elif val is True:
                pinned = True
            return

        if low in ("enemy_level", "enemylevel"):
            if val is None:
                pinned = False
                requested_enemy_level = None
                _set_input(config_set, "enemyLevel", None)
                return
            if isinstance(val, bool) or not isinstance(val, (int, float)) or int(val) < 1:
                raise InputError(
                    "invalid_config",
                    f"enemy_level must be a positive integer (got {val!r}).",
                    "Pass an integer >= 1 or null to unpin.",
                )
            lvl = int(val)
            pinned = True
            requested_enemy_level = lvl
            _set_input(config_set, "enemyLevel", lvl)
            if lvl > index.max_enemy_level:
                warnings.append(
                    f"Requested enemy_level {lvl} exceeds PoB2 cap ({index.max_enemy_level}); "
                    f"PoB2 calculates with effective enemy level {index.max_enemy_level}."
                )
            return

        if low in ("enemy_type", "boss", "enemyisboss"):
            if val is None:
                _set_input(config_set, "enemyIsBoss", "None")
                return
            mapped = BOSS_ALIASES.get(str(val).strip().lower())
            if mapped is None:
                raise InputError(
                    "invalid_config",
                    f"Unsupported enemy_type/boss value {val!r}.",
                    "Use 'none', 'boss', 'pinnacle', or 'uber'.",
                )
            _set_input(config_set, "enemyIsBoss", mapped)
            return

        if low == "shock_effect":
            if val is None:
                _set_input(config_set, "conditionShockEffect", None)
            elif isinstance(val, (int, float)) and not isinstance(val, bool):
                _set_input(config_set, "conditionEnemyShocked", True)
                _set_input(config_set, "conditionShockEffect", float(val))
            else:
                raise InputError("invalid_config", "shock_effect must be a number.", "Pass e.g. 20.")
            return

        if low == "rage":
            if val is None or val is False or val == 0:
                _set_input(config_set, "multiplierRage", None)
            elif isinstance(val, (int, float)) and not isinstance(val, bool) and int(val) > 0:
                _set_input(config_set, "multiplierRage", int(val))
            else:
                raise InputError("invalid_config", "rage must be a non-negative integer.", "Pass e.g. 30.")
            return

        if low in ("tailwind", "multipliertailwind"):
            if val is None or val == 0:
                _set_input(config_set, "multiplierTailwind", None)
            elif isinstance(val, int) and not isinstance(val, bool) and val > 0:
                _set_input(config_set, "multiplierTailwind", val)
                if val > TAILWIND_MAX_STACKS:
                    warnings.append(
                        f"Requested tailwind stacks ({val}) exceed PoB2 base cap ({TAILWIND_MAX_STACKS}); "
                        f"PoB2 caps base Tailwind effect at {TAILWIND_MAX_STACKS} stacks."
                    )
            else:
                raise InputError(
                    "invalid_config",
                    f"tailwind requires a non-negative integer stack count (got {val!r}).",
                    f"Pass an integer 0..{TAILWIND_MAX_STACKS} (multiplierTailwind).",
                )
            return

        if low in ("resistance_penalty", "resistancepenalty"):
            if val is None:
                _set_input(config_set, "resistancePenalty", None)
            elif isinstance(val, (int, float)) and not isinstance(val, bool):
                _set_input(config_set, "resistancePenalty", int(val))
            else:
                raise InputError("invalid_config", "resistance_penalty must be an integer.", "Pass e.g. -60.")
            return

        if low in CHARGE_CONFIG_ALIASES:
            use_var, override_var = CHARGE_CONFIG_ALIASES[low]
            if val is None or val is False or val == 0:
                _set_input(config_set, use_var, False)
                _set_input(config_set, override_var, None)
            elif val is True:
                _set_input(config_set, use_var, True)
                _set_input(config_set, override_var, None)
            elif isinstance(val, int) and val > 0:
                _set_input(config_set, use_var, True)
                _set_input(config_set, override_var, val)
            else:
                raise InputError(
                    "invalid_config",
                    f"Invalid value {val!r} for {key}.",
                    "Pass a boolean or non-negative integer.",
                )
            return

        if low == "buffs" and isinstance(val, dict):
            for bk, bv in val.items():
                _apply_one(str(bk), bv)
            return

        if low in BOOL_CONFIG_ALIASES:
            if val is None:
                _set_input(config_set, BOOL_CONFIG_ALIASES[low], None)
            elif isinstance(val, bool):
                _set_input(config_set, BOOL_CONFIG_ALIASES[low], val)
            else:
                raise InputError(
                    "invalid_config",
                    f"Config option {key} requires a boolean.",
                    "Pass true or false.",
                )
            return

        if key in index.config_vars:
            if val is None or isinstance(val, (bool, int, float, str)):
                _set_input(config_set, key, val)
                return
            raise InputError(
                "invalid_config",
                f"Unsupported value type for PoB2 config input {key!r}.",
                "Pass bool, number, string, or null.",
            )

        raise InputError(
            "invalid_config",
            f"Unknown config key {key!r}.",
            "Use documented config keys (enemy_level, enemy_type, shocked, bleeding, power_charges, rage, etc.) or exact PoB2 Config input names.",
        )

    for k, v in patch.items():
        _apply_one(k, v)

    return pinned, requested_enemy_level, warnings


def apply_skills_xml(
    root: ET.Element,
    skill_groups: list[dict],
    main_skill_group: str | None,
    build_level: int,
    index: GameIndex,
    *,
    active_weapon_set: int = 1,
) -> tuple[int, str, str | None, str, list[str]]:
    """Replace active SkillSet groups and synchronize mainSocketGroup + includeInFullDPS.

    Returns (group_index_1based, group_label, primary_gem_name, selection_method, warnings).
    """
    skill_set = _ensure_active_child(root, "Skills", "SkillSet", "activeSkillSet", {"id": "1"})
    header = root.find("Build")
    assert header is not None

    resolved_groups: list[tuple[dict, list[tuple[dict, object]]]] = []
    warnings: list[str] = []

    for group in skill_groups:
        ws = group.get("weapon_set")
        if ws not in (None, 1, 2):
            raise InputError(
                "invalid_weapon_set",
                f"Skill group weapon_set must be 1, 2, or omitted (got {ws!r}).",
                "Use 1, 2, or omit weapon_set.",
            )
        resolved_gems = []
        for gem_in in group.get("gems") or []:
            gem_info = index.resolve_gem(str(gem_in["name"]))
            lvl = int(gem_in.get("level", 1))
            if not gem_info.has_level(lvl):
                lo, hi = gem_info.valid_level_bounds()
                raise InputError(
                    "invalid_gem_level",
                    f"Gem {gem_info.name!r} does not define level {lvl} (valid range: {lo}..{hi}).",
                    f"Use a valid gem level between {lo} and {hi}.",
                )
            req_lvl = gem_info.level_requirement(lvl)
            if req_lvl > build_level:
                warnings.append(
                    f"gem_level_requirement: {gem_info.name} Lv{lvl} requires character level {req_lvl} "
                    f"(build is level {build_level})."
                )
            resolved_gems.append((gem_in, gem_info))
        resolved_groups.append((group, resolved_gems))

    # Determine main_skill_group index (1-based)
    main_idx = 1
    selection_method = "inferred"
    if main_skill_group is not None:
        selection_method = "explicit"
        target_low = main_skill_group.strip().lower()
        found = None
        for idx, (group, _) in enumerate(resolved_groups, 1):
            if str(group.get("label") or "").strip().lower() == target_low:
                found = idx
                break
        if found is None:
            labels = [str(g.get("label") or f"#{i}") for i, (g, _) in enumerate(resolved_groups, 1)]
            raise InputError(
                "unknown_skill_group",
                f"main_skill_group {main_skill_group!r} does not match any group label.",
                f"Available group labels: {', '.join(labels) or '(none)'}.",
            )
        chosen_ws = resolved_groups[found - 1][0].get("weapon_set")
        if chosen_ws is not None and chosen_ws != active_weapon_set:
            raise InputError(
                "weapon_set_mismatch",
                f"main_skill_group {main_skill_group!r} is bound to weapon_set={chosen_ws}, "
                f"but the build's active weapon set is {active_weapon_set}.",
                "Assign main_skill_group to a group active in the current weapon set or omit weapon_set.",
            )
        main_idx = found
    elif resolved_groups:
        # Infer: require an enabled group active in current weapon_set; never silently fall back
        # to an inactive weapon-set or disabled group (which PoB2 would force-enable as mainSocketGroup).
        eligible = [
            (idx, group, rgems)
            for idx, (group, rgems) in enumerate(resolved_groups, 1)
            if group.get("enabled", True) is not False
            and group.get("weapon_set") in (None, active_weapon_set)
        ]
        if not eligible:
            if any(group.get("enabled", True) is not False for group, _ in resolved_groups):
                raise InputError(
                    "weapon_set_mismatch",
                    f"No enabled skill group is active in weapon set {active_weapon_set}.",
                    "Provide an enabled skill group for the active weapon set or omit weapon_set.",
                )
            raise InputError(
                "no_active_main_skill",
                "No enabled skill group is available to select as main skill.",
                "Enable at least one skill group or pass [] to clear skills.",
            )
        inferred: int | None = None
        for idx, _group, rgems in eligible:
            for gem_in, gem_info in rgems:
                if gem_in.get("enabled", True) is False:
                    continue
                if not gem_info.support and not gem_info.is_reservation:
                    inferred = idx
                    break
            if inferred is not None:
                break
        if inferred is None:
            for idx, _group, rgems in eligible:
                if any(gem_in.get("enabled", True) is not False for gem_in, _ in rgems):
                    inferred = idx
                    break
        if inferred is None:
            raise InputError(
                "no_active_main_skill",
                "No enabled gem is available in any active skill group.",
                "Enable at least one gem in an active group or pass [] to clear skills.",
            )
        main_idx = inferred

    # Replace active SkillSet's <Skill> elements
    for child in list(skill_set.findall("Skill")):
        skill_set.remove(child)

    selected_label = ""
    selected_gem_name: str | None = None

    for idx, (group, rgems) in enumerate(resolved_groups, 1):
        is_main = idx == main_idx
        label = str(group.get("label") or "")
        enabled = bool(group.get("enabled", True))
        weapon_set = group.get("weapon_set")

        skill_attrib = {
            "enabled": "true" if enabled else "false",
            "includeInFullDPS": "true" if is_main else "false",
            "label": label,
            "mainActiveSkill": "1",
            "mainActiveSkillCalcs": "1",
        }
        # PoB2 SkillsTab gates weapon-set groups via Skill/@slot ('Weapon 1' vs 'Weapon 1 Swap').
        if weapon_set == 1:
            skill_attrib["slot"] = "Weapon 1"
        elif weapon_set == 2:
            skill_attrib["slot"] = "Weapon 1 Swap"

        skill_el = ET.SubElement(skill_set, "Skill", skill_attrib)

        for gem_in, gem_info in rgems:
            gem_enabled = bool(gem_in.get("enabled", True))
            gem_lvl = int(gem_in.get("level", 1))
            gem_qual = int(gem_in.get("quality", 0))
            attrib = {
                "nameSpec": gem_info.name,
                "skillId": gem_info.granted_effect_id,
                "gemId": gem_info.game_id,
                "level": str(gem_lvl),
                "quality": str(gem_qual),
                "enabled": "true" if gem_enabled else "false",
                "enableGlobal1": "true",
                "enableGlobal2": "true",
                "count": "1",
            }
            if gem_info.variant_id:
                attrib["variantId"] = gem_info.variant_id
            ET.SubElement(skill_el, "Gem", attrib)
            if is_main and selected_gem_name is None and gem_enabled and not gem_info.support:
                selected_gem_name = gem_info.name
        if is_main:
            selected_label = label

    header.set("mainSocketGroup", str(main_idx))
    return main_idx, selected_label, selected_gem_name, selection_method, warnings


def apply_tree_xml(
    root: ET.Element,
    *,
    class_info: ClassInfo,
    normal_nodes: set[int],
    preserved_non_normal: list[int],
    overrides: dict[int, tuple[AttrName, bool]],
    index: GameIndex,
    preserved_overrides: dict[int, AttrName] | None = None,
) -> None:
    """Write updated normal nodes + AttributeOverride onto active Spec, preserving non-normal nodes & other Specs."""
    spec_el = active(root, "Tree", "Spec", "activeSpec", [])
    assert spec_el is not None

    # Ensure classInternalId / treeVersion stay explicit so PoB2 never falls back to legacy mapping.
    spec_el.set("treeVersion", index.tree_version)
    spec_el.set("classId", str(class_info.id))
    spec_el.set("classInternalId", str(class_info.integer_id))
    if spec_el.get("ascendancyInternalId") is None:
        asc_id_str = spec_el.get("ascendClassId", "0")
        asc_internal = ""
        if asc_id_str.isdigit() and int(asc_id_str) > 0:
            asc_match = next((a for a in class_info.ascendancies if a.id == int(asc_id_str)), None)
            if asc_match:
                asc_internal = asc_match.internal_id
        spec_el.set("ascendancyInternalId", asc_internal)

    combined: list[int] = [class_info.start_node_id]
    seen = {class_info.start_node_id}
    for nid in sorted(normal_nodes):
        if nid not in seen:
            combined.append(nid)
            seen.add(nid)
    for nid in preserved_non_normal:
        if nid not in seen:
            combined.append(nid)
            seen.add(nid)
    spec_el.set("nodes", ",".join(str(n) for n in combined))

    overrides_el = spec_el.find("Overrides")
    if overrides_el is None:
        overrides_el = ET.SubElement(spec_el, "Overrides")
    for child in list(overrides_el.findall("AttributeOverride")):
        overrides_el.remove(child)

    merged_overrides: dict[int, AttrName] = dict(preserved_overrides or {})
    for nid, (attr, _) in overrides.items():
        merged_overrides[nid] = attr

    by_attr: dict[AttrName, list[str]] = {"str": [], "dex": [], "int": []}
    for nid in sorted(merged_overrides):
        by_attr[merged_overrides[nid]].append(str(nid))

    ET.SubElement(
        overrides_el,
        "AttributeOverride",
        {
            "strNodes": ",".join(by_attr["str"]),
            "dexNodes": ",".join(by_attr["dex"]),
            "intNodes": ",".join(by_attr["int"]),
        },
    )
