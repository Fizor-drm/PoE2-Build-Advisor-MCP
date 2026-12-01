import asyncio
import base64
import zlib

from poe2_advisor.server import (
    poe2_pob_apply_item,
    poe2_pob_eval_item,
    poe2_pob_export,
    poe2_pob_load,
)


def test_export_includes_committed_slot_in_both_formats():
    xml = '<PathOfBuilding2><Build level="90"/></PathOfBuilding2>'
    asyncio.run(poe2_pob_load(xml, "export"))
    assert poe2_pob_export("export", "xml").root.xml == xml
    code = poe2_pob_export("export").root.code
    assert zlib.decompress(base64.urlsafe_b64decode(code)).decode() == xml


def test_eval_errors_precede_runtime_start(monkeypatch, tmp_path):
    monkeypatch.setenv("POE2_ADVISOR_POB2", str(tmp_path))

    async def exercise():
        await poe2_pob_load("<PathOfBuilding2><Build/></PathOfBuilding2>", "errors")
        for tool in (poe2_pob_eval_item, poe2_pob_apply_item):
            assert (await tool("empty", "boots", "item")).root.error == "slot_not_loaded"
            assert (await tool("errors", "LeftSock", "item")).root.error == "unknown_equip_slot"
            failed = (await tool("errors", "weapon1swap", "item")).root
            assert failed.error == "pob_runtime_missing"
            assert "setup pob2" in failed.hint

    asyncio.run(exercise())
