"""Phase C build progression snapshot and export tests (TDD)."""

from __future__ import annotations

import asyncio
import math
from xml.etree import ElementTree as ET

import pytest

from poe2_advisor import server
from poe2_advisor.build import parse_build
from poe2_advisor.builder import (
    ClassInfo,
    GameIndex,
    GemInfo,
    NodeInfo,
    QuestRewardInfo,
    extract_spec_state,
)
from poe2_advisor.codec import decode, parse_xml
from poe2_advisor.runtime import runtime_dir


def _has_runtime() -> bool:
    rt = runtime_dir()
    return (rt / "HeadlessWrapper.lua").is_file()


requires_runtime = pytest.mark.skipif(not _has_runtime(), reason="requires installed PoB2 runtime")


@pytest.fixture(autouse=True)
def _clean_state():
    server.slots.clear()
    if hasattr(server, "snapshot_store"):
        server.snapshot_store.clear()
    yield
    server.slots.clear()
    if hasattr(server, "snapshot_store"):
        server.snapshot_store.clear()


def _node(
    nid: int,
    name: str,
    raw_type: str = "Normal",
    node_type: str = "small",
    connections: tuple[int, ...] = (),
    *,
    attribute_choice: bool = False,
) -> NodeInfo:
    return NodeInfo(
        id=nid,
        name=name,
        raw_type=raw_type,
        node_type=node_type,
        stats=(f"+10 {name}",),
        connections=connections,
        attribute_choice=attribute_choice,
        ascendancy_name=None,
        is_multiple_choice_option=False,
        options={"str": ("+5 to Strength",), "dex": ("+5 to Dexterity",), "int": ("+5 to Intelligence",)}
        if attribute_choice
        else None,
    )


def _synthetic_index() -> GameIndex:
    cls = ClassInfo(
        id=3,
        integer_id=3,
        name="Witch",
        start_node_id=100,
        base_str=7,
        base_dex=7,
        base_int=15,
        ascendancies=(),
    )
    nodes = {
        100: _node(100, "Witch Start", "ClassStart", "class_start", (101, 102)),
        101: _node(101, "Attribute A", "Normal", "travel_attribute", (100, 103), attribute_choice=True),
        102: _node(102, "Attribute B", "Normal", "travel_attribute", (100, 104), attribute_choice=True),
        103: _node(103, "Arcane Focus", "Notable", "notable", (101,)),
        104: _node(104, "Raw Power", "Notable", "notable", (102,)),
    }
    gems = (
        GemInfo(
            id="Spark",
            name="Spark",
            base_type_name="Spark",
            game_id="Metadata/Items/Gems/SkillGemSpark",
            variant_id="Spark",
            granted_effect_id="SparkPlayer",
            gem_type="Spell",
            support=False,
            req_str=0,
            req_dex=0,
            req_int=10,
            natural_max_level=20,
            is_reservation=False,
            levels={},
        ),
        GemInfo(
            id="Fireball",
            name="Fireball",
            base_type_name="Fireball",
            game_id="Metadata/Items/Gems/SkillGemFireball",
            variant_id="Fireball",
            granted_effect_id="FireballPlayer",
            gem_type="Spell",
            support=False,
            req_str=0,
            req_dex=0,
            req_int=14,
            natural_max_level=20,
            is_reservation=False,
            levels={},
        ),
        GemInfo(
            id="ArcaneTempo",
            name="Arcane Tempo",
            base_type_name="Arcane Tempo",
            game_id="Metadata/Items/Gems/SupportGemArcaneTempo",
            variant_id="ArcaneTempo",
            granted_effect_id="SupportArcaneTempo",
            gem_type="Support",
            support=True,
            req_str=0,
            req_dex=0,
            req_int=10,
            natural_max_level=20,
            is_reservation=False,
            levels={},
        ),
        GemInfo(
            id="InfernalCry",
            name="Infernal Cry",
            base_type_name="Infernal Cry",
            game_id="Metadata/Items/Gems/SkillGemInfernalCry",
            variant_id="InfernalCry",
            granted_effect_id="InfernalCryPlayer",
            gem_type="Warcry",
            support=False,
            req_str=14,
            req_dex=0,
            req_int=0,
            natural_max_level=20,
            is_reservation=False,
            levels={},
        ),
        GemInfo(
            id="ImpendingDoom",
            name="Impending Doom",
            base_type_name="Impending Doom",
            game_id="Metadata/Items/Gems/SupportGemImpendingDoom",
            variant_id="ImpendingDoom",
            granted_effect_id="SupportImpendingDoom",
            gem_type="Support",
            support=True,
            req_str=0,
            req_dex=0,
            req_int=14,
            natural_max_level=20,
            is_reservation=False,
            levels={},
        ),
    )
    return GameIndex(
        commit="test-commit",
        target_version="0_5",
        tree_version="0_5",
        max_enemy_level=84,
        classes=(cls,),
        nodes=nodes,
        gems=gems,
        quest_rewards=(
            QuestRewardInfo(
                act=1,
                description="Act 1",
                area="A1",
                info="+2",
                stat=None,
                quest_points=2,
                area_level=10,
                use_config=False,
                config_key=None,
            ),
            QuestRewardInfo(
                act=2,
                description="Act 2",
                area="A2",
                info="+2",
                stat=None,
                quest_points=2,
                area_level=25,
                use_config=False,
                config_key=None,
            ),
        ),
        config_vars=frozenset({"enemyLevel", "enemyIsBoss", "conditionEnemyShocked"}),
    )


def _make_build_xml(
    *,
    class_name: str = "Witch",
    level: int = 10,
    tree_version: str = "0_5",
    nodes: list[int] | None = None,
    weapon_set_1: list[int] | None = None,
    weapon_set_2: list[int] | None = None,
    overrides: dict[int, str] | None = None,
    skill_groups: list[dict] | None = None,
    main_socket_group: int = 1,
    stats: dict[str, float] | None = None,
    config_inputs: dict[str, str | bool | float] | None = None,
    config_placeholders: dict[str, str | bool | float] | None = None,
    equipped_items: dict[str, str] | None = None,
) -> str:
    root = ET.Element("PathOfBuilding2")
    build_el = ET.SubElement(
        root,
        "Build",
        {
            "level": str(level),
            "targetVersion": "0_5",
            "className": class_name,
            "ascendClassName": "None",
            "mainSocketGroup": str(main_socket_group),
        },
    )
    for stat_name, val in (stats or {}).items():
        ET.SubElement(build_el, "PlayerStat", {"stat": stat_name, "value": str(val)})

    tree_el = ET.SubElement(root, "Tree", {"activeSpec": "1"})
    spec_nodes = list(dict.fromkeys([100, *(nodes or []), *(weapon_set_1 or []), *(weapon_set_2 or [])]))
    spec_el = ET.SubElement(
        tree_el,
        "Spec",
        {
            "treeVersion": tree_version,
            "classId": "3",
            "classInternalId": "3",
            "nodes": ",".join(str(n) for n in spec_nodes),
        },
    )
    if weapon_set_1:
        ET.SubElement(spec_el, "WeaponSet1", {"nodes": ",".join(str(n) for n in weapon_set_1)})
    if weapon_set_2:
        ET.SubElement(spec_el, "WeaponSet2", {"nodes": ",".join(str(n) for n in weapon_set_2)})
    if overrides:
        ov_el = ET.SubElement(spec_el, "Overrides")
        buckets: dict[str, list[str]] = {"strNodes": [], "dexNodes": [], "intNodes": []}
        key_map = {"str": "strNodes", "dex": "dexNodes", "int": "intNodes"}
        for nid, attr in sorted(overrides.items()):
            buckets[key_map[attr]].append(str(nid))
        attr_attrib = {k: ",".join(v) for k, v in buckets.items() if v}
        ET.SubElement(ov_el, "AttributeOverride", attr_attrib)

    skills_el = ET.SubElement(root, "Skills", {"activeSkillSet": "1"})
    skill_set = ET.SubElement(skills_el, "SkillSet", {"id": "1"})
    for idx_g, group in enumerate(skill_groups or [], 1):
        g_attrib = {
            "enabled": "true" if group.get("enabled", True) else "false",
            "includeInFullDPS": "true" if idx_g == main_socket_group else "false",
            "label": str(group.get("label", "")),
            "mainActiveSkill": str(group.get("main_active_skill", "1")),
            "mainActiveSkillCalcs": "1",
        }
        if group.get("slot"):
            g_attrib["slot"] = str(group["slot"])
        elif group.get("weapon_set") == 1:
            g_attrib["slot"] = "Weapon 1"
        elif group.get("weapon_set") == 2:
            g_attrib["slot"] = "Weapon 1 Swap"
        sk_el = ET.SubElement(skill_set, "Skill", g_attrib)
        for gem in group.get("gems", []):
            gem_attrib: dict[str, str] = {}
            if "name" in gem and gem["name"] is not None:
                gem_attrib["nameSpec"] = str(gem["name"])
            if "level" in gem:
                if gem["level"] is not None:
                    gem_attrib["level"] = str(gem["level"])
            else:
                gem_attrib["level"] = "1"
            if "quality" in gem:
                if gem["quality"] is not None:
                    gem_attrib["quality"] = str(gem["quality"])
            else:
                gem_attrib["quality"] = "0"
            gem_attrib["enabled"] = "true" if gem.get("enabled", True) else "false"
            ET.SubElement(sk_el, "Gem", gem_attrib)

    cfg_el = ET.SubElement(root, "Config", {"activeConfigSet": "1"})
    cfg_set = ET.SubElement(cfg_el, "ConfigSet", {"id": "1"})
    for tag, entries in (("Input", config_inputs), ("Placeholder", config_placeholders)):
        for k, v in (entries or {}).items():
            if isinstance(v, bool):
                ET.SubElement(cfg_set, tag, {"name": k, "boolean": "true" if v else "false"})
            elif isinstance(v, (int, float)):
                ET.SubElement(cfg_set, tag, {"name": k, "number": str(v)})
            else:
                ET.SubElement(cfg_set, tag, {"name": k, "string": str(v)})

    items_el = ET.SubElement(root, "Items", {"activeItemSet": "1"})
    item_set = ET.SubElement(items_el, "ItemSet", {"id": "1"})
    for item_id, (eq_slot, text) in enumerate((equipped_items or {}).items(), 1):
        item_node = ET.SubElement(items_el, "Item", {"id": str(item_id)})
        item_node.text = text
        ET.SubElement(item_set, "Slot", {"name": eq_slot, "itemId": str(item_id)})
    return ET.tostring(root, encoding="unicode")


