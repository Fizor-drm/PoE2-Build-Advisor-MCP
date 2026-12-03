import asyncio
import copy
import inspect
import re
import sys
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal
from xml.etree import ElementTree as ET

from mcp.server.fastmcp import FastMCP
from pydantic import Field, FiniteFloat

from .advisor import (
    PriceSummary,
    SearchResult,
    Upgrades,
    assess,
    candidate_filters,
    market_summary,
    matches_kept,
)
from .audit import audit
from .bridge import BackgroundLockCancelled, Bridge
from .build import Build, active, parse_build
from .builder import (
    DEFAULT_BEAM_WIDTH,
    DEFAULT_MAX_EVALUATIONS,
    DEFAULT_MAX_HOPS,
    DEFAULT_MAX_SECONDS,
    EVALUATION_MODE,
    MAX_EVAL_NEIGHBORS_RECALCS,
    MAX_LABEL_LENGTH,
    MAX_SNAPSHOTS,
    AttrName,
    ClassInfo,
    EvaluatedTree,
    EvaluationBudgetExhausted,
    EvaluationCancelled,
    GameIndex,
    GearTemplateName,
    JobManager,
    OptimizationJob,
    OptimizeMethod,
    SnapshotStore,
    SpecTreeState,
    TreeEvaluator,
    TreeObjective,
    TreeRejectedError,
    apply_config_xml,
    apply_gear_xml,
    apply_quest_and_spirit_config,
    apply_skills_xml,
    apply_tree_op,
    apply_tree_xml,
    build_constraint_spec,
    build_empty_xml,
    capture_build_snapshot,
    compute_frontier,
    default_campaign_penalty,
    diff_snapshots,
    encode_pob_code,
    ensure_pinned_enemy_level_xml,
    evaluate_neighbors,
    extract_spec_state,
    make_tree_cache_key,
    render_template_items,
    resolve_auto_overrides,
    run_tree_optimization,
    select_level_band,
    serialize_xml,
    snapshot_to_created_result,
    snapshot_to_progression_entry,
    validate_node_overrides,
    verify_gear_template_applied,
)
from .codec import MAX_CODE, MAX_XML, InputError, decode, parse_xml, too_large
from .fetcher import fetch
from .items import differences, normalize
from .market import Filter, Objective, base_name, price_guard, search, weapon_category
from .results import (
    AllocatedNodeEntry,
    Applied,
    Audited,
    BudgetOverrides,
    ConfigUpdated,
    Created,
    Evaluated,
    Exported,
    Failure,
    FrontierCandidateSummary,
    GearTemplateApplied,
    KeystoneEntry,
    LevelUpdated,
    Loaded,
    MainSkillInfo,
    Measured,
    NeighborCandidateResult,
    NeighborsEvaluated,
    NodeOverrideEntry,
    OptimizeCancelled,
    OptimizeConstraintsInput,
    OptimizedTree,
    OptimizeResult,
    OptimizeResultOutput,
    OptimizeStarted,
    OptimizeStatus,
    OptimizeUnsatisfiable,
    ParetoEntry,
    PathSummaryEntry,
    PointBudget,
    PointBudgets,
    ProgressionExported,
    SkillGroupInput,
    SkillsUpdated,
    SkippedNeighbor,
    SnapshotCreated,
    SpiritSummary,
    ToolResult,
    TreeInfoResult,
    TreeLookupResult,
    TreeNodeSummary,
    TreeUpdated,
)
from .runtime import COMMIT, runtime_dir, setup_cli
from .settings import read_settings

bridge = Bridge()
jobs = JobManager()


@asynccontextmanager
async def lifespan(_server):
    try:
        yield {}
    finally:
        await jobs.shutdown()
        await bridge.close()
        snapshot_store.clear()


mcp = FastMCP("poe2-advisor", lifespan=lifespan)
settings = read_settings()
slots: dict[str, Build] = {}
snapshot_store = SnapshotStore(max_snapshots=MAX_SNAPSHOTS)
_index_cache: tuple[Path, GameIndex] | None = None


def metadata(source: str) -> dict[str, str]:
    return {"patch": settings.patch, "league": settings.league, "source": source}


def failure(exc: InputError) -> Failure:
    return Failure(
        **metadata("poe2_advisor"),
        error=exc.code,
        error_detail=str(exc),
        hint=exc.hint,
        context=exc.context,
    )


PINNED_PATCH = "0.5.5"
PINNED_TREE_VERSION = "0_5"


def _detect_runtime_commit(rt: Path) -> str:
    marker = rt / "advisor-runtime.txt"
    if marker.is_file():
        value = marker.read_text(encoding="ascii", errors="ignore").strip()
        if value:
            return value
    # Check git checkout metadata (either runtime dir or its parent checkout root).
    for base in (rt, rt.parent):
        head = base / ".git" / "HEAD"
        if head.is_file():
            content = head.read_text(encoding="ascii", errors="ignore").strip()
            if content.startswith("ref:"):
                ref_path = base / ".git" / content.removeprefix("ref:").strip()
                if ref_path.is_file():
                    sha = ref_path.read_text(encoding="ascii", errors="ignore").strip()
                    if sha:
                        return sha
            elif content:
                return content
    return "unverified"


def _validate_runtime_and_patch(rt: Path, tree_version: str | None = None) -> str:
    if settings.patch != PINNED_PATCH:
        raise InputError(
            "tree_data_version_mismatch",
            f"Configured patch {settings.patch!r} does not match pinned PoB2 data patch {PINNED_PATCH!r}.",
            f"Use patch {PINNED_PATCH} or update PoB2 data bindings for this patch.",
        )
    if not rt.is_dir() or not (rt / "HeadlessWrapper.lua").is_file():
        raise InputError(
            "pob_runtime_missing", "PoB2 runtime is not installed.", "Run: poe2-advisor setup pob2"
        )
    commit = _detect_runtime_commit(rt)
    if commit != COMMIT:
        raise InputError(
            "tree_data_version_mismatch",
            f"PoB2 runtime commit {commit!r} does not match pinned commit {COMMIT!r}.",
            "Install the pinned PoB2 runtime via: poe2-advisor setup pob2",
        )
    if tree_version is not None and tree_version != PINNED_TREE_VERSION:
        raise InputError(
            "tree_data_version_mismatch",
            f"PoB2 runtime tree version {tree_version!r} does not match pinned tree version {PINNED_TREE_VERSION!r}.",
            f"Install the pinned PoB2 runtime providing tree version {PINNED_TREE_VERSION}.",
        )
    return commit


async def _get_index_locked() -> GameIndex:
    global _index_cache
    rt = runtime_dir()
    commit = _validate_runtime_and_patch(rt)
    if _index_cache is not None and _index_cache[0] == rt:
        _validate_runtime_and_patch(rt, _index_cache[1].tree_version)
        return _index_cache[1]
    raw = await bridge.index(settings.calc_timeout)
    idx = GameIndex.from_raw(raw, commit=commit)
    _validate_runtime_and_patch(rt, idx.tree_version)
    _index_cache = (rt, idx)
    return idx


async def _get_index() -> GameIndex:
    rt = runtime_dir()
    _validate_runtime_and_patch(rt)
    if _index_cache is not None and _index_cache[0] == rt:
        _validate_runtime_and_patch(rt, _index_cache[1].tree_version)
        return _index_cache[1]
    async with bridge.lock:
        return await _get_index_locked()


def _copy_builder_meta(dst: Build, src: Build) -> None:
    dst.act = src.act
    dst.bonus_points = src.bonus_points
    dst.bonus_spirit = src.bonus_spirit
    dst.gear_template = src.gear_template
    dst.weapon_type = src.weapon_type
    dst.level_band = src.level_band
    dst.gear_customized = src.gear_customized
    dst.enemy_level_pinned = src.enemy_level_pinned
    dst.requested_enemy_level = src.requested_enemy_level
    dst.manual_overrides = dict(src.manual_overrides)
    dst.resolved_overrides = dict(src.resolved_overrides)


def _resolve_build_class(root: ET.Element, build: Build, index: GameIndex) -> ClassInfo:
    spec_el = active(root, "Tree", "Spec", "activeSpec", [])
    if spec_el is not None:
        raw_internal = spec_el.get("classInternalId")
        if raw_internal and raw_internal.isdigit():
            found = index.classes_by_internal_id.get(int(raw_internal))
            if found is not None:
                return found
    if build.character_class:
        found = index.classes_by_name.get(build.character_class.strip().lower())
        if found is not None:
            return found
    if spec_el is not None:
        raw_id = spec_el.get("classId")
        if raw_id and raw_id.isdigit():
            found = index.classes_by_id.get(int(raw_id))
            if found is not None:
                return found
    raise InputError(
        "unknown_class",
        f"Cannot resolve character class {build.character_class!r} in pinned PoB2 data.",
        "Load or create a build with a supported PoE2 class.",
    )


def _enrich_config_summary(build: Build, calc: dict, index: GameIndex, extra_defaults: list[str] | None = None) -> None:
    summary = build.stats.config_summary
    eff = calc.get("effective_enemy_level")
    max_lvl = int(calc.get("max_enemy_level") or index.max_enemy_level)
    eff_int = int(eff) if eff is not None else None
    summary.enemy_level_pinned = build.enemy_level_pinned
    summary.enemy_level_effective = eff_int
    if build.enemy_level_pinned and build.requested_enemy_level is not None:
        summary.enemy_level = build.requested_enemy_level
        summary.enemy_level_capped = eff_int is not None and build.requested_enemy_level > max_lvl
    else:
        summary.enemy_level = build.level
        summary.enemy_level_capped = bool(build.level is not None and build.level > max_lvl)
    defaults = list(extra_defaults or [])
    if not build.enemy_level_pinned and "enemy_level=build.level" not in defaults:
        defaults.append("enemy_level=build.level")
    summary.defaults_used = defaults


def _point_budgets_from_calc(build: Build, calc: dict, index: GameIndex) -> PointBudgets:
    counts = calc.get("counts") or {}
    ws1 = int(counts.get("weapon_set_1_used") or 0)
    ws2 = int(counts.get("weapon_set_2_used") or 0)
    raw_used = int(counts.get("passive_used") or 0)
    normal_used = max(0, raw_used - min(ws1, ws2))
    asc_used = int(counts.get("ascendancy_used") or 0)
    raw = index.compute_budgets(
        level=build.level or 1,
        passive_used=normal_used,
        asc_used=asc_used,
        ws1_used=ws1,
        ws2_used=ws2,
        act=build.act,
        bonus_points=build.bonus_points,
        extra_points=int(calc.get("extra_points") or 0),
        extra_weapon_set_points=int(calc.get("extra_weapon_set_points") or 0),
    )
    return PointBudgets(
        passive=PointBudget(**raw["passive"]),
        ascendancy=PointBudget(**raw["ascendancy"]),
        weapon_set=PointBudget(**raw["weapon_set"]),
    )


async def _recalc_candidate_locked(
    candidate_xml: str,
    index: GameIndex,
    *,
    base_build: Build | None = None,
    extra_warnings: list[str] | None = None,
    pinned_enemy_level: int | None = None,
    deadline: float | None = None,
    max_attempts: int = 2,
) -> tuple[Build, dict]:
    if pinned_enemy_level is not None:
        candidate_xml = ensure_pinned_enemy_level_xml(candidate_xml, pinned_enemy_level)
    if deadline is None and max_attempts == 2:
        raw = await bridge.recalc(candidate_xml, settings.calc_timeout)
    else:
        raw = await bridge.recalc(
            candidate_xml,
            settings.calc_timeout,
            max_attempts=max_attempts,
            deadline=deadline,
        )
    saved_xml = raw["xml"]
    if pinned_enemy_level is not None:
        saved_xml = ensure_pinned_enemy_level_xml(saved_xml, pinned_enemy_level)
    calc = dict(raw.get("calc") or {})
    if "_attempts" in raw:
        calc["_attempts"] = raw["_attempts"]
    new_build = parse_build(*decode(saved_xml))
    new_build.source = "pob_recalculated"
    new_build.calc_meta = {k: v for k, v in calc.items() if k != "_attempts"}
    if base_build is not None:
        _copy_builder_meta(new_build, base_build)
    if pinned_enemy_level is not None:
        new_build.enemy_level_pinned = True
        new_build.requested_enemy_level = pinned_enemy_level
    if extra_warnings:
        new_build.warnings = list(dict.fromkeys(new_build.warnings + extra_warnings))
    return new_build, calc


