"""Phase A build creation, editing, tree graph, and runtime integration tests."""

import asyncio
from xml.etree import ElementTree as ET

import pytest

from poe2_advisor import server
from poe2_advisor.runtime import runtime_dir


def _has_runtime() -> bool:
    rt = runtime_dir()
    return (rt / "HeadlessWrapper.lua").is_file()


requires_runtime = pytest.mark.skipif(not _has_runtime(), reason="requires installed PoB2 runtime")


@pytest.fixture(autouse=True)
def _clean_slots():
    server.slots.clear()
    yield
    server.slots.clear()


@requires_runtime
def test_tree_lookup_pure_energy_and_attribute_nodes():
    async def exercise():
        try:
            by_id = (await server.poe2_tree_lookup(2254)).root
            assert by_id.ok
            assert by_id.tree_version == "0_5"
            assert by_id.pob_commit
            assert any(n.id == 2254 and n.name == "Pure Energy" and n.type == "notable" for n in by_id.nodes)
            pure = next(n for n in by_id.nodes if n.id == 2254)
            assert pure.attribute_choice is False
            assert any("Energy Shield" in s for s in pure.stats)
            assert len(pure.connections) > 0

            by_name = (await server.poe2_tree_lookup("Pure Energy")).root
            assert by_name.ok
            assert any(n.id == 2254 for n in by_name.nodes)

            attr_lookup = (await server.poe2_tree_lookup("Attribute")).root
            assert attr_lookup.ok
            assert any(n.attribute_choice for n in attr_lookup.nodes)
        finally:
            await server.bridge.close()

    asyncio.run(exercise())


@requires_runtime
def test_create_witch_unknown_class_and_slot_isolation():
    async def exercise():
        try:
            bad = (await server.poe2_pob_create(slot="bad", **{"class": "Duelist"})).root
            assert not bad.ok
            assert bad.error == "unknown_class"
            assert "bad" not in server.slots

            bad_asc = (
                await server.poe2_pob_create(slot="bad_asc", **{"class": "Witch", "ascendancy": "Champion"})
            ).root
            assert not bad_asc.ok
            assert bad_asc.error == "unknown_ascendancy"
            assert "bad_asc" not in server.slots

            witch = (
                await server.poe2_pob_create(
                    slot="witch_a",
                    **{"class": "witch"},
                    level=65,
                    act=3,
                    gear_template="act_white",
                    weapon_type="wand",
                )
            ).root
            assert witch.ok
            assert witch.model_dump(by_alias=True)["class"] == "Witch"
            assert witch.level == 65
            assert witch.points.passive.used == 0
            assert witch.points.passive.available == 64 + 12  # Lv65 (64) + Act 3 quests (12)
            assert witch.points.ascendancy.used == 0
            assert witch.points.ascendancy.available == 8
            assert witch.points.weapon_set.used == 0
            assert witch.points.weapon_set.available == 12
            assert witch.spirit_cap == 60  # Act 1 (+30) + Act 3 (+30)

            ranger = (
                await server.poe2_pob_create(
                    slot="ranger_b",
                    **{"class": "Ranger"},
                    level=25,
                    bonus_points=5,
                    bonus_spirit=45,
                    gear_template="none",
                )
            ).root
            assert ranger.ok
            assert ranger.model_dump(by_alias=True)["class"] == "Ranger"
            assert ranger.points.passive.available == 24 + 5
            assert ranger.spirit_cap == 45
            assert any("none" in w.lower() for w in ranger.warnings)

            # Slot isolation: ranger_b did not disturb witch_a
            assert server.slots["witch_a"].character_class == "Witch"
            assert server.slots["witch_a"].level == 65
            assert server.slots["ranger_b"].character_class == "Ranger"
            assert server.slots["ranger_b"].level == 25
        finally:
            await server.bridge.close()

    asyncio.run(exercise())


@requires_runtime
def test_set_level_budget_boundaries_and_enemy_level_tracking():
    async def exercise():
        try:
            created = (
                await server.poe2_pob_create(
                    slot="lvl_test", **{"class": "Witch"}, level=10, bonus_points=0, gear_template="act_white"
                )
            ).root
            assert created.ok
            assert created.points.passive.available == 9

            # Add path to Pure Energy (2254)
            tree_res = (await server.poe2_pob_set_tree("lvl_test", [2254], mode="add")).root
            assert tree_res.ok
            used = tree_res.points.passive.used
            assert used > 0

            # Exact budget: level = used + 1 with bonus_points=0 -> succeeds
            exact = (await server.poe2_pob_set_level("lvl_test", level=used + 1, bonus_points=0)).root
            assert exact.ok
            assert exact.points.passive.used == used
            assert exact.points.passive.available == used
            assert exact.config_summary.enemy_level_effective == used + 1
            assert exact.config_summary.enemy_level_pinned is False

            # 1 point short -> rejected with points_over_budget and context="set_level", slot unchanged
            before_xml = server.poe2_pob_export("lvl_test", "xml").root.xml
            short = (await server.poe2_pob_set_level("lvl_test", level=used, bonus_points=0)).root
            assert not short.ok
            assert short.error == "points_over_budget"
            assert short.context == "set_level"
            assert server.poe2_pob_export("lvl_test", "xml").root.xml == before_xml

            # Explicit bonus_points takes precedence over act
            override = (await server.poe2_pob_set_level("lvl_test", level=20, act=3, bonus_points=2)).root
            assert override.ok
            assert override.points.passive.available == 19 + 2
        finally:
            await server.bridge.close()

    asyncio.run(exercise())


