"""Phase B frontier, optimizer, async job manager, and live runtime tests."""

from __future__ import annotations

import asyncio
import math
import time
from xml.etree import ElementTree as ET

import pytest

from poe2_advisor import server
from poe2_advisor.bridge import BackgroundLockCancelled, Bridge
from poe2_advisor.build import Build, parse_build
from poe2_advisor.builder.editor import apply_tree_xml, build_empty_xml, serialize_xml
from poe2_advisor.builder.index import ClassInfo, GameIndex, NodeInfo
from poe2_advisor.builder.jobs import JobManager, OptimizationJob
from poe2_advisor.builder.optimizer import (
    DEFAULT_MAX_EVALUATIONS,
    DEFAULT_MAX_SECONDS,
    MAX_EVAL_NEIGHBORS_RECALCS,
    ConstraintSpec,
    EvaluatedTree,
    EvaluationBudgetExhausted,
    EvaluationCancelled,
    TreeEvaluator,
    TreeRejectedError,
    assess_constraints,
    compute_tree_gain,
    evaluate_neighbors,
    run_tree_optimization,
)
from poe2_advisor.builder.tree import (
    compute_frontier,
    deterministic_shortest_path,
    extract_spec_state,
)
from poe2_advisor.codec import InputError, decode, parse_xml
from poe2_advisor.runtime import runtime_dir


def _has_runtime() -> bool:
    rt = runtime_dir()
    return (rt / "HeadlessWrapper.lua").is_file()


requires_runtime = pytest.mark.skipif(not _has_runtime(), reason="requires installed PoB2 runtime")


@pytest.fixture(autouse=True)
def _clean_server_state():
    server.slots.clear()
    yield
    asyncio.run(server.jobs.shutdown())
    server.slots.clear()


def _make_synthetic_index(nodes: list[NodeInfo], start_id: int = 1) -> GameIndex:
    cls = ClassInfo(
        id=1,
        integer_id=1,
        name="TestClass",
        start_node_id=start_id,
        base_str=10,
        base_dex=10,
        base_int=20,
        ascendancies=(),
    )
    return GameIndex(
        commit="testcommit",
        target_version="0_5",
        tree_version="0_5",
        max_enemy_level=85,
        classes=(cls,),
        nodes={n.id: n for n in nodes},
        gems=(),
        quest_rewards=(),
        config_vars=frozenset({"resistancePenalty", "enemyIsBoss", "enemyLevel"}),
    )


def _node(
    nid: int,
    name: str,
    conns: tuple[int, ...],
    *,
    raw_type: str = "Normal",
    node_type: str | None = None,
    attr_choice: bool = False,
    asc: str | None = None,
    stats: tuple[str, ...] = (),
) -> NodeInfo:
    if node_type is None:
        if attr_choice:
            node_type = "travel_attribute"
        else:
            node_type = {
                "Normal": "small",
                "Notable": "notable",
                "Keystone": "keystone",
                "Socket": "jewel_socket",
                "Mastery": "mastery",
                "ClassStart": "class_start",
            }[raw_type]
    return NodeInfo(
        id=nid,
        name=name,
        raw_type=raw_type,
        node_type=node_type,
        stats=stats,
        connections=conns,
        attribute_choice=attr_choice,
        ascendancy_name=asc,
        is_multiple_choice_option=False,
    )


def _synthetic_build_from_stats(
    xml_template: str,
    *,
    full_dps: float | None = 100.0,
    total_ehp: float | None = 1000.0,
    life: float | None = 1000.0,
    es: float | None = 0.0,
    movement_mod: float = 1.0,
    fire_res: float | None = 75.0,
    cold_res: float | None = 75.0,
    light_res: float | None = 75.0,
    chaos_res: float | None = 0.0,
    str_val: float | None = 20.0,
    dex_val: float | None = 20.0,
    int_val: float | None = 20.0,
    req_str: float | None = 10.0,
    req_dex: float | None = 10.0,
    req_int: float | None = 10.0,
    main_skill: str | None = "Spark",
    res_penalty: int | None = 0,
    extra_points: int = 0,
    attempts: int = 1,
) -> tuple[Build, dict]:
    root = parse_xml(xml_template)
    header = root.find("Build")
    assert header is not None
    for ps in list(header.findall("PlayerStat")):
        header.remove(ps)

    stat_pairs: dict[str, float | None] = {
        "FullDPS": full_dps,
        "TotalEHP": total_ehp,
        "Life": life,
        "EnergyShield": es,
        "Mana": 200.0,
        "Spirit": 60.0,
        "SpiritUnreserved": 30.0,
        "Armour": 0.0,
        "Evasion": 0.0,
        "EffectiveBlockChance": 0.0,
        "EffectiveMovementSpeedMod": movement_mod,
        "PreEffectiveCritChance": 5.0,
        "CritMultiplier": 1.5,
        "FireResist": fire_res,
        "ColdResist": cold_res,
        "LightningResist": light_res,
        "ChaosResist": chaos_res,
        "PhysicalMaximumHitTaken": life if life is not None else 1000.0,
        "FireMaximumHitTaken": (life if life is not None else 1000.0) * 2,
        "ColdMaximumHitTaken": (life if life is not None else 1000.0) * 2,
        "LightningMaximumHitTaken": (life if life is not None else 1000.0) * 2,
        "ChaosMaximumHitTaken": life if life is not None else 1000.0,
        "Str": str_val,
        "Dex": dex_val,
        "Int": int_val,
        "ReqStr": req_str,
        "ReqDex": req_dex,
        "ReqInt": req_int,
    }
    for k, v in stat_pairs.items():
        if v is not None:
            ET.SubElement(header, "PlayerStat", {"stat": k, "value": str(v)})

    skills = root.find("Skills/SkillSet")
    if skills is not None:
        for child in list(skills.findall("Skill")):
            skills.remove(child)
        if main_skill is not None:
            sk = ET.SubElement(skills, "Skill", {"enabled": "true", "mainActiveSkill": "1"})
            ET.SubElement(sk, "Gem", {"nameSpec": main_skill, "enabled": "true"})

    cfg = root.find("Config/ConfigSet")
    if cfg is not None and res_penalty is not None:
        for inp in list(cfg.findall("Input")):
            if inp.get("name") == "resistancePenalty":
                cfg.remove(inp)
        ET.SubElement(cfg, "Input", {"name": "resistancePenalty", "number": str(res_penalty)})

    xml_out = serialize_xml(root)
    b = parse_build(*decode(xml_out))
    b.source = "pob_recalculated"
    spec_el = root.find("Tree/Spec")
    nodes_csv = spec_el.get("nodes", "") if spec_el is not None else ""
    alloc_count = max(0, len([x for x in nodes_csv.split(",") if x.strip()]) - 1)
    calc = {
        "str": str_val,
        "dex": dex_val,
        "int": int_val,
        "req_str": req_str,
        "req_dex": req_dex,
        "req_int": req_int,
        "extra_points": extra_points,
        "extra_weapon_set_points": 0,
        "_attempts": attempts,
        "counts": {
            "passive_used": alloc_count,
            "ascendancy_used": 0,
            "weapon_set_1_used": 0,
            "weapon_set_2_used": 0,
        },
    }
    b.calc_meta = {k: v for k, v in calc.items() if k != "_attempts"}
    return b, calc