def missing(slot: str) -> Failure:
    return failure(
        InputError(
            "slot_not_loaded", f"Build slot {slot!r} is empty.", "Load this slot with poe2_pob_load first."
        )
    )


@mcp.tool()
async def poe2_pob_load(code: str, slot: str = "main") -> ToolResult[Loaded]:
    """Load a PoB2 share code, XML document or HTTPS pobb.in share URL into a named slot."""
    try:
        prefix = code.lstrip()
        if re.match(r"^(?:[a-z][a-z0-9+.\-]*:|//)", prefix, re.IGNORECASE):
            code = await fetch(prefix.strip())
        xml, root, warnings = decode(code)
        build = parse_build(xml, root, warnings)
        build.gear_customized = bool(build.equipment_slots)
    except InputError as exc:
        return ToolResult[Loaded](failure(exc))
    async with bridge.lock:
        slots[slot] = build
    result = Loaded(
        **metadata("pob_saved_xml"),
        slot=slot,
        **{"class": build.character_class},
        ascendancy=build.ascendancy,
        level=build.level,
        main_skill=build.stats.config_summary.main_skill,
        equipment_slots=build.equipment_slots,
        config_summary=build.stats.config_summary,
        warnings=build.warnings,
    )
    return ToolResult[Loaded](result)


@mcp.tool()
def poe2_pob_stats(slot: str = "main") -> ToolResult[Measured]:
    """Read saved player stats from a loaded slot. Movement and crit multiplier are percentages."""
    build = slots.get(slot)
    if build is None:
        return ToolResult[Measured](missing(slot))
    result = Measured(
        **metadata(build.source), slot=slot, **build.stats.model_dump(), warnings=build.warnings
    )
    return ToolResult[Measured](result)


@mcp.tool()
def poe2_pob_audit(slot: str = "main") -> ToolResult[Audited]:
    """Check a loaded build's saved resistances, resources, requirements and max hits."""
    build = slots.get(slot)
    if build is None:
        return ToolResult[Audited](missing(slot))
    result = Audited(
        **metadata(build.source),
        slot=slot,
        findings=audit(build, settings),
        keystones_detected=build.keystones,
        warnings=build.warnings,
    )
    return ToolResult[Audited](result)


SocketMode = Literal["as_listed", "transfer_current"]


async def change_item(
    slot: str,
    equip_slot: str,
    item_text: str,
    socket_mode: SocketMode,
    jewel_socket: int | None,
    apply: bool,
    expected: Build | None = None,
) -> Applied | Evaluated | Failure:
    async with bridge.lock:
        build = slots.get(slot)
        if build is None:
            return missing(slot)
        if expected is not None and expected is not build:
            return failure(
                InputError("slot_changed", "Build changed during the search.", "Repeat the search.")
            )
        try:
            name, engine_slot = normalize(equip_slot, jewel_socket)
            if len(item_text.encode("utf-8")) > MAX_CODE:
                raise too_large(MAX_CODE)
            raw = await bridge.change(
                build,
                settings.calc_timeout,
                op="apply" if apply else "eval",
                equip_slot=engine_slot,
                item_text=item_text,
                socket_mode=socket_mode,
            )
            before = parse_build(*decode(raw["before"]))
            after_xml = raw["after"]
            if apply and build.enemy_level_pinned and build.requested_enemy_level is not None:
                after_xml = ensure_pinned_enemy_level_xml(after_xml, build.requested_enemy_level)
            after = parse_build(*decode(after_xml))
            after.source = "pob_recalculated"
            fields = dict(
                **metadata(after.source),
                slot=slot,
                equip_slot=name,
                socket_mode=socket_mode,
                warnings=list(dict.fromkeys(before.warnings + after.warnings + raw["warnings"])),
                **differences(before, after),
            )
            if apply:
                _copy_builder_meta(after, build)
                after.gear_customized = True
                result = Applied(**fields, stats=after.stats)
                slots[slot] = after
                bridge.loaded = after
                return result
            bridge.loaded = build
            return Evaluated(**fields)
        except InputError as exc:
            return failure(exc)


@mcp.tool()
async def poe2_pob_eval_item(
    slot: str,
    equip_slot: str,
    item_text: str,
    socket_mode: SocketMode = "as_listed",
    jewel_socket: int | None = None,
) -> ToolResult[Evaluated]:
    """Evaluate one replacement in PoB2 and restore the build. For Jewel, supply the tree socket node ID."""
    return ToolResult[Evaluated](
        await change_item(slot, equip_slot, item_text, socket_mode, jewel_socket, False)
    )


@mcp.tool()
async def poe2_pob_apply_item(
    slot: str,
    equip_slot: str,
    item_text: str,
    socket_mode: SocketMode = "as_listed",
    jewel_socket: int | None = None,
) -> ToolResult[Applied]:
    """Commit one replacement in the named build slot. Returns recalculated stats and deltas."""
    return ToolResult[Applied](
        await change_item(slot, equip_slot, item_text, socket_mode, jewel_socket, True)
    )


@mcp.tool()
def poe2_pob_export(slot: str = "main", format: Literal["code", "xml"] = "code") -> ToolResult[Exported]:
    """Export the current committed build as a PoB2 share code or an XML document."""
    build = slots.get(slot)
    if build is None:
        return ToolResult[Exported](missing(slot))
    value = build.xml
    try:
        if format == "code":
            value = encode_pob_code(value)
        elif len(value.encode("utf-8")) > MAX_XML:
            raise too_large(MAX_XML)
    except InputError as exc:
        return ToolResult[Exported](failure(exc))
    return ToolResult[Exported](
        Exported(**metadata(build.source), slot=slot, format=format, warnings=[], **{format: value})
    )


Count = Annotated[int, Field(ge=1, le=20)]


def market_failure(exc, league):
    if not isinstance(exc, InputError):
        exc = InputError("trade_unavailable", "Unrecognized market response.", "Retry later.")
    return failure(exc).model_copy(update={"league": league})


@mcp.tool()
async def poe2_trade_search(
    equip_slot: str,
    filters: list[Filter],
    max_price_exalted: FiniteFloat,
    league: str | None = None,
    limit: Count = 10,
) -> ToolResult[SearchResult]:
    """Search official trade2. Returns priced online listings and any partial-result reason."""
    league = league or settings.league
    try:
        name, _ = normalize(equip_slot, 1)
        base = {**metadata("official_trade2"), "league": league}
        if max_price_exalted <= 0:
            return ToolResult[SearchResult](SearchResult(**base, reason="non_positive_budget"))
        result = await asyncio.to_thread(
            search, league, max_price_exalted, limit, settings, slot=name, filters=filters
        )
        return ToolResult[SearchResult](SearchResult(**base, **result.model_dump()))
    except (InputError, ValueError, TypeError, KeyError, IndexError) as exc:
        return ToolResult[SearchResult](market_failure(exc, league))


@mcp.tool()
async def poe2_price_check(
    item_text: str | None = None, unique_name: str | None = None
) -> ToolResult[PriceSummary]:
    """Summarize a trade2 listing sample in Exalted and report poe2scout daily history for a unique."""
    try:
        name = (unique_name or "").strip()
        base_type = None
        if not name and item_text:
            lines = [s.strip() for s in item_text.splitlines() if s.strip()]
            ix = next((i for i, line in enumerate(lines) if line.lower().startswith("rarity:")), -1)
            if ix < 0 or ix + 1 >= len(lines):
                raise InputError(
                    "item_parse_failed", "Missing item rarity or name.", "Paste the complete item text."
                )
            rarity = lines[ix].partition(":")[2].strip().lower()
            if rarity == "unique":
                name = lines[ix + 1]
            elif rarity == "normal":
                base_type = lines[ix + 1]
            elif rarity == "rare" and ix + 2 < len(lines):
                base_type = lines[ix + 2]
            elif rarity == "magic":
                base_type = base_name(lines[ix + 1])
            else:
                raise InputError(
                    "item_parse_failed",
                    "Cannot isolate the item base for this price sample.",
                    "Supply a unique name or a complete rare or normal item.",
                )
        if not name and not base_type:
            raise InputError("item_parse_failed", "Missing item name.", "Supply unique_name or item_text.")
        market = await asyncio.to_thread(
            search, settings.league, None, 20, settings, unique=name, base_type=base_type
        )
        summary = await asyncio.to_thread(market_summary, market, name, settings)
        if base_type:
            summary["warnings"].append(f"Distribution covers the {base_type} base type across rolls.")
        result = PriceSummary(**metadata("official_trade2"), **summary)
        return ToolResult[PriceSummary](result)
    except (InputError, ValueError, TypeError, KeyError, IndexError) as exc:
        return ToolResult[PriceSummary](market_failure(exc, settings.league))


@mcp.tool()
async def poe2_find_upgrades(
    slot: str,
    equip_slot: str,
    budget_exalted: FiniteFloat,
    objective: Objective = "balanced",
    limit: Count = 5,
    required_filters: list[Filter] | None = None,
    keep_mods: list[str] | None = None,
    socket_mode: SocketMode = "as_listed",
    jewel_socket: int | None = None,
) -> ToolResult[Upgrades]:
    """Rank real listings by measured PoB2 gains, with price, build and required-mod guards."""
    build = slots.get(slot)
    if build is None:
        return ToolResult[Upgrades](missing(slot))
    result = Upgrades(**metadata("official_trade2+pob_recalculated"))
    if budget_exalted <= 0:
        result.reason = "non_positive_budget"
        return ToolResult[Upgrades](result)
    try:
        name, engine_slot = normalize(equip_slot, jewel_socket)
        filters, preserved = candidate_filters(
            build, engine_slot, required_filters or [], keep_mods or [], settings
        )
        category = (
            weapon_category(build.equipped_text.get(engine_slot, "")) if name.startswith("Weapon") else None
        )
        market = await asyncio.to_thread(
            search,
            settings.league,
            budget_exalted,
            20,
            settings,
            slot=name,
            category=category,
            filters=filters,
        )
        candidates, excluded = price_guard(market.listings)
        counts = Counter(market.excluded) + Counter(excluded)
        result.rates, result.reason = market.rates, market.reason
        result.truncated, result.retry_after = market.truncated, market.retry_after
        accepted = []
        for row in candidates:
            if not matches_kept(row.item_text, preserved):
                counts["keep_mods"] += 1
                continue
            measured = await change_item(
                slot, name, row.item_text, socket_mode, jewel_socket, False, expected=build
            )
            if isinstance(measured, Failure):
                if measured.error not in ("item_parse_failed", "weapon_set_transition_unsupported"):
                    return ToolResult[Upgrades](measured)
                counts[measured.error] += 1
                continue
            result.evaluated_count += 1
            recommendation, reason, mode = assess(row, measured, objective, settings)
            if mode:
                result.ranking_mode = mode
            if not recommendation:
                counts[reason] += 1
                if any(v is not None and v < 0 for v in (measured.full_dps_delta, measured.total_ehp_delta)):
                    result.worsened_count += 1
                continue
            if any(
                build.stats.resistances[k] is not None
                and build.stats.resistances[k] < 75
                and v is not None
                and build.stats.resistances[k] + v >= 75
                for k, v in measured.resistance_deltas.items()
            ):
                recommendation.verdict.append("fixes_resist")
            accepted.append(recommendation)
        if result.ranking_mode == "absolute":
            result.warnings.append("Baseline is zero or unavailable. Ranking uses measured absolute deltas.")
        result.excluded = dict(counts)
        if accepted:
            result.by_gain = sorted(accepted, key=lambda r: (-r.gain, -r.score, r.listing.id))[:limit]
            result.by_score = sorted(accepted, key=lambda r: (-r.score, -r.gain, r.listing.id))[:limit]
            result.recommendations = result.by_gain if result.ranking_mode == "absolute" else result.by_score
            result.by_score[0].verdict.append("best_value")
            result.by_gain[0].verdict.append("biggest_gain")
        elif not result.reason:
            result.reason = "no_qualifying_upgrades"
        return ToolResult[Upgrades](result)
    except (InputError, ValueError, TypeError, KeyError, IndexError) as exc:
        return ToolResult[Upgrades](market_failure(exc, settings.league))