@requires_runtime
def test_set_config_partial_patch_pinned_and_enemy_level_cap():
    async def exercise():
        try:
            assert (
                await server.poe2_pob_create(
                    slot="cfg", **{"class": "Witch"}, level=50, act=3, gear_template="act_white"
                )
            ).root.ok
            cfg1 = (
                await server.poe2_pob_set_config(
                    "cfg", {"enemy_level": 70, "enemy_type": "boss", "shocked": True}
                )
            ).root
            assert cfg1.ok
            assert cfg1.config_summary.enemy_level == 70
            assert cfg1.config_summary.enemy_level_effective == 70
            assert cfg1.config_summary.enemy_level_pinned is True
            assert cfg1.config_summary.boss == "Boss"
            assert cfg1.config_summary.inputs.get("conditionEnemyShocked") is True

            # Partial update preserves enemy_level=70 and shocked=True
            cfg2 = (await server.poe2_pob_set_config("cfg", {"power_charges": True})).root
            assert cfg2.ok
            assert cfg2.config_summary.enemy_level == 70
            assert cfg2.config_summary.inputs.get("conditionEnemyShocked") is True
            assert cfg2.config_summary.inputs.get("usePowerCharges") is True

            # set_level does NOT overwrite pinned enemy_level
            lvl = (await server.poe2_pob_set_level("cfg", level=60)).root
            assert lvl.ok
            assert lvl.config_summary.enemy_level == 70
            assert lvl.config_summary.enemy_level_pinned is True

            # Enemy level above PoB2 cap (85) reports both requested and effective capped value
            capped = (await server.poe2_pob_set_config("cfg", {"enemy_level": 95})).root
            assert capped.ok
            assert capped.config_summary.enemy_level == 95
            assert capped.config_summary.enemy_level_effective == 85
            assert capped.config_summary.enemy_level_capped is True
        finally:
            await server.bridge.close()

    asyncio.run(exercise())


@requires_runtime
def test_set_gear_template_and_overwrite_warning():
    async def exercise():
        try:
            assert (
                await server.poe2_pob_create(
                    slot="gear", **{"class": "Witch"}, level=45, act=3, gear_template="act_white", weapon_type="wand"
                )
            ).root.ok
            rare = (await server.poe2_pob_set_gear_template("gear", "act_rare", weapon_type="wand")).root
            assert rare.ok
            assert rare.gear_template == "act_rare"
            assert rare.level_band == 45
            assert rare.weapon_type == "wand"

            # Apply one individual item, then call set_gear_template -> warns about overwriting
            custom_boots = "Rarity: Normal\nLattice Sandals\n"
            applied = (await server.poe2_pob_apply_item("gear", "Boots", custom_boots)).root
            assert applied.ok
            reapplied = (await server.poe2_pob_set_gear_template("gear", "act_white")).root
            assert reapplied.ok
            assert any("overwrit" in w.lower() or "individual" in w.lower() for w in reapplied.warnings)
        finally:
            await server.bridge.close()

    asyncio.run(exercise())


@requires_runtime
def test_set_skills_main_switch_spirit_and_level_warning():
    async def exercise():
        try:
            assert (
                await server.poe2_pob_create(
                    slot="sk", **{"class": "Witch"}, level=65, act=3, gear_template="act_white", weapon_type="wand"
                )
            ).root.ok
            groups = [
                {"label": "Spark", "gems": [{"name": "Spark", "level": 9, "quality": 0, "enabled": True}]},
                {"label": "Fireball", "gems": [{"name": "Fireball", "level": 9, "quality": 0, "enabled": True}]},
                {"label": "Aura", "gems": [{"name": "Arctic Armour", "level": 9, "quality": 0, "enabled": True}]},
            ]
            r1 = (await server.poe2_pob_set_skills("sk", groups, main_skill_group="Spark")).root
            assert r1.ok
            assert r1.main_skill.group_label == "Spark"
            assert r1.main_skill.selection_method == "explicit"
            assert r1.spirit.cap == 60
            assert r1.spirit.reserved == 30
            assert r1.spirit.unreserved == 30
            assert r1.spirit.over_cap is False
            assert r1.stats.full_dps and r1.stats.full_dps > 0

            # Switch main_skill_group to Fireball -> FullDPS changes
            r2 = (await server.poe2_pob_set_skills("sk", groups, main_skill_group="Fireball")).root
            assert r2.ok
            assert r2.main_skill.group_label == "Fireball"
            assert r2.stats.full_dps and r2.stats.full_dps != r1.stats.full_dps

            # Disable reservation gem -> reserved drops to 0
            groups_disabled = [
                groups[0],
                groups[1],
                {"label": "Aura", "gems": [{"name": "Arctic Armour", "level": 9, "quality": 0, "enabled": False}]},
            ]
            r3 = (await server.poe2_pob_set_skills("sk", groups_disabled, main_skill_group="Spark")).root
            assert r3.ok
            assert r3.spirit.reserved == 0
            assert r3.spirit.unreserved == 60

            # Future-level gem requirement -> warning, not error
            future = [{"label": "Spark", "gems": [{"name": "Spark", "level": 20, "quality": 0, "enabled": True}]}]
            r4 = (await server.poe2_pob_set_skills("sk", future, main_skill_group="Spark")).root
            assert r4.ok
            assert any("gem_level_requirement" in w for w in r4.warnings)

            # Unknown gem -> error and rollback (previous state preserved)
            before_xml = server.poe2_pob_export("sk", "xml").root.xml
            before_stats = server.poe2_pob_stats("sk").root
            bad_gem = (
                await server.poe2_pob_set_skills(
                    "sk", [{"label": "Bad", "gems": [{"name": "NotARealGemXYZ", "level": 1}]}]
                )
            ).root
            assert not bad_gem.ok
            assert bad_gem.error == "unknown_gem"
            assert server.poe2_pob_export("sk", "xml").root.xml == before_xml
            assert server.poe2_pob_stats("sk").root == before_stats
        finally:
            await server.bridge.close()

    asyncio.run(exercise())