def _install_synthetic_build(
    slot: str,
    *,
    xml: str,
    source: str = "pob_recalculated",
    act: int | None = 1,
    gear_template: str | None = "act_white",
    weapon_type: str | None = "wand",
    level_band: int | None = 10,
    resolved_overrides: dict[int, tuple[str, bool]] | None = None,
    manual_overrides: dict[int, str] | None = None,
) -> None:
    b = parse_build(*decode(xml))
    b.source = source
    b.act = act
    b.gear_template = gear_template
    b.weapon_type = weapon_type
    b.level_band = level_band
    if resolved_overrides is not None:
        b.resolved_overrides = dict(resolved_overrides)
    if manual_overrides is not None:
        b.manual_overrides = dict(manual_overrides)
    server.slots[slot] = b


def test_snapshot_store_capacity_32_no_overwrite_and_order(monkeypatch):
    idx = _synthetic_index()

    async def fake_get_index_locked():
        return idx

    monkeypatch.setattr(server, "_get_index_locked", fake_get_index_locked)

    async def exercise():
        xml = _make_build_xml(
            level=10,
            nodes=[101],
            overrides={101: "int"},
            skill_groups=[{"label": "Spark", "gems": [{"name": "Spark", "level": 3}]}],
            stats={"Life": 200.0, "FullDPS": 50.0, "TotalEHP": 300.0},
        )
        _install_synthetic_build(
            "main",
            xml=xml,
            resolved_overrides={101: ("int", True)},
        )

        ids: list[str] = []
        for i in range(1, 33):
            res = (await server.poe2_pob_snapshot("main", f"Step {i}")).root
            assert res.ok, f"Snapshot {i} failed: {res}"
            assert res.stored_count == i
            assert res.max_snapshots == 32
            assert res.label == f"Step {i}"
            ids.append(res.snapshot_id)

        assert len(set(ids)) == 32

        # 33rd snapshot must fail with structured rejection without overwriting existing 32.
        overflow = (await server.poe2_pob_snapshot("main", "Step 33")).root
        assert not overflow.ok
        assert overflow.error == "snapshot_limit_reached"
        assert len(server.snapshot_store) == 32

        # Original 32 remain intact in order and retrievable.
        exported = server.poe2_pob_export_progression([ids[0], ids[-1]]).root
        assert exported.ok
        assert exported.snapshot_ids == [ids[0], ids[-1]]
        assert [s.label for s in exported.snapshots] == ["Step 1", "Step 32"]

    asyncio.run(exercise())


def test_export_progression_validation_order_and_single(monkeypatch):
    idx = _synthetic_index()

    async def fake_get_index_locked():
        return idx

    monkeypatch.setattr(server, "_get_index_locked", fake_get_index_locked)

    async def exercise():
        empty = server.poe2_pob_export_progression([]).root
        assert not empty.ok
        assert empty.error == "invalid_arguments"

        unknown_only = server.poe2_pob_export_progression(["snap_9999"]).root
        assert not unknown_only.ok
        assert unknown_only.error == "snapshot_not_found"

        ids: list[str] = []
        for lvl, lbl in ((25, "A"), (45, "B"), (65, "C")):
            xml = _make_build_xml(
                level=lvl,
                nodes=[101],
                overrides={101: "int"},
                stats={"Life": float(lvl * 10), "FullDPS": float(lvl * 5)},
            )
            _install_synthetic_build("main", xml=xml, level_band=lvl)
            snap = (await server.poe2_pob_snapshot("main", lbl)).root
            assert snap.ok
            ids.append(snap.snapshot_id)

        # Mixed valid + unknown must fail cleanly.
        mixed_unknown = server.poe2_pob_export_progression([ids[0], "snap_does_not_exist"]).root
        assert not mixed_unknown.ok
        assert mixed_unknown.error == "snapshot_not_found"

        # Single snapshot export succeeds with empty diffs.
        single = server.poe2_pob_export_progression([ids[1]]).root
        assert single.ok
        assert single.snapshot_ids == [ids[1]]
        assert len(single.snapshots) == 1
        assert single.diffs == []

        # Caller order [C, A, B] is preserved verbatim for entries and diffs.
        reordered = [ids[2], ids[0], ids[1]]
        exp = server.poe2_pob_export_progression(reordered).root
        assert exp.ok
        assert exp.snapshot_ids == reordered
        assert [s.label for s in exp.snapshots] == ["C", "A", "B"]
        assert len(exp.diffs) == 2
        assert exp.diffs[0].from_label == "C" and exp.diffs[0].to_label == "A"
        assert exp.diffs[0].level_delta == 25 - 65
        assert exp.diffs[1].from_label == "A" and exp.diffs[1].to_label == "B"
        assert exp.diffs[1].level_delta == 45 - 25

    asyncio.run(exercise())