@mcp.tool()
async def poe2_tree_lookup(query: str | int, limit: int = 50) -> ToolResult[TreeLookupResult]:
    """Look up PoE2 passive tree nodes by name substring or exact node ID from pinned PoB2 data."""
    try:
        idx = await _get_index()
        clamped = max(1, min(int(limit), 200))
        matches, total = idx.lookup_nodes(query, limit=clamped)
        nodes = [
            TreeNodeSummary(
                id=n.id,
                name=n.name,
                type=n.node_type,
                stats=list(n.stats),
                connections=list(n.connections),
                attribute_choice=n.attribute_choice,
                ascendancy=n.ascendancy_name,
                options={k: list(v) for k, v in n.options.items()} if n.options else None,
            )
            for n in matches
        ]
        warnings = (
            [f"Showing {len(nodes)} of {total} matching nodes. Refine query for exact matches."]
            if total > len(nodes)
            else []
        )
        return ToolResult[TreeLookupResult](
            TreeLookupResult(
                **metadata("pob_tree_data"),
                pob_commit=idx.commit,
                tree_version=idx.tree_version,
                query=str(query),
                total_matches=total,
                nodes=nodes,
                warnings=warnings,
            )
        )
    except InputError as exc:
        return ToolResult[TreeLookupResult](failure(exc))


async def poe2_pob_create(
    slot: str = "main",
    character_class: str | None = None,
    ascendancy: str | None = None,
    level: int = 1,
    name: str | None = None,
    act: int | None = None,
    bonus_points: int | None = None,
    bonus_spirit: int | None = None,
    gear_template: GearTemplateName = "act_white",
    weapon_type: str | None = None,
    **extra: Any,
) -> ToolResult[Created]:
    """Create a new PoB2 build in a named slot with optional gear template and budget overrides."""
    cls_arg = extra.pop("class", character_class)
    if extra:
        return ToolResult[Created](
            failure(
                InputError(
                    "invalid_arguments",
                    f"Unexpected arguments: {', '.join(sorted(extra))}.",
                    "Check poe2_pob_create parameters.",
                )
            )
        )
    if not cls_arg or not isinstance(cls_arg, str):
        return ToolResult[Created](
            failure(InputError("unknown_class", "Missing required 'class' parameter.", "Specify a PoE2 class."))
        )
    if level < 1 or level > 100:
        return ToolResult[Created](
            failure(InputError("invalid_level", f"Level must be between 1 and 100 (got {level}).", "Use 1..100."))
        )
    if act is not None and (act < 0 or act > 6):
        return ToolResult[Created](
            failure(InputError("invalid_act", f"Act must be between 0 and 6 (got {act}).", "Use 0..6."))
        )
    if bonus_points is not None and bonus_points < 0:
        return ToolResult[Created](
            failure(InputError("invalid_budget", "bonus_points must be >= 0.", "Use a non-negative integer."))
        )
    if bonus_spirit is not None and bonus_spirit < 0:
        return ToolResult[Created](
            failure(InputError("invalid_budget", "bonus_spirit must be >= 0.", "Use a non-negative integer."))
        )

    async with bridge.lock:
        try:
            idx = await _get_index_locked()
            cls_info, asc_info = idx.resolve_class(cls_arg, ascendancy)
            band = select_level_band(level) if gear_template != "none" else None
            gear_items, resolved_weapon, resolved_band = render_template_items(
                gear_template, weapon_type, band or 10, class_name=cls_info.name
            )
            root = build_empty_xml(
                index=idx,
                class_info=cls_info,
                ascendancy=asc_info,
                level=level,
                name=name,
                act=act,
                bonus_spirit=bonus_spirit,
            )
            applied_gear_map = apply_gear_xml(root, gear_items) if gear_items else {}
            candidate_xml = serialize_xml(root)
            extra_warnings: list[str] = []
            if gear_template == "none":
                extra_warnings.append(
                    "gear_template is 'none': stats are reference-only without equipment."
                )
            new_build, calc = await _recalc_candidate_locked(
                candidate_xml, idx, extra_warnings=extra_warnings
            )
            if applied_gear_map:
                verify_gear_template_applied(new_build.equipped_text, applied_gear_map)
            new_build.act = act
            new_build.bonus_points = bonus_points
            new_build.bonus_spirit = bonus_spirit
            new_build.gear_template = gear_template
            new_build.weapon_type = resolved_weapon
            new_build.level_band = resolved_band
            new_build.gear_customized = False
            new_build.enemy_level_pinned = False
            new_build.requested_enemy_level = None
            _enrich_config_summary(
                new_build, calc, idx, extra_defaults=["enemy_level=build.level", "no_ailments"]
            )
            budgets = _point_budgets_from_calc(new_build, calc, idx)
            slots[slot] = new_build
            bridge.loaded = new_build
            return ToolResult[Created](
                Created(
                    **metadata(new_build.source),
                    slot=slot,
                    **{"class": cls_info.name},
                    ascendancy=asc_info.name if asc_info else None,
                    level=level,
                    name=name,
                    points=budgets,
                    budget_overrides=BudgetOverrides(
                        act=act, bonus_points=bonus_points, bonus_spirit=bonus_spirit
                    ),
                    spirit_cap=calc.get("spirit"),
                    gear_template=gear_template,
                    weapon_type=resolved_weapon,
                    level_band=resolved_band,
                    config_summary=new_build.stats.config_summary,
                    stats=new_build.stats,
                    warnings=new_build.warnings,
                )
            )
        except InputError as exc:
            return ToolResult[Created](failure(exc))


poe2_pob_create.__signature__ = inspect.Signature(
    parameters=[
        inspect.Parameter("slot", inspect.Parameter.POSITIONAL_OR_KEYWORD, default="main", annotation=str),
        inspect.Parameter(
            "character_class",
            inspect.Parameter.KEYWORD_ONLY,
            annotation=Annotated[str, Field(alias="class")],
        ),
        inspect.Parameter(
            "ascendancy", inspect.Parameter.KEYWORD_ONLY, default=None, annotation=str | None
        ),
        inspect.Parameter("level", inspect.Parameter.KEYWORD_ONLY, default=1, annotation=int),
        inspect.Parameter("name", inspect.Parameter.KEYWORD_ONLY, default=None, annotation=str | None),
        inspect.Parameter("act", inspect.Parameter.KEYWORD_ONLY, default=None, annotation=int | None),
        inspect.Parameter(
            "bonus_points", inspect.Parameter.KEYWORD_ONLY, default=None, annotation=int | None
        ),
        inspect.Parameter(
            "bonus_spirit", inspect.Parameter.KEYWORD_ONLY, default=None, annotation=int | None
        ),
        inspect.Parameter(
            "gear_template",
            inspect.Parameter.KEYWORD_ONLY,
            default="act_white",
            annotation=GearTemplateName,
        ),
        inspect.Parameter(
            "weapon_type", inspect.Parameter.KEYWORD_ONLY, default=None, annotation=str | None
        ),
    ],
    return_annotation=ToolResult[Created],
)
mcp.add_tool(
    poe2_pob_create,
    name="poe2_pob_create",
    description="Create a new PoB2 build in a named slot with optional gear template and budget overrides.",
)


@mcp.tool()
async def poe2_pob_set_level(
    slot: str,
    level: int,
    act: int | None = None,
    bonus_points: int | None = None,
    bonus_spirit: int | None = None,
) -> ToolResult[LevelUpdated]:
    """Update build level and budget overrides; rejects if allocated normal passives exceed the new budget."""
    if level < 1 or level > 100:
        return ToolResult[LevelUpdated](
            failure(InputError("invalid_level", f"Level must be between 1 and 100 (got {level}).", "Use 1..100."))
        )
    if act is not None and (act < 0 or act > 6):
        return ToolResult[LevelUpdated](
            failure(InputError("invalid_act", f"Act must be between 0 and 6 (got {act}).", "Use 0..6."))
        )
    if bonus_points is not None and bonus_points < 0:
        return ToolResult[LevelUpdated](
            failure(InputError("invalid_budget", "bonus_points must be >= 0.", "Use a non-negative integer."))
        )
    if bonus_spirit is not None and bonus_spirit < 0:
        return ToolResult[LevelUpdated](
            failure(InputError("invalid_budget", "bonus_spirit must be >= 0.", "Use a non-negative integer."))
        )

    async with bridge.lock:
        build = slots.get(slot)
        if build is None:
            return ToolResult[LevelUpdated](missing(slot))
        try:
            idx = await _get_index_locked()
            root = parse_xml(build.xml)
            cls_info = _resolve_build_class(root, build, idx)
            spec_el = active(root, "Tree", "Spec", "activeSpec", [])
            if spec_el is not None:
                idx.check_tree_version(spec_el.get("treeVersion"))
                state = extract_spec_state(spec_el, cls_info, idx)
                normal_used = len(state.normal_nodes) + max(len(state.weapon_set_1), len(state.weapon_set_2))
            else:
                normal_used = 0

            # Precedence: explicit bonus_points > explicit act > stored slot overrides.
            new_act = act if act is not None else build.act
            if bonus_points is not None:
                new_bonus_points: int | None = bonus_points
            elif act is not None:
                new_bonus_points = None
            else:
                new_bonus_points = build.bonus_points
            new_bonus_spirit = bonus_spirit if bonus_spirit is not None else build.bonus_spirit

            extra_pts = int(build.calc_meta.get("extra_points") or 0)
            quest_pts = idx.quest_points_for(level, new_act)
            effective_bonus = new_bonus_points if new_bonus_points is not None else quest_pts
            passive_available = max(0, level - 1) + effective_bonus + extra_pts
            if normal_used > passive_available:
                raise InputError(
                    "points_over_budget",
                    f"Build uses {normal_used} normal passive points, exceeding budget {passive_available} at level {level}.",
                    "Remove passive nodes first or provide a higher level/act/bonus_points.",
                    context="set_level",
                )

            header = root.find("Build")
            assert header is not None
            header.set("level", str(level))
            header.set("characterLevelAutoMode", "false")
            if not header.get("targetVersion"):
                header.set("targetVersion", idx.target_version)

            config_set = active(root, "Config", "ConfigSet", "activeConfigSet", [])
            if config_set is not None:
                if act is not None or bonus_spirit is not None:
                    apply_quest_and_spirit_config(
                        config_set, idx, act=new_act, bonus_spirit=new_bonus_spirit
                    )
                if not build.enemy_level_pinned:
                    for inp in list(config_set.findall("Input")):
                        if inp.get("name") == "enemyLevel":
                            config_set.remove(inp)

            candidate_xml = serialize_xml(root)
            pinned_lvl = build.requested_enemy_level if build.enemy_level_pinned else None
            new_build, calc = await _recalc_candidate_locked(
                candidate_xml, idx, base_build=build, pinned_enemy_level=pinned_lvl
            )
            new_build.act = new_act
            new_build.bonus_points = new_bonus_points
            new_build.bonus_spirit = new_bonus_spirit
            extra_defaults = (
                ["enemy_level_followed_build_level"] if not new_build.enemy_level_pinned else []
            )
            _enrich_config_summary(new_build, calc, idx, extra_defaults=extra_defaults)
            budgets = _point_budgets_from_calc(new_build, calc, idx)
            if budgets.passive.used > budgets.passive.available:
                raise InputError(
                    "points_over_budget",
                    f"Build uses {budgets.passive.used} normal passive points, exceeding budget {budgets.passive.available}.",
                    "Remove passive nodes first or adjust level/bonus_points.",
                    context="set_level",
                )
            slots[slot] = new_build
            bridge.loaded = new_build
            return ToolResult[LevelUpdated](
                LevelUpdated(
                    **metadata(new_build.source),
                    slot=slot,
                    level=level,
                    points=budgets,
                    budget_overrides=BudgetOverrides(
                        act=new_act, bonus_points=new_bonus_points, bonus_spirit=new_bonus_spirit
                    ),
                    spirit_cap=calc.get("spirit"),
                    config_summary=new_build.stats.config_summary,
                    stats=new_build.stats,
                    warnings=new_build.warnings,
                )
            )
        except InputError as exc:
            return ToolResult[LevelUpdated](failure(exc))