@requires_runtime
def test_set_tree_add_remove_cascade_overrides_and_export_roundtrip():
    async def exercise():
        try:
            assert (
                await server.poe2_pob_create(
                    slot="tr", **{"class": "Witch"}, level=65, act=3, gear_template="act_white", weapon_type="wand"
                )
            ).root.ok

            # Disconnected single distant node in replace mode -> tree_disconnected, state untouched
            before_xml = server.poe2_pob_export("tr", "xml").root.xml
            disc = (await server.poe2_pob_set_tree("tr", [2254], mode="replace")).root
            assert not disc.ok
            assert disc.error == "tree_disconnected"
            assert server.poe2_pob_export("tr", "xml").root.xml == before_xml

            # Unknown node ID -> unknown_node_id
            unk = (await server.poe2_pob_set_tree("tr", [999999999], mode="add")).root
            assert not unk.ok
            assert unk.error == "unknown_node_id"

            # Add distant notable Pure Energy (2254) -> shortest path auto-completed
            added = (await server.poe2_pob_set_tree("tr", [2254], mode="add")).root
            assert added.ok
            assert len(added.path_nodes_added) > 0
            assert added.points.passive.used == len(added.path_nodes_added) + 1

            # Invalid node_override on non-attribute node (2254 Pure Energy) -> invalid_node_override
            bad_ovr = (
                await server.poe2_pob_set_tree("tr", [], mode="add", node_overrides={"2254": "str"})
            ).root
            assert not bad_ovr.ok
            assert bad_ovr.error == "invalid_node_override"

            # Remove middle path node with cascade=False -> tree_disconnected
            mid = added.path_nodes_added[0]
            refused = (await server.poe2_pob_set_tree("tr", [mid], mode="remove", cascade=False)).root
            assert not refused.ok
            assert refused.error == "tree_disconnected"

            # Remove middle path node with cascade=True -> lists cascade removed nodes
            casc = (await server.poe2_pob_set_tree("tr", [mid], mode="remove", cascade=True)).root
            assert casc.ok
            assert 2254 in casc.nodes_cascade_removed

            # Re-add Pure Energy and verify export roundtrip preserves stats & tree
            added2 = (await server.poe2_pob_set_tree("tr", [2254], mode="add")).root
            assert added2.ok
            exported = server.poe2_pob_export("tr", "code").root
            assert exported.ok and exported.code
            reloaded = (await server.poe2_pob_load(exported.code, "reloaded")).root
            assert reloaded.ok
            assert server.poe2_pob_stats("reloaded").root.energy_shield == server.poe2_pob_stats("tr").root.energy_shield
        finally:
            await server.bridge.close()

    asyncio.run(exercise())


@requires_runtime
def test_set_tree_over_budget_and_attribute_auto_vs_explicit_overrides():
    async def exercise():
        try:
            # §9-4: set_tree itself rejects over-budget trees with context='set_tree' and preserves state
            assert (
                await server.poe2_pob_create(
                    slot="bud", **{"class": "Witch"}, level=3, bonus_points=0, gear_template="none"
                )
            ).root.ok  # 2 points available
            before_xml = server.poe2_pob_export("bud", "xml").root.xml
            before_stats = server.poe2_pob_stats("bud").root
            over = (await server.poe2_pob_set_tree("bud", [2254], mode="add")).root  # needs 5 points
            assert not over.ok
            assert over.error == "points_over_budget"
            assert over.context == "set_tree"
            assert server.poe2_pob_export("bud", "xml").root.xml == before_xml
            assert server.poe2_pob_stats("bud").root == before_stats

            # §9-5 (auto-allocation for non-primary attribute deficit):
            # Witch (base Str=7, Dex=7, Int=15; primary=int) equips a Slim Mace (ReqStr=21 -> deficit 14).
            # Allocating Mana Blessing (61027) walks through 5 attribute travel nodes
            # [56216, 9485, 60685, 1826, 39037]: 3 must auto-allocate to 'str' (+15 -> 22 >= 21),
            # and the remaining 2 auto-allocate to class primary 'int', all with auto=True.
            assert (
                await server.poe2_pob_create(
                    slot="attr", **{"class": "Witch"}, level=20, bonus_points=0, gear_template="none"
                )
            ).root.ok
            applied_mace = (
                await server.poe2_pob_apply_item("attr", "Weapon 1", "Rarity: Normal\nSlim Mace\n")
            ).root
            assert applied_mace.ok

            auto_res = (await server.poe2_pob_set_tree("attr", [61027], mode="add")).root
            assert auto_res.ok
            assert len(auto_res.node_overrides) == 5
            assert all(entry.auto is True for entry in auto_res.node_overrides.values())
            str_auto = [k for k, v in auto_res.node_overrides.items() if v.attr == "str"]
            int_auto = [k for k, v in auto_res.node_overrides.items() if v.attr == "int"]
            assert len(str_auto) == 3
            assert len(int_auto) == 2
            calc = server.slots["attr"].calc_meta
            assert calc["str"] >= calc["req_str"]
            assert calc["dex"] >= calc["req_dex"]
            assert calc["int"] >= calc["req_int"]

            # §9-5 (explicit override): on a Witch with travel node 56216 (auto -> 'int'),
            # explicitly overriding 56216 to 'str' sets auto=False, raises Str by +5 and Life by +10,
            # and survives export -> load roundtrip.
            assert (
                await server.poe2_pob_create(
                    slot="ovr", **{"class": "Witch"}, level=10, bonus_points=0, gear_template="none"
                )
            ).root.ok
            base_tree = (await server.poe2_pob_set_tree("ovr", [56216], mode="add")).root
            assert base_tree.ok
            assert base_tree.node_overrides["56216"].attr == "int"
            assert base_tree.node_overrides["56216"].auto is True
            life_before = server.poe2_pob_stats("ovr").root.life
            str_before = server.slots["ovr"].calc_meta["str"]

            explicit = (
                await server.poe2_pob_set_tree("ovr", [], mode="add", node_overrides={"56216": "str"})
            ).root
            assert explicit.ok
            assert explicit.node_overrides["56216"].attr == "str"
            assert explicit.node_overrides["56216"].auto is False
            assert server.slots["ovr"].calc_meta["str"] == str_before + 5
            assert server.poe2_pob_stats("ovr").root.life > life_before

            # Export -> load roundtrip preserves the AttributeOverride stats
            code = server.poe2_pob_export("ovr", "code").root.code
            assert code
            assert (await server.poe2_pob_load(code, "ovr_re")).root.ok
            assert server.poe2_pob_stats("ovr_re").root.life == server.poe2_pob_stats("ovr").root.life
        finally:
            await server.bridge.close()

    asyncio.run(exercise())