def test_snapshot_guards_and_error_isolation(monkeypatch):
    idx = _synthetic_index()

    async def fake_get_index_locked():
        return idx

    monkeypatch.setattr(server, "_get_index_locked", fake_get_index_locked)

    async def exercise():
        # Missing slot
        miss = (await server.poe2_pob_snapshot("absent", "Lv10")).root
        assert not miss.ok
        assert miss.error == "slot_not_loaded"
        assert len(server.snapshot_store) == 0

        # Blank label
        xml_ok = _make_build_xml(level=10, nodes=[101], overrides={101: "int"}, stats={"Life": 100.0})
        _install_synthetic_build("ok_slot", xml=xml_ok)
        blank = (await server.poe2_pob_snapshot("ok_slot", "   ")).root
        assert not blank.ok
        assert blank.error == "invalid_arguments"
        assert len(server.snapshot_store) == 0

        # Overly long label rejected
        too_long = (await server.poe2_pob_snapshot("ok_slot", "L" * 121)).root
        assert not too_long.ok
        assert too_long.error == "invalid_arguments"
        assert len(server.snapshot_store) == 0

        # Repeated snapshot IDs beyond max_snapshots (32) rejected in export_progression
        ok_snap = (await server.poe2_pob_snapshot("ok_slot", "Valid")).root
        assert ok_snap.ok
        repeated_too_many = server.poe2_pob_export_progression([ok_snap.snapshot_id] * 33).root
        assert not repeated_too_many.ok
        assert repeated_too_many.error == "invalid_arguments"
        server.snapshot_store.clear()

        # Oversized XML / encoded code rejected cleanly (never returned as ok=True)
        from poe2_advisor.builder import progression as prog_mod
        monkeypatch.setattr(prog_mod, "MAX_CODE", 10)
        oversized_snap = (await server.poe2_pob_snapshot("ok_slot", "Too Big Code")).root
        assert not oversized_snap.ok
        assert oversized_snap.error == "payload_too_large"
        assert len(server.snapshot_store) == 0
        oversized_export = server.poe2_pob_export("ok_slot", format="code").root
        assert not oversized_export.ok
        assert oversized_export.error == "payload_too_large"
        monkeypatch.undo()
        monkeypatch.setattr(server, "_get_index_locked", fake_get_index_locked)

        # Unknown class rejected by pinned guard
        xml_bad_cls = _make_build_xml(class_name="Duelist", level=10, stats={"Life": 100.0})
        root_bad = parse_xml(xml_bad_cls)
        spec_bad = root_bad.find("Tree/Spec")
        assert spec_bad is not None
        spec_bad.attrib.pop("classId", None)
        spec_bad.attrib.pop("classInternalId", None)
        _install_synthetic_build("bad_cls", xml=ET.tostring(root_bad, encoding="unicode"))
        res_bad_cls = (await server.poe2_pob_snapshot("bad_cls", "Duelist Lv10")).root
        assert not res_bad_cls.ok
        assert res_bad_cls.error == "unknown_class"
        assert len(server.snapshot_store) == 0

        # Tree version mismatch rejected by pinned guard
        xml_bad_tree = _make_build_xml(level=10, tree_version="0_4", stats={"Life": 100.0})
        _install_synthetic_build("bad_tree", xml=xml_bad_tree)
        res_bad_tree = (await server.poe2_pob_snapshot("bad_tree", "Old Tree")).root
        assert not res_bad_tree.ok
        assert res_bad_tree.error == "tree_data_version_mismatch"
        assert len(server.snapshot_store) == 0

    asyncio.run(exercise())


def test_snapshot_source_honesty_and_unknown_stat_distinction(monkeypatch):
    idx = _synthetic_index()

    async def fake_get_index_locked():
        return idx

    monkeypatch.setattr(server, "_get_index_locked", fake_get_index_locked)

    async def exercise():
        # Snapshot 1: loaded saved stats (NOT recalculated), missing FullDPS and EnergyShield
        xml_saved = _make_build_xml(
            level=10,
            nodes=[101],
            overrides={101: "int"},
            stats={"Life": 150.0, "FireResist": 10.0},
        )
        loaded = (await server.poe2_pob_load(xml_saved, slot="imported")).root
        assert loaded.ok

        s1 = (await server.poe2_pob_snapshot("imported", "Imported Saved")).root
        assert s1.ok
        assert s1.source == "pob_saved_stats"
        assert s1.stats.full_dps is None
        assert s1.stats.life == 150.0

        # Snapshot 2: recalculated build with FullDPS present, EnergyShield still missing, Armour=0
        xml_recalc = _make_build_xml(
            level=25,
            nodes=[101, 103],
            overrides={101: "int"},
            stats={"Life": 150.0, "FullDPS": 420.0, "Armour": 0.0},
        )
        _install_synthetic_build(
            "recalc_slot",
            xml=xml_recalc,
            source="pob_recalculated",
            act=2,
            gear_template="act_rare",
            weapon_type="wand",
            level_band=25,
            resolved_overrides={101: ("int", False)},
        )
        s2 = (await server.poe2_pob_snapshot("recalc_slot", "Recalculated Lv25")).root
        assert s2.ok
        assert s2.source == "pob_recalculated"

        # Single saved progression keeps pob_saved_stats source
        exp_saved = server.poe2_pob_export_progression([s1.snapshot_id]).root
        assert exp_saved.ok
        assert exp_saved.source == "pob_saved_stats"
        assert exp_saved.snapshots[0].source == "pob_saved_stats"

        # Mixed progression reports mixed source and preserves each entry's exact source
        exp_mixed = server.poe2_pob_export_progression([s1.snapshot_id, s2.snapshot_id]).root
        assert exp_mixed.ok
        assert exp_mixed.source == "mixed"
        assert exp_mixed.snapshots[0].source == "pob_saved_stats"
        assert exp_mixed.snapshots[1].source == "pob_recalculated"
        assert any("source" in w.lower() for w in exp_mixed.warnings)

        diff = exp_mixed.diffs[0]
        assert diff.from_source == "pob_saved_stats"
        assert diff.to_source == "pob_recalculated"
        # Unknown vs measured distinction
        assert diff.stats.life.status == "unchanged"
        assert diff.stats.life.delta == 0.0
        assert diff.stats.full_dps.status == "unknown_before"
        assert diff.stats.full_dps.before is None and diff.stats.full_dps.after == 420.0
        assert diff.stats.full_dps.delta is None
        assert diff.stats.energy_shield.status == "unknown_both"
        assert diff.stats.energy_shield.delta is None
        assert diff.stats.resistances["fire"].status == "unknown_after"
        assert diff.stats.resistances["fire"].before == 10.0 and diff.stats.resistances["fire"].after is None
        assert diff.stats.resistances["fire"].delta is None
        assert diff.stats.armour.status == "unknown_before"
        assert diff.stats.armour.after == 0.0
        assert "full_dps" in diff.stats.unknown_fields
        assert "energy_shield" in diff.stats.unknown_fields
        assert "resistances.fire" in diff.stats.unknown_fields

    asyncio.run(exercise())


def test_snapshot_preserves_captured_patch_and_league_across_settings_changes(monkeypatch):
    idx = _synthetic_index()

    async def fake_get_index_locked():
        return idx

    monkeypatch.setattr(server, "_get_index_locked", fake_get_index_locked)
    orig_settings = server.settings

    async def exercise():
        try:
            xml1 = _make_build_xml(level=25, nodes=[101], overrides={101: "int"}, stats={"Life": 300.0})
            _install_synthetic_build("slot_l1", xml=xml1)
            server.settings = orig_settings.model_copy(update={"league": "LeagueA"})
            s1 = (await server.poe2_pob_snapshot("slot_l1", "Snap LeagueA")).root
            assert s1.ok
            assert s1.league == "LeagueA"
            assert s1.patch == orig_settings.patch

            # Change global settings.league afterwards (e.g., overlay local league switch)
            server.settings = orig_settings.model_copy(update={"league": "LeagueB"})

            # Exporting s1 alone must report captured LeagueA, not mutated LeagueB
            exp1 = server.poe2_pob_export_progression([s1.snapshot_id]).root
            assert exp1.ok
            assert exp1.league == "LeagueA"
            assert exp1.patch == orig_settings.patch
            assert exp1.snapshots[0].league == "LeagueA"
            assert exp1.snapshots[0].patch == orig_settings.patch

            # Capturing s2 under LeagueB and exporting [s1, s2] reports mixed league honestly
            s2 = (await server.poe2_pob_snapshot("slot_l1", "Snap LeagueB")).root
            assert s2.ok
            assert s2.league == "LeagueB"

            exp_mix = server.poe2_pob_export_progression([s1.snapshot_id, s2.snapshot_id]).root
            assert exp_mix.ok
            assert exp_mix.league == "mixed"
            assert exp_mix.patch == orig_settings.patch
            assert exp_mix.snapshots[0].league == "LeagueA"
            assert exp_mix.snapshots[1].league == "LeagueB"
            assert any("league" in w.lower() for w in exp_mix.warnings)
        finally:
            server.settings = orig_settings

    asyncio.run(exercise())