@mcp.tool()
async def poe2_pob_set_gear_template(
    slot: str,
    gear_template: GearTemplateName,
    weapon_type: str | None = None,
    level_band: int | None = None,
) -> ToolResult[GearTemplateApplied]:
    """Apply an externalized leveling gear template (act_white, act_rare, or none) to the active ItemSet."""
    async with bridge.lock:
        build = slots.get(slot)
        if build is None:
            return ToolResult[GearTemplateApplied](missing(slot))
        try:
            idx = await _get_index_locked()
            band = select_level_band(build.level or 1, level_band) if gear_template != "none" else None
            effective_weapon = weapon_type or build.weapon_type
            gear_items, resolved_weapon, resolved_band = render_template_items(
                gear_template, effective_weapon, band or 10, class_name=build.character_class
            )
            root = parse_xml(build.xml)
            header = root.find("Build")
            if header is not None and not header.get("targetVersion"):
                header.set("targetVersion", idx.target_version)
            applied_gear_map = apply_gear_xml(root, gear_items)
            candidate_xml = serialize_xml(root)
            extra_warnings: list[str] = []
            if build.gear_customized:
                extra_warnings.append(
                    "Template application overwrote individually equipped items in the active ItemSet."
                )
            if gear_template == "none":
                extra_warnings.append(
                    "gear_template is 'none': stats are reference-only without equipment."
                )
            pinned_lvl = build.requested_enemy_level if build.enemy_level_pinned else None
            new_build, calc = await _recalc_candidate_locked(
                candidate_xml,
                idx,
                base_build=build,
                extra_warnings=extra_warnings,
                pinned_enemy_level=pinned_lvl,
            )
            if applied_gear_map:
                verify_gear_template_applied(new_build.equipped_text, applied_gear_map)
            new_build.gear_template = gear_template
            new_build.weapon_type = resolved_weapon
            new_build.level_band = resolved_band
            new_build.gear_customized = False
            _enrich_config_summary(new_build, calc, idx)
            slots[slot] = new_build
            bridge.loaded = new_build
            return ToolResult[GearTemplateApplied](
                GearTemplateApplied(
                    **metadata(new_build.source),
                    slot=slot,
                    gear_template=gear_template,
                    weapon_type=resolved_weapon,
                    level_band=resolved_band,
                    equipped_slots=list(new_build.equipment_slots),
                    stats=new_build.stats,
                    warnings=new_build.warnings,
                )
            )
        except InputError as exc:
            return ToolResult[GearTemplateApplied](failure(exc))


@mcp.tool()
async def poe2_pob_set_config(
    slot: str,
    config: dict[str, Any],
) -> ToolResult[ConfigUpdated]:
    """Partially patch PoB2 Config inputs (enemy level, boss type, ailments, charges, rage, buffs)."""
    async with bridge.lock:
        build = slots.get(slot)
        if build is None:
            return ToolResult[ConfigUpdated](missing(slot))
        try:
            idx = await _get_index_locked()
            root = parse_xml(build.xml)
            header = root.find("Build")
            if header is not None and not header.get("targetVersion"):
                header.set("targetVersion", idx.target_version)
            pinned, req_enemy_lvl, cfg_warnings = apply_config_xml(
                root, config, idx, currently_pinned=build.enemy_level_pinned
            )
            candidate_xml = serialize_xml(root)
            new_build, calc = await _recalc_candidate_locked(
                candidate_xml,
                idx,
                base_build=build,
                extra_warnings=cfg_warnings,
                pinned_enemy_level=req_enemy_lvl if pinned else None,
            )
            new_build.enemy_level_pinned = pinned
            new_build.requested_enemy_level = req_enemy_lvl
            _enrich_config_summary(new_build, calc, idx)
            slots[slot] = new_build
            bridge.loaded = new_build
            return ToolResult[ConfigUpdated](
                ConfigUpdated(
                    **metadata(new_build.source),
                    slot=slot,
                    config_summary=new_build.stats.config_summary,
                    stats=new_build.stats,
                    warnings=new_build.warnings,
                )
            )
        except InputError as exc:
            return ToolResult[ConfigUpdated](failure(exc))


@mcp.tool()
async def poe2_pob_set_skills(
    slot: str,
    skill_groups: list[SkillGroupInput],
    main_skill_group: str | None = None,
) -> ToolResult[SkillsUpdated]:
    """Replace active SkillSet groups, synchronize main skill & FullDPS, and report Spirit reservation."""
    async with bridge.lock:
        build = slots.get(slot)
        if build is None:
            return ToolResult[SkillsUpdated](missing(slot))
        try:
            idx = await _get_index_locked()
            root = parse_xml(build.xml)
            header = root.find("Build")
            if header is not None and not header.get("targetVersion"):
                header.set("targetVersion", idx.target_version)
            raw_groups = [
                g.model_dump() if isinstance(g, SkillGroupInput) else dict(g)
                for g in skill_groups
            ]
            group_idx, group_label, skill_name, selection_method, skill_warnings = apply_skills_xml(
                root,
                raw_groups,
                main_skill_group,
                build.level or 1,
                idx,
                active_weapon_set=build.weapon_set,
            )
            candidate_xml = serialize_xml(root)
            pinned_lvl = build.requested_enemy_level if build.enemy_level_pinned else None
            new_build, calc = await _recalc_candidate_locked(
                candidate_xml,
                idx,
                base_build=build,
                extra_warnings=skill_warnings,
                pinned_enemy_level=pinned_lvl,
            )
            _enrich_config_summary(new_build, calc, idx)

            spirit_cap = calc.get("spirit")
            spirit_reserved = calc.get("spirit_reserved")
            spirit_unreserved = calc.get("spirit_unreserved")
            if spirit_reserved is None and spirit_cap is not None and spirit_unreserved is not None:
                spirit_reserved = spirit_cap - spirit_unreserved
            over_cap = bool(
                spirit_reserved is not None and spirit_cap is not None and spirit_reserved > spirit_cap
            )
            if over_cap:
                new_build.warnings.append(
                    f"Spirit reservation ({spirit_reserved}) exceeds spirit cap ({spirit_cap})."
                )
            slots[slot] = new_build
            bridge.loaded = new_build
            return ToolResult[SkillsUpdated](
                SkillsUpdated(
                    **metadata(new_build.source),
                    slot=slot,
                    main_skill=MainSkillInfo(
                        group_label=group_label,
                        group_index=group_idx,
                        skill_name=skill_name or new_build.stats.config_summary.main_skill,
                        selection_method=selection_method,  # type: ignore[arg-type]
                    ),
                    spirit=SpiritSummary(
                        reserved=spirit_reserved,
                        cap=spirit_cap,
                        unreserved=spirit_unreserved,
                        over_cap=over_cap,
                    ),
                    stats=new_build.stats,
                    warnings=new_build.warnings,
                )
            )
        except InputError as exc:
            return ToolResult[SkillsUpdated](failure(exc))