# ---------------------------------------------------------------------------
# 1. Frontier & Priority Lock unit tests
# ---------------------------------------------------------------------------


def test_frontier_4_hops_on_path_small_and_forbidden_types():
    nodes = [
        _node(1, "Start", (2, 10, 20, 30, 40), raw_type="ClassStart"),
        _node(2, "Small 2", (1, 3)),
        _node(3, "Attr 3", (2, 4), attr_choice=True),
        _node(4, "Notable A", (3, 5), raw_type="Notable"),
        _node(5, "Small 5", (4, 6)),
        _node(6, "Notable Far", (5,), raw_type="Notable"),
        _node(10, "Dead Small", (1,)),
        _node(20, "Jewel Socket", (1, 21), raw_type="Socket"),
        _node(21, "Keystone K", (20,), raw_type="Keystone"),
        _node(30, "Mastery Node", (1,), raw_type="Mastery"),
        _node(40, "Asc Notable", (1,), raw_type="Notable", asc="Blood Mage"),
    ]
    idx = _make_synthetic_index(nodes)
    cls = idx.classes[0]

    frontier = compute_frontier(allocated_normal=set(), class_info=cls, index=idx, max_hops=4)
    ids = [c.node_id for c in frontier]

    assert ids == [21, 4, 2]
    assert frontier[0].path == (20, 21)
    assert frontier[0].path_cost == 2
    assert frontier[0].radius_expanded is False
    assert frontier[1].path == (2, 3, 4)
    assert frontier[1].path_cost == 3
    assert frontier[2].path == (2,)
    assert frontier[2].on_path_to == (4,)


def test_frontier_radius_expansion_beyond_4_hops():
    nodes = [
        _node(1, "Start", (2,), raw_type="ClassStart"),
        _node(2, "S2", (1, 3)),
        _node(3, "S3", (2, 4)),
        _node(4, "S4", (3, 5)),
        _node(5, "S5", (4, 6)),
        _node(6, "S6", (5, 7)),
        _node(7, "Notable 6-hop", (6, 8), raw_type="Notable"),
        _node(8, "Notable 7-hop", (7,), raw_type="Notable"),
    ]
    idx = _make_synthetic_index(nodes)
    cls = idx.classes[0]

    frontier = compute_frontier(allocated_normal=set(), class_info=cls, index=idx, max_hops=4)
    ids = [c.node_id for c in frontier]
    assert ids == [7, 2]
    assert frontier[0].path == (2, 3, 4, 5, 6, 7)
    assert frontier[0].path_cost == 6
    assert frontier[0].radius_expanded is True
    assert frontier[1].node_id == 2
    assert frontier[1].radius_expanded is True
    assert frontier[1].on_path_to == (7,)


def test_frontier_equal_length_path_determinism():
    nodes_fwd = [
        _node(1, "Start", (10, 5), raw_type="ClassStart"),
        _node(5, "S5", (1, 30)),
        _node(10, "S10", (1, 20)),
        _node(20, "S20", (10, 100)),
        _node(30, "S30", (5, 100)),
        _node(100, "Target Notable", (20, 30), raw_type="Notable"),
    ]
    nodes_rev = list(reversed(nodes_fwd))
    idx1 = _make_synthetic_index(nodes_fwd)
    idx2 = _make_synthetic_index(nodes_rev)

    f1 = compute_frontier(allocated_normal=set(), class_info=idx1.classes[0], index=idx1, max_hops=4)
    f2 = compute_frontier(allocated_normal=set(), class_info=idx2.classes[0], index=idx2, max_hops=4)
    assert f1 == f2
    assert f1[0].node_id == 100
    assert f1[0].path == (5, 30, 100)
    assert deterministic_shortest_path({1}, 100, 1, idx1) == (5, 30, 100)


def test_frontier_excludes_user_excluded_and_weapon_set_paths():
    nodes = [
        _node(1, "Start", (2, 4, 6), raw_type="ClassStart"),
        _node(2, "S2", (1, 3)),
        _node(3, "Notable A", (2,), raw_type="Notable"),
        _node(4, "WS Node", (1, 5)),
        _node(5, "Notable B", (4,), raw_type="Notable"),
        _node(6, "Ex Node", (1, 7)),
        _node(7, "Notable C", (6,), raw_type="Notable"),
    ]
    idx = _make_synthetic_index(nodes)
    cls = idx.classes[0]

    frontier = compute_frontier(
        allocated_normal=set(),
        class_info=cls,
        index=idx,
        max_hops=4,
        blocked_nodes={4},
        exclude_nodes={6},
    )
    assert [c.node_id for c in frontier] == [3, 2]

    empty = compute_frontier(
        allocated_normal=set(),
        class_info=cls,
        index=idx,
        max_hops=4,
        blocked_nodes={4},
        exclude_nodes={2, 6},
    )
    assert empty == []