@requires_runtime
def test_pinned_enemy_level_equal_to_build_level_persists_across_export_retry_and_set_level():
    async def exercise():
        try:
            assert (
                await server.poe2_pob_create(
                    slot="pin", **{"class": "Witch"}, level=65, act=3, gear_template="act_white", weapon_type="wand"
                )
            ).root.ok
            # Pin enemy_level to 65 (same as build.level=65 -> PoB2 SaveDB normally omits it)
            pinned = (await server.poe2_pob_set_config("pin", {"enemy_level": 65})).root
            assert pinned.ok
            assert pinned.config_summary.enemy_level == 65
            assert pinned.config_summary.enemy_level_pinned is True

            # Export -> load preserves enemy_level_pinned=True and enemyLevel=65
            code = server.poe2_pob_export("pin", "code").root.code
            assert code
            reloaded = (await server.poe2_pob_load(code, "pin_re")).root
            assert reloaded.ok
            assert reloaded.config_summary.enemy_level == 65
            assert reloaded.config_summary.enemy_level_pinned is True

            # Kill worker, then change level to 70 -> pinned enemy_level stays 65 (not 70)
            assert server.bridge.process is not None
            server.bridge.process.kill()
            await server.bridge.process.wait()
            leveled = (await server.poe2_pob_set_level("pin", level=70)).root
            assert leveled.ok
            assert leveled.config_summary.enemy_level == 65
            assert leveled.config_summary.enemy_level_effective == 65
            assert leveled.config_summary.enemy_level_pinned is True
        finally:
            await server.bridge.close()

    asyncio.run(exercise())


@requires_runtime
def test_class_start_non_traversal_and_weapon_set_disjointness():
    async def exercise():
        try:
            idx = await server._get_index()
            # No ClassStart node appears as a target in normal_adj (prevents routing through other classes)
            class_starts = {c.start_node_id for c in idx.classes}
            for nid, neighbors in idx.normal_adj.items():
                assert nid not in class_starts
                assert not (set(neighbors) & class_starts)

            # WeaponSet1 node on imported build cannot be edited/double-counted in set_tree
            assert (
                await server.poe2_pob_create(
                    slot="ws", **{"class": "Witch"}, level=65, act=3, gear_template="act_white", weapon_type="wand"
                )
            ).root.ok
            raw_xml = server.poe2_pob_export("ws", "xml").root.xml
            root = ET.fromstring(raw_xml)
            spec_el = root.find("Tree/Spec")
            ET.SubElement(spec_el, "WeaponSet1", {"nodes": "4739"})
            assert (await server.poe2_pob_load(ET.tostring(root, encoding="unicode"), "ws_imp")).root.ok
            rejected = (await server.poe2_pob_set_tree("ws_imp", [4739], mode="add")).root
            assert not rejected.ok
            assert rejected.error == "unknown_node_id"
        finally:
            await server.bridge.close()

    asyncio.run(exercise())


@requires_runtime
def test_unsupported_patch_and_runtime_commit_mismatch(tmp_path, monkeypatch):
    async def exercise():
        try:
            # Warm cache first on the valid pinned runtime & patch so cache-bypass is tested.
            warm = (await server.poe2_tree_lookup(2254)).root
            assert warm.ok
            assert warm.tree_version == "0_5"
            assert server._index_cache is not None

            # 1. Even with warm cache, changing settings.patch away from pinned 0.5.5 cannot bypass validation
            monkeypatch.setattr(server.settings, "patch", "0.5.6")
            res_minor = (await server.poe2_tree_lookup(2254)).root
            assert not res_minor.ok
            assert res_minor.error == "tree_data_version_mismatch"

            monkeypatch.setattr(server.settings, "patch", "1.0.0")
            res_major_create = (await server.poe2_pob_create(slot="bad_patch", **{"class": "Witch"})).root
            assert not res_major_create.ok
            assert res_major_create.error == "tree_data_version_mismatch"
            assert "bad_patch" not in server.slots
            monkeypatch.undo()

            # 2. Unverified runtime directory (HeadlessWrapper present, no advisor-runtime.txt/.git)
            unverified_dir = tmp_path / "unverified_rt"
            unverified_dir.mkdir()
            (unverified_dir / "HeadlessWrapper.lua").write_text("-- stub", encoding="ascii")
            monkeypatch.setenv("POE2_ADVISOR_POB2", str(unverified_dir))
            res_unverified = (await server.poe2_tree_lookup("Pure Energy")).root
            assert not res_unverified.ok
            assert res_unverified.error == "tree_data_version_mismatch"

            # 3. Wrong commit in advisor-runtime.txt (also cannot bypass even if cache points to wrong_dir)
            wrong_dir = tmp_path / "wrong_commit_rt"
            wrong_dir.mkdir()
            (wrong_dir / "HeadlessWrapper.lua").write_text("-- stub", encoding="ascii")
            (wrong_dir / "advisor-runtime.txt").write_text("0" * 40, encoding="ascii")
            monkeypatch.setenv("POE2_ADVISOR_POB2", str(wrong_dir))
            cached_idx = server._index_cache[1]
            server._index_cache = (wrong_dir.resolve(), cached_idx)
            res_wrong = (await server.poe2_pob_create(slot="bad_rt", **{"class": "Witch"})).root
            assert not res_wrong.ok
            assert res_wrong.error == "tree_data_version_mismatch"
            assert "bad_rt" not in server.slots
            monkeypatch.undo()

            # 4. Runtime actual tree_version != 0_5 -> tree_data_version_mismatch (neither uncached nor cached)
            server._index_cache = None
            real_index = server.bridge.index

            async def fake_future_tree_index(timeout: float) -> dict:
                raw = await real_index(timeout)
                return {**raw, "tree_version": "0_6"}

            monkeypatch.setattr(server.bridge, "index", fake_future_tree_index)
            res_tree_ver = (await server.poe2_tree_lookup(2254)).root
            assert not res_tree_ver.ok
            assert res_tree_ver.error == "tree_data_version_mismatch"
            assert server._index_cache is None
            monkeypatch.undo()

            # 5. Restored pinned runtime + patch 0.5.5 succeeds cleanly
            ok_lookup = (await server.poe2_tree_lookup(2254)).root
            assert ok_lookup.ok
            assert ok_lookup.tree_version == "0_5"
        finally:
            server._index_cache = None
            await server.bridge.close()

    asyncio.run(exercise())