@mcp.tool()
async def poe2_pob_set_tree(
    slot: str,
    nodes: list[int],
    mode: Literal["replace", "add", "remove"] = "replace",
    node_overrides: dict[str, Literal["str", "dex", "int"]] | None = None,
    cascade: bool = False,
) -> ToolResult[TreeUpdated]:
    """Edit normal passive tree nodes (replace/add/remove) with connectivity, budget, and attribute override resolution."""
    async with bridge.lock:
        build = slots.get(slot)
        if build is None:
            return ToolResult[TreeUpdated](missing(slot))
        try:
            idx = await _get_index_locked()
            root = parse_xml(build.xml)
            header = root.find("Build")
            if header is not None and not header.get("targetVersion"):
                header.set("targetVersion", idx.target_version)
            spec_el = active(root, "Tree", "Spec", "activeSpec", [])
            if spec_el is None:
                raise InputError(
                    "tree_data_version_mismatch",
                    "Build has no active passive tree Spec.",
                    "Recreate the build with poe2_pob_create or load a full PoB2 export.",
                )
            idx.check_tree_version(spec_el.get("treeVersion"))
            cls_info = _resolve_build_class(root, build, idx)
            state = extract_spec_state(spec_el, cls_info, idx)
            weapon_set_blocked = state.weapon_set_1 | state.weapon_set_2

            plan = apply_tree_op(
                current_normal=state.normal_nodes,
                target_nodes=nodes,
                mode=mode,
                cascade=cascade,
                class_info=cls_info,
                index=idx,
                blocked_nodes=weapon_set_blocked,
            )

            # Budget validation for normal passives before touching PoB2.
            normal_used = len(plan.normal_nodes) + max(len(state.weapon_set_1), len(state.weapon_set_2))
            extra_pts = int(build.calc_meta.get("extra_points") or 0)
            quest_pts = idx.quest_points_for(build.level or 1, build.act)
            effective_bonus = build.bonus_points if build.bonus_points is not None else quest_pts
            passive_available = max(0, (build.level or 1) - 1) + effective_bonus + extra_pts
            if normal_used > passive_available:
                raise InputError(
                    "points_over_budget",
                    f"Resulting tree requires {normal_used} normal passive points, exceeding budget {passive_available}.",
                    "Reduce nodes or increase level/act/bonus_points.",
                    context="set_tree",
                )

            explicit_overrides = validate_node_overrides(node_overrides, plan.normal_nodes, idx)
            # Carry forward previously manual overrides in add/remove modes for still-allocated nodes.
            if mode == "replace":
                manual_map: dict[int, AttrName] = dict(explicit_overrides)
            else:
                manual_map = {
                    nid: attr  # type: ignore[misc]
                    for nid, attr in build.manual_overrides.items()
                    if nid in plan.normal_nodes and idx.nodes[nid].attribute_choice
                }
                # Also preserve imported XML overrides if not already marked auto.
                for nid, attr in state.existing_overrides.items():
                    if (
                        nid in plan.normal_nodes
                        and nid not in manual_map
                        and nid not in build.resolved_overrides
                        and idx.nodes[nid].attribute_choice
                    ):
                        manual_map[nid] = attr
                manual_map.update(explicit_overrides)

            preserved_set = set(state.preserved_non_normal)
            preserved_overrides: dict[int, AttrName] = {
                nid: attr
                for nid, attr in state.existing_overrides.items()
                if nid in preserved_set
            }

            # Pass 1: resolve initial overrides (manual + class primary for auto) and recalc.
            pass1_overrides = resolve_auto_overrides(
                allocated_normal=plan.normal_nodes,
                manual_overrides=manual_map,
                class_info=cls_info,
                index=idx,
            )
            apply_tree_xml(
                root,
                class_info=cls_info,
                normal_nodes=plan.normal_nodes,
                preserved_non_normal=state.preserved_non_normal,
                overrides=pass1_overrides,
                index=idx,
                preserved_overrides=preserved_overrides,
            )
            candidate_xml = serialize_xml(root)
            pinned_lvl = build.requested_enemy_level if build.enemy_level_pinned else None
            new_build, calc = await _recalc_candidate_locked(
                candidate_xml, idx, base_build=build, pinned_enemy_level=pinned_lvl
            )

            # Pass 2: if there are auto-assigned attribute nodes, check real PoB2 ReqStr/ReqDex/ReqInt
            # and re-allocate auto nodes to cover deficits before filling class primary attribute.
            final_overrides = pass1_overrides
            has_auto = any(is_auto for _, is_auto in pass1_overrides.values())
            if has_auto:
                cur_attrs: dict[AttrName, float] = {
                    "str": float(calc.get("str") or 0.0),
                    "dex": float(calc.get("dex") or 0.0),
                    "int": float(calc.get("int") or 0.0),
                }
                req_attrs: dict[AttrName, float] = {
                    "str": float(calc.get("req_str") or 0.0),
                    "dex": float(calc.get("req_dex") or 0.0),
                    "int": float(calc.get("req_int") or 0.0),
                }
                prev_auto = {nid: attr for nid, (attr, is_auto) in pass1_overrides.items() if is_auto}
                pass2_overrides = resolve_auto_overrides(
                    allocated_normal=plan.normal_nodes,
                    manual_overrides=manual_map,
                    class_info=cls_info,
                    index=idx,
                    current_attrs=cur_attrs,
                    required_attrs=req_attrs,
                    prev_auto_assignment=prev_auto,
                )
                if pass2_overrides != pass1_overrides:
                    final_overrides = pass2_overrides
                    root2 = parse_xml(candidate_xml)
                    apply_tree_xml(
                        root2,
                        class_info=cls_info,
                        normal_nodes=plan.normal_nodes,
                        preserved_non_normal=state.preserved_non_normal,
                        overrides=final_overrides,
                        index=idx,
                        preserved_overrides=preserved_overrides,
                    )
                    new_build, calc = await _recalc_candidate_locked(
                        serialize_xml(root2), idx, base_build=build, pinned_enemy_level=pinned_lvl
                    )

            # Verify PoB2 saved XML retained all expected normal/preserved nodes and overrides.
            saved_root = parse_xml(new_build.xml)
            saved_spec = active(saved_root, "Tree", "Spec", "activeSpec", [])
            if saved_spec is None:
                raise InputError(
                    "pob_calc_failed",
                    "PoB2 saved XML is missing the active passive Spec.",
                    "Check tree validity and retry.",
                )
            saved_state = extract_spec_state(saved_spec, cls_info, idx)
            expected_overrides: dict[int, AttrName] = dict(preserved_overrides)
            for nid, (attr, _) in final_overrides.items():
                expected_overrides[nid] = attr
            if (
                saved_state.normal_nodes != plan.normal_nodes
                or saved_state.weapon_set_1 != state.weapon_set_1
                or saved_state.weapon_set_2 != state.weapon_set_2
                or not preserved_set.issubset(set(saved_state.preserved_non_normal))
                or any(saved_state.existing_overrides.get(nid) != attr for nid, attr in expected_overrides.items())
            ):
                raise InputError(
                    "tree_disconnected",
                    "PoB2 dropped one or more passive nodes or attribute overrides during tree recalculation.",
                    "Ensure all normal and weapon-set nodes remain connected to the tree.",
                )

            new_build.manual_overrides = dict(manual_map)
            new_build.resolved_overrides = dict(final_overrides)
            _enrich_config_summary(new_build, calc, idx)
            budgets = _point_budgets_from_calc(new_build, calc, idx)
            if budgets.passive.used > budgets.passive.available:
                raise InputError(
                    "points_over_budget",
                    f"Resulting tree requires {budgets.passive.used} normal passive points, exceeding budget {budgets.passive.available}.",
                    "Reduce nodes or increase level/act/bonus_points.",
                    context="set_tree",
                )

            slots[slot] = new_build
            bridge.loaded = new_build
            overrides_out = {
                str(nid): NodeOverrideEntry(attr=attr, auto=is_auto)
                for nid, (attr, is_auto) in sorted(final_overrides.items())
            }
            return ToolResult[TreeUpdated](
                TreeUpdated(
                    **metadata(new_build.source),
                    slot=slot,
                    points=budgets,
                    allocated_count=len(plan.normal_nodes),
                    node_overrides=overrides_out,
                    path_nodes_added=plan.path_nodes_added,
                    nodes_cascade_removed=plan.nodes_cascade_removed,
                    stats=new_build.stats,
                    warnings=new_build.warnings,
                )
            )
        except InputError as exc:
            return ToolResult[TreeUpdated](failure(exc))


def _point_budgets_for_state(
    build: Build, state: SpecTreeState, index: GameIndex
) -> PointBudgets:
    if build.calc_meta and build.calc_meta.get("counts"):
        return _point_budgets_from_calc(build, build.calc_meta, index)
    ws1 = len(state.weapon_set_1)
    ws2 = len(state.weapon_set_2)
    normal_used = len(state.normal_nodes) + max(ws1, ws2)
    asc_used = sum(
        1
        for nid in state.preserved_non_normal
        if (n := index.nodes.get(nid)) is not None and n.ascendancy_name is not None
    )
    raw = index.compute_budgets(
        level=build.level or 1,
        passive_used=normal_used,
        asc_used=asc_used,
        ws1_used=ws1,
        ws2_used=ws2,
        act=build.act,
        bonus_points=build.bonus_points,
        extra_points=int(build.calc_meta.get("extra_points") or 0),
        extra_weapon_set_points=int(build.calc_meta.get("extra_weapon_set_points") or 0),
    )
    return PointBudgets(
        passive=PointBudget(**raw["passive"]),
        ascendancy=PointBudget(**raw["ascendancy"]),
        weapon_set=PointBudget(**raw["weapon_set"]),
    )


def _resolved_overrides_for_build(
    build: Build, state: SpecTreeState, index: GameIndex
) -> dict[int, tuple[AttrName, bool]]:
    resolved: dict[int, tuple[AttrName, bool]] = {}
    for nid in sorted(state.normal_nodes):
        node = index.nodes.get(nid)
        if node is None or not node.attribute_choice:
            continue
        if nid in build.resolved_overrides:
            attr, is_auto = build.resolved_overrides[nid]
            resolved[nid] = (attr, is_auto)  # type: ignore[assignment]
        elif nid in state.existing_overrides:
            resolved[nid] = (state.existing_overrides[nid], False)
    return resolved


def _manual_overrides_for_build(
    build: Build,
    state: SpecTreeState,
    allowed_nodes: set[int],
    index: GameIndex,
) -> dict[int, AttrName]:
    manual: dict[int, AttrName] = {
        nid: attr  # type: ignore[misc]
        for nid, attr in build.manual_overrides.items()
        if nid in allowed_nodes and nid in index.nodes and index.nodes[nid].attribute_choice
    }
    for nid, attr in state.existing_overrides.items():
        if (
            nid in allowed_nodes
            and nid not in manual
            and nid not in build.resolved_overrides
            and nid in index.nodes
            and index.nodes[nid].attribute_choice
        ):
            manual[nid] = attr
    return manual


def _validate_node_id_list(
    node_ids: list[int] | None,
    *,
    class_info: ClassInfo,
    index: GameIndex,
    blocked_nodes: set[int],
    field_name: str,
) -> set[int]:
    validated: set[int] = set()
    for nid in node_ids or ():
        node = index.nodes.get(nid)
        if node is None:
            raise InputError(
                "unknown_node_id",
                f"Passive node ID {nid} in {field_name} does not exist in tree version {index.tree_version}.",
                "Use poe2_tree_lookup to find valid node IDs.",
            )
        if nid != class_info.start_node_id and not node.is_normal_passive:
            raise InputError(
                "unknown_node_id",
                f"Node {nid} ({node.name}) in {field_name} is not a normal passive node.",
                "Specify normal passive node IDs only.",
            )
        if nid in blocked_nodes:
            raise InputError(
                "unknown_node_id",
                f"Node {nid} ({node.name}) in {field_name} belongs to a weapon-set passive subgraph.",
                "Specify normal passive node IDs outside weapon sets.",
            )
        if nid != class_info.start_node_id:
            validated.add(nid)
    return validated


def _format_overrides_out(overrides: dict[int, tuple[AttrName, bool]]) -> dict[str, NodeOverrideEntry]:
    return {
        str(nid): NodeOverrideEntry(attr=attr, auto=is_auto)
        for nid, (attr, is_auto) in sorted(overrides.items())
    }


def _path_summary_entries(node_ids: tuple[int, ...], index: GameIndex) -> list[PathSummaryEntry]:
    entries: list[PathSummaryEntry] = []
    for nid in node_ids:
        node = index.nodes.get(nid)
        if node is not None:
            entries.append(PathSummaryEntry(node_id=nid, name=node.name, type=node.node_type))
    return entries


@mcp.tool()
async def poe2_pob_tree_info(
    slot: str = "main",
    max_hops: int = DEFAULT_MAX_HOPS,
    exclude_nodes: list[int] | None = None,
) -> ToolResult[TreeInfoResult]:
    """Inspect allocated normal passives, separated budgets, keystones, and the unified BFS frontier."""
    if max_hops < 1 or max_hops > 20:
        return ToolResult[TreeInfoResult](
            failure(
                InputError(
                    "invalid_arguments",
                    f"max_hops must be between 1 and 20 (got {max_hops}).",
                    "Pass an integer between 1 and 20.",
                )
            )
        )
    async with bridge.lock:
        build = slots.get(slot)
        if build is None:
            return ToolResult[TreeInfoResult](missing(slot))
        try:
            idx = await _get_index_locked()
            snapshot = copy.deepcopy(build)
        except InputError as exc:
            return ToolResult[TreeInfoResult](failure(exc))

    try:
        root = parse_xml(snapshot.xml)
        spec_el = active(root, "Tree", "Spec", "activeSpec", [])
        if spec_el is None:
            raise InputError(
                "tree_data_version_mismatch",
                "Build has no active passive tree Spec.",
                "Recreate the build with poe2_pob_create or load a full PoB2 export.",
            )
        idx.check_tree_version(spec_el.get("treeVersion"))
        cls_info = _resolve_build_class(root, snapshot, idx)
        state = extract_spec_state(spec_el, cls_info, idx)
        weapon_set_blocked = state.weapon_set_1 | state.weapon_set_2
        excluded = _validate_node_id_list(
            exclude_nodes,
            class_info=cls_info,
            index=idx,
            blocked_nodes=weapon_set_blocked,
            field_name="exclude_nodes",
        )
        resolved = _resolved_overrides_for_build(snapshot, state, idx)
        budgets = _point_budgets_for_state(snapshot, state, idx)
        frontier = compute_frontier(
            allocated_normal=state.normal_nodes,
            class_info=cls_info,
            index=idx,
            max_hops=max_hops,
            blocked_nodes=weapon_set_blocked,
            exclude_nodes=excluded,
        )

        allocated_entries: list[AllocatedNodeEntry] = []
        keystones_entries: list[KeystoneEntry] = []
        for nid in sorted(state.normal_nodes):
            node = idx.nodes[nid]
            ov = resolved.get(nid)
            allocated_entries.append(
                AllocatedNodeEntry(
                    id=nid,
                    name=node.name,
                    type=node.node_type,
                    override=NodeOverrideEntry(attr=ov[0], auto=ov[1]) if ov is not None else None,
                )
            )
            if node.node_type == "keystone":
                keystones_entries.append(KeystoneEntry(id=nid, name=node.name))

        frontier_out = [
            FrontierCandidateSummary(
                node_id=c.node_id,
                name=c.name,
                type=c.node_type,
                stats=list(idx.nodes[c.node_id].stats),
                path=list(c.path),
                path_cost=c.path_cost,
                radius_expanded=c.radius_expanded,
                on_path_to=list(c.on_path_to),
            )
            for c in frontier
        ]
        return ToolResult[TreeInfoResult](
            TreeInfoResult(
                **metadata(snapshot.source),
                slot=slot,
                tree_version=idx.tree_version,
                max_hops=max_hops,
                radius_expanded=any(c.radius_expanded for c in frontier),
                points=budgets,
                allocated=allocated_entries,
                node_overrides=_format_overrides_out(resolved),
                keystones_allocated=keystones_entries,
                frontier=frontier_out,
                warnings=list(snapshot.warnings),
            )
        )
    except InputError as exc:
        return ToolResult[TreeInfoResult](failure(exc))