def test_bridge_priority_lock_prioritizes_normal_tool_over_background():
    async def exercise():
        b = Bridge()
        events: list[str] = []
        bg_started = asyncio.Event()
        normal_queued = asyncio.Event()

        async def bg_worker():
            async with b.background_lock():
                events.append("bg_step_1_start")
                bg_started.set()
                await normal_queued.wait()
                events.append("bg_step_1_end")
            await asyncio.sleep(0)
            async with b.background_lock(
                on_pause=lambda: events.append("bg_paused"),
                on_resume=lambda: events.append("bg_resumed"),
            ):
                events.append("bg_step_2")

        async def normal_tool():
            await bg_started.wait()
            task_wait = asyncio.create_task(b.lock.acquire())
            await asyncio.sleep(0)
            normal_queued.set()
            await task_wait
            try:
                events.append("normal_tool")
            finally:
                await b.lock.release()

        await asyncio.gather(bg_worker(), normal_tool())
        assert events.index("normal_tool") < events.index("bg_step_2")
        assert "bg_paused" in events
        assert "bg_resumed" in events

    asyncio.run(exercise())


def test_background_lock_cancel_and_timeout_complete_before_normal_holder_releases():
    """Review item 3: cancel and deadline expiry terminate paused waiter WITHOUT waiting for normal holder."""

    async def exercise():
        b = Bridge()
        release_normal = asyncio.Event()
        normal_acquired = asyncio.Event()

        async def normal_holder():
            async with b.lock:
                normal_acquired.set()
                await release_normal.wait()

        holder_task = asyncio.create_task(normal_holder())
        await normal_acquired.wait()

        # Case A: Cancel fires while normal_holder STILL holds lock.
        paused_flag = False
        cancel_ev = asyncio.Event()

        async def waiter_cancel():
            nonlocal paused_flag
            async with b.background_lock(
                on_pause=lambda: _set_true(),
                cancel_event=cancel_ev,
            ):
                raise AssertionError("Should never acquire while normal_holder holds lock")

        def _set_true():
            nonlocal paused_flag
            paused_flag = True

        t_cancel = asyncio.create_task(waiter_cancel())
        await asyncio.sleep(0.02)
        assert paused_flag is True
        assert b.lock.locked() is True
        cancel_ev.set()
        with pytest.raises(BackgroundLockCancelled):
            await asyncio.wait_for(t_cancel, timeout=0.5)
        # Normal holder is STILL holding the lock undisturbed!
        assert b.lock.locked() is True
        assert not holder_task.done()

        # Case B: Deadline expires while normal_holder STILL holds lock.
        async def waiter_timeout():
            async with b.background_lock(deadline=time.monotonic() + 0.05):
                raise AssertionError("Should never acquire before deadline")

        with pytest.raises(TimeoutError):
            await asyncio.wait_for(waiter_timeout(), timeout=0.5)
        # Normal holder is STILL undisturbed and releases cleanly afterward.
        assert b.lock.locked() is True
        release_normal.set()
        await holder_task
        assert b.lock.locked() is False

    asyncio.run(exercise())


# ---------------------------------------------------------------------------
# 2. Scoring, Split Ranking/40-Cap Tests, Lightweight Cache, Constraints, Retries
# ---------------------------------------------------------------------------


def test_gain_per_point_and_zero_baseline_and_act_run_ms_denominator():
    idx = _make_synthetic_index([_node(1, "Start", (), raw_type="ClassStart")])
    xml = serialize_xml(build_empty_xml(index=idx, class_info=idx.classes[0], ascendancy=None, level=20))

    b0, _ = _synthetic_build_from_stats(xml, full_dps=100.0, total_ehp=1000.0, movement_mod=1.0)
    b1, _ = _synthetic_build_from_stats(xml, full_dps=100.0, total_ehp=1000.0, movement_mod=1.03)
    res_ms = compute_tree_gain(b0, b1, "act_run", path_cost=1)
    assert res_ms.ranking_mode == "relative"
    assert math.isclose(res_ms.gain, 0.2 * 0.03, rel_tol=1e-6)

    b_zero, _ = _synthetic_build_from_stats(xml, full_dps=0.0, total_ehp=1000.0, main_skill=None)
    b_ehp, _ = _synthetic_build_from_stats(xml, full_dps=0.0, total_ehp=1200.0, main_skill=None)
    res_abs = compute_tree_gain(b_zero, b_ehp, "balanced", path_cost=2)
    assert res_abs.ranking_mode == "absolute"
    assert res_abs.main_skill_unset is True
    assert math.isclose(res_abs.gain, 0.5 * 200.0, rel_tol=1e-6)
    assert math.isclose(res_abs.gain_per_point, 50.0, rel_tol=1e-6)