@requires_runtime
def test_set_level_with_act_does_not_double_count_bonus_spirit():
    async def exercise():
        try:
            created = (
                await server.poe2_pob_create(
                    slot="sp", **{"class": "Witch"}, level=25, bonus_spirit=45, gear_template="none"
                )
            ).root
            assert created.ok
            assert created.spirit_cap == 45

            leveled = (await server.poe2_pob_set_level("sp", level=65, act=3)).root
            assert leveled.ok
            assert leveled.spirit_cap == 45  # Must NOT add Act 1/3 +60 on top of bonus_spirit=45
        finally:
            await server.bridge.close()

    asyncio.run(exercise())


@requires_runtime
def test_config_buff_aliases_and_multiline_custom_mods_effect():
    async def exercise():
        try:
            assert (
                await server.poe2_pob_create(
                    slot="buffs", **{"class": "Witch"}, level=65, act=3, gear_template="act_white", weapon_type="wand"
                )
            ).root.ok
            groups = [{"label": "Spark", "gems": [{"name": "Spark", "level": 9, "enabled": True}]}]
            base = (await server.poe2_pob_set_skills("buffs", groups, main_skill_group="Spark")).root
            assert base.ok
            base_ms = base.stats.movement_speed
            base_dps = base.stats.full_dps
            base_life = base.stats.life

            # Official PoB2 buffOnslaught increases movement speed (+20%) and cast speed (DPS)
            ons = (await server.poe2_pob_set_config("buffs", {"onslaught": True})).root
            assert ons.ok
            assert ons.config_summary.inputs.get("buffOnslaught") is True
            assert ons.stats.movement_speed > base_ms
            assert ons.stats.full_dps > base_dps

            # buffArcaneSurge and buffUnholyMight apply real PoB2 DPS increases
            as_res = (await server.poe2_pob_set_config("buffs", {"arcane_surge": True, "unholy_might": True})).root
            assert as_res.ok
            assert as_res.config_summary.inputs.get("buffArcaneSurge") is True
            assert as_res.config_summary.inputs.get("buffUnholyMight") is True
            assert as_res.stats.full_dps > ons.stats.full_dps

            # multiplierTailwind takes integer stacks (bool rejected, >10 warned)
            bad_tw = (await server.poe2_pob_set_config("buffs", {"tailwind": True})).root
            assert not bad_tw.ok
            assert bad_tw.error == "invalid_config"

            tw = (await server.poe2_pob_set_config("buffs", {"tailwind": 12})).root
            assert tw.ok
            assert tw.config_summary.inputs.get("multiplierTailwind") == 12
            assert any("10" in w for w in tw.warnings)

            # Multiline customMods survives PoB2 save -> Python ET parse -> subsequent edit -> recalculation
            multi_res = (
                await server.poe2_pob_set_config(
                    "buffs", {"customMods": "+100 to maximum Life\n+25% to Fire Resistance"}
                )
            ).root
            assert multi_res.ok
            assert multi_res.stats.life >= base_life + 100
            fire_after = multi_res.stats.resistances["fire"]

            # Follow-up edit (set_level) must preserve BOTH lines of multiline customMods
            after_lvl = (await server.poe2_pob_set_level("buffs", level=66)).root
            assert after_lvl.ok
            assert "\n" in str(after_lvl.config_summary.inputs.get("customMods", ""))
            assert after_lvl.stats.life >= multi_res.stats.life
            assert after_lvl.stats.resistances["fire"] == fire_after
        finally:
            await server.bridge.close()

    asyncio.run(exercise())


@requires_runtime
def test_pinned_enemy_level_equal_to_build_level_survives_apply_item_export_load():
    async def exercise():
        try:
            assert (
                await server.poe2_pob_create(
                    slot="pin_item", **{"class": "Witch"}, level=65, act=3, gear_template="act_white", weapon_type="wand"
                )
            ).root.ok
            assert (await server.poe2_pob_set_config("pin_item", {"enemy_level": 65})).root.ok
            applied = (
                await server.poe2_pob_apply_item("pin_item", "Boots", "Rarity: Normal\nLattice Sandals\n")
            ).root
            assert applied.ok
            code = server.poe2_pob_export("pin_item", "code").root.code
            assert code
            reloaded = (await server.poe2_pob_load(code, "pin_item_re")).root
            assert reloaded.ok
            assert reloaded.config_summary.enemy_level == 65
            assert reloaded.config_summary.enemy_level_pinned is True
        finally:
            await server.bridge.close()

    asyncio.run(exercise())


@requires_runtime
def test_tree_preserves_weapon_set_attribute_overrides_and_rejects_silent_drops(monkeypatch):
    async def exercise():
        try:
            # Build with WeaponSet1 owning attribute node 22419 overridden to 'dex' (connected via 4739)
            assert (
                await server.poe2_pob_create(
                    slot="ws_attr", **{"class": "Witch"}, level=65, act=3, gear_template="none"
                )
            ).root.ok
            assert (await server.poe2_pob_set_tree("ws_attr", [4739], mode="add")).root.ok
            raw_xml = server.poe2_pob_export("ws_attr", "xml").root.xml
            root = ET.fromstring(raw_xml)
            spec = root.find("Tree/Spec")
            spec.set("nodes", spec.get("nodes", "") + ",22419")
            ET.SubElement(spec, "WeaponSet1", {"nodes": "22419"})
            ovr = spec.find("Overrides")
            ao = ovr.find("AttributeOverride")
            ao.set("dexNodes", "22419")
            assert (await server.poe2_pob_load(ET.tostring(root, encoding="unicode"), "ws_attr_imp")).root.ok

            # Adding normal node 2254 must preserve WeaponSet1 node 22419 AND its dex AttributeOverride!
            res = (await server.poe2_pob_set_tree("ws_attr_imp", [2254], mode="add")).root
            assert res.ok
            out_xml = server.poe2_pob_export("ws_attr_imp", "xml").root.xml
            out_root = ET.fromstring(out_xml)
            out_ao = out_root.find("Tree/Spec/Overrides/AttributeOverride")
            assert out_ao is not None
            assert "22419" in (out_ao.get("dexNodes") or "").split(",")

            # If PoB2 silently drops an expected node on recalc, set_tree must NOT commit!
            before_xml = out_xml
            real_recalc = server.bridge.recalc

            async def drop_node_recalc(xml_in: str, timeout: float) -> dict:
                res_raw = await real_recalc(xml_in, timeout)
                dropped_root = ET.fromstring(res_raw["xml"])
                sp = dropped_root.find("Tree/Spec")
                sp.set("nodes", ",".join(n for n in sp.get("nodes", "").split(",") if n != "56216"))
                return {**res_raw, "xml": ET.tostring(dropped_root, encoding="unicode")}

            monkeypatch.setattr(server.bridge, "recalc", drop_node_recalc)
            failed = (await server.poe2_pob_set_tree("ws_attr_imp", [56216], mode="add")).root
            assert not failed.ok
            assert failed.error == "tree_disconnected"
            assert server.poe2_pob_export("ws_attr_imp", "xml").root.xml == before_xml
        finally:
            await server.bridge.close()

    asyncio.run(exercise())


