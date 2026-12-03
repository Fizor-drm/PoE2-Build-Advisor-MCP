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
                "poe2_pob_tree_info",
                "poe2_pob_eval_neighbors",
                "poe2_pob_optimize_start",
                "poe2_pob_optimize_status",
                "poe2_pob_optimize_result",
                "poe2_pob_optimize_cancel",
                "poe2_pob_snapshot",
                "poe2_pob_export_progression",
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
            missing_info = await client.call_tool("poe2_pob_tree_info", {"slot": "empty"})
            assert missing_info.structuredContent["error"] == "slot_not_loaded"
            missing_neighbors = await client.call_tool("poe2_pob_eval_neighbors", {"slot": "empty"})
            assert missing_neighbors.structuredContent["error"] == "slot_not_loaded"
            missing_job = await client.call_tool("poe2_pob_optimize_status", {"job_id": "nonexistent"})
            assert missing_job.structuredContent["error"] == "job_not_found"
            missing_res = await client.call_tool("poe2_pob_optimize_result", {"job_id": "nonexistent"})
            assert missing_res.structuredContent["error"] == "job_not_found"
            missing_cancel = await client.call_tool("poe2_pob_optimize_cancel", {"job_id": "nonexistent"})
            assert missing_cancel.structuredContent["error"] == "job_not_found"
            missing_snap = await client.call_tool("poe2_pob_snapshot", {"slot": "empty", "label": "Lv10"})
            assert missing_snap.structuredContent["error"] == "slot_not_loaded"
            empty_prog = await client.call_tool("poe2_pob_export_progression", {"snapshots": []})
            assert empty_prog.structuredContent["error"] == "invalid_arguments"
            missing_prog = await client.call_tool("poe2_pob_export_progression", {"snapshots": ["snap_missing"]})
            assert missing_prog.structuredContent["error"] == "snapshot_not_found"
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
                info = await client.call_tool("poe2_pob_tree_info", {"slot": "stdio_w"})
                assert info.structuredContent["ok"] is True
                assert info.structuredContent["tree_version"] == "0_5"
                assert len(info.structuredContent["frontier"]) > 0
                neighbors = await client.call_tool(
                    "poe2_pob_eval_neighbors",
                    {"slot": "stdio_w", "objective": "balanced", "limit": 5},
                )
                assert neighbors.structuredContent["ok"] is True
                assert neighbors.structuredContent["ranking_mode"] == "absolute"
                assert neighbors.structuredContent["evaluated_count"] <= 40
                started = await client.call_tool(
                    "poe2_pob_optimize_start",
                    {
                        "slot": "stdio_w",
                        "method": "greedy",
                        "max_evaluations": 3,
                        "constraints": {"check_resistances": False, "check_attributes": False, "check_life_es": False},
                    },
                )
                assert started.structuredContent["ok"] is True
                assert started.structuredContent["evaluation_mode"] == "full_reload"
                job_id = started.structuredContent["job_id"]
                for _ in range(100):
                    st = await client.call_tool("poe2_pob_optimize_status", {"job_id": job_id})
                    if st.structuredContent["state"] in ("done", "cancelled", "failed"):
                        break
                    await asyncio.sleep(0.05)
                res = await client.call_tool("poe2_pob_optimize_result", {"job_id": job_id})
                assert res.structuredContent["ok"] is True
                assert res.structuredContent["optimality"] == "best_of_evaluated"
                assert res.structuredContent["pareto_note"] == "byproduct_of_search"
                snap = await client.call_tool("poe2_pob_snapshot", {"slot": "stdio_w", "label": "Lv10 Start"})
                assert snap.structuredContent["ok"] is True
                assert snap.structuredContent["gear_template"] == "none"
                snap_id = snap.structuredContent["snapshot_id"]
                prog = await client.call_tool("poe2_pob_export_progression", {"snapshots": [snap_id]})
                assert prog.structuredContent["ok"] is True
                assert prog.structuredContent["snapshot_ids"] == [snap_id]
                assert prog.structuredContent["diffs"] == []
                assert prog.structuredContent["snapshots"][0]["code"]

    asyncio.run(exercise())