def test_eval_neighbors_per_point_discounting():
    """Acceptance #12: focused ranking graph where 1-hop (+6%) beats 3-hop (+12%) per point."""
    nodes = [
        _node(1, "Start", (2, 3, 10), raw_type="ClassStart"),
        _node(2, "Near Notable", (1,), raw_type="Notable"),
        _node(3, "S3", (1, 4)),
        _node(4, "S4", (3, 5)),
        _node(5, "Far 3-Hop Notable", (4,), raw_type="Notable"),
        _node(10, "Attr 10", (1, 11), attr_choice=True),
        _node(11, "Attr Notable", (10,), raw_type="Notable"),
    ]
    idx = _make_synthetic_index(nodes)
    cls = idx.classes[0]
    base_xml = serialize_xml(build_empty_xml(index=idx, class_info=cls, ascendancy=None, level=40))
    spec_state = extract_spec_state(parse_xml(base_xml).find("Tree/Spec"), cls, idx)
    base_build, _ = _synthetic_build_from_stats(base_xml, full_dps=100.0, total_ehp=1000.0, str_val=10, req_str=15)

    async def fake_recalc(cand_xml: str, _timeout: float | None, _max_attempts: int):
        st = extract_spec_state(parse_xml(cand_xml).find("Tree/Spec"), cls, idx)
        dps = 100.0 + (6.0 if 2 in st.normal_nodes else 0.0) + (12.0 if 5 in st.normal_nodes else 0.0)
        str_val = 10.0 + 5.0 * sum(1 for a in st.existing_overrides.values() if a == "str")
        return _synthetic_build_from_stats(
            cand_xml, full_dps=dps, total_ehp=1000.0, str_val=str_val, req_str=15.0
        )

    async def exercise():
        ev = TreeEvaluator(
            base_xml=base_xml,
            class_info=cls,
            spec_state=spec_state,
            index=idx,
            recalc_fn=fake_recalc,
            max_evaluations=MAX_EVAL_NEIGHBORS_RECALCS,
        )
        outcome = await evaluate_neighbors(
            baseline=base_build,
            baseline_normal=set(),
            manual_overrides={},
            class_info=cls,
            spec_state=spec_state,
            index=idx,
            evaluator=ev,
            objective="balanced",
            limit=20,
            max_hops=4,
            passive_available=40,
        )
        by_id = {c.candidate.node_id: c for c in outcome.candidates}
        assert {2, 5, 11}.issubset(by_id)
        assert outcome.candidates[0].candidate.node_id == 2
        assert by_id[2].gain_result.gain < by_id[5].gain_result.gain
        assert by_id[2].gain_result.gain_per_point > by_id[5].gain_result.gain_per_point
        assert by_id[11].evaluated.overrides[10] == ("str", True)
        assert not hasattr(by_id[11].evaluated, "build")
        assert not hasattr(by_id[11].evaluated, "xml")

    asyncio.run(exercise())


def test_eval_neighbors_40_recalc_cap_includes_attr_precalc():
    """Focused cap graph: 25 x 2-pass attribute branches (50 potential recalcs) strictly capped at <= 40."""
    nodes = [_node(1, "Start", tuple(range(100, 125)), raw_type="ClassStart")]
    for i in range(100, 125):
        nodes.append(_node(i, f"Attr {i}", (1, i + 100), attr_choice=True))
        nodes.append(_node(i + 100, f"Attr Notable {i}", (i,), raw_type="Notable"))

    idx = _make_synthetic_index(nodes)
    cls = idx.classes[0]
    base_xml = serialize_xml(build_empty_xml(index=idx, class_info=cls, ascendancy=None, level=40))
    spec_state = extract_spec_state(parse_xml(base_xml).find("Tree/Spec"), cls, idx)
    base_build, _ = _synthetic_build_from_stats(base_xml, full_dps=100.0, total_ehp=1000.0, str_val=10, req_str=15)

    real_calls = 0

    async def fake_recalc(cand_xml: str, _timeout: float | None, _max_attempts: int):
        nonlocal real_calls
        real_calls += 1
        st = extract_spec_state(parse_xml(cand_xml).find("Tree/Spec"), cls, idx)
        str_val = 10.0 + 5.0 * sum(1 for a in st.existing_overrides.values() if a == "str")
        return _synthetic_build_from_stats(
            cand_xml, full_dps=105.0, total_ehp=1000.0, str_val=str_val, req_str=15.0
        )

    async def exercise():
        ev = TreeEvaluator(
            base_xml=base_xml,
            class_info=cls,
            spec_state=spec_state,
            index=idx,
            recalc_fn=fake_recalc,
            max_evaluations=MAX_EVAL_NEIGHBORS_RECALCS,
        )
        outcome = await evaluate_neighbors(
            baseline=base_build,
            baseline_normal=set(),
            manual_overrides={},
            class_info=cls,
            spec_state=spec_state,
            index=idx,
            evaluator=ev,
            objective="balanced",
            limit=40,
            max_hops=4,
            passive_available=40,
        )
        # 20 candidates x 2 passes = 40 recalcs; remaining 5 notables + 25 on-path smalls cut cleanly.
        assert real_calls == MAX_EVAL_NEIGHBORS_RECALCS
        assert outcome.evaluated_count == MAX_EVAL_NEIGHBORS_RECALCS
        assert outcome.candidates_evaluated == 20
        assert outcome.truncated_count > 0
        assert any(s.reason == "evaluation_cap_reached" for s in outcome.skipped)
        # Every returned candidate has fully finalized Pass 2 attribute override ('str', auto=True).
        assert all(c.evaluated.overrides[c.candidate.path[0]] == ("str", True) for c in outcome.candidates)

    asyncio.run(exercise())