@mcp.tool()
async def poe2_pob_eval_neighbors(
    slot: str = "main",
    objective: TreeObjective = "balanced",
    limit: int = 20,
    max_hops: int = DEFAULT_MAX_HOPS,
    exclude_nodes: list[int] | None = None,
    within_budget_only: bool = False,
) -> ToolResult[NeighborsEvaluated]:
    """Evaluate frontier paths via PoB2 recalculation (max 40 real recalcs), normalized per point, without mutating slot."""
    if limit < 1 or limit > MAX_EVAL_NEIGHBORS_RECALCS:
        return ToolResult[NeighborsEvaluated](
            failure(
                InputError(
                    "invalid_arguments",
                    f"limit must be between 1 and {MAX_EVAL_NEIGHBORS_RECALCS} (got {limit}).",
                    f"Pass an integer between 1 and {MAX_EVAL_NEIGHBORS_RECALCS}.",
                )
            )
        )
    if max_hops < 1 or max_hops > 20:
        return ToolResult[NeighborsEvaluated](
            failure(
                InputError(
                    "invalid_arguments",
                    f"max_hops must be between 1 and 20 (got {max_hops}).",
                    "Pass an integer between 1 and 20.",
                )
            )
        )

    async with bridge.lock:
        build = slots.get(slot)
        if build is None:
            return ToolResult[NeighborsEvaluated](missing(slot))
        try:
            idx = await _get_index_locked()
            snapshot = copy.deepcopy(build)
        except InputError as exc:
            return ToolResult[NeighborsEvaluated](failure(exc))

    try:
        root = parse_xml(snapshot.xml)
        spec_el = active(root, "Tree", "Spec", "activeSpec", [])
        if spec_el is None:
            raise InputError(
                "tree_data_version_mismatch",
                "Build has no active passive tree Spec.",
                "Recreate the build with poe2_pob_create or load a full PoB2 export.",
            )
        idx.check_tree_version(spec_el.get("treeVersion"))
        cls_info = _resolve_build_class(root, snapshot, idx)
        state = extract_spec_state(spec_el, cls_info, idx)
        weapon_set_blocked = state.weapon_set_1 | state.weapon_set_2
        excluded = _validate_node_id_list(
            exclude_nodes,
            class_info=cls_info,
            index=idx,
            blocked_nodes=weapon_set_blocked,
            field_name="exclude_nodes",
        )
        manual_map = _manual_overrides_for_build(snapshot, state, state.normal_nodes, idx)
        pinned_lvl = snapshot.requested_enemy_level if snapshot.enemy_level_pinned else None

        async def _recalc_one(
            candidate_xml: str, deadline: float | None, max_attempts: int
        ) -> tuple[Build, dict[str, Any]]:
            await asyncio.sleep(0)
            async with bridge.lock:
                return await _recalc_candidate_locked(
                    candidate_xml,
                    idx,
                    base_build=snapshot,
                    pinned_enemy_level=pinned_lvl,
                    deadline=deadline,
                    max_attempts=max_attempts,
                )

        evaluator = TreeEvaluator(
            base_xml=snapshot.xml,
            class_info=cls_info,
            spec_state=state,
            index=idx,
            recalc_fn=_recalc_one,
            max_evaluations=MAX_EVAL_NEIGHBORS_RECALCS,
        )

        # Establish live PoB2 baseline; reuse cached recalc if already freshly recalculated.
        if snapshot.source == "pob_recalculated" and snapshot.calc_meta:
            base_overrides = _resolved_overrides_for_build(snapshot, state, idx)
            base_ev = EvaluatedTree.from_build(
                normal_nodes=frozenset(state.normal_nodes),
                overrides=base_overrides,
                cache_key=make_tree_cache_key(state.normal_nodes, base_overrides),
                build=snapshot,
                calc=snapshot.calc_meta,
            )
            evaluator.seed_cache(base_ev)
        else:
            try:
                base_ev = await evaluator.evaluate(state.normal_nodes, manual_map)
            except (EvaluationBudgetExhausted, TreeRejectedError) as exc:
                raise InputError(
                    "pob_calc_failed",
                    f"Could not evaluate baseline tree: {exc}",
                    "Check build validity and retry.",
                ) from exc

        budgets = _point_budgets_from_calc(snapshot, base_ev.calc, idx)
        outcome = await evaluate_neighbors(
            baseline=base_ev,
            baseline_normal=set(state.normal_nodes),
            manual_overrides=manual_map,
            class_info=cls_info,
            spec_state=state,
            index=idx,
            evaluator=evaluator,
            objective=objective,
            limit=limit,
            max_hops=max_hops,
            exclude_nodes=excluded,
            passive_available=budgets.passive.available,
            within_budget_only=within_budget_only,
        )

        cands_out = [
            NeighborCandidateResult(
                node_id=item.candidate.node_id,
                name=item.candidate.name,
                type=item.candidate.node_type,
                stats=list(idx.nodes[item.candidate.node_id].stats),
                path=list(item.candidate.path),
                path_cost=item.candidate.path_cost,
                radius_expanded=item.candidate.radius_expanded,
                within_budget=item.within_budget,
                gain=item.gain_result.gain,
                gain_per_point=item.gain_result.gain_per_point,
                full_dps_delta=item.deltas["full_dps_delta"],
                total_ehp_delta=item.deltas["total_ehp_delta"],
                life_delta=item.deltas["life_delta"],
                es_delta=item.deltas["es_delta"],
                mana_delta=item.deltas["mana_delta"],
                movement_speed_delta=item.deltas["movement_speed_delta"],
                spirit_unreserved_delta=item.deltas["spirit_unreserved_delta"],
                resistance_deltas=item.deltas["resistance_deltas"],
                max_hit_deltas=item.deltas["max_hit_deltas"],
                node_overrides=_format_overrides_out(item.evaluated.overrides),
                breaks=item.deltas["breaks"],
            )
            for item in outcome.candidates
        ]
        skipped_out = [
            SkippedNeighbor(
                node_id=s.candidate.node_id,
                name=s.candidate.name,
                path=list(s.candidate.path),
                path_cost=s.candidate.path_cost,
                reason=s.reason,
            )
            for s in outcome.skipped
        ]
        all_warnings = list(dict.fromkeys(list(base_ev.warnings) + outcome.warnings))
        return ToolResult[NeighborsEvaluated](
            NeighborsEvaluated(
                **metadata("pob_recalculated"),
                slot=slot,
                objective=objective,
                ranking_mode=outcome.ranking_mode,
                baseline={
                    "full_dps": base_ev.stats.full_dps,
                    "total_ehp": base_ev.stats.total_ehp,
                    "movement_speed": base_ev.stats.movement_speed,
                    "life": base_ev.stats.life,
                    "energy_shield": base_ev.stats.energy_shield,
                },
                points=budgets,
                max_hops=max_hops,
                radius_expanded=outcome.radius_expanded,
                evaluated_count=outcome.evaluated_count,
                cache_hits=outcome.cache_hits,
                candidates_evaluated=outcome.candidates_evaluated,
                truncated_count=outcome.truncated_count,
                max_recalcs=MAX_EVAL_NEIGHBORS_RECALCS,
                candidates=cands_out,
                skipped=skipped_out,
                warnings=all_warnings,
            )
        )
    except InputError as exc:
        return ToolResult[NeighborsEvaluated](failure(exc))