def test_weapon_set_allocations_overrides_and_node_scope_moves(monkeypatch):
    """Review #1: preserve WeaponSet1/2 allocations & overrides and diff same-node moves across scopes."""
    idx = _synthetic_index()

    async def fake_get_index_locked():
        return idx

    monkeypatch.setattr(server, "_get_index_locked", fake_get_index_locked)

    async def exercise():
        xml_a = _make_build_xml(
            level=25,
            nodes=[102],
            weapon_set_1=[101, 103],
            overrides={101: "str", 102: "int"},
            stats={"Life": 300.0},
        )
        _install_synthetic_build(
            "ws_a",
            xml=xml_a,
            resolved_overrides={102: ("int", True)},
        )
        sa = (await server.poe2_pob_snapshot("ws_a", "WS Before")).root
        assert sa.ok
        # WeaponSet1 attribute override for 101 must be preserved (auto=None since not proven by session)
        assert "101" in sa.node_overrides
        assert sa.node_overrides["101"].attr == "str"
        assert sa.node_overrides["101"].auto is None
        assert sa.node_overrides["102"].attr == "int"
        assert sa.node_overrides["102"].auto is True

        # Move 101 WeaponSet1->WeaponSet2 & change str->dex, move 102 normal->WeaponSet1, remove 103, add 104 to WS2
        xml_b = _make_build_xml(
            level=25,
            nodes=[],
            weapon_set_1=[102],
            weapon_set_2=[101, 104],
            overrides={101: "dex", 102: "int"},
            stats={"Life": 300.0},
        )
        _install_synthetic_build("ws_b", xml=xml_b)
        sb = (await server.poe2_pob_snapshot("ws_b", "WS After")).root
        assert sb.ok

        prog = server.poe2_pob_export_progression([sa.snapshot_id, sb.snapshot_id]).root
        assert prog.ok
        assert [n.id for n in prog.snapshots[0].weapon_set_1_nodes] == [101, 103]
        assert prog.snapshots[0].weapon_set_2_nodes == []
        assert [n.id for n in prog.snapshots[1].weapon_set_1_nodes] == [102]
        assert [n.id for n in prog.snapshots[1].weapon_set_2_nodes] == [101, 104]

        d = prog.diffs[0]
        assert [n.id for n in d.nodes_added] == [104]
        assert [n.id for n in d.nodes_removed] == [103]
        moved = {m.node_id: m for m in d.nodes_moved}
        assert set(moved) == {101, 102}
        assert moved[101].before_scope == "weapon_set_1" and moved[101].after_scope == "weapon_set_2"
        assert moved[102].before_scope == "normal" and moved[102].after_scope == "weapon_set_1"
        ov_changes = {c.node_id: c for c in d.node_overrides_changed}
        assert 101 in ov_changes
        assert ov_changes[101].change_type == "attr_changed"
        assert ov_changes[101].before.attr == "str" and ov_changes[101].after.attr == "dex"

    asyncio.run(exercise())


def test_xml_load_provenance_unknown_auto_and_gear_customized(monkeypatch):
    """Review #2: XML-loaded builds report auto=None and gear_customized=None unless session-proven."""
    idx = _synthetic_index()

    async def fake_get_index_locked():
        return idx

    monkeypatch.setattr(server, "_get_index_locked", fake_get_index_locked)

    async def exercise():
        xml_loaded = _make_build_xml(
            level=25,
            nodes=[101],
            overrides={101: "int"},
            stats={"Life": 250.0},
            equipped_items={"Helmet": "Rarity: Rare\nTest Helm\nWrapped Greathelm\n+20 to maximum Life"},
        )
        loaded = (await server.poe2_pob_load(xml_loaded, slot="xml_in")).root
        assert loaded.ok
        assert server.slots["xml_in"].gear_customized is True  # Phase A flag untouched

        snap_loaded = (await server.poe2_pob_snapshot("xml_in", "Loaded XML")).root
        assert snap_loaded.ok
        assert snap_loaded.node_overrides["101"].attr == "int"
        assert snap_loaded.node_overrides["101"].auto is None
        assert snap_loaded.gear_customized is None

        # Session-proven build keeps concrete bools
        _install_synthetic_build(
            "session_b",
            xml=xml_loaded,
            gear_template="act_white",
            resolved_overrides={101: ("int", True)},
        )
        snap_sess = (await server.poe2_pob_snapshot("session_b", "Session Proven")).root
        assert snap_sess.ok
        assert snap_sess.node_overrides["101"].auto is True
        assert snap_sess.gear_customized is False

        prog = server.poe2_pob_export_progression([snap_loaded.snapshot_id, snap_sess.snapshot_id]).root
        assert prog.ok
        assert prog.snapshots[0].gear_customized is None
        assert prog.snapshots[1].gear_customized is False
        ov = prog.diffs[0].node_overrides_changed
        assert len(ov) == 1 and ov[0].change_type == "auto_changed"
        assert ov[0].before.auto is None and ov[0].after.auto is True

    asyncio.run(exercise())


def test_skills_order_duplicates_same_name_main_move_and_weapon2_slots(monkeypatch):
    """Review #3: group/gem order, duplicates, same-name main move by occurrence, Weapon 2 / Swap."""
    idx = _synthetic_index()

    async def fake_get_index_locked():
        return idx

    monkeypatch.setattr(server, "_get_index_locked", fake_get_index_locked)

    async def exercise():
        xml_a = _make_build_xml(
            level=25,
            skill_groups=[
                {
                    "label": "Spark",
                    "slot": "Weapon 2",
                    "gems": [{"name": "Spark", "level": 5}, {"name": "Arcane Tempo", "level": 5}],
                },
                {
                    "label": "Spark",
                    "slot": "Weapon 2 Swap",
                    "gems": [{"name": "Spark", "level": 5}],
                },
                {
                    "label": "Utility",
                    "gems": [{"name": "Fireball", "level": 5}],
                },
            ],
            main_socket_group=1,
            stats={"Life": 300.0},
        )
        _install_synthetic_build("sk_a", xml=xml_a)
        sa = (await server.poe2_pob_snapshot("sk_a", "Skills A")).root
        assert sa.ok
        assert sa.skill_groups[0].weapon_set == 1 and sa.skill_groups[0].slot == "Weapon 2"
        assert sa.skill_groups[1].weapon_set == 2 and sa.skill_groups[1].slot == "Weapon 2 Swap"
        assert sa.main_skill.group_index == 1
        assert sa.main_skill.group_occurrence == 0

        # Swap group order (Utility before second Spark), move main to 2nd Spark occurrence,
        # reorder gems in 1st Spark, and add duplicate Spark gem in 2nd Spark.
        xml_b = _make_build_xml(
            level=25,
            skill_groups=[
                {
                    "label": "Spark",
                    "slot": "Weapon 2",
                    "gems": [{"name": "Arcane Tempo", "level": 5}, {"name": "Spark", "level": 5}],
                },
                {
                    "label": "Utility",
                    "gems": [{"name": "Fireball", "level": 5}],
                },
                {
                    "label": "Spark",
                    "slot": "Weapon 2 Swap",
                    "gems": [{"name": "Spark", "level": 5}, {"name": "Spark", "level": 5}],
                },
            ],
            main_socket_group=3,
            stats={"Life": 300.0},
        )
        _install_synthetic_build("sk_b", xml=xml_b)
        sb = (await server.poe2_pob_snapshot("sk_b", "Skills B")).root
        assert sb.ok
        assert sb.main_skill.group_index == 3
        assert sb.main_skill.group_occurrence == 1

        prog = server.poe2_pob_export_progression([sa.snapshot_id, sb.snapshot_id]).root
        assert prog.ok
        skd = prog.diffs[0].skills
        assert skd.changed is True
        assert skd.group_order_changed is True
        assert skd.main_skill_changed is True
        assert skd.main_skill_before.group_occurrence == 0
        assert skd.main_skill_after.group_occurrence == 1

        mod_by_idx = {(m.before.index, m.after.index): m for m in skd.groups_modified}
        assert (1, 1) in mod_by_idx
        assert mod_by_idx[(1, 1)].gem_order_changed is True
        assert mod_by_idx[(1, 1)].main_changed is True
        assert (2, 3) in mod_by_idx
        assert mod_by_idx[(2, 3)].main_changed is True
        assert [g.name for g in mod_by_idx[(2, 3)].gems_added] == ["Spark"]

    asyncio.run(exercise())