def test_same_nodes_different_overrides_retry_counting_timeout_and_cancel_on_cache_hit():
    """Acceptance #18c + retry exact counting (remaining=1 -> max_attempts=1, worker error -> 1 not 2) + cancel on cache hit."""
    nodes = [
        _node(1, "Start", (2, 3, 4), raw_type="ClassStart"),
        _node(2, "Attr Node", (1,), attr_choice=True),
        _node(3, "Error Node", (1,), raw_type="Notable"),
        _node(4, "Last Node", (1,), raw_type="Notable"),
    ]
    idx = _make_synthetic_index(nodes)
    cls = idx.classes[0]
    base_xml = serialize_xml(build_empty_xml(index=idx, class_info=cls, ascendancy=None, level=10))
    spec_state = extract_spec_state(parse_xml(base_xml).find("Tree/Spec"), cls, idx)

    observed: list[tuple[float | None, int]] = []
    call_idx = 0

    async def fake_recalc(cand_xml: str, timeout_rem: float | None, max_attempts: int):
        nonlocal call_idx
        call_idx += 1
        observed.append((timeout_rem, max_attempts))
        st = extract_spec_state(parse_xml(cand_xml).find("Tree/Spec"), cls, idx)
        if 3 in st.normal_nodes:
            # Worker returned an error on attempt 1 (no restart retry -> _attempts = 1, NOT 2!).
            err = InputError("pob_calc_failed", "worker error", "retry")
            setattr(err, "_attempts", 1)
            raise err
        attr = st.existing_overrides.get(2, "int")
        life = 1010.0 if attr == "str" else 1000.0
        # Call 2 simulates a real retry (attempts=2).
        return _synthetic_build_from_stats(
            cand_xml,
            life=life,
            total_ehp=life,
            str_val=15.0 if attr == "str" else 10.0,
            dex_val=15.0 if attr == "dex" else 10.0,
            int_val=25.0 if attr == "int" else 20.0,
            attempts=2 if call_idx == 2 else 1,
        )

    async def exercise():
        cancelled = False
        ev = TreeEvaluator(
            base_xml=base_xml,
            class_info=cls,
            spec_state=spec_state,
            index=idx,
            recalc_fn=fake_recalc,
            max_evaluations=5,
            max_seconds=5.0,
            cancel_check=lambda: cancelled,
        )
        r_str = await ev.evaluate({2}, {2: "str"})  # +1 (total 1)
        r_dex = await ev.evaluate({2}, {2: "dex"})  # +2 retry (total 3)
        r_str_again = await ev.evaluate({2}, {2: "str"})  # cache hit

        assert r_str.cache_key != r_dex.cache_key
        assert r_str.stats.life == 1010.0
        assert r_dex.stats.life == 1000.0
        assert r_str_again.stats.life == 1010.0
        assert ev.real_evaluations == 3
        assert ev.cache_hits == 1

        # Worker error on node 3 counts as 1 attempt (NOT 2), bringing total to 4!
        with pytest.raises(TreeRejectedError):
            await ev.evaluate({3}, {})
        assert ev.real_evaluations == 4

        # Now remaining_evals == 1 -> evaluator MUST pass max_attempts=1 so Bridge does not retry over cap!
        await ev.evaluate({4}, {})
        assert observed[-1][1] == 1
        assert ev.real_evaluations == 5
        now_m = time.monotonic()
        assert all(d is not None and d > now_m - 1.0 and d <= ev.started_at + 5.01 for d, _ in observed)

        # Cancel MUST stop immediately even on cache hit!
        cancelled = True
        with pytest.raises(EvaluationCancelled):
            await ev.evaluate({2}, {2: "str"})

        # Deadline expiry MUST stop cleanly even on cache hit!
        cancelled = False
        ev.started_at = time.monotonic() - 10.0
        with pytest.raises(EvaluationBudgetExhausted) as exc_info:
            await ev.evaluate({2}, {2: "str"})
        assert exc_info.value.reason == "max_seconds"

    asyncio.run(exercise())


def test_constraints_no_linear_res_math_and_none_fails_hard_check():
    """Review item 2: resistances checked strictly against measured PoB stats; None is NEVER satisfied."""
    idx = _make_synthetic_index([_node(1, "Start", (), raw_type="ClassStart")])
    xml = serialize_xml(build_empty_xml(index=idx, class_info=idx.classes[0], ascendancy=None, level=10))

    # Even with assumed_penalty=0 and pob resistancePenalty=-60, measured 50% FireResist MUST fail (< 75);
    # NO linear +60 addition that could falsely pass under non-linear modifiers like 50% less Resistance!
    b_low, c_low = _synthetic_build_from_stats(xml, fire_res=50.0, cold_res=75.0, light_res=75.0, res_penalty=-60)
    spec = ConstraintSpec(
        check_resistances=True,
        elemental_res_cap=75.0,
        assumed_penalty=0.0,
        check_attributes=True,
        check_life_es=False,
    )
    a_low = assess_constraints(b_low, frozenset(), c_low, spec)
    assert a_low.hard_satisfied is False
    assert "fire_resistance_below_cap" in a_low.violations
    assert math.isclose(a_low.deficits["fire_res"], 25.0)

    # Missing (None) resistance, attribute, or life MUST fail hard check.
    b_none, c_none = _synthetic_build_from_stats(
        xml, fire_res=None, str_val=None, life=None, res_penalty=0
    )
    spec_strict = ConstraintSpec(
        check_resistances=True,
        check_attributes=True,
        check_life_es=True,
        min_life=500.0,
    )
    a_none = assess_constraints(b_none, frozenset(), c_none, spec_strict)
    assert a_none.hard_satisfied is False
    assert "fire_resistance_unavailable" in a_none.violations
    assert "str_unavailable" in a_none.violations
    assert "life_unavailable" in a_none.violations


def test_soft_to_hard_repair_forced_keystone_beam_dedup_reproducibility_and_pareto():
    nodes = [
        _node(1, "Start", (2, 4, 5, 6), raw_type="ClassStart"),
        _node(2, "Attr Travel", (1, 3), attr_choice=True),
        _node(3, "Flame Ward", (2, 4), raw_type="Notable", stats=("+25% to Fire Resistance",)),
        _node(4, "Glass Cannon", (1, 3, 5), raw_type="Notable", stats=("30% increased Damage",)),
        _node(5, "Iron Bastion", (1, 4), raw_type="Notable", stats=("30% increased Maximum Life",)),
        _node(6, "Iron Keystone", (1,), raw_type="Keystone", stats=("Keystone effect",)),
    ]
    idx = _make_synthetic_index(nodes)
    cls = idx.classes[0]
    base_xml = serialize_xml(build_empty_xml(index=idx, class_info=cls, ascendancy=None, level=20))
    spec_state = extract_spec_state(parse_xml(base_xml).find("Tree/Spec"), cls, idx)

    async def fake_recalc(cand_xml: str, _timeout: float | None, _max_attempts: int):
        st = extract_spec_state(parse_xml(cand_xml).find("Tree/Spec"), cls, idx)
        n = st.normal_nodes
        dps = 100.0 + (30.0 if 4 in n else 0.0) - (2.0 if 6 in n else 0.0)
        ehp = 1000.0 + (300.0 if 5 in n else 0.0)
        fire = 55.0 + (25.0 if 3 in n else 0.0)
        str_val = 10.0 + 5.0 * sum(1 for a in st.existing_overrides.values() if a == "str")
        return _synthetic_build_from_stats(
            cand_xml,
            full_dps=dps,
            total_ehp=ehp,
            life=ehp,
            fire_res=min(75.0, fire),
            str_val=str_val,
            req_str=15.0,
        )

    async def run_once(method: str, require_ks: bool, budget: int):
        ev = TreeEvaluator(
            base_xml=base_xml,
            class_info=cls,
            spec_state=spec_state,
            index=idx,
            recalc_fn=fake_recalc,
            max_evaluations=50,
        )
        seed_ev = await ev.evaluate(set(), {})
        spec = ConstraintSpec(
            require_nodes=frozenset({6}) if require_ks else frozenset(),
            check_resistances=True,
            elemental_res_cap=75.0,
            elemental_res_explicit=True,
            check_attributes=True,
            check_life_es=False,
        )
        return await run_tree_optimization(
            seed_evaluated=seed_ev,
            manual_overrides={},
            class_info=cls,
            spec_state=spec_state,
            index=idx,
            evaluator=ev,
            constraint_spec=spec,
            objective="balanced",
            method=method,  # type: ignore[arg-type]
            beam_width=3,
            max_hops=4,
            passive_available=budget,
            include_keystone_branch=True,
        )

    async def exercise():
        out1 = await run_once("beam", require_ks=True, budget=4)
        out2 = await run_once("beam", require_ks=True, budget=4)
        assert out1.hard_satisfied is True
        assert {2, 3, 6}.issubset(out1.best_state.evaluated.normal_nodes)
        assert out1.best_state.evaluated.overrides[2] == ("str", True)
        assert out1.best_state.cache_key == out2.best_state.cache_key
        assert out1.evaluated_count == out2.evaluated_count
        assert [p.cache_key for p in out1.pareto] == [p.cache_key for p in out2.pareto]
        assert out1.cache_hits > 0
        assert 1 <= len(out1.pareto) <= 3
        pareto_sets = [set(p.evaluated.normal_nodes) for p in out1.pareto]
        assert {2, 3, 4, 6} in pareto_sets and {2, 3, 5, 6} in pareto_sets

        unsat = await run_once("greedy", require_ks=False, budget=1)
        assert unsat.hard_satisfied is False
        assert "fire_res" in unsat.best_state.assessment.deficits

    asyncio.run(exercise())


