import asyncio
import base64
import re
import sys
import zlib
from collections import Counter
from contextlib import asynccontextmanager
from typing import Annotated, Literal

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
from .bridge import Bridge
from .build import Build, parse_build
from .codec import MAX_CODE, InputError, decode, too_large
from .fetcher import fetch
from .items import differences, normalize
from .market import Filter, Objective, base_name, price_guard, search, weapon_category
from .results import (
    Applied,
    Audited,
    Evaluated,
    Exported,
    Failure,
    Loaded,
    Measured,
    ToolResult,
)
from .runtime import setup_cli
from .settings import read_settings

bridge = Bridge()


@asynccontextmanager
async def lifespan(_server):
    try:
        yield {}
    finally:
        await bridge.close()


mcp = FastMCP("poe2-advisor", lifespan=lifespan)
settings = read_settings()
slots: dict[str, Build] = {}


def metadata(source: str) -> dict[str, str]:
    return {"patch": settings.patch, "league": settings.league, "source": source}


def failure(exc: InputError) -> Failure:
    return Failure(**metadata("poe2_advisor"), error=exc.code, error_detail=str(exc), hint=exc.hint)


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
            after = parse_build(*decode(raw["after"]))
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
    if format == "code":
        value = base64.urlsafe_b64encode(zlib.compress(value.encode("utf-8"))).decode("ascii")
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


def main() -> None:
    if sys.argv[1:2] == ["setup"]:
        setup_cli()
        return
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