@mcp.tool()
async def poe2_pob_optimize_start(
    slot: str = "main",
    objective: TreeObjective = "balanced",
    constraints: OptimizeConstraintsInput | None = None,
    method: OptimizeMethod = "greedy",
    beam_width: int = DEFAULT_BEAM_WIDTH,
    max_evaluations: int = DEFAULT_MAX_EVALUATIONS,
    max_seconds: float = DEFAULT_MAX_SECONDS,
    max_hops: int = DEFAULT_MAX_HOPS,
    include_keystone_branch: bool = True,
    seed_tree: list[int] | None = None,
    seed_overrides: dict[str, Literal["str", "dex", "int"]] | None = None,
    gear_template: GearTemplateName | None = None,
    weapon_type: str | None = None,
    level_band: int | None = None,
    config: dict[str, Any] | None = None,
) -> ToolResult[OptimizeStarted]:
    """Start an asynchronous read-only passive tree optimization job (1 concurrent job, full-reload default 1500/600s)."""
    if beam_width < 1 or beam_width > 20:
        return ToolResult[OptimizeStarted](
            failure(InputError("invalid_arguments", f"beam_width must be 1..20 (got {beam_width}).", "Use 1..20."))
        )
    if method == "beam" and beam_width < 2 and include_keystone_branch:
        return ToolResult[OptimizeStarted](
            failure(
                InputError(
                    "invalid_arguments",
                    "beam search with include_keystone_branch=true requires beam_width >= 2.",
                    "Pass beam_width >= 2 or set include_keystone_branch=false.",
                )
            )
        )
    if max_evaluations < 1 or max_evaluations > 3000:
        return ToolResult[OptimizeStarted](
            failure(
                InputError(
                    "invalid_arguments",
                    f"max_evaluations must be 1..3000 (got {max_evaluations}).",
                    f"Default for full_reload mode is {DEFAULT_MAX_EVALUATIONS}.",
                )
            )
        )
    if max_seconds <= 0 or max_seconds > 3600:
        return ToolResult[OptimizeStarted](
            failure(
                InputError(
                    "invalid_arguments",
                    f"max_seconds must be > 0 and <= 3600 (got {max_seconds}).",
                    f"Default is {DEFAULT_MAX_SECONDS}.",
                )
            )
        )
    if max_hops < 1 or max_hops > 20:
        return ToolResult[OptimizeStarted](
            failure(InputError("invalid_arguments", f"max_hops must be 1..20 (got {max_hops}).", "Use 1..20."))
        )

    try:
        jobs.ensure_no_active_job()
        build = slots.get(slot)
        if build is None:
            return ToolResult[OptimizeStarted](missing(slot))
        idx = await _get_index()
        # Re-check after potential await in _get_index() and snapshot synchronously without holding bridge.lock.
        jobs.ensure_no_active_job()
        build = slots.get(slot)
        if build is None:
            return ToolResult[OptimizeStarted](missing(slot))
        snapshot = copy.deepcopy(build)
        root = parse_xml(snapshot.xml)
        header = root.find("Build")
        if header is not None and not header.get("targetVersion"):
            header.set("targetVersion", idx.target_version)
        spec_el = active(root, "Tree", "Spec", "activeSpec", [])
        if spec_el is None:
            raise InputError(
                "tree_data_version_mismatch",
                "Build has no active passive tree Spec.",
                "Recreate the build with poe2_pob_create or load a full PoB2 export.",
            )
        idx.check_tree_version(spec_el.get("treeVersion"))
        cls_info = _resolve_build_class(root, snapshot, idx)
        state = extract_spec_state(spec_el, cls_info, idx)
        weapon_set_blocked = state.weapon_set_1 | state.weapon_set_2
        weapon_set_used = max(len(state.weapon_set_1), len(state.weapon_set_2))

        # Validate constraints & node lists synchronously before spawning the job.
        raw_constraints = (
            constraints.model_dump()
            if isinstance(constraints, OptimizeConstraintsInput)
            else (dict(constraints) if isinstance(constraints, dict) else None)
        )
        validated_excl: set[int] = set()
        if raw_constraints:
            validated_excl = _validate_node_id_list(
                raw_constraints.get("exclude_nodes"),
                class_info=cls_info,
                index=idx,
                blocked_nodes=weapon_set_blocked,
                field_name="constraints.exclude_nodes",
            )
            validated_req = _validate_node_id_list(
                raw_constraints.get("require_nodes"),
                class_info=cls_info,
                index=idx,
                blocked_nodes=weapon_set_blocked,
                field_name="constraints.require_nodes",
            )
            overlap = sorted(validated_excl & validated_req)
            if overlap:
                raise InputError(
                    "invalid_constraints",
                    f"Nodes cannot be in both exclude_nodes and require_nodes: {overlap}.",
                    "Remove overlapping node IDs from exclude_nodes or require_nodes.",
                )
            raw_constraints["exclude_nodes"] = sorted(validated_excl)
            raw_constraints["require_nodes"] = sorted(validated_req)

        # Validate optional seed_tree & seed_overrides.
        if seed_tree is not None:
            plan = apply_tree_op(
                current_normal=state.normal_nodes,
                target_nodes=seed_tree,
                mode="replace",
                cascade=False,
                class_info=cls_info,
                index=idx,
                blocked_nodes=weapon_set_blocked,
            )
            seed_normal = set(plan.normal_nodes)
        else:
            seed_normal = set(state.normal_nodes)

        # Reject seed trees (current slot or explicit seed_tree) that already allocate excluded nodes.
        seed_excl_overlap = sorted(seed_normal & validated_excl)
        if seed_excl_overlap:
            raise InputError(
                "invalid_constraints",
                f"Seed tree already allocates excluded node(s): {seed_excl_overlap}.",
                "Remove those node IDs from exclude_nodes or pass a seed_tree without them.",
            )

        # Only enforce passive budget synchronously when extra_points is already measured by PoB2;
        # freshly imported builds defer budget check until after live seed recalculation.
        has_measured_calc = snapshot.source == "pob_recalculated" and bool(snapshot.calc_meta)
        if has_measured_calc:
            extra_pts = int(snapshot.calc_meta.get("extra_points") or 0)
            quest_pts = idx.quest_points_for(snapshot.level or 1, snapshot.act)
            effective_bonus = snapshot.bonus_points if snapshot.bonus_points is not None else quest_pts
            passive_available = max(0, (snapshot.level or 1) - 1) + effective_bonus + extra_pts
            if len(seed_normal) + weapon_set_used > passive_available:
                raise InputError(
                    "points_over_budget",
                    f"Seed tree requires {len(seed_normal) + weapon_set_used} normal passive points, "
                    f"exceeding budget {passive_available}.",
                    "Reduce seed_tree nodes or increase level/act/bonus_points.",
                    context="optimize_start",
                )

        if seed_overrides is not None:
            manual_map = validate_node_overrides(seed_overrides, seed_normal, idx)
        elif seed_tree is not None:
            manual_map = {
                nid: attr
                for nid, attr in _manual_overrides_for_build(snapshot, state, seed_normal, idx).items()
            }
        else:
            manual_map = _manual_overrides_for_build(snapshot, state, seed_normal, idx)

        # Apply optional job-only gear_template / config overrides to snapshot XML only.
        job_warnings: list[str] = []
        applied_gear_map: dict[str, str] = {}
        effective_gear_template = snapshot.gear_template
        if gear_template is not None:
            band = select_level_band(snapshot.level or 1, level_band) if gear_template != "none" else None
            eff_weapon = weapon_type or snapshot.weapon_type
            gear_items, resolved_weapon, resolved_band = render_template_items(
                gear_template, eff_weapon, band or 10, class_name=cls_info.name
            )
            applied_gear_map = apply_gear_xml(root, gear_items)
            snapshot.gear_template = gear_template
            snapshot.weapon_type = resolved_weapon
            snapshot.level_band = resolved_band
            effective_gear_template = gear_template
            if gear_template == "none":
                job_warnings.append(
                    "gear_template is 'none': stats are reference-only without equipment."
                )

        pinned = snapshot.enemy_level_pinned
        req_enemy_lvl = snapshot.requested_enemy_level
        if config:
            pinned, req_enemy_lvl, cfg_warnings = apply_config_xml(
                root, config, idx, currently_pinned=snapshot.enemy_level_pinned
            )
            snapshot.enemy_level_pinned = pinned
            snapshot.requested_enemy_level = req_enemy_lvl
            job_warnings.extend(cfg_warnings)

        # Write level/act-band resistancePenalty onto the job XML if check_resistances is active
        # and neither explicit min_elemental_res nor explicit Config resistancePenalty is set,
        # so PoB2 itself computes exact resistances (including non-linear modifiers like % less res).
        res_penalty_patched = False
        check_res_enabled = bool((raw_constraints or {}).get("check_resistances", True))
        explicit_min_res = (raw_constraints or {}).get("min_elemental_res") is not None
        cfg_set_el = active(root, "Config", "ConfigSet", "activeConfigSet", [])
        has_explicit_res_pen = cfg_set_el is not None and any(
            el.get("name") == "resistancePenalty" for el in cfg_set_el.findall("Input")
        )
        if check_res_enabled and not explicit_min_res and not has_explicit_res_pen:
            assumed_pen = int(default_campaign_penalty(snapshot.level, snapshot.act))
            if assumed_pen != -60:
                apply_config_xml(
                    root,
                    {"resistance_penalty": assumed_pen},
                    idx,
                    currently_pinned=pinned,
                )
                res_penalty_patched = True

        snapshot_base_xml = serialize_xml(root)
        pinned_lvl = req_enemy_lvl if pinned else None
        needs_seed_recalc = bool(
            seed_tree is not None
            or seed_overrides is not None
            or gear_template is not None
            or config
            or res_penalty_patched
            or not has_measured_calc
        )
        # Drop large raw XML / equipped_text from snapshot metadata holder now that snapshot_base_xml is serialized.
        snapshot_meta = copy.copy(snapshot)
        snapshot_meta.xml = ""
        snapshot_meta.equipped_text = {}

        job_id = jobs.new_job_id()
        job = OptimizationJob(
            job_id=job_id,
            slot=slot,
            method=method,
            objective=objective,
            beam_width=beam_width,
            max_evaluations=max_evaluations,
            max_seconds=max_seconds,
            max_hops=max_hops,
            gear_template=effective_gear_template,
            warnings=list(dict.fromkeys(list(snapshot.warnings) + job_warnings)),
        )
        # Keep lightweight snapshot metadata needed to format points/config on optimize_result.
        job._snapshot_meta = snapshot_meta  # type: ignore[attr-defined]

        async def _job_coro():
            gear_verified = not bool(applied_gear_map)

            async def _recalc_bg(
                candidate_xml: str, deadline: float | None, max_attempts: int
            ) -> tuple[Build, dict[str, Any]]:
                nonlocal gear_verified
                await asyncio.sleep(0)
                if job.cancel_requested:
                    raise EvaluationCancelled()
                eff_deadline = deadline if deadline is not None else evaluator.deadline
                try:
                    async with bridge.background_lock(
                        on_pause=job.mark_paused,
                        on_resume=job.mark_resumed,
                        cancel_event=job.cancel_event,
                        deadline=eff_deadline,
                    ):
                        if job.cancel_requested:
                            raise EvaluationCancelled()
                        new_b, calc = await _recalc_candidate_locked(
                            candidate_xml,
                            idx,
                            base_build=snapshot_meta,
                            pinned_enemy_level=pinned_lvl,
                            deadline=eff_deadline,
                            max_attempts=max_attempts,
                        )
                        if not gear_verified:
                            verify_gear_template_applied(new_b.equipped_text, applied_gear_map)
                            gear_verified = True
                        _enrich_config_summary(new_b, calc, idx)
                        return new_b, calc
                except BackgroundLockCancelled:
                    raise EvaluationCancelled() from None
                except TimeoutError:
                    raise EvaluationBudgetExhausted("max_seconds") from None

            evaluator = TreeEvaluator(
                base_xml=snapshot_base_xml,
                class_info=cls_info,
                spec_state=state,
                index=idx,
                recalc_fn=_recalc_bg,
                max_evaluations=max_evaluations,
                max_seconds=max_seconds,
                cancel_check=lambda: job.cancel_requested,
            )

            if needs_seed_recalc:
                try:
                    seed_ev = await evaluator.evaluate(seed_normal, manual_map)
                except EvaluationCancelled:
                    job.evaluated_count = evaluator.real_evaluations
                    job.cache_hits = evaluator.cache_hits
                    job.error = InputError(
                        "job_cancelled",
                        "Optimization job was cancelled before the seed tree completed evaluation.",
                        "Start a new optimization job.",
                    )
                    raise asyncio.CancelledError() from None
                except EvaluationBudgetExhausted as exc:
                    job.evaluated_count = evaluator.real_evaluations
                    job.cache_hits = evaluator.cache_hits
                    raise InputError(
                        "seed_evaluation_incomplete",
                        f"Seed tree evaluation did not complete before {exc.reason} limit; no verified tree was produced.",
                        "Increase max_evaluations or max_seconds so the seed tree can complete evaluation.",
                    ) from exc
                except TreeRejectedError as exc:
                    job.evaluated_count = evaluator.real_evaluations
                    job.cache_hits = evaluator.cache_hits
                    raise InputError(
                        exc.reason,
                        f"Could not evaluate seed tree: {exc.detail}",
                        "Check seed tree validity and retry.",
                    ) from exc
            else:
                base_overrides = _resolved_overrides_for_build(snapshot, state, idx)
                seed_ev = EvaluatedTree.from_build(
                    normal_nodes=frozenset(seed_normal),
                    overrides=base_overrides,
                    cache_key=make_tree_cache_key(seed_normal, base_overrides),
                    build=snapshot,
                    calc=snapshot.calc_meta,
                )
                evaluator.seed_cache(seed_ev)

            budgets = _point_budgets_from_calc(snapshot_meta, seed_ev.calc, idx)
            if budgets.passive.used > budgets.passive.available:
                job.evaluated_count = evaluator.real_evaluations
                job.cache_hits = evaluator.cache_hits
                raise InputError(
                    "points_over_budget",
                    f"Seed tree uses {budgets.passive.used} normal passive points, "
                    f"exceeding measured budget {budgets.passive.available}.",
                    "Reduce seed_tree nodes or increase level/act/bonus_points.",
                    context="optimize_start",
                )
            constraint_spec = build_constraint_spec(
                raw_constraints,
                level=snapshot_meta.level,
                act=snapshot_meta.act,
                settings=settings,
            )
            return await run_tree_optimization(
                seed_evaluated=seed_ev,
                manual_overrides=manual_map,
                class_info=cls_info,
                spec_state=state,
                index=idx,
                evaluator=evaluator,
                constraint_spec=constraint_spec,
                objective=objective,
                method=method,
                beam_width=beam_width,
                max_hops=max_hops,
                passive_available=budgets.passive.available,
                include_keystone_branch=include_keystone_branch,
                on_progress=job.record_progress,
            )

        jobs.start(job, _job_coro())
        return ToolResult[OptimizeStarted](
            OptimizeStarted(
                **metadata("pob_recalculated"),
                slot=slot,
                job_id=job.job_id,
                state=job.state,
                method=method,
                objective=objective,
                beam_width=beam_width,
                max_evaluations=max_evaluations,
                max_seconds=max_seconds,
                max_hops=max_hops,
                evaluation_mode=EVALUATION_MODE,
                warnings=list(job.warnings),
            )
        )
    except InputError as exc:
        return ToolResult[OptimizeStarted](failure(exc))