def test_optimize_start_validation_review_items_1_4_5_6(monkeypatch):
    """Review items 1, 4, 5, 6: seed∩exclude, beam_width=1+ks, seed 2-pass budget/cancel terminal, imported ExtraPoints."""
    nodes = [
        _node(1, "Start", (2, 3), raw_type="ClassStart"),
        _node(2, "Attr 2", (1, 4), attr_choice=True),
        _node(3, "Small 3", (1,)),
        _node(4, "Notable 4", (2,), raw_type="Notable"),
    ]
    idx = _make_synthetic_index(nodes)
    cls = idx.classes[0]
    root = build_empty_xml(index=idx, class_info=cls, ascendancy=None, level=2)  # level 2 => 1 base pt!
    apply_tree_xml(
        root,
        class_info=cls,
        normal_nodes={2, 3},  # 2 points allocated (needs extra_points >= 1!)
        preserved_non_normal=[],
        overrides={2: ("int", True)},
        index=idx,
    )
    xml_2pts = serialize_xml(root)

    async def fake_get_index():
        return idx

    monkeypatch.setattr(server, "_get_index", fake_get_index)

    async def exercise():
        # Item 6: beam_width=1 + include_keystone_branch=True rejected synchronously.
        b_recalc, _ = _synthetic_build_from_stats(xml_2pts, extra_points=2)
        b_recalc.resolved_overrides = {2: ("int", True)}
        server.slots["s1"] = b_recalc
        bad_beam = (
            await server.poe2_pob_optimize_start(
                slot="s1",
                method="beam",
                beam_width=1,
                include_keystone_branch=True,
            )
        ).root
        assert not bad_beam.ok
        assert bad_beam.error == "invalid_arguments"

        # Item 1a: current slot tree allocates node 2 -> exclude_nodes=[2] MUST be rejected!
        bad_excl_cur = (
            await server.poe2_pob_optimize_start(
                slot="s1",
                constraints={"exclude_nodes": [2]},
            )
        ).root
        assert not bad_excl_cur.ok
        assert bad_excl_cur.error == "invalid_constraints"

        # Item 1b: explicit seed_tree=[3] with exclude_nodes=[3] MUST be rejected!
        bad_excl_seed = (
            await server.poe2_pob_optimize_start(
                slot="s1",
                seed_tree=[3],
                constraints={"exclude_nodes": [3]},
            )
        ).root
        assert not bad_excl_seed.ok
        assert bad_excl_seed.error == "invalid_constraints"

        # Item 4: Seed 2-pass attribute resolution hitting max_evaluations=1 -> terminal 'failed',
        # NO provisional Pass 1 returned as verified best, and optimize_result does NOT return job_not_finished!
        async def fake_recalc_2pass(cand_xml, _idx, **kwargs):
            st = extract_spec_state(parse_xml(cand_xml).find("Tree/Spec"), cls, idx)
            str_val = 10.0 + 5.0 * sum(1 for a in st.existing_overrides.values() if a == "str")
            return _synthetic_build_from_stats(
                cand_xml, str_val=str_val, req_str=15.0, extra_points=2, res_penalty=0
            )

        monkeypatch.setattr(server, "_recalc_candidate_locked", fake_recalc_2pass)
        started_1 = (
            await server.poe2_pob_optimize_start(
                slot="s1",
                seed_tree=[2],
                max_evaluations=1,
                constraints={"check_resistances": False, "check_attributes": False, "check_life_es": False},
            )
        ).root
        assert started_1.ok
        job1 = server.jobs.get(started_1.job_id)
        await asyncio.wait_for(job1.done_event.wait(), timeout=2.0)
        assert job1.state == "failed"
        res1 = (await server.poe2_pob_optimize_result(started_1.job_id)).root
        assert not res1.ok
        assert res1.error == "seed_evaluation_incomplete"
        assert res1.error != "job_not_finished"

        # Item 5: Imported build (source="pob_saved_stats", calc_meta={}) allocates 2 pts at level 2 (1 base pt)
        # because it has +2 ExtraPoints from gear/quest -> must NOT be rejected before live recalc!
        imported = parse_build(*decode(xml_2pts))
        assert imported.source == "pob_saved_stats"
        assert imported.calc_meta == {}
        server.slots["imp"] = imported

        started_imp = (
            await server.poe2_pob_optimize_start(
                slot="imp",
                max_evaluations=5,
                constraints={"check_resistances": False, "check_attributes": False, "check_life_es": False},
            )
        ).root
        assert started_imp.ok
        job_imp = server.jobs.get(started_imp.job_id)
        await asyncio.wait_for(job_imp.done_event.wait(), timeout=2.0)
        assert job_imp.state == "done"
        res_imp = (await server.poe2_pob_optimize_result(started_imp.job_id)).root
        assert res_imp.ok
        assert res_imp.best_tree.points.passive.available == 3  # (level 2 - 1) + extra_points 2

    asyncio.run(exercise())


