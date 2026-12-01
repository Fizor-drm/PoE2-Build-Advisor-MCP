"""Run against a locally supplied real build; the repository carries no private build data."""

import asyncio
import os
from pathlib import Path

import pytest

from poe2_advisor import server


@pytest.mark.skipif(
    not os.getenv("POE2_ADVISOR_TEST_BUILD"), reason="requires a local PoB2 share code or XML file"
)
def test_real_engine_transaction_and_recovery():
    async def exercise():
        source = Path(os.environ["POE2_ADVISOR_TEST_BUILD"]).read_text(encoding="utf-8-sig")
        slot = "acceptance"
        assert (await server.poe2_pob_load(source, slot)).root.ok
        build = server.slots[slot]
        equip_slot = os.getenv("POE2_ADVISOR_TEST_SLOT", "Boots")
        item = build.equipped_text[equip_slot]
        baseline_xml = server.poe2_pob_export(slot, "xml").root.xml
        try:
            first = (await server.poe2_pob_eval_item(slot, equip_slot, item)).root
            assert first.ok and first.life_delta == 0 and first.total_ehp_delta == 0
            assert server.poe2_pob_export(slot, "xml").root.xml == baseline_xml
            original_pid = server.bridge.process.pid
            server.bridge.process.kill()
            recovered = (await server.poe2_pob_eval_item(slot, equip_slot, item)).root
            assert recovered == first
            assert server.bridge.process.pid != original_pid
            committed = (await server.poe2_pob_apply_item(slot, equip_slot, item)).root
            assert committed.ok and committed.stats.life == server.poe2_pob_stats(slot).root.life
            assert server.poe2_pob_audit(slot).root.source == "pob_recalculated"
            shared = server.poe2_pob_export(slot, "code").root.code
            assert (await server.poe2_pob_load(shared, "reimport")).root.ok
            assert server.poe2_pob_stats("reimport").root.life == committed.stats.life
        finally:
            await server.bridge.close()

    asyncio.run(exercise())