@requires_runtime
def test_gear_template_preserves_unequipped_and_inactive_weapon_set_items():
    async def exercise():
        try:
            assert (
                await server.poe2_pob_create(
                    slot="gt", **{"class": "Witch"}, level=45, act=3, gear_template="act_white", weapon_type="wand"
                )
            ).root.ok
            raw_xml = server.poe2_pob_export("gt", "xml").root.xml
            root = ET.fromstring(raw_xml)
            items_el = root.find("Items")
            item_set = items_el.find("ItemSet")
            # Add a Weapon 1 Swap item and an unequipped stash item, then switch to active weapon set 2
            swap_item = ET.Element("Item", {"id": "901"})
            swap_item.text = "\nRarity: Normal\nShortbow\n"
            stash_item = ET.Element("Item", {"id": "902"})
            stash_item.text = "\nRarity: Normal\nRuby Ring\n"
            items_el.append(swap_item)
            items_el.append(stash_item)
            ET.SubElement(item_set, "Slot", {"name": "Weapon 1 Swap", "itemId": "901"})
            assert (await server.poe2_pob_load(ET.tostring(root, encoding="unicode"), "gt_set1")).root.ok

            # Applying template on set 1 preserves Weapon 1 Swap (901) and unequipped Ruby Ring (902)
            r1 = (await server.poe2_pob_set_gear_template("gt_set1", "act_rare", weapon_type="wand")).root
            assert r1.ok
            assert "Weapon 1" in r1.equipped_slots
            assert "Weapon 1 Swap" in r1.equipped_slots
            out1 = server.poe2_pob_export("gt_set1", "xml").root.xml
            assert "Shortbow" in out1
            assert "Ruby Ring" in out1

            # Switch active weapon set to 2 -> template equips into Weapon 1 Swap and preserves Weapon 1!
            r1_root = ET.fromstring(out1)
            r1_root.find("Items").set("useSecondWeaponSet", "true")
            r1_root.find("Items/ItemSet").set("useSecondWeaponSet", "true")
            assert (await server.poe2_pob_load(ET.tostring(r1_root, encoding="unicode"), "gt_set2")).root.ok
            r2 = (await server.poe2_pob_set_gear_template("gt_set2", "act_white", weapon_type="bow")).root
            assert r2.ok
            out2 = server.poe2_pob_export("gt_set2", "xml").root.xml
            out2_root = ET.fromstring(out2)
            slots_map = {
                s.get("name"): s.get("itemId")
                for s in out2_root.findall("Items/ItemSet/Slot")
                if s.get("itemId") not in (None, "0")
            }
            items_map = {it.get("id"): (it.text or "") for it in out2_root.findall("Items/Item")}
            assert "Artillery Bow" in items_map[slots_map["Weapon 1 Swap"]]
            assert "Frigid Wand" in items_map[slots_map["Weapon 1"]]  # Preserved set 1 weapon!
        finally:
            await server.bridge.close()

    asyncio.run(exercise())


@requires_runtime
def test_skills_weapon_set_mechanics_and_invalid_gem_level():
    async def exercise():
        try:
            assert (
                await server.poe2_pob_create(
                    slot="sk_ws", **{"class": "Witch"}, level=65, act=3, gear_template="act_white", weapon_type="wand"
                )
            ).root.ok
            # Non-existent gem level (999) rejected with invalid_gem_level (not silently clamped)
            bad_lvl = (
                await server.poe2_pob_set_skills(
                    "sk_ws", [{"label": "Spark", "gems": [{"name": "Spark", "level": 999}]}]
                )
            ).root
            assert not bad_lvl.ok
            assert bad_lvl.error == "invalid_gem_level"

            # Explicit main_skill_group bound to inactive weapon_set=2 on set 1 build -> rejected
            bad_main_ws = (
                await server.poe2_pob_set_skills(
                    "sk_ws",
                    [{"label": "Spark", "weapon_set": 2, "gems": [{"name": "Spark", "level": 9}]}],
                    main_skill_group="Spark",
                )
            ).root
            assert not bad_main_ws.ok
            assert bad_main_ws.error == "weapon_set_mismatch"

            # Non-main reservation gem bound to weapon_set=2 reserves 0 on set 1 and 30 on set 2
            groups = [
                {"label": "Spark", "gems": [{"name": "Spark", "level": 9, "enabled": True}]},
                {
                    "label": "SwapAura",
                    "weapon_set": 2,
                    "gems": [{"name": "Arctic Armour", "level": 9, "enabled": True}],
                },
            ]
            set1 = (await server.poe2_pob_set_skills("sk_ws", groups, main_skill_group="Spark")).root
            assert set1.ok
            assert set1.spirit.reserved == 0
            assert set1.spirit.unreserved == 60

            # Switch active weapon set to 2 and re-apply same skills -> Arctic Armour now active, reserves 30!
            raw = server.poe2_pob_export("sk_ws", "xml").root.xml
            root = ET.fromstring(raw)
            root.find("Items").set("useSecondWeaponSet", "true")
            root.find("Items/ItemSet").set("useSecondWeaponSet", "true")
            assert (await server.poe2_pob_load(ET.tostring(root, encoding="unicode"), "sk_ws2")).root.ok
            set2 = (await server.poe2_pob_set_skills("sk_ws2", groups, main_skill_group="Spark")).root
            assert set2.ok
            assert set2.spirit.reserved == 30
            assert set2.spirit.unreserved == 30
        finally:
            await server.bridge.close()

    asyncio.run(exercise())