def test_skills_nullable_gem_level_quality_and_no_uncertain_main_fallback(monkeypatch):
    """Review #4 + Final review: nullable gem level/quality, config_summary sync without slot mutation, and expanded-effect mainActiveSkill index."""
    idx = _synthetic_index()

    async def fake_get_index_locked():
        return idx

    monkeypatch.setattr(server, "_get_index_locked", fake_get_index_locked)

    async def exercise():
        # Support-only group: Phase A parse_build keeps "Arcane Tempo" in slot's config_summary.main_skill,
        # but snapshot MUST normalize snapshot config_summary & stats.config_summary to None WITHOUT mutating slot.
        xml_support = _make_build_xml(
            level=25,
            skill_groups=[
                {
                    "label": "SupOnly",
                    "gems": [{"name": "Arcane Tempo", "level": None, "quality": "bad"}],
                }
            ],
            main_socket_group=1,
            stats={"Life": 200.0},
        )
        _install_synthetic_build("sup", xml=xml_support)
        assert server.slots["sup"].stats.config_summary.main_skill == "Arcane Tempo"

        s_sup = (await server.poe2_pob_snapshot("sup", "Support Only")).root
        assert s_sup.ok
        gem0 = s_sup.skill_groups[0].gems[0]
        assert gem0.level is None
        assert gem0.quality is None
        assert s_sup.main_skill.main_active_skill_index == 1
        assert s_sup.main_skill.skill_name is None
        assert s_sup.config_summary.main_skill is None
        assert s_sup.stats.config_summary.main_skill is None
        # Source slot must remain completely unmodified!
        assert server.slots["sup"].stats.config_summary.main_skill == "Arcane Tempo"

        # Multi-effect gem Infernal Cry + Spark:
        # mainActiveSkill=1 is provably Infernal Cry; mainActiveSkill=2 is an expanded effect index (NOT gem #2 Spark!)
        xml_ic1 = _make_build_xml(
            level=25,
            skill_groups=[
                {
                    "label": "WarcryCombo",
                    "main_active_skill": "1",
                    "gems": [{"name": "Infernal Cry", "level": 5}, {"name": "Spark", "level": 5}],
                }
            ],
            main_socket_group=1,
            stats={"Life": 200.0},
        )
        _install_synthetic_build("ic1", xml=xml_ic1)
        s_ic1 = (await server.poe2_pob_snapshot("ic1", "Infernal Cry #1")).root
        assert s_ic1.ok
        assert s_ic1.main_skill.main_active_skill_index == 1
        assert s_ic1.main_skill.skill_name == "Infernal Cry"
        assert s_ic1.config_summary.main_skill == "Infernal Cry"
        assert s_ic1.stats.config_summary.main_skill == "Infernal Cry"
        assert s_ic1.skill_groups[0].main_active_skill_index == 1

        xml_ic2 = _make_build_xml(
            level=25,
            skill_groups=[
                {
                    "label": "WarcryCombo",
                    "main_active_skill": "2",
                    "gems": [{"name": "Infernal Cry", "level": 5}, {"name": "Spark", "level": 5}],
                }
            ],
            main_socket_group=1,
            stats={"Life": 200.0},
        )
        _install_synthetic_build("ic2", xml=xml_ic2)
        s_ic2 = (await server.poe2_pob_snapshot("ic2", "Infernal Cry #2")).root
        assert s_ic2.ok
        # Must preserve raw main_active_skill_index=2 and NOT guess "Spark"!
        assert s_ic2.main_skill.main_active_skill_index == 2
        assert s_ic2.main_skill.skill_name is None
        assert s_ic2.config_summary.main_skill is None
        assert s_ic2.stats.config_summary.main_skill is None
        assert s_ic2.skill_groups[0].main_active_skill_index == 2

        # mainActiveSkill="nil" preserves main_active_skill_index=None and skill_name=None
        xml_nil = _make_build_xml(
            level=25,
            skill_groups=[
                {
                    "label": "NilActive",
                    "main_active_skill": "nil",
                    "gems": [{"name": "Spark", "level": 5}],
                }
            ],
            main_socket_group=1,
            stats={"Life": 200.0},
        )
        _install_synthetic_build("nil_s", xml=xml_nil)
        s_nil = (await server.poe2_pob_snapshot("nil_s", "Nil Active")).root
        assert s_nil.ok
        assert s_nil.main_skill.main_active_skill_index is None
        assert s_nil.main_skill.skill_name is None
        assert s_nil.config_summary.main_skill is None
        assert s_nil.stats.config_summary.main_skill is None
        assert server.slots["nil_s"].stats.config_summary.main_skill == "Spark"

        # Disabled main group must NOT claim active skill
        xml_dis = _make_build_xml(
            level=25,
            skill_groups=[
                {
                    "label": "Disabled",
                    "enabled": False,
                    "gems": [{"name": "Spark", "level": 5}],
                }
            ],
            main_socket_group=1,
            stats={"Life": 200.0},
        )
        _install_synthetic_build("dis", xml=xml_dis)
        s_dis = (await server.poe2_pob_snapshot("dis", "Disabled")).root
        assert s_dis.ok
        assert s_dis.main_skill.main_active_skill_index == 1
        assert s_dis.main_skill.skill_name is None
        assert s_dis.config_summary.main_skill is None

        # Preceding enabled support (e.g. Impending Doom which may grant Doom Blast) before Spark:
        # idx 1 is preserved, but skill_name MUST be None because the support may expand an active effect first.
        xml_sup_first = _make_build_xml(
            level=25,
            skill_groups=[
                {
                    "label": "DoomFirst",
                    "main_active_skill": "1",
                    "gems": [{"name": "Impending Doom", "level": 5}, {"name": "Spark", "level": 5}],
                }
            ],
            main_socket_group=1,
            stats={"Life": 200.0},
        )
        _install_synthetic_build("doom_first", xml=xml_sup_first)
        s_doom_first = (await server.poe2_pob_snapshot("doom_first", "Impending Doom Before Spark")).root
        assert s_doom_first.ok
        assert s_doom_first.main_skill.main_active_skill_index == 1
        assert s_doom_first.main_skill.skill_name is None
        assert s_doom_first.config_summary.main_skill is None
        assert s_doom_first.stats.config_summary.main_skill is None
        assert server.slots["doom_first"].stats.config_summary.main_skill == "Impending Doom"

        # Normal active-first order [Spark, Impending Doom] stays provably "Spark" at idx 1.
        xml_act_first = _make_build_xml(
            level=25,
            skill_groups=[
                {
                    "label": "SparkFirst",
                    "main_active_skill": "1",
                    "gems": [{"name": "Spark", "level": 5}, {"name": "Impending Doom", "level": 5}],
                }
            ],
            main_socket_group=1,
            stats={"Life": 200.0},
        )
        _install_synthetic_build("spark_first", xml=xml_act_first)
        s_spark_first = (await server.poe2_pob_snapshot("spark_first", "Spark Before Impending Doom")).root
        assert s_spark_first.ok
        assert s_spark_first.main_skill.main_active_skill_index == 1
        assert s_spark_first.main_skill.skill_name == "Spark"
        assert s_spark_first.config_summary.main_skill == "Spark"

        # Diff between Infernal Cry #1 and #2 tracks raw main_active_skill_index change cleanly
        prog = server.poe2_pob_export_progression([s_sup.snapshot_id, s_ic1.snapshot_id, s_ic2.snapshot_id]).root
        assert prog.ok
        assert prog.snapshots[0].config_summary.main_skill is None
        assert prog.snapshots[0].stats.config_summary.main_skill is None
        assert prog.snapshots[2].config_summary.main_skill is None
        assert prog.snapshots[2].stats.config_summary.main_skill is None
        d_ic = prog.diffs[1]
        assert d_ic.skills.changed is True
        assert d_ic.skills.main_skill_changed is True
        assert d_ic.skills.main_skill_before.main_active_skill_index == 1
        assert d_ic.skills.main_skill_before.skill_name == "Infernal Cry"
        assert d_ic.skills.main_skill_after.main_active_skill_index == 2
        assert d_ic.skills.main_skill_after.skill_name is None
        assert len(d_ic.skills.groups_modified) == 1
        assert d_ic.skills.groups_modified[0].main_active_skill_changed is True

    asyncio.run(exercise())


