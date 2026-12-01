import asyncio
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def test_structured_stdio_session():
    async def exercise():
        server = StdioServerParameters(command=sys.executable, args=["-m", "poe2_advisor.server"])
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
            }
            assert all(tool.outputSchema for tool in tools)
            missing = await client.call_tool("poe2_pob_audit", {})
            assert missing.structuredContent["error"] == "slot_not_loaded"
            xml = '<PathOfBuilding2><Build><PlayerStat stat="Life" value="1234"/></Build></PathOfBuilding2>'
            loaded = await client.call_tool("poe2_pob_load", {"code": xml})
            assert loaded.structuredContent["ok"]
            stats = await client.call_tool("poe2_pob_stats", {})
            assert stats.structuredContent["life"] == 1234

    asyncio.run(exercise())
