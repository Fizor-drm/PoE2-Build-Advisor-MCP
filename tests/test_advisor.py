import asyncio
import base64
import zlib

import pytest

from poe2_advisor.server import poe2_pob_audit, poe2_pob_load, poe2_pob_stats

XML = """<PathOfBuilding2>
<Build level="93" className="Witch" ascendClassName="Blood Mage" mainSocketGroup="1">
  <PlayerStat stat="Life" value="1"/><PlayerStat stat="FullDPS" value="0"/>
  <PlayerStat stat="ChaosResist" value="-10"/><PlayerStat stat="FireResist" value="63"/>
  <PlayerStat stat="PhysicalMaximumHitTaken" value="2500"/>
  <PlayerStat stat="Str" value="50"/><PlayerStat stat="ReqStr" value="70"/>
  <PlayerStat stat="SpiritUnreserved" value="-2"/><PlayerStat stat="TotalEHP" value="inf"/>
  <MinionStat stat="Life" value="5000"/>
</Build>
<Skills activeSkillSet="2"><SkillSet id="1"/><SkillSet id="2">
<Skill removed="true"/><Skill set2="false"><Gem nameSpec="Frostbolt"/></Skill></SkillSet></Skills>
<Config activeConfigSet="2"><ConfigSet id="1"/><ConfigSet id="2">
<Input name="enemyIsBoss" string="Pinnacle"/><Placeholder name="enemyLevel" number="82"/>
</ConfigSet></Config>
<Tree activeSpec="2"><Spec nodes="57513"/><Spec treeVersion="0_5" nodes="56349"/></Tree>
<Items activeItemSet="2"><Item id="7">Rarity: Rare
Boots</Item><ItemSet id="1"/><ItemSet id="2" useSecondWeaponSet="true">
<Slot name="Boots" itemId="7"/></ItemSet></Items></PathOfBuilding2>"""


def load(value, slot):
    return asyncio.run(poe2_pob_load(value, slot)).model_dump(by_alias=True)


def code(data):
    return base64.urlsafe_b64encode(zlib.compress(data)).decode().rstrip("=")


def test_active_sets_and_saved_values():
    summary = load(code(XML.encode()), "a")
    assert summary["class"] == "Witch"
    assert summary["main_skill"] == "Frostbolt"
    assert summary["equipment_slots"] == ["Boots"]
    assert summary["config_summary"]["boss"] == "Pinnacle"
    assert "enemyLevel" not in summary["config_summary"]["inputs"]
    stats = poe2_pob_stats("a").model_dump()
    assert stats["source"] == "pob_saved_stats"
    assert stats["life"] == 1 and stats["full_dps"] == 0
    assert stats["total_ehp"] is None and stats["mana"] is None
    assert stats["max_hit"]["physical"] == 2500
    assert stats["warnings"]


def test_audit_checks_only_active_spec_and_reports_shortfalls():
    load(XML, "audit")
    result = poe2_pob_audit("audit").model_dump()
    assert result["keystones_detected"] == ["Chaos Inoculation"]
    findings = {f["code"]: f for f in result["findings"]}
    assert not {"low_life", "negative_chaos_resistance"} & findings.keys()
    assert findings["fire_resistance_below_cap"]["current"] == 63
    assert findings["fire_resistance_below_cap"]["target"] == 75
    assert {"insufficient_str", "spirit_overreserved", "weapon_set_mismatch"} <= findings.keys()


@pytest.mark.parametrize(
    ("value", "error"),
    [
        ("garbage", "invalid_pob_code"),
        ("<PathOfBuilding/>", "invalid_pob_code"),
        ("<!DOCTYPE x><PathOfBuilding2><Build/></PathOfBuilding2>", "invalid_pob_code"),
        (code(b"x" * (10 * 1024**2 + 1)), "payload_too_large"),
        ("a" * (2 * 1024**2 + 1), "payload_too_large"),
        ("https://poe.ninja/foo", "url_not_allowed"),
        ("https://pobb.in@localhost/x", "url_not_allowed"),
    ],
)
def test_failed_load_preserves_previous_slot(value, error):
    load(XML, "persist")
    failed = load(value, "persist")
    assert failed["error"] == error
    assert {"patch", "league", "source", "hint", "error_detail"} <= failed.keys()
    assert poe2_pob_stats("persist").root.life == 1


def test_unloaded_slot():
    for tool in (poe2_pob_stats, poe2_pob_audit):
        assert tool("absent").root.error == "slot_not_loaded"