def test_bridge_recalc_absolute_deadline_prevents_retry_and_releases_normal_lock():
    """Verify monotonic absolute deadline stops Bridge.recalc after attempt 0 (no 2nd send) and releases lock."""

    async def exercise():
        b = Bridge()
        send_count = 0

        async def fake_start():
            b.process = object()  # type: ignore[assignment]

        async def fake_close():
            b.process = None

        async def slow_send(**req):
            nonlocal send_count
            send_count += 1
            await asyncio.sleep(0.5)
            return {"ok": True, "xml": req["xml"], "calc": {}}

        b._start = fake_start  # type: ignore[method-assign]
        b.close = fake_close  # type: ignore[method-assign]
        b._send = slow_send  # type: ignore[method-assign]

        bg_entered = asyncio.Event()
        normal_acquired = False

        async def bg_recalc():
            deadline = time.monotonic() + 0.08
            async with b.background_lock(deadline=deadline):
                bg_entered.set()
                with pytest.raises(InputError) as exc_info:
                    await b.recalc("<xml/>", timeout=5.0, max_attempts=2, deadline=deadline)
                assert exc_info.value.code == "pob_calc_timeout"
                assert getattr(exc_info.value, "_attempts", None) == 1

        async def normal_caller():
            nonlocal normal_acquired
            await bg_entered.wait()
            async with b.lock:
                normal_acquired = True

        await asyncio.wait_for(asyncio.gather(bg_recalc(), normal_caller()), timeout=1.0)
        assert send_count == 1, f"Expected no retry past absolute deadline, got {send_count} sends"
        assert normal_acquired is True
        assert b.lock.locked() is False

    asyncio.run(exercise())


def test_job_manager_single_concurrency_and_cancellation():
    async def exercise():
        jm = JobManager()
        gate = asyncio.Event()

        async def slow_job(job: OptimizationJob):
            while not job.cancel_requested:
                await asyncio.sleep(0.01)
                gate.set()
            raise asyncio.CancelledError()

        j1 = OptimizationJob(
            job_id="opt-1",
            slot="main",
            method="greedy",
            objective="balanced",
            beam_width=5,
            max_evaluations=DEFAULT_MAX_EVALUATIONS,
            max_seconds=DEFAULT_MAX_SECONDS,
            max_hops=4,
            gear_template="act_white",
        )
        jm.start(j1, slow_job(j1))
        await gate.wait()

        with pytest.raises(InputError) as exc_info:
            jm.ensure_no_active_job()
        assert exc_info.value.code == "job_already_running"
        assert exc_info.value.context == "opt-1"

        cancelled = await jm.cancel("opt-1", wait_timeout=2.0)
        assert cancelled.state == "cancelled"
        assert cancelled.cancel_event.is_set()
        jm.ensure_no_active_job()

    asyncio.run(exercise())


# ---------------------------------------------------------------------------
# 3. Live PoB2 Runtime Integration Tests (§9 #11–18c)
# ---------------------------------------------------------------------------


@requires_runtime
def test_live_witch_tree_info_eval_neighbors_and_radius_expansion():
    """Verify lead's Windows reference case (Witch Lv65 Act3 wand, Spark9 + Arctic Armour9, Pure Energy 2254)."""

    async def exercise():
        try:
            created = (
                await server.poe2_pob_create(
                    slot="w65",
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
                    slot="w65",
                    skill_groups=[
                        {"label": "Spark", "gems": [{"name": "Spark", "level": 9}]},
                        {"label": "Aura", "gems": [{"name": "Arctic Armour", "level": 9}]},
                    ],
                    main_skill_group="Spark",
                )
            ).root
            assert skilled.ok
            xml_before = server.slots["w65"].xml
            ehp_before = server.slots["w65"].stats.total_ehp
            es_before = server.slots["w65"].stats.energy_shield

            info4 = (await server.poe2_pob_tree_info(slot="w65")).root
            assert info4.ok
            assert info4.max_hops == 4
            assert len(info4.frontier) > 0
            assert all(f.type != "jewel_socket" for f in info4.frontier)
            assert any(f.type in ("notable", "keystone") for f in info4.frontier)

            info1 = (await server.poe2_pob_tree_info(slot="w65", max_hops=1)).root
            assert info1.ok
            assert info1.radius_expanded is True
            assert any(f.radius_expanded and f.type in ("notable", "keystone") for f in info1.frontier)

            neighbors = (
                await server.poe2_pob_eval_neighbors(
                    slot="w65",
                    objective="balanced",
                    limit=40,
                    max_hops=5,
                )
            ).root
            assert neighbors.ok
            assert neighbors.evaluated_count <= MAX_EVAL_NEIGHBORS_RECALCS
            assert neighbors.ranking_mode == "relative"
            pure = next((c for c in neighbors.candidates if c.node_id == 2254), None)
            assert pure is not None, "Pure Energy (2254) should be evaluated at max_hops=5"
            assert pure.path == [44871, 30346, 29695, 43736, 2254]
            assert pure.path_cost == 5
            assert math.isclose(pure.full_dps_delta or 0.0, 0.0, abs_tol=1e-4)
            assert math.isclose(pure.total_ehp_delta or 0.0, 121.2037573352, abs_tol=0.05)
            assert math.isclose(pure.es_delta or 0.0, 142.0, abs_tol=1e-4)

            assert server.slots["w65"].xml == xml_before
            assert server.slots["w65"].stats.total_ehp == ehp_before
            assert server.slots["w65"].stats.energy_shield == es_before
        finally:
            await server.bridge.close()

    asyncio.run(exercise())