@mcp.tool()
def poe2_pob_optimize_status(job_id: str) -> ToolResult[OptimizeStatus]:
    """Check progress, state (running/paused/done/cancelled/failed), and current best stats of an optimization job."""
    try:
        job = jobs.get(job_id)
    except InputError as exc:
        return ToolResult[OptimizeStatus](failure(exc))

    return ToolResult[OptimizeStatus](
        OptimizeStatus(
            **metadata("pob_recalculated"),
            slot=job.slot,
            job_id=job.job_id,
            state=job.state,
            evaluated_count=job.evaluated_count,
            cache_hits=job.cache_hits,
            max_evaluations=job.max_evaluations,
            max_seconds=job.max_seconds,
            elapsed_seconds=round(job.elapsed_seconds(), 4),
            method=job.method,
            objective=job.objective,
            evaluation_mode=job.evaluation_mode,
            best_stats=job.best_stats,
            best_hard_satisfied=job.best_hard_satisfied,
            error=job.error.code if job.error is not None else None,
            warnings=list(job.warnings),
        )
    )


@mcp.tool()
async def poe2_pob_optimize_result(job_id: str) -> OptimizeResultOutput:
    """Retrieve the completed or cancelled optimization result without mutating any build slot."""
    try:
        job = jobs.get(job_id)
    except InputError as exc:
        return OptimizeResultOutput(failure(exc))

    if job.is_active:
        return OptimizeResultOutput(
            failure(
                InputError(
                    "job_not_finished",
                    f"Optimization job {job_id!r} is still {job.state} ({job.evaluated_count}/{job.max_evaluations} evaluated).",
                    "Poll poe2_pob_optimize_status until state is done or cancelled.",
                )
            )
        )
    if job.state == "failed":
        return OptimizeResultOutput(
            failure(
                job.error
                or InputError("pob_calc_failed", "Optimization job failed.", "Check build and retry.")
            )
        )
    if job.outcome is None:
        return OptimizeResultOutput(
            failure(
                job.error
                or InputError(
                    "job_cancelled",
                    f"Optimization job {job_id!r} terminated before producing any verified tree.",
                    "Start a new optimization job.",
                )
            )
        )

    try:
        idx = await _get_index()
    except InputError as exc:
        return OptimizeResultOutput(failure(exc))

    outcome = job.outcome
    best_ev = outcome.best_state.evaluated
    snapshot_meta = getattr(job, "_snapshot_meta", None)
    assert snapshot_meta is not None
    best_points = _point_budgets_from_calc(snapshot_meta, best_ev.calc, idx)
    best_tree = OptimizedTree(
        nodes=sorted(best_ev.normal_nodes),
        node_overrides=_format_overrides_out(best_ev.overrides),
        points=best_points,
    )
    all_warnings = list(dict.fromkeys(list(job.warnings) + list(best_ev.warnings)))
    terminal_state: Literal["done", "cancelled"] = "cancelled" if outcome.cancelled else "done"

    if not outcome.hard_satisfied:
        return OptimizeResultOutput(
            OptimizeUnsatisfiable(
                **metadata("pob_recalculated"),
                error="constraints_unsatisfiable",
                error_detail=(
                    f"No evaluated tree satisfied all hard constraints "
                    f"(closest violations: {', '.join(outcome.best_state.assessment.violations)})."
                ),
                hint="Inspect deficit_breakdown and closest_tree, or relax constraints / upgrade gear template.",
                context=job.job_id,
                slot=job.slot,
                job_id=job.job_id,
                state=terminal_state,
                evaluated_count=outcome.evaluated_count,
                cache_hits=outcome.cache_hits,
                method=job.method,
                objective=job.objective,
                ranking_mode=outcome.ranking_mode,
                evaluation_mode=job.evaluation_mode,
                constraints_applied=outcome.constraints_applied,
                gear_template=job.gear_template,
                config_summary=best_ev.stats.config_summary,
                optimality="best_of_evaluated",
                closest_tree=best_tree,
                closest_stats=best_ev.stats,
                deficit_breakdown=dict(outcome.best_state.assessment.deficits),
                constraint_violations=list(outcome.best_state.assessment.violations),
                truncated=outcome.truncated,
                truncation_reason=outcome.truncation_reason,
                elapsed_seconds=round(outcome.elapsed_seconds, 4),
                warnings=all_warnings,
            )
        )

    pareto_entries = [
        ParetoEntry(
            nodes=sorted(st.evaluated.normal_nodes),
            node_overrides=_format_overrides_out(st.evaluated.overrides),
            points_used=len(st.evaluated.normal_nodes),
            full_dps=st.evaluated.stats.full_dps,
            total_ehp=st.evaluated.stats.total_ehp,
            movement_speed=st.evaluated.stats.movement_speed,
            life=st.evaluated.stats.life,
            energy_shield=st.evaluated.stats.energy_shield,
            path_summary=_path_summary_entries(st.acquired_major, idx),
        )
        for st in outcome.pareto
    ]

    return OptimizeResultOutput(
        OptimizeResult(
            **metadata("pob_recalculated"),
            slot=job.slot,
            job_id=job.job_id,
            state=terminal_state,
            best_tree=best_tree,
            stats=best_ev.stats,
            evaluated_count=outcome.evaluated_count,
            cache_hits=outcome.cache_hits,
            method=job.method,
            objective=job.objective,
            ranking_mode=outcome.ranking_mode,
            evaluation_mode=job.evaluation_mode,
            constraints_applied=outcome.constraints_applied,
            gear_template=job.gear_template,
            config_summary=best_ev.stats.config_summary,
            path_summary=_path_summary_entries(outcome.best_state.acquired_major, idx),
            optimality="best_of_evaluated",
            pareto=pareto_entries,
            pareto_note="byproduct_of_search",
            truncated=outcome.truncated,
            truncation_reason=outcome.truncation_reason,
            elapsed_seconds=round(outcome.elapsed_seconds, 4),
            warnings=all_warnings,
        )
    )


@mcp.tool()
async def poe2_pob_optimize_cancel(job_id: str) -> ToolResult[OptimizeCancelled]:
    """Cancel a running optimization job at the next evaluation boundary while keeping the best candidate so far."""
    try:
        job = await jobs.cancel(job_id, wait_timeout=min(settings.calc_timeout, 5.0))
    except InputError as exc:
        return ToolResult[OptimizeCancelled](failure(exc))

    warnings = list(job.warnings)
    if job.state == "done":
        warnings.append("Job had already finished before cancellation.")
    return ToolResult[OptimizeCancelled](
        OptimizeCancelled(
            **metadata("pob_recalculated"),
            slot=job.slot,
            job_id=job.job_id,
            state=job.state,
            evaluated_count=job.evaluated_count,
            best_available=job.outcome is not None or job.best_stats is not None,
            warnings=warnings,
        )
    )


@mcp.tool()
async def poe2_pob_snapshot(slot: str, label: str) -> ToolResult[SnapshotCreated]:
    """Capture an immutable progression snapshot of a slot's committed build state into a separate store (max 32)."""
    if not isinstance(label, str) or not label.strip():
        return ToolResult[SnapshotCreated](
            failure(
                InputError(
                    "invalid_arguments",
                    "label must be a non-empty string.",
                    "Provide a descriptive snapshot label such as 'Lv14 Act2開始'.",
                    context="snapshot",
                )
            )
        )
    if len(label) > MAX_LABEL_LENGTH:
        return ToolResult[SnapshotCreated](
            failure(
                InputError(
                    "invalid_arguments",
                    f"label must be at most {MAX_LABEL_LENGTH} characters (got {len(label)}).",
                    f"Shorten label to {MAX_LABEL_LENGTH} characters or fewer.",
                    context="snapshot",
                )
            )
        )
    async with bridge.lock:
        build = slots.get(slot)
        if build is None:
            return ToolResult[SnapshotCreated](missing(slot))
        try:
            snapshot_store.ensure_capacity()
            idx = await _get_index_locked()
            root = parse_xml(build.xml)
            spec_el = active(root, "Tree", "Spec", "activeSpec", [])
            if spec_el is None:
                raise InputError(
                    "tree_data_version_mismatch",
                    "Build has no active passive tree Spec.",
                    "Recreate the build with poe2_pob_create or load a full PoB2 export.",
                )
            idx.check_tree_version(spec_el.get("treeVersion"))
            cls_info = _resolve_build_class(root, build, idx)
            state = extract_spec_state(spec_el, cls_info, idx)
            budgets = _point_budgets_for_state(build, state, idx)
            snapshot_id = snapshot_store.peek_next_id()
            snap = capture_build_snapshot(
                snapshot_id=snapshot_id,
                label=label,
                slot=slot,
                patch=settings.patch,
                league=settings.league,
                build=build,
                root=root,
                class_info=cls_info,
                spec_state=state,
                points=budgets,
                index=idx,
            )
            stored_count = snapshot_store.add(snap)
        except InputError as exc:
            return ToolResult[SnapshotCreated](failure(exc))

    return ToolResult[SnapshotCreated](
        snapshot_to_created_result(
            snap,
            stored_count=stored_count,
            max_snapshots=snapshot_store.max_snapshots,
        )
    )


@mcp.tool()
def poe2_pob_export_progression(snapshots: list[str]) -> ToolResult[ProgressionExported]:
    """Export ordered snapshots as PoB2 share codes with typed tree, override, skill, template, and stat diffs."""
    try:
        ordered = snapshot_store.get_many(list(snapshots))
        entries = [snapshot_to_progression_entry(snap) for snap in ordered]
    except InputError as exc:
        return ToolResult[ProgressionExported](failure(exc))

    diffs = [diff_snapshots(ordered[i], ordered[i + 1]) for i in range(len(ordered) - 1)]

    warnings: list[str] = []

    unique_patches = list(dict.fromkeys(snap.patch for snap in ordered))
    if len(unique_patches) == 1:
        top_patch = unique_patches[0]
    else:
        top_patch = "mixed"
        warnings.append(
            f"Snapshots have mixed patches ({', '.join(unique_patches)}); inspect each snapshot's patch field."
        )

    unique_leagues = list(dict.fromkeys(snap.league for snap in ordered))
    if len(unique_leagues) == 1:
        top_league = unique_leagues[0]
    else:
        top_league = "mixed"
        warnings.append(
            f"Snapshots have mixed leagues ({', '.join(unique_leagues)}); inspect each snapshot's league field."
        )

    unique_sources = list(dict.fromkeys(snap.source for snap in ordered))
    if len(unique_sources) == 1:
        top_source = unique_sources[0]
    else:
        top_source = "mixed"
        warnings.append(
            f"Snapshots have mixed stat sources ({', '.join(unique_sources)}); inspect each snapshot's source field."
        )

    classes = list(dict.fromkeys(snap.character_class for snap in ordered))
    if len(classes) > 1:
        warnings.append(
            f"Snapshots span multiple character classes ({', '.join(classes)})."
        )

    return ToolResult[ProgressionExported](
        ProgressionExported(
            patch=top_patch,
            league=top_league,
            source=top_source,
            snapshot_ids=[snap.snapshot_id for snap in ordered],
            snapshots=entries,
            diffs=diffs,
            warnings=warnings,
        )
    )


def main() -> None:
    if sys.argv[1:2] == ["setup"]:
        setup_cli()
        return
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
