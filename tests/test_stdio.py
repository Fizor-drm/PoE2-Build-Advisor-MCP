import asyncio
import os
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from poe2_advisor.runtime import runtime_dir


def test_structured_stdio_session():
    async def exercise():
        env = dict(os.environ)
        server = StdioServerParameters(command=sys.executable, args=["-m", "poe2_advisor.server"], env=env)
        async with stdio_client(server) as (reader, writer), ClientSession(reader, writer) as client:
            await client.initialize()
            tools = (await client.list_tools()).tools
            assert {tool.name for tool in tools} == {
                "poe2_pob_load",
                "poe2_pob_stats",
                "poe2_pob_audit",
                "poe2_pob_eval_item",
                "poe2_pob_apply_item",
                "poe2_pob_export",
                "poe2_trade_search",
                "poe2_price_check",
                "poe2_find_upgrades",
                "poe2_tree_lookup",
                "poe2_pob_create",
                "poe2_pob_set_level",
                "poe2_pob_set_gear_template",
                "poe2_pob_set_config",
                "poe2_pob_set_skills",
                "poe2_pob_set_tree",
            }
            assert all(tool.outputSchema for tool in tools)
            create_tool = next(tool for tool in tools if tool.name == "poe2_pob_create")
            assert "class" in create_tool.inputSchema["properties"]
            assert "class" in create_tool.inputSchema.get("required", [])
            assert "character_class" not in create_tool.inputSchema["properties"]
            missing = await client.call_tool("poe2_pob_audit", {})
            assert missing.structuredContent["error"] == "slot_not_loaded"
            missing_tree = await client.call_tool("poe2_pob_set_tree", {"slot": "empty", "nodes": []})
            assert missing_tree.structuredContent["error"] == "slot_not_loaded"
            xml = '<PathOfBuilding2><Build><PlayerStat stat="Life" value="1234"/></Build></PathOfBuilding2>'
            loaded = await client.call_tool("poe2_pob_load", {"code": xml})
            assert loaded.structuredContent["ok"]
            stats = await client.call_tool("poe2_pob_stats", {})
            assert stats.structuredContent["life"] == 1234
            if (runtime_dir() / "HeadlessWrapper.lua").is_file():
                lookup = await client.call_tool("poe2_tree_lookup", {"query": 2254})
                assert lookup.structuredContent["ok"] is True
                assert any(n["id"] == 2254 for n in lookup.structuredContent["nodes"])
                created = await client.call_tool(
                    "poe2_pob_create",
                    {"slot": "stdio_w", "class": "Witch", "level": 10, "gear_template": "none"},
                )
                assert created.structuredContent["ok"] is True
                assert created.structuredContent["class"] == "Witch"

    asyncio.run(exercise())