@requires_runtime
def test_skills_inferred_main_rejects_when_no_active_group_and_allows_empty_clear():
    async def exercise():
        try:
            assert (
                await server.poe2_pob_create(
                    slot="sk_inf", **{"class": "Witch"}, level=65, act=3, gear_template="act_white", weapon_type="wand"
                )
            ).root.ok
            before_xml = server.poe2_pob_export("sk_inf", "xml").root.xml

            # Non-empty groups where the only group is bound to inactive weapon_set=2 and main_skill_group is omitted -> reject!
            inactive_only = (
                await server.poe2_pob_set_skills(
                    "sk_inf",
                    [{"label": "SwapSpark", "weapon_set": 2, "gems": [{"name": "Spark", "level": 9}]}],
                )
            ).root
            assert not inactive_only.ok
            assert inactive_only.error == "weapon_set_mismatch"
            assert server.poe2_pob_export("sk_inf", "xml").root.xml == before_xml

            # Non-empty groups where all groups are disabled and main_skill_group is omitted -> reject!
            disabled_only = (
                await server.poe2_pob_set_skills(
                    "sk_inf",
                    [{"label": "OffSpark", "enabled": False, "gems": [{"name": "Spark", "level": 9}]}],
                )
            ).root
            assert not disabled_only.ok
            assert disabled_only.error == "no_active_main_skill"
            assert server.poe2_pob_export("sk_inf", "xml").root.xml == before_xml

            # Empty list [] is allowed to clear skills cleanly
            cleared = (await server.poe2_pob_set_skills("sk_inf", [])).root
            assert cleared.ok
            assert cleared.spirit.reserved == 0
        finally:
            await server.bridge.close()

    asyncio.run(exercise())


@requires_runtime
def test_legacy_config_direct_inputs_and_placeholders_preserved():
    async def exercise():
        try:
            # Build legacy XML where <Config> holds <Input> and <Placeholder> directly (no <ConfigSet>)
            assert (
                await server.poe2_pob_create(
                    slot="leg_base", **{"class": "Witch"}, level=65, act=3, gear_template="act_white", weapon_type="wand"
                )
            ).root.ok
            raw_xml = server.poe2_pob_export("leg_base", "xml").root.xml
            root = ET.fromstring(raw_xml)
            old_cfg = root.find("Config")
            root.remove(old_cfg)
            legacy_cfg = ET.SubElement(root, "Config")
            ET.SubElement(legacy_cfg, "Input", {"name": "conditionEnemyShocked", "boolean": "true"})
            ET.SubElement(legacy_cfg, "Input", {"name": "enemyIsBoss", "string": "Boss"})
            ET.SubElement(legacy_cfg, "Placeholder", {"name": "enemySpeed", "number": "750"})
            assert (await server.poe2_pob_load(ET.tostring(root, encoding="unicode"), "leg")).root.ok

            # Patching one unrelated field must preserve the legacy direct <Input> and <Placeholder> entries!
            patched = (await server.poe2_pob_set_config("leg", {"power_charges": True})).root
            assert patched.ok
            assert patched.config_summary.inputs.get("conditionEnemyShocked") is True
            assert patched.config_summary.boss == "Boss"
            assert patched.config_summary.inputs.get("usePowerCharges") is True
            out_xml = server.poe2_pob_export("leg", "xml").root.xml
            assert 'name="enemySpeed"' in out_xml
        finally:
            await server.bridge.close()

    asyncio.run(exercise())


@requires_runtime
def test_gear_template_rejects_and_rolls_back_when_pob_drops_invalid_base(monkeypatch):
    async def exercise():
        try:
            assert (
                await server.poe2_pob_create(
                    slot="gt_bad", **{"class": "Witch"}, level=45, act=3, gear_template="act_white", weapon_type="wand"
                )
            ).root.ok
            before_xml = server.poe2_pob_export("gt_bad", "xml").root.xml
            before_stats = server.poe2_pob_stats("gt_bad").root

            # Simulate a typo'd base name in gear_templates.json that PoB2 silently drops on load
            def bad_render(*args, **kwargs):
                return (
                    {"Weapon 1": "Rarity: Normal\nNonexistent Typo Wand\n"},
                    "wand",
                    45,
                )

            monkeypatch.setattr(server, "render_template_items", bad_render)

            # set_gear_template must fail and leave existing slot untouched
            res_set = (await server.poe2_pob_set_gear_template("gt_bad", "act_white", weapon_type="wand")).root
            assert not res_set.ok
            assert res_set.error == "invalid_gear_template"
            assert server.poe2_pob_export("gt_bad", "xml").root.xml == before_xml
            assert server.poe2_pob_stats("gt_bad").root == before_stats

            # poe2_pob_create must also fail and not commit a broken slot
            res_create = (
                await server.poe2_pob_create(
                    slot="gt_bad_new", **{"class": "Witch"}, level=45, act=3, gear_template="act_white"
                )
            ).root
            assert not res_create.ok
            assert res_create.error == "invalid_gear_template"
            assert "gt_bad_new" not in server.slots
        finally:
            await server.bridge.close()

    asyncio.run(exercise())