def test_config_placeholders_captured_and_diffed_separately_from_inputs(monkeypatch):
    """Review #5: active ConfigSet Placeholders stored and diffed separately from Inputs."""
    idx = _synthetic_index()

    async def fake_get_index_locked():
        return idx

    monkeypatch.setattr(server, "_get_index_locked", fake_get_index_locked)

    async def exercise():
        xml_a = _make_build_xml(
            level=25,
            stats={"Life": 300.0},
            config_inputs={"enemyLevel": 25},
            config_placeholders={"enemyLevel": 65, "sigilOfPowerStages": 1},
        )
        _install_synthetic_build("cfg_a", xml=xml_a)
        sa = (await server.poe2_pob_snapshot("cfg_a", "Cfg A")).root
        assert sa.ok
        assert sa.config_summary.inputs == {"enemyLevel": 25.0}
        assert sa.config_placeholders == {"enemyLevel": 65.0, "sigilOfPowerStages": 1.0}

        xml_b = _make_build_xml(
            level=25,
            stats={"Life": 300.0},
            config_inputs={"enemyLevel": 25},
            config_placeholders={"enemyLevel": 65, "sigilOfPowerStages": 3},
        )
        _install_synthetic_build("cfg_b", xml=xml_b)
        sb = (await server.poe2_pob_snapshot("cfg_b", "Cfg B")).root
        assert sb.ok

        prog = server.poe2_pob_export_progression([sa.snapshot_id, sb.snapshot_id]).root
        assert prog.ok
        assert prog.snapshots[0].config_placeholders == {"enemyLevel": 65.0, "sigilOfPowerStages": 1.0}
        assert prog.snapshots[1].config_placeholders == {"enemyLevel": 65.0, "sigilOfPowerStages": 3.0}
        d = prog.diffs[0]
        assert d.config_changed is True
        assert d.config_changes == {}
        assert "sigilOfPowerStages" in d.config_placeholder_changes
        assert d.config_placeholder_changes["sigilOfPowerStages"].before == 1.0
        assert d.config_placeholder_changes["sigilOfPowerStages"].after == 3.0

    asyncio.run(exercise())


def test_lifespan_clears_snapshot_store(monkeypatch):
    """Review #6: server lifespan exit clears snapshot_store."""
    idx = _synthetic_index()

    async def fake_get_index_locked():
        return idx

    monkeypatch.setattr(server, "_get_index_locked", fake_get_index_locked)

    async def exercise():
        xml = _make_build_xml(level=10, stats={"Life": 100.0})
        _install_synthetic_build("lf", xml=xml)
        async with server.lifespan(server.mcp):
            snap = (await server.poe2_pob_snapshot("lf", "In Lifespan")).root
            assert snap.ok
            assert len(server.snapshot_store) == 1
        assert len(server.snapshot_store) == 0

    asyncio.run(exercise())


def test_progression_diff_nodes_overrides_auto_skills_and_slot_immutability(monkeypatch):
    idx = _synthetic_index()

    async def fake_get_index_locked():
        return idx

    monkeypatch.setattr(server, "_get_index_locked", fake_get_index_locked)

    async def exercise():
        # Slot A: nodes [101(int, auto=True), 102(str, auto=False), 103], Spark main
        xml_a = _make_build_xml(
            level=14,
            nodes=[101, 102, 103],
            overrides={101: "int", 102: "str"},
            skill_groups=[
                {"label": "Spark", "gems": [{"name": "Spark", "level": 4, "quality": 0}]},
                {"label": "Utility", "gems": [{"name": "Fireball", "level": 2, "quality": 0}]},
            ],
            main_socket_group=1,
            stats={"Life": 240.0, "FullDPS": 120.0, "TotalEHP": 450.0, "EffectiveMovementSpeedMod": 1.1},
            config_inputs={"enemyLevel": 14},
        )
        _install_synthetic_build(
            "slot_a",
            xml=xml_a,
            act=2,
            gear_template="act_white",
            weapon_type="wand",
            level_band=10,
            resolved_overrides={101: ("int", True), 102: ("str", False)},
            manual_overrides={102: "str"},
        )
        slot_a_xml_before = server.slots["slot_a"].xml
        snap_a = (await server.poe2_pob_snapshot("slot_a", "Lv14 Act2開始")).root
        assert snap_a.ok
        assert snap_a.gear_template == "act_white"
        assert snap_a.weapon_type == "wand"
        assert snap_a.level_band == 10
        assert snap_a.level == 14 and snap_a.act == 2
        assert snap_a.main_skill.group_label == "Spark"
        assert snap_a.main_skill.skill_name == "Spark"
        # Same code as Phase A poe2_pob_export
        exported_a = server.poe2_pob_export("slot_a", format="code").root
        assert exported_a.ok

        # Mutate slot_a afterwards — snap_a must remain completely untouched
        server.slots["slot_a"].level = 99
        server.slots["slot_a"].gear_template = "none"

        # Slot B (different source slot):
        # - Remove 103, add 104
        # - 101 stays int but changes auto True -> False (auto_changed)
        # - 102 changes str -> dex and auto False -> True (attr_and_auto_changed)
        # - Skills: Utility removed, Spark leveled & added Arcane Tempo, FireballMain added as new main
        xml_b = _make_build_xml(
            level=28,
            nodes=[101, 102, 104],
            overrides={101: "int", 102: "dex"},
            skill_groups=[
                {
                    "label": "Spark",
                    "gems": [
                        {"name": "Spark", "level": 8, "quality": 5},
                        {"name": "Arcane Tempo", "level": 8, "quality": 0},
                    ],
                },
                {"label": "FireballMain", "gems": [{"name": "Fireball", "level": 8, "quality": 0}]},
            ],
            main_socket_group=2,
            stats={"Life": 520.0, "FullDPS": 840.0, "TotalEHP": 1100.0, "EffectiveMovementSpeedMod": 1.2},
            config_inputs={"enemyLevel": 28, "conditionEnemyShocked": True},
        )
        _install_synthetic_build(
            "slot_b",
            xml=xml_b,
            act=3,
            gear_template="act_rare",
            weapon_type="wand",
            level_band=25,
            resolved_overrides={101: ("int", False), 102: ("dex", True)},
            manual_overrides={101: "int"},
        )
        snap_b = (await server.poe2_pob_snapshot("slot_b", "Lv28 Act3開始")).root
        assert snap_b.ok

        prog = server.poe2_pob_export_progression([snap_a.snapshot_id, snap_b.snapshot_id]).root
        assert prog.ok
        assert prog.source == "pob_recalculated"
        assert prog.snapshots[0].code == exported_a.code
        assert prog.snapshots[0].level == 14
        assert prog.snapshots[0].gear_template == "act_white"
        assert prog.snapshots[0].slot == "slot_a"
        assert prog.snapshots[1].slot == "slot_b"
        assert prog.snapshots[1].gear_template == "act_rare"
        assert prog.snapshots[1].weapon_type == "wand"
        assert prog.snapshots[1].level_band == 25

        assert len(prog.diffs) == 1
        d = prog.diffs[0]
        assert d.from_slot == "slot_a" and d.to_slot == "slot_b"
        assert d.level_before == 14 and d.level_after == 28 and d.level_delta == 14
        assert d.act_before == 2 and d.act_after == 3
        assert d.gear_template_changed is True
        assert [n.id for n in d.nodes_added] == [104]
        assert [n.id for n in d.nodes_removed] == [103]

        ov_by_id = {c.node_id: c for c in d.node_overrides_changed}
        assert set(ov_by_id) == {101, 102}
        assert ov_by_id[101].change_type == "auto_changed"
        assert ov_by_id[101].before.attr == "int" and ov_by_id[101].before.auto is True
        assert ov_by_id[101].after.attr == "int" and ov_by_id[101].after.auto is False
        assert ov_by_id[102].change_type == "attr_and_auto_changed"
        assert ov_by_id[102].before.attr == "str" and ov_by_id[102].before.auto is False
        assert ov_by_id[102].after.attr == "dex" and ov_by_id[102].after.auto is True

        assert d.skills.changed is True
        assert d.skills.main_skill_changed is True
        assert d.skills.main_skill_before.group_label == "Spark"
        assert d.skills.main_skill_after.group_label == "FireballMain"
        assert d.skills.main_skill_after.skill_name == "Fireball"
        assert [g.label for g in d.skills.groups_added] == ["FireballMain"]
        assert [g.label for g in d.skills.groups_removed] == ["Utility"]
        assert len(d.skills.groups_modified) == 1
        spark_mod = d.skills.groups_modified[0]
        assert spark_mod.label == "Spark"
        assert spark_mod.main_changed is True
        assert [g.name for g in spark_mod.gems_added] == ["Arcane Tempo"]
        assert len(spark_mod.gems_changed) == 1
        assert spark_mod.gems_changed[0].name == "Spark"
        assert spark_mod.gems_changed[0].before.level == 4
        assert spark_mod.gems_changed[0].after.level == 8

        assert d.stats.life.delta == 280.0 and d.stats.life.status == "changed"
        assert d.stats.full_dps.delta == 720.0 and d.stats.full_dps.status == "changed"
        assert math.isclose(d.stats.movement_speed.delta or 0.0, 10.0, abs_tol=1e-6)
        assert slot_a_xml_before == decode(prog.snapshots[0].code)[0]

    asyncio.run(exercise())