@requires_runtime
def test_live_optimize_isolation_normal_tool_priority_concurrency_and_cancel():
    """Verify #15, #18, #18a on live PoB2 runtime: immediate start, isolation, 1-job limit, normal priority, cancel."""

    async def exercise():
        try:
            created = (
                await server.poe2_pob_create(
                    slot="opt_w",
                    **{"class": "Witch"},
                    level=25,
                    act=2,
                    gear_template="act_white",
                    weapon_type="wand",
                )
            ).root
            assert created.ok
            skilled = (
                await server.poe2_pob_set_skills(
                    slot="opt_w",
                    skill_groups=[{"label": "Spark", "gems": [{"name": "Spark", "level": 5}]}],
                    main_skill_group="Spark",
                )
            ).root
            assert skilled.ok

            t0 = time.monotonic()
            started = (
                await server.poe2_pob_optimize_start(
                    slot="opt_w",
                    objective="balanced",
                    method="greedy",
                    max_evaluations=8,
                    constraints={
                        "check_resistances": False,
                        "check_attributes": False,
                        "check_life_es": False,
                    },
                )
            ).root
            start_elapsed = time.monotonic() - t0
            assert started.ok
            assert started.evaluation_mode == "full_reload"
            assert start_elapsed < 1.0, f"optimize_start should return immediately (took {start_elapsed:.2f}s)"
            job_id = started.job_id

            second = (
                await server.poe2_pob_optimize_start(
                    slot="opt_w",
                    method="greedy",
                    max_evaluations=2,
                )
            ).root
            assert not second.ok
            assert second.error == "job_already_running"
            assert second.context == job_id

            early_res = (await server.poe2_pob_optimize_result(job_id)).root
            if server.jobs.get(job_id).is_active:
                assert not early_res.ok
                assert early_res.error == "job_not_finished"

            cfg_upd = (await server.poe2_pob_set_config(slot="opt_w", config={"shocked": True})).root
            assert cfg_upd.ok
            assert cfg_upd.config_summary.inputs.get("conditionEnemyShocked") is True
            slot_xml_after_normal_edit = server.slots["opt_w"].xml

            for _ in range(300):
                st = server.poe2_pob_optimize_status(job_id).root
                assert st.ok
                if st.state in ("done", "cancelled", "failed"):
                    break
                await asyncio.sleep(0.05)

            result = (await server.poe2_pob_optimize_result(job_id)).root
            assert result.ok, f"Expected ok result, got {result}"
            assert result.optimality == "best_of_evaluated"
            assert result.pareto_note == "byproduct_of_search"
            assert result.evaluation_mode == "full_reload"
            assert 1 <= result.evaluated_count <= 8
            assert result.config_summary.inputs.get("conditionEnemyShocked") is not True
            assert server.slots["opt_w"].xml == slot_xml_after_normal_edit

            applied = (
                await server.poe2_pob_set_tree(
                    slot="opt_w",
                    nodes=result.best_tree.nodes,
                    mode="replace",
                )
            ).root
            assert applied.ok

            started2 = (
                await server.poe2_pob_optimize_start(
                    slot="opt_w",
                    method="beam",
                    beam_width=3,
                    max_evaluations=30,
                    constraints={
                        "check_resistances": False,
                        "check_attributes": False,
                        "check_life_es": False,
                    },
                )
            ).root
            assert started2.ok
            await asyncio.sleep(0.2)
            cancelled = (await server.poe2_pob_optimize_cancel(started2.job_id)).root
            assert cancelled.ok
            assert cancelled.state in ("cancelled", "done")
            res2 = (await server.poe2_pob_optimize_result(started2.job_id)).root
            assert res2.ok
            assert res2.optimality == "best_of_evaluated"
            if cancelled.state == "cancelled":
                assert res2.truncated is True
                assert res2.truncation_reason == "cancelled"
        finally:
            await server.jobs.shutdown()
            await server.bridge.close()

    asyncio.run(exercise())


@requires_runtime
def test_live_same_nodes_different_overrides_real_pob():
    """Verify #18c against real PoB2 runtime: same nodes with str vs dex override on 56216."""

    async def exercise():
        try:
            created = (
                await server.poe2_pob_create(
                    slot="ov_w",
                    **{"class": "Witch"},
                    level=65,
                    act=3,
                    gear_template="act_white",
                    weapon_type="wand",
                )
            ).root
            assert created.ok
            added = (
                await server.poe2_pob_set_tree(
                    slot="ov_w",
                    nodes=[2254, 56216],
                    mode="add",
                    node_overrides={"56216": "str"},
                )
            ).root
            assert added.ok

            idx = await server._get_index()
            build = server.slots["ov_w"]
            root = parse_xml(build.xml)
            cls_info = server._resolve_build_class(root, build, idx)
            state = extract_spec_state(root.find("Tree/Spec"), cls_info, idx)

            async def real_recalc(cand_xml: str, deadline: float | None, max_attempts: int):
                async with server.bridge.lock:
                    return await server._recalc_candidate_locked(
                        cand_xml, idx, base_build=build, deadline=deadline, max_attempts=max_attempts
                    )

            ev = TreeEvaluator(
                base_xml=build.xml,
                class_info=cls_info,
                spec_state=state,
                index=idx,
                recalc_fn=real_recalc,
                max_evaluations=5,
            )
            r_str = await ev.evaluate(state.normal_nodes, {56216: "str"})
            r_dex = await ev.evaluate(state.normal_nodes, {56216: "dex"})
            assert r_str.cache_key != r_dex.cache_key
            assert r_str.attrs["str"] == r_dex.attrs["str"] + 5.0
            assert r_dex.attrs["dex"] == r_str.attrs["dex"] + 5.0
            assert ev.real_evaluations == 2
        finally:
            await server.bridge.close()

    asyncio.run(exercise())