@requires_runtime
def test_legacy_items_use_second_weapon_set_promoted_without_touching_set1():
    async def exercise():
        try:
            # Build legacy XML: <Items useSecondWeaponSet="true"> with direct <Slot> children (no <ItemSet>)
            assert (
                await server.poe2_pob_create(
                    slot="leg_ws_base", **{"class": "Witch"}, level=45, act=3, gear_template="none"
                )
            ).root.ok
            raw_xml = server.poe2_pob_export("leg_ws_base", "xml").root.xml
            root = ET.fromstring(raw_xml)
            old_items = root.find("Items")
            root.remove(old_items)
            legacy_items = ET.SubElement(root, "Items", {"useSecondWeaponSet": "true"})
            it1 = ET.SubElement(legacy_items, "Item", {"id": "1"})
            it1.text = "\nRarity: Normal\nFrigid Wand\n"
            it2 = ET.SubElement(legacy_items, "Item", {"id": "2"})
            it2.text = "\nRarity: Normal\nShortbow\n"
            ET.SubElement(legacy_items, "Slot", {"name": "Weapon 1", "itemId": "1"})
            ET.SubElement(legacy_items, "Slot", {"name": "Weapon 1 Swap", "itemId": "2"})
            assert (await server.poe2_pob_load(ET.tostring(root, encoding="unicode"), "leg_ws2")).root.ok
            assert server.slots["leg_ws2"].weapon_set == 2

            # Applying gear template must keep set 2 active, replace Weapon 1 Swap only, and preserve Weapon 1 (set 1)
            res = (await server.poe2_pob_set_gear_template("leg_ws2", "act_white", weapon_type="bow")).root
            assert res.ok
            assert server.slots["leg_ws2"].weapon_set == 2
            out_xml = server.poe2_pob_export("leg_ws2", "xml").root.xml
            out_root = ET.fromstring(out_xml)
            item_set = out_root.find("Items/ItemSet")
            assert item_set is not None
            assert item_set.get("useSecondWeaponSet") == "true"
            slots_map = {
                s.get("name"): s.get("itemId")
                for s in item_set.findall("Slot")
                if s.get("itemId") not in (None, "0")
            }
            items_map = {it.get("id"): (it.text or "") for it in out_root.findall("Items/Item")}
            assert "Artillery Bow" in items_map[slots_map["Weapon 1 Swap"]]
            assert "Frigid Wand" in items_map[slots_map["Weapon 1"]]
        finally:
            await server.bridge.close()

    asyncio.run(exercise())


@requires_runtime
def test_tree_version_mismatch_and_imported_non_normal_preservation():
    async def exercise():
        try:
            old_xml = (
                '<PathOfBuilding2>'
                '<Build targetVersion="0_1" level="20" className="Witch" ascendClassName="None">'
                '<PlayerStat stat="Life" value="200"/></Build>'
                '<Tree activeSpec="1"><Spec treeVersion="0_1" classId="1" classInternalId="1" '
                'ascendClassId="0" ascendancyInternalId="" nodes="54447"/></Tree>'
                '</PathOfBuilding2>'
            )
            assert (await server.poe2_pob_load(old_xml, "old")).root.ok
            mismatch = (await server.poe2_pob_set_tree("old", [2254], mode="add")).root
            assert not mismatch.ok
            assert mismatch.error == "tree_data_version_mismatch"

            # Create a real Infernalist build, then inject an ascendancy node, WeaponSet1, and secondary sets
            assert (
                await server.poe2_pob_create(
                    slot="base_imp",
                    **{"class": "Witch"},
                    ascendancy="Infernalist",
                    level=65,
                    act=3,
                    gear_template="act_white",
                    weapon_type="wand",
                )
            ).root.ok
            raw_xml = server.poe2_pob_export("base_imp", "xml").root.xml
            root = ET.fromstring(raw_xml)
            tree_el = root.find("Tree")
            spec_el = tree_el.find("Spec")
            # Add Infernalist ascendancy start node (32699) and a second spec + WeaponSet1
            nodes_list = [n for n in spec_el.get("nodes", "").split(",") if n]
            if "32699" not in nodes_list:
                nodes_list.append("32699")
            spec_el.set("nodes", ",".join(nodes_list))
            ET.SubElement(spec_el, "WeaponSet1", {"nodes": "13769"})
            ET.SubElement(
                tree_el,
                "Spec",
                {
                    "title": "AltSpec",
                    "treeVersion": "0_5",
                    "classId": spec_el.get("classId", "1"),
                    "classInternalId": spec_el.get("classInternalId", "1"),
                    "ascendClassId": spec_el.get("ascendClassId", "1"),
                    "ascendancyInternalId": spec_el.get("ascendancyInternalId", ""),
                    "nodes": "54447",
                },
            )
            ET.SubElement(root.find("Skills"), "SkillSet", {"id": "2", "title": "AltSkills"})
            ET.SubElement(root.find("Items"), "ItemSet", {"id": "2", "title": "AltItems"})
            ET.SubElement(root.find("Config"), "ConfigSet", {"id": "2", "title": "AltConfig"})
            imported_xml = ET.tostring(root, encoding="unicode")

            assert (await server.poe2_pob_load(imported_xml, "imp")).root.ok
            res = (await server.poe2_pob_set_tree("imp", [2254], mode="add")).root
            assert res.ok
            exported_xml = server.poe2_pob_export("imp", "xml").root.xml
            assert "32699" in exported_xml  # Ascendancy start node preserved
            assert "AltSpec" in exported_xml  # Second Spec preserved
            assert "AltSkills" in exported_xml  # Second SkillSet preserved
            assert "AltItems" in exported_xml  # Second ItemSet preserved
            assert "AltConfig" in exported_xml  # Second ConfigSet preserved
            assert "WeaponSet1" in exported_xml  # WeaponSet1 preserved
        finally:
            await server.bridge.close()

    asyncio.run(exercise())


@requires_runtime
def test_worker_crash_retry_and_rollback():
    async def exercise():
        try:
            assert (
                await server.poe2_pob_create(
                    slot="retry", **{"class": "Witch"}, level=65, act=3, gear_template="act_white", weapon_type="wand"
                )
            ).root.ok
            assert server.bridge.process is not None
            old_pid = server.bridge.process.pid
            # Kill worker process; next recalc must transparently restart & succeed from committed XML
            server.bridge.process.kill()
            await server.bridge.process.wait()
            res = (await server.poe2_pob_set_tree("retry", [2254], mode="add")).root
            assert res.ok
            assert server.bridge.process is not None
            assert server.bridge.process.pid != old_pid
        finally:
            await server.bridge.close()

    asyncio.run(exercise())