@requires_runtime
def test_live_three_level_bands_progression_roundtrip_and_job_isolation():
    """§9-19 + §9-21 + §9-22: 3 live level bands (Lv25/45/65, 56216 int->str->dex, Spark->Fireball->Spark, white/white/rare)."""

    async def exercise():
        try:
            # --- Band 1: Lv25 Act 2, act_white wand, Spark Lv5, 56216 auto=True (int) ---
            created = (
                await server.poe2_pob_create(
                    slot="prog_w",
                    **{"class": "Witch"},
                    level=25,
                    act=2,
                    gear_template="act_white",
                    weapon_type="wand",
                )
            ).root
            assert created.ok
            sk1 = (
                await server.poe2_pob_set_skills(
                    slot="prog_w",
                    skill_groups=[{"label": "Spark", "gems": [{"name": "Spark", "level": 5}]}],
                    main_skill_group="Spark",
                )
            ).root
            assert sk1.ok
            t1 = (
                await server.poe2_pob_set_tree(
                    slot="prog_w",
                    nodes=[56216],
                    mode="add",
                )
            ).root
            assert t1.ok
            assert t1.node_overrides["56216"].attr == "int"
            assert t1.node_overrides["56216"].auto is True

            snap1 = (await server.poe2_pob_snapshot("prog_w", "Lv25 Act2 序盤")).root
            assert snap1.ok
            assert snap1.source == "pob_recalculated"
            assert snap1.level == 25 and snap1.act == 2
            assert snap1.gear_template == "act_white"
            assert snap1.weapon_type == "wand"
            assert snap1.level_band == 25
            assert snap1.node_overrides["56216"].attr == "int"
            assert snap1.node_overrides["56216"].auto is True
            code1_direct = server.poe2_pob_export("prog_w", format="code").root
            assert code1_direct.ok

            # Failed edit must not corrupt slot or snapshot
            bad_tree = (await server.poe2_pob_set_tree(slot="prog_w", nodes=[2254], mode="replace")).root
            assert not bad_tree.ok
            assert bad_tree.error == "tree_disconnected"

            # --- Band 2: Lv45 Act 3, act_white wand (band 45), add Pure Energy (2254), 56216 -> str (manual), main Fireball ---
            lvl2 = (await server.poe2_pob_set_level(slot="prog_w", level=45, act=3)).root
            assert lvl2.ok
            gear2 = (
                await server.poe2_pob_set_gear_template(
                    slot="prog_w", gear_template="act_white", weapon_type="wand", level_band=45
                )
            ).root
            assert gear2.ok
            cfg2 = (await server.poe2_pob_set_config(slot="prog_w", config={"shocked": True})).root
            assert cfg2.ok
            sk2 = (
                await server.poe2_pob_set_skills(
                    slot="prog_w",
                    skill_groups=[
                        {"label": "Spark", "gems": [{"name": "Spark", "level": 7}]},
                        {"label": "Fireball", "gems": [{"name": "Fireball", "level": 7}]},
                    ],
                    main_skill_group="Fireball",
                )
            ).root
            assert sk2.ok
            t2 = (
                await server.poe2_pob_set_tree(
                    slot="prog_w",
                    nodes=[2254],
                    mode="add",
                    node_overrides={"56216": "str"},
                )
            ).root
            assert t2.ok
            assert t2.node_overrides["56216"].attr == "str"
            assert t2.node_overrides["56216"].auto is False

            snap2 = (await server.poe2_pob_snapshot("prog_w", "Lv45 Act3 中盤")).root
            assert snap2.ok
            assert snap2.level == 45 and snap2.act == 3
            assert snap2.gear_template == "act_white"
            assert snap2.level_band == 45
            code2_direct = server.poe2_pob_export("prog_w", format="code").root
            assert code2_direct.ok

            # --- Band 3: Lv65 Act 3, act_rare wand (band 65), remove Pure Energy (2254), 56216 str -> dex, main Spark + Arctic Armour ---
            lvl3 = (await server.poe2_pob_set_level(slot="prog_w", level=65, act=3)).root
            assert lvl3.ok
            gear3 = (
                await server.poe2_pob_set_gear_template(
                    slot="prog_w", gear_template="act_rare", weapon_type="wand", level_band=65
                )
            ).root
            assert gear3.ok
            sk3 = (
                await server.poe2_pob_set_skills(
                    slot="prog_w",
                    skill_groups=[
                        {"label": "Spark", "gems": [{"name": "Spark", "level": 9}]},
                        {"label": "Arctic Armour", "gems": [{"name": "Arctic Armour", "level": 9}]},
                    ],
                    main_skill_group="Spark",
                )
            ).root
            assert sk3.ok
            t3 = (
                await server.poe2_pob_set_tree(
                    slot="prog_w",
                    nodes=[2254],
                    mode="remove",
                    node_overrides={"56216": "dex"},
                )
            ).root
            assert t3.ok
            assert t3.node_overrides["56216"].attr == "dex"
            assert t3.node_overrides["56216"].auto is False

            # Verify snapshot isolation while an act_run optimization job is active on the same slot
            started = (
                await server.poe2_pob_optimize_start(
                    slot="prog_w",
                    objective="act_run",
                    method="greedy",
                    max_evaluations=4,
                    constraints={"check_resistances": False, "check_attributes": False, "check_life_es": False},
                )
            ).root
            assert started.ok
            snap3 = (await server.poe2_pob_snapshot("prog_w", "Lv65 Act3 終盤")).root
            assert snap3.ok
            assert snap3.level == 65 and snap3.act == 3
            assert snap3.gear_template == "act_rare"
            assert snap3.level_band == 65
            code3_direct = server.poe2_pob_export("prog_w", format="code").root
            assert code3_direct.ok

            for _ in range(200):
                st = server.poe2_pob_optimize_status(started.job_id).root
                assert st.ok
                if st.state in ("done", "cancelled", "failed"):
                    break
                await asyncio.sleep(0.05)
            job_res = (await server.poe2_pob_optimize_result(started.job_id)).root
            assert job_res.ok

            # Export progression across all 3 bands
            prog = server.poe2_pob_export_progression(
                [snap1.snapshot_id, snap2.snapshot_id, snap3.snapshot_id]
            ).root
            assert prog.ok
            assert prog.source == "pob_recalculated"
            assert [s.code for s in prog.snapshots] == [
                code1_direct.code,
                code2_direct.code,
                code3_direct.code,
            ]
            assert [s.label for s in prog.snapshots] == [
                "Lv25 Act2 序盤",
                "Lv45 Act3 中盤",
                "Lv65 Act3 終盤",
            ]

            # Diff 1 (Lv25 -> Lv45): added 2254, 56216 int(auto)->str(manual), Spark->Fireball
            d12 = prog.diffs[0]
            assert d12.level_before == 25 and d12.level_after == 45 and d12.level_delta == 20
            assert d12.act_before == 2 and d12.act_after == 3
            assert d12.gear_template_before == "act_white" and d12.gear_template_after == "act_white"
            assert d12.level_band_before == 25 and d12.level_band_after == 45
            assert d12.gear_template_changed is True  # level_band changed 25 -> 45
            assert 2254 in {n.id for n in d12.nodes_added}
            assert d12.nodes_removed == []
            ov12 = {c.node_id: c for c in d12.node_overrides_changed}
            assert 56216 in ov12
            assert ov12[56216].change_type == "attr_and_auto_changed"
            assert ov12[56216].before.attr == "int" and ov12[56216].before.auto is True
            assert ov12[56216].after.attr == "str" and ov12[56216].after.auto is False
            assert d12.skills.main_skill_changed is True
            assert d12.skills.main_skill_before.skill_name == "Spark"
            assert d12.skills.main_skill_after.skill_name == "Fireball"
            assert d12.stats.life.status == "changed" and (d12.stats.life.delta or 0) > 0

            # Diff 2 (Lv45 -> Lv65): removed 2254, 56216 str->dex(manual), Fireball->Spark + Arctic Armour, white->rare
            d23 = prog.diffs[1]
            assert d23.level_before == 45 and d23.level_after == 65 and d23.level_delta == 20
            assert d23.gear_template_before == "act_white" and d23.gear_template_after == "act_rare"
            assert d23.level_band_before == 45 and d23.level_band_after == 65
            assert d23.gear_template_changed is True
            assert 2254 in {n.id for n in d23.nodes_removed}
            ov23 = {c.node_id: c for c in d23.node_overrides_changed}
            assert 56216 in ov23
            assert ov23[56216].change_type == "attr_changed"
            assert ov23[56216].before.attr == "str" and ov23[56216].after.attr == "dex"
            assert d23.skills.main_skill_changed is True
            assert d23.skills.main_skill_before.skill_name == "Fireball"
            assert d23.skills.main_skill_after.skill_name == "Spark"
            assert [g.label for g in d23.skills.groups_added] == ["Arctic Armour"]
            assert [g.label for g in d23.skills.groups_removed] == ["Fireball"]
            assert any(
                gm.label == "Spark"
                and any(gc.name == "Spark" and gc.before.level == 7 and gc.after.level == 9 for gc in gm.gems_changed)
                for gm in d23.skills.groups_modified
            )

            # Reload every exported PoB code via poe2_pob_load and verify exact reproduction!
            idx = await server._get_index()
            for i, entry in enumerate(prog.snapshots):
                reload_slot = f"reloaded_{i}"
                reloaded = (await server.poe2_pob_load(entry.code, slot=reload_slot)).root
                assert reloaded.ok
                assert reloaded.level == entry.level
                assert reloaded.model_dump(by_alias=True)["class"] == entry.model_dump(by_alias=True)["class"]
                rb = server.slots[reload_slot]
                assert rb.stats.life == entry.stats.life
                assert rb.stats.full_dps == entry.stats.full_dps
                assert rb.stats.total_ehp == entry.stats.total_ehp
                root_r = parse_xml(rb.xml)
                cls_r = server._resolve_build_class(root_r, rb, idx)
                st_r = extract_spec_state(root_r.find("Tree/Spec"), cls_r, idx)
                assert sorted(st_r.normal_nodes) == [n.id for n in entry.allocated_nodes]
                for nid_str, ov in entry.node_overrides.items():
                    assert st_r.existing_overrides.get(int(nid_str)) == ov.attr
        finally:
            await server.jobs.shutdown()
            await server.bridge.close()

    asyncio.run(exercise())


@requires_runtime
def test_live_act_run_gear_template_changes_optimization_and_tracks_provenance():
    """§9-20 regression: Witch Lv65 Act3 Spark9/Arctic Armour9, act_run, act_white vs act_rare."""

    async def exercise():
        try:
            created = (
                await server.poe2_pob_create(
                    slot="tpl_w",
                    **{"class": "Witch"},
                    level=65,
                    act=3,
                    gear_template="act_white",
                    weapon_type="wand",
                )
            ).root
            assert created.ok
            skilled = (
                await server.poe2_pob_set_skills(
                    slot="tpl_w",
                    skill_groups=[
                        {"label": "Spark", "gems": [{"name": "Spark", "level": 9}]},
                        {"label": "Arctic Armour", "gems": [{"name": "Arctic Armour", "level": 9}]},
                    ],
                    main_skill_group="Spark",
                )
            ).root
            assert skilled.ok

            snap_white = (await server.poe2_pob_snapshot("tpl_w", "Lv65 act_white")).root
            assert snap_white.ok
            assert snap_white.gear_template == "act_white"
            assert snap_white.weapon_type == "wand"
            assert snap_white.level_band == 65

            opt_white_start = (
                await server.poe2_pob_optimize_start(
                    slot="tpl_w",
                    objective="act_run",
                    method="greedy",
                    max_evaluations=20,
                    max_seconds=40.0,
                    gear_template="act_white",
                    weapon_type="wand",
                    level_band=65,
                    constraints={"check_resistances": False, "check_attributes": False, "check_life_es": False},
                )
            ).root
            assert opt_white_start.ok
            for _ in range(800):
                st = server.poe2_pob_optimize_status(opt_white_start.job_id).root
                if st.state in ("done", "cancelled", "failed"):
                    break
                await asyncio.sleep(0.05)
            opt_white = (await server.poe2_pob_optimize_result(opt_white_start.job_id)).root
            assert opt_white.ok
            assert opt_white.gear_template == "act_white"

            # Switch ONLY gear_template to act_rare
            sw = (
                await server.poe2_pob_set_gear_template(
                    slot="tpl_w", gear_template="act_rare", weapon_type="wand", level_band=65
                )
            ).root
            assert sw.ok
            snap_rare = (await server.poe2_pob_snapshot("tpl_w", "Lv65 act_rare")).root
            assert snap_rare.ok
            assert snap_rare.gear_template == "act_rare"

            opt_rare_start = (
                await server.poe2_pob_optimize_start(
                    slot="tpl_w",
                    objective="act_run",
                    method="greedy",
                    max_evaluations=20,
                    max_seconds=40.0,
                    gear_template="act_rare",
                    weapon_type="wand",
                    level_band=65,
                    constraints={"check_resistances": False, "check_attributes": False, "check_life_es": False},
                )
            ).root
            assert opt_rare_start.ok
            for _ in range(800):
                st = server.poe2_pob_optimize_status(opt_rare_start.job_id).root
                if st.state in ("done", "cancelled", "failed"):
                    break
                await asyncio.sleep(0.05)
            opt_rare = (await server.poe2_pob_optimize_result(opt_rare_start.job_id)).root
            assert opt_rare.ok
            assert opt_rare.gear_template == "act_rare"

            # Different gear_template under identical act_run configuration yields different selected tree & stats
            assert opt_white.best_tree.nodes != opt_rare.best_tree.nodes
            assert opt_white.stats.full_dps != opt_rare.stats.full_dps

            # Progression export explicitly tracks the gear_template provenance and diff
            prog = server.poe2_pob_export_progression([snap_white.snapshot_id, snap_rare.snapshot_id]).root
            assert prog.ok
            assert prog.snapshots[0].gear_template == "act_white"
            assert prog.snapshots[1].gear_template == "act_rare"
            assert prog.diffs[0].gear_template_changed is True
            assert prog.diffs[0].gear_template_before == "act_white"
            assert prog.diffs[0].gear_template_after == "act_rare"
        finally:
            await server.jobs.shutdown()
            await server.bridge.close()

    asyncio.run(exercise())
