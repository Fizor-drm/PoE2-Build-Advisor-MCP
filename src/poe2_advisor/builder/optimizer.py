"""Phase B candidate evaluation, scoring, constraint assessment, greedy/beam search, and Pareto extraction."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from ..build import ELEMENTS, Build, Stats, active
from ..codec import InputError, parse_xml
from ..items import delta, differences
from ..settings import Settings
from .editor import apply_tree_xml, serialize_xml
from .index import AttrName, ClassInfo, GameIndex
from .tree import (
    FrontierCandidate,
    SpecTreeState,
    compute_frontier,
    deterministic_shortest_path,
    extract_spec_state,
    resolve_auto_overrides,
)

TreeObjective = Literal["balanced", "dps", "ehp", "act_run"]
OptimizeMethod = Literal["greedy", "beam"]

EVALUATION_MODE: Literal["full_reload"] = "full_reload"
MAX_EVAL_NEIGHBORS_RECALCS = 40
DEFAULT_MAX_EVALUATIONS = 1500
DEFAULT_MAX_SECONDS = 600.0
DEFAULT_BEAM_WIDTH = 5
DEFAULT_MAX_HOPS = 4
DEFAULT_STEP_CANDIDATE_CAP = 40
DEFAULT_SOFT_PENALTY_PER_PCT = 0.02

OBJECTIVE_WEIGHTS: dict[TreeObjective, tuple[float, float, float]] = {
    "balanced": (0.5, 0.5, 0.0),
    "dps": (0.8, 0.2, 0.0),
    "ehp": (0.2, 0.8, 0.0),
    "act_run": (0.4, 0.4, 0.2),
}

TreeCacheKey = tuple[frozenset[int], tuple[tuple[int, AttrName], ...]]


class _StatsCarrier(Protocol):
    stats: Stats
    saved: dict[str, float | None]
    keystones: list[str] | tuple[str, ...]


class EvaluationBudgetExhausted(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class EvaluationCancelled(Exception):
    pass


class TreeRejectedError(Exception):
    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail or reason


def make_tree_cache_key(
    normal_nodes: set[int] | frozenset[int],
    overrides: dict[int, tuple[AttrName, bool]] | dict[int, AttrName],
) -> TreeCacheKey:
    """Canonical key combining allocated normal node set and finalized attribute overrides."""
    normalized: list[tuple[int, AttrName]] = []
    for nid, val in overrides.items():
        attr: AttrName = val[0] if isinstance(val, tuple) else val
        normalized.append((nid, attr))
    normalized.sort(key=lambda item: item[0])
    return (frozenset(normal_nodes), tuple(normalized))


def _cache_key_sort(key: TreeCacheKey) -> tuple[tuple[int, ...], tuple[tuple[int, str], ...]]:
    return (tuple(sorted(key[0])), key[1])


@dataclass(frozen=True)
class GainResult:
    gain: float
    gain_per_point: float
    ranking_mode: Literal["relative", "absolute"]
    main_skill_unset: bool
    dps_delta: float | None
    ehp_delta: float | None
    ms_delta: float | None


def compute_tree_gain(
    baseline: _StatsCarrier,
    candidate: _StatsCarrier,
    objective: TreeObjective,
    path_cost: int = 1,
) -> GainResult:
    """Compute objective gain and gain_per_point using §6 definitions and zero-baseline fallback."""
    base_dps = baseline.stats.full_dps
    base_ehp = baseline.stats.total_ehp
    base_ms = baseline.stats.movement_speed
    main_skill_unset = baseline.stats.config_summary.main_skill is None

    dps_d = delta(base_dps, candidate.stats.full_dps)
    ehp_d = delta(base_ehp, candidate.stats.total_ehp)
    ms_d = delta(base_ms, candidate.stats.movement_speed)

    total_base_ms = (100.0 + base_ms) if base_ms is not None else None
    relative_ok = (
        not main_skill_unset
        and base_dps is not None
        and base_dps > 0
        and base_ehp is not None
        and base_ehp > 0
        and (objective != "act_run" or (total_base_ms is not None and total_base_ms > 0))
    )
    ranking_mode: Literal["relative", "absolute"] = "relative" if relative_ok else "absolute"

    w_dps, w_ehp, w_ms = OBJECTIVE_WEIGHTS[objective]
    if ranking_mode == "relative":
        assert base_dps is not None and base_ehp is not None
        g_dps = (dps_d / base_dps) if dps_d is not None else 0.0
        g_ehp = (ehp_d / base_ehp) if ehp_d is not None else 0.0
        g_ms = (
            (ms_d / total_base_ms)
            if (ms_d is not None and total_base_ms is not None and total_base_ms > 0)
            else 0.0
        )
    else:
        g_dps = 0.0 if main_skill_unset else (dps_d or 0.0)
        g_ehp = ehp_d or 0.0
        g_ms = ms_d or 0.0

    gain = w_dps * g_dps + w_ehp * g_ehp + w_ms * g_ms
    cost = max(1, path_cost)
    return GainResult(
        gain=gain,
        gain_per_point=gain / cost,
        ranking_mode=ranking_mode,
        main_skill_unset=main_skill_unset,
        dps_delta=dps_d,
        ehp_delta=ehp_d,
        ms_delta=ms_d,
    )


def ranking_warnings(ranking_mode: str, main_skill_unset: bool) -> list[str]:
    warnings: list[str] = []
    if ranking_mode == "absolute":
        warnings.append(
            "Baseline full_dps or total_ehp is zero or unavailable; switched to absolute delta ranking."
        )
    if main_skill_unset:
        warnings.append(
            "main_skill_unset: No main active skill is set; results are reference-only without DPS evaluation."
        )
    return warnings


@dataclass(frozen=True)
class ConstraintSpec:
    exclude_nodes: frozenset[int] = frozenset()
    require_nodes: frozenset[int] = frozenset()
    check_resistances: bool = True
    elemental_res_cap: float = 75.0
    elemental_res_explicit: bool = False
    assumed_penalty: float = -60.0
    min_chaos_res: float | None = None
    check_attributes: bool = True
    check_life_es: bool = True
    min_life: float = 0.0
    min_es: float = 0.0
    min_es_explicit: bool = False
    soft_penalty_per_pct: float = DEFAULT_SOFT_PENALTY_PER_PCT

    def to_summary(self, pob_penalty: float) -> dict[str, Any]:
        return {
            "exclude_nodes": sorted(self.exclude_nodes),
            "require_nodes": sorted(self.require_nodes),
            "check_resistances": self.check_resistances,
            "elemental_res_cap": self.elemental_res_cap,
            "elemental_res_explicit": self.elemental_res_explicit,
            "assumed_campaign_penalty": self.assumed_penalty,
            "pob_active_penalty": pob_penalty,
            "min_chaos_res": self.min_chaos_res,
            "check_attributes": self.check_attributes,
            "check_life_es": self.check_life_es,
            "min_life": self.min_life,
            "min_es": self.min_es,
            "soft_penalty_per_pct": self.soft_penalty_per_pct,
        }


def default_campaign_penalty(level: int | None, act: int | None) -> float:
    """Level/act-band elemental resistance penalty premise (§6)."""
    if act is not None:
        if act <= 2:
            return 0.0
        if act == 3:
            return -30.0
        return -60.0
    lvl = level or 1
    if lvl < 35:
        return 0.0
    if lvl < 55:
        return -30.0
    return -60.0


def build_constraint_spec(
    raw_constraints: dict[str, Any] | None,
    *,
    level: int | None,
    act: int | None,
    settings: Settings,
) -> ConstraintSpec:
    cfg = raw_constraints or {}
    band = max(
        (b for b in settings.bands if level and b.min_level <= level),
        key=lambda b: b.min_level,
        default=None,
    )
    default_life = float(band.life) if band else 0.0
    default_es = float(band.energy_shield) if band else 0.0

    min_elem = cfg.get("min_elemental_res")
    min_life = cfg.get("min_life")
    min_es = cfg.get("min_es")
    min_chaos = cfg.get("min_chaos_res")

    return ConstraintSpec(
        exclude_nodes=frozenset(int(x) for x in (cfg.get("exclude_nodes") or ())),
        require_nodes=frozenset(int(x) for x in (cfg.get("require_nodes") or ())),
        check_resistances=bool(cfg.get("check_resistances", True)),
        elemental_res_cap=float(min_elem) if min_elem is not None else 75.0,
        elemental_res_explicit=min_elem is not None,
        assumed_penalty=default_campaign_penalty(level, act),
        min_chaos_res=float(min_chaos) if min_chaos is not None else None,
        check_attributes=bool(cfg.get("check_attributes", True)),
        check_life_es=bool(cfg.get("check_life_es", True)),
        min_life=float(min_life) if min_life is not None else default_life,
        min_es=float(min_es) if min_es is not None else default_es,
        min_es_explicit=min_es is not None,
        soft_penalty_per_pct=float(cfg.get("soft_penalty_weight", DEFAULT_SOFT_PENALTY_PER_PCT)),
    )


def _pob_active_penalty(stats: Stats) -> float:
    raw = stats.config_summary.inputs.get("resistancePenalty")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    return -60.0


@dataclass(frozen=True)
class ConstraintAssessment:
    hard_satisfied: bool
    deficit_pct_units: float
    deficits: dict[str, float]
    missing_required_nodes: tuple[int, ...]
    violations: tuple[str, ...]


def assess_constraints(
    carrier: _StatsCarrier,
    normal_nodes: set[int] | frozenset[int],
    calc: dict[str, Any],
    spec: ConstraintSpec,
) -> ConstraintAssessment:
    """Assess hard constraints and soft deficit magnitude using PoB2 measured stats only (no linear res math)."""
    stats = carrier.stats
    ci = "Chaos Inoculation" in carrier.keystones
    deficits: dict[str, float] = {}
    violations: list[str] = []
    pct_units = 0.0

    # 1. Required & excluded nodes
    missing_req = tuple(sorted(spec.require_nodes - normal_nodes))
    if missing_req:
        deficits["missing_required_nodes"] = float(len(missing_req))
        pct_units += 100.0 * len(missing_req)
        for nid in missing_req:
            violations.append(f"missing_required_node:{nid}")

    forbidden_alloc = tuple(sorted(spec.exclude_nodes & normal_nodes))
    if forbidden_alloc:
        deficits["excluded_nodes_allocated"] = float(len(forbidden_alloc))
        pct_units += 100.0 * len(forbidden_alloc)
        for nid in forbidden_alloc:
            violations.append(f"excluded_node_allocated:{nid}")

    # 2. Elemental & chaos resistances (measured directly by PoB2 under job's configured resistancePenalty)
    if spec.check_resistances:
        for elem in ELEMENTS:
            cur = stats.resistances.get(elem)
            if cur is None:
                deficits[f"{elem}_res"] = round(max(1.0, spec.elemental_res_cap), 4)
                pct_units += max(1.0, spec.elemental_res_cap)
                violations.append(f"{elem}_resistance_unavailable")
                continue
            shortfall = max(0.0, spec.elemental_res_cap - cur)
            if shortfall > 1e-6:
                deficits[f"{elem}_res"] = round(shortfall, 4)
                pct_units += shortfall
                violations.append(f"{elem}_resistance_below_cap")

        if spec.min_chaos_res is not None and not ci:
            chaos = stats.resistances.get("chaos")
            if chaos is None:
                deficits["chaos_res"] = round(max(1.0, abs(spec.min_chaos_res)), 4)
                pct_units += max(1.0, abs(spec.min_chaos_res))
                violations.append("chaos_resistance_unavailable")
            else:
                shortfall = max(0.0, spec.min_chaos_res - chaos)
                if shortfall > 1e-6:
                    deficits["chaos_res"] = round(shortfall, 4)
                    pct_units += shortfall
                    violations.append("chaos_resistance_below_target")

    # 3. Attribute requirements (already includes resolved auto overrides)
    if spec.check_attributes:
        for attr, saved_key in (("str", "Str"), ("dex", "Dex"), ("int", "Int")):
            cur_val = calc.get(attr)
            if cur_val is None:
                cur_val = carrier.saved.get(saved_key)
            req_val = calc.get(f"req_{attr}")
            if req_val is None:
                req_val = carrier.saved.get(f"Req{saved_key}")
            if cur_val is None:
                deficits[attr] = 100.0
                pct_units += 100.0
                violations.append(f"{attr}_unavailable")
            elif req_val is not None:
                shortfall = max(0.0, float(req_val) - float(cur_val))
                if shortfall > 1e-6:
                    deficits[attr] = round(shortfall, 4)
                    pct_units += 100.0 * shortfall / max(float(req_val), 10.0)
                    violations.append(f"insufficient_{attr}")

    # 4. Life / ES guidelines (reusing audit.py rules; missing required stats fail hard check)
    if spec.check_life_es:
        if not ci and spec.min_life > 0:
            if stats.life is None:
                deficits["life"] = round(spec.min_life, 4)
                pct_units += 100.0
                violations.append("life_unavailable")
            else:
                shortfall = max(0.0, spec.min_life - stats.life)
                if shortfall > 1e-6:
                    deficits["life"] = round(shortfall, 4)
                    pct_units += 100.0 * shortfall / max(spec.min_life, 100.0)
                    violations.append("low_life")
        if spec.min_es > 0:
            if stats.energy_shield is None:
                if spec.min_es_explicit or ci:
                    deficits["energy_shield"] = round(spec.min_es, 4)
                    pct_units += 100.0
                    violations.append("energy_shield_unavailable")
            else:
                check_es = spec.min_es_explicit or ci or stats.energy_shield > 0
                if check_es:
                    shortfall = max(0.0, spec.min_es - stats.energy_shield)
                    if shortfall > 1e-6:
                        deficits["energy_shield"] = round(shortfall, 4)
                        pct_units += 100.0 * shortfall / max(spec.min_es, 100.0)
                        violations.append("low_energy_shield")

    return ConstraintAssessment(
        hard_satisfied=(len(violations) == 0),
        deficit_pct_units=pct_units,
        deficits=deficits,
        missing_required_nodes=missing_req,
        violations=tuple(violations),
    )


def _node_helps_deficits(
    cand: FrontierCandidate,
    assessment: ConstraintAssessment,
    index: GameIndex,
) -> bool:
    if assessment.hard_satisfied:
        return False
    missing_req = set(assessment.missing_required_nodes)
    if missing_req and (cand.node_id in missing_req or bool(missing_req.intersection(cand.path))):
        return True

    deficits = assessment.deficits
    need_fire = "fire_res" in deficits
    need_cold = "cold_res" in deficits
    need_light = "lightning_res" in deficits
    need_chaos = "chaos_res" in deficits
    need_str = "str" in deficits
    need_dex = "dex" in deficits
    need_int = "int" in deficits
    need_life = "life" in deficits
    need_es = "energy_shield" in deficits

    for nid in cand.path:
        node = index.nodes.get(nid)
        if node is None:
            continue
        if (need_str or need_dex or need_int) and node.attribute_choice:
            return True
        for line in node.stats:
            low = line.lower()
            if "reduced" in low or "less" in low:
                continue
            if (need_fire or need_cold or need_light) and "all elemental resistances" in low:
                return True
            if need_fire and "fire resistance" in low:
                return True
            if need_cold and "cold resistance" in low:
                return True
            if need_light and "lightning resistance" in low:
                return True
            if need_chaos and "chaos resistance" in low:
                return True
            if (need_str or need_dex or need_int) and "all attributes" in low:
                return True
            if need_str and "strength" in low:
                return True
            if need_dex and "dexterity" in low:
                return True
            if need_int and "intelligence" in low:
                return True
            if need_life and "maximum life" in low:
                return True
            if need_es and "energy shield" in low:
                return True
    return False


def prioritize_frontier_for_repair(
    candidates: list[FrontierCandidate],
    assessment: ConstraintAssessment,
    index: GameIndex,
) -> list[FrontierCandidate]:
    """Place deficit-repairing candidates ahead of non-repair candidates while preserving static priority."""
    if assessment.hard_satisfied:
        return candidates
    repair: list[FrontierCandidate] = []
    other: list[FrontierCandidate] = []
    for cand in candidates:
        if _node_helps_deficits(cand, assessment, index):
            repair.append(cand)
        else:
            other.append(cand)
    return repair + other


_COMPACT_SAVED_KEYS = (
    "Str",
    "Dex",
    "Int",
    "ReqStr",
    "ReqDex",
    "ReqInt",
    "FireResistOverCap",
    "ColdResistOverCap",
    "LightningResistOverCap",
)


@dataclass(frozen=True)
class EvaluatedTree:
    """Lightweight measurement record stored in cache / search states (retains NO Build.xml or equipped_text)."""

    normal_nodes: frozenset[int]
    overrides: dict[int, tuple[AttrName, bool]]
    cache_key: TreeCacheKey
    stats: Stats
    saved: dict[str, float | None]
    keystones: tuple[str, ...]
    warnings: tuple[str, ...]
    calc: dict[str, Any]

    @classmethod
    def from_build(
        cls,
        *,
        normal_nodes: frozenset[int],
        overrides: dict[int, tuple[AttrName, bool]],
        cache_key: TreeCacheKey,
        build: Build,
        calc: dict[str, Any],
    ) -> EvaluatedTree:
        compact_saved = {k: build.saved.get(k) for k in _COMPACT_SAVED_KEYS if k in build.saved}
        compact_calc = {k: v for k, v in calc.items() if k != "_attempts"}
        return cls(
            normal_nodes=normal_nodes,
            overrides=dict(overrides),
            cache_key=cache_key,
            stats=build.stats,
            saved=compact_saved,
            keystones=tuple(build.keystones),
            warnings=tuple(build.warnings),
            calc=compact_calc,
        )

    @property
    def attrs(self) -> dict[AttrName, float]:
        return {
            "str": float(
                self.calc.get("str")
                if self.calc.get("str") is not None
                else (self.saved.get("Str") or 0.0)
            ),
            "dex": float(
                self.calc.get("dex")
                if self.calc.get("dex") is not None
                else (self.saved.get("Dex") or 0.0)
            ),
            "int": float(
                self.calc.get("int")
                if self.calc.get("int") is not None
                else (self.saved.get("Int") or 0.0)
            ),
        }

    @property
    def req_attrs(self) -> dict[AttrName, float]:
        return {
            "str": float(
                self.calc.get("req_str")
                if self.calc.get("req_str") is not None
                else (self.saved.get("ReqStr") or 0.0)
            ),
            "dex": float(
                self.calc.get("req_dex")
                if self.calc.get("req_dex") is not None
                else (self.saved.get("ReqDex") or 0.0)
            ),
            "int": float(
                self.calc.get("req_int")
                if self.calc.get("req_int") is not None
                else (self.saved.get("ReqInt") or 0.0)
            ),
        }


RecalcCallback = Callable[[str, float | None, int], Awaitable[tuple[Build, dict[str, Any]]]]


def _verify_saved_tree(
    new_build: Build,
    expected_normal: frozenset[int],
    expected_overrides: dict[int, tuple[AttrName, bool]],
    spec_state: SpecTreeState,
    preserved_overrides: dict[int, AttrName],
    class_info: ClassInfo,
    index: GameIndex,
) -> None:
    saved_root = parse_xml(new_build.xml)
    saved_spec = active(saved_root, "Tree", "Spec", "activeSpec", [])
    if saved_spec is None:
        raise TreeRejectedError("pob_calc_failed", "PoB2 saved XML is missing the active passive Spec.")
    saved_state = extract_spec_state(saved_spec, class_info, index)
    preserved_set = set(spec_state.preserved_non_normal)
    expected_all_overrides: dict[int, AttrName] = dict(preserved_overrides)
    for nid, (attr, _) in expected_overrides.items():
        expected_all_overrides[nid] = attr
    if (
        saved_state.normal_nodes != expected_normal
        or saved_state.weapon_set_1 != spec_state.weapon_set_1
        or saved_state.weapon_set_2 != spec_state.weapon_set_2
        or not preserved_set.issubset(set(saved_state.preserved_non_normal))
        or any(saved_state.existing_overrides.get(nid) != attr for nid, attr in expected_all_overrides.items())
    ):
        raise TreeRejectedError(
            "tree_disconnected",
            "PoB2 dropped one or more passive nodes or attribute overrides during recalculation.",
        )


class TreeEvaluator:
    """Evaluates candidate passive trees with Phase A XML/override resolution, strict budget caps, and caching.

    Retains only one base XML document; every cached candidate is stored as a lightweight EvaluatedTree
    without Build.xml or equipped_text. Real engine invocations (including Bridge restart retries reported
    in calc['_attempts']) are strictly counted toward max_evaluations.
    """

    def __init__(
        self,
        *,
        base_xml: str,
        class_info: ClassInfo,
        spec_state: SpecTreeState,
        index: GameIndex,
        recalc_fn: RecalcCallback,
        max_evaluations: int,
        max_seconds: float | None = None,
        cancel_check: Callable[[], bool] | None = None,
        verify_saved: bool = True,
    ) -> None:
        self.base_xml = base_xml
        self.class_info = class_info
        self.spec_state = spec_state
        self.index = index
        self.recalc_fn = recalc_fn
        self.max_evaluations = max_evaluations
        self.max_seconds = max_seconds
        self.cancel_check = cancel_check
        self.verify_saved = verify_saved
        self.started_at = time.monotonic()

        preserved_set = set(spec_state.preserved_non_normal)
        self.preserved_overrides: dict[int, AttrName] = {
            nid: attr
            for nid, attr in spec_state.existing_overrides.items()
            if nid in preserved_set
        }
        self.cache: dict[TreeCacheKey, EvaluatedTree] = {}
        self.real_evaluations = 0
        self.cache_hits = 0

    @property
    def deadline(self) -> float | None:
        if self.max_seconds is None:
            return None
        return self.started_at + self.max_seconds

    def elapsed_seconds(self) -> float:
        return time.monotonic() - self.started_at

    def remaining_seconds(self) -> float | None:
        if self.max_seconds is None:
            return None
        return max(0.0, self.max_seconds - self.elapsed_seconds())

    def seed_cache(self, evaluated: EvaluatedTree) -> None:
        self.cache[evaluated.cache_key] = evaluated

    def _check_interrupt_or_time(self) -> None:
        """Checked on EVERY evaluation lookup including cache hits."""
        if self.cancel_check is not None and self.cancel_check():
            raise EvaluationCancelled()
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise EvaluationBudgetExhausted("max_seconds")

    def _check_eval_budget(self) -> float | None:
        self._check_interrupt_or_time()
        if self.real_evaluations >= self.max_evaluations:
            raise EvaluationBudgetExhausted("max_evaluations")
        return self.deadline

    async def _recalc_exact(
        self,
        normal_nodes: frozenset[int],
        overrides: dict[int, tuple[AttrName, bool]],
    ) -> EvaluatedTree:
        # Always honor cancellation and wall-clock deadline even on cache hits.
        self._check_interrupt_or_time()
        key = make_tree_cache_key(normal_nodes, overrides)
        cached = self.cache.get(key)
        if cached is not None:
            self.cache_hits += 1
            return cached

        deadline = self._check_eval_budget()
        remaining_evals = self.max_evaluations - self.real_evaluations
        max_attempts = 1 if remaining_evals <= 1 else 2
        root = parse_xml(self.base_xml)
        apply_tree_xml(
            root,
            class_info=self.class_info,
            normal_nodes=set(normal_nodes),
            preserved_non_normal=self.spec_state.preserved_non_normal,
            overrides=overrides,
            index=self.index,
            preserved_overrides=self.preserved_overrides,
        )
        candidate_xml = serialize_xml(root)
        try:
            new_build, calc = await self.recalc_fn(candidate_xml, deadline, max_attempts)
        except InputError as exc:
            # Count exact worker attempts reported by Bridge (0 if deadline expired pre-send, 1 on single try, 2 on retry).
            failed_attempts = int(getattr(exc, "_attempts", 1))
            self.real_evaluations += max(0, failed_attempts)
            if (
                exc.code == "pob_calc_timeout"
                and (
                    getattr(exc, "_deadline_exhausted", False)
                    or (self.deadline is not None and time.monotonic() >= self.deadline - 0.05)
                )
            ):
                raise EvaluationBudgetExhausted("max_seconds") from exc
            raise TreeRejectedError(exc.code, str(exc)) from exc

        attempts = int(calc.get("_attempts") or 1)
        self.real_evaluations += max(1, attempts)

        if self.verify_saved:
            _verify_saved_tree(
                new_build,
                normal_nodes,
                overrides,
                self.spec_state,
                self.preserved_overrides,
                self.class_info,
                self.index,
            )

        # Immediately convert to lightweight record and release Build.xml / equipped_text.
        rec = EvaluatedTree.from_build(
            normal_nodes=normal_nodes,
            overrides=overrides,
            cache_key=key,
            build=new_build,
            calc=calc,
        )
        self.cache[key] = rec
        return rec

    async def evaluate(
        self,
        normal_nodes: set[int] | frozenset[int],
        manual_overrides: dict[int, AttrName],
    ) -> EvaluatedTree:
        """Evaluate normal_nodes with Phase A 2-pass auto attribute resolution and cache-keyed deduplication."""
        self._check_interrupt_or_time()
        nodes_frozen = frozenset(normal_nodes)
        pass1_overrides = resolve_auto_overrides(
            allocated_normal=set(nodes_frozen),
            manual_overrides=manual_overrides,
            class_info=self.class_info,
            index=self.index,
        )
        rec1 = await self._recalc_exact(nodes_frozen, pass1_overrides)

        has_auto = any(is_auto for _, is_auto in pass1_overrides.values())
        if not has_auto:
            return rec1

        prev_auto = {nid: attr for nid, (attr, is_auto) in pass1_overrides.items() if is_auto}
        pass2_overrides = resolve_auto_overrides(
            allocated_normal=set(nodes_frozen),
            manual_overrides=manual_overrides,
            class_info=self.class_info,
            index=self.index,
            current_attrs=rec1.attrs,
            required_attrs=rec1.req_attrs,
            prev_auto_assignment=prev_auto,
        )
        if pass2_overrides == pass1_overrides:
            return rec1

        return await self._recalc_exact(nodes_frozen, pass2_overrides)


@dataclass
class NeighborEvaluation:
    candidate: FrontierCandidate
    evaluated: EvaluatedTree
    gain_result: GainResult
    deltas: dict[str, Any]
    within_budget: bool


@dataclass
class NeighborSkipped:
    candidate: FrontierCandidate
    reason: str


@dataclass
class NeighborsOutcome:
    ranking_mode: Literal["relative", "absolute"]
    main_skill_unset: bool
    radius_expanded: bool
    evaluated_count: int
    cache_hits: int
    candidates_evaluated: int
    truncated_count: int
    candidates: list[NeighborEvaluation]
    skipped: list[NeighborSkipped]
    warnings: list[str]


async def evaluate_neighbors(
    *,
    baseline: _StatsCarrier,
    baseline_normal: set[int],
    manual_overrides: dict[int, AttrName],
    class_info: ClassInfo,
    spec_state: SpecTreeState,
    index: GameIndex,
    evaluator: TreeEvaluator,
    objective: TreeObjective = "balanced",
    limit: int = 20,
    max_hops: int = DEFAULT_MAX_HOPS,
    exclude_nodes: set[int] | None = None,
    passive_available: int = 0,
    within_budget_only: bool = False,
) -> NeighborsOutcome:
    """Evaluate frontier paths with PoB2, normalized per point, capped at evaluator.max_evaluations (40)."""
    weapon_set_blocked = spec_state.weapon_set_1 | spec_state.weapon_set_2
    weapon_set_used = max(len(spec_state.weapon_set_1), len(spec_state.weapon_set_2))
    remaining_points = passive_available - (len(baseline_normal) + weapon_set_used)

    frontier = compute_frontier(
        allocated_normal=baseline_normal,
        class_info=class_info,
        index=index,
        max_hops=max_hops,
        blocked_nodes=weapon_set_blocked,
        exclude_nodes=exclude_nodes,
    )
    radius_expanded = any(c.radius_expanded for c in frontier)

    results: list[NeighborEvaluation] = []
    skipped: list[NeighborSkipped] = []
    truncated_count = 0

    probe_gain = compute_tree_gain(baseline, baseline, objective, path_cost=1)
    ranking_mode = probe_gain.ranking_mode
    main_skill_unset = probe_gain.main_skill_unset

    cap_hit = False
    for cand in frontier:
        within_budget = cand.path_cost <= remaining_points
        if within_budget_only and not within_budget:
            skipped.append(NeighborSkipped(candidate=cand, reason="points_over_budget"))
            continue
        if cap_hit:
            truncated_count += 1
            skipped.append(NeighborSkipped(candidate=cand, reason="evaluation_cap_reached"))
            continue

        target_nodes = baseline_normal | set(cand.path)
        try:
            ev = await evaluator.evaluate(target_nodes, manual_overrides)
        except EvaluationBudgetExhausted:
            cap_hit = True
            truncated_count += 1
            skipped.append(NeighborSkipped(candidate=cand, reason="evaluation_cap_reached"))
            continue
        except TreeRejectedError as exc:
            skipped.append(NeighborSkipped(candidate=cand, reason=exc.reason))
            continue

        gain_res = compute_tree_gain(baseline, ev, objective, path_cost=cand.path_cost)
        ranking_mode = gain_res.ranking_mode
        main_skill_unset = gain_res.main_skill_unset
        diff = differences(baseline, ev)  # type: ignore[arg-type]
        diff["mana_delta"] = delta(baseline.stats.mana, ev.stats.mana)
        diff["movement_speed_delta"] = delta(baseline.stats.movement_speed, ev.stats.movement_speed)
        results.append(
            NeighborEvaluation(
                candidate=cand,
                evaluated=ev,
                gain_result=gain_res,
                deltas=diff,
                within_budget=within_budget,
            )
        )

    results.sort(
        key=lambda r: (
            -r.gain_result.gain_per_point,
            -r.gain_result.gain,
            r.candidate.path_cost,
            r.candidate.node_id,
        )
    )
    warnings = ranking_warnings(ranking_mode, main_skill_unset)
    if truncated_count > 0:
        warnings.append(
            f"Frontier evaluation reached the {evaluator.max_evaluations}-recalc cap; "
            f"{truncated_count} lower-priority candidate(s) were not evaluated."
        )

    return NeighborsOutcome(
        ranking_mode=ranking_mode,
        main_skill_unset=main_skill_unset,
        radius_expanded=radius_expanded,
        evaluated_count=evaluator.real_evaluations,
        cache_hits=evaluator.cache_hits,
        candidates_evaluated=len(results),
        truncated_count=truncated_count,
        candidates=results[:limit],
        skipped=skipped,
        warnings=warnings,
    )


@dataclass
class SearchState:
    evaluated: EvaluatedTree
    assessment: ConstraintAssessment
    total_gain: float
    state_score: float
    points_spent_since_seed: int
    acquired_major: tuple[int, ...] = ()

    @property
    def score_per_point(self) -> float:
        return self.state_score / max(1, self.points_spent_since_seed)

    @property
    def cache_key(self) -> TreeCacheKey:
        return self.evaluated.cache_key


@dataclass
class OptimizationOutcome:
    best_state: SearchState
    hard_satisfied: bool
    evaluated_count: int
    cache_hits: int
    ranking_mode: Literal["relative", "absolute"]
    main_skill_unset: bool
    pareto: list[SearchState]
    truncated: bool
    truncation_reason: str | None
    cancelled: bool
    elapsed_seconds: float
    warnings: list[str]
    constraints_applied: dict[str, Any]


def _penalty_scale(seed_stats: Stats, ranking_mode: Literal["relative", "absolute"]) -> float:
    if ranking_mode == "relative":
        return 1.0
    candidates = [1.0]
    if seed_stats.total_ehp is not None and math.isfinite(seed_stats.total_ehp):
        candidates.append(abs(seed_stats.total_ehp))
    if seed_stats.full_dps is not None and math.isfinite(seed_stats.full_dps):
        candidates.append(abs(seed_stats.full_dps))
    return max(candidates)


def _pareto_vector(state: SearchState, objective: TreeObjective) -> tuple[float, ...]:
    stats = state.evaluated.stats
    dps = stats.full_dps if stats.full_dps is not None else float("-inf")
    ehp = stats.total_ehp if stats.total_ehp is not None else float("-inf")
    if objective == "act_run":
        ms = stats.movement_speed if stats.movement_speed is not None else float("-inf")
        return (dps, ehp, ms)
    return (dps, ehp)


def _dominates(a: tuple[float, ...], b: tuple[float, ...]) -> bool:
    ge_all = all(x >= y - 1e-12 for x, y in zip(a, b, strict=True))
    gt_any = any(x > y + 1e-12 for x, y in zip(a, b, strict=True))
    return ge_all and gt_any


def extract_pareto(
    states: list[SearchState],
    objective: TreeObjective,
    max_items: int = 3,
) -> list[SearchState]:
    """Extract up to max_items non-dominated feasible states discovered during search (byproduct)."""
    feasible = [s for s in states if s.assessment.hard_satisfied]
    if not feasible:
        return []

    by_key: dict[TreeCacheKey, SearchState] = {}
    for s in feasible:
        prev = by_key.get(s.cache_key)
        if prev is None or s.acquired_major < prev.acquired_major:
            by_key[s.cache_key] = s
    unique = list(by_key.values())

    vec_best: dict[tuple[float, ...], SearchState] = {}
    for s in unique:
        vec = tuple(round(v, 6) if math.isfinite(v) else v for v in _pareto_vector(s, objective))
        prev = vec_best.get(vec)
        if prev is None or (len(s.evaluated.normal_nodes), _cache_key_sort(s.cache_key)) < (
            len(prev.evaluated.normal_nodes),
            _cache_key_sort(prev.cache_key),
        ):
            vec_best[vec] = s

    candidates = list(vec_best.items())
    non_dominated: list[tuple[tuple[float, ...], SearchState]] = []
    for vec_a, state_a in candidates:
        if not any(_dominates(vec_b, vec_a) for vec_b, state_b in candidates if state_b is not state_a):
            non_dominated.append((vec_a, state_a))

    non_dominated.sort(
        key=lambda item: (
            -item[0][0],
            -item[0][1],
            len(item[1].evaluated.normal_nodes),
            _cache_key_sort(item[1].cache_key),
        )
    )
    if len(non_dominated) <= max_items:
        return [s for _, s in non_dominated]

    picked: list[SearchState] = []
    picked_keys: set[TreeCacheKey] = set()

    def _add(state: SearchState) -> None:
        if state.cache_key not in picked_keys and len(picked) < max_items:
            picked.append(state)
            picked_keys.add(state.cache_key)

    _add(non_dominated[0][1])
    ehp_sorted = sorted(
        non_dominated,
        key=lambda item: (
            -item[0][1],
            -item[0][0],
            len(item[1].evaluated.normal_nodes),
            _cache_key_sort(item[1].cache_key),
        ),
    )
    _add(ehp_sorted[0][1])
    gain_sorted = sorted(
        non_dominated,
        key=lambda item: (
            -item[1].total_gain,
            len(item[1].evaluated.normal_nodes),
            _cache_key_sort(item[1].cache_key),
        ),
    )
    for _, st in gain_sorted:
        _add(st)
        if len(picked) >= max_items:
            break
    return picked


def _best_state_rank_key(state: SearchState) -> tuple:
    stats = state.evaluated.stats
    dps = stats.full_dps if stats.full_dps is not None else float("-inf")
    ehp = stats.total_ehp if stats.total_ehp is not None else float("-inf")
    if state.assessment.hard_satisfied:
        return (
            0,
            -state.total_gain,
            -dps,
            -ehp,
            len(state.evaluated.normal_nodes),
            _cache_key_sort(state.cache_key),
        )
    return (
        1,
        state.assessment.deficit_pct_units,
        -state.total_gain,
        -dps,
        -ehp,
        len(state.evaluated.normal_nodes),
        _cache_key_sort(state.cache_key),
    )


def _select_best_state(states: list[SearchState]) -> SearchState:
    return min(states, key=_best_state_rank_key)


async def run_tree_optimization(
    *,
    seed_evaluated: EvaluatedTree,
    manual_overrides: dict[int, AttrName],
    class_info: ClassInfo,
    spec_state: SpecTreeState,
    index: GameIndex,
    evaluator: TreeEvaluator,
    constraint_spec: ConstraintSpec,
    objective: TreeObjective = "balanced",
    method: OptimizeMethod = "greedy",
    beam_width: int = DEFAULT_BEAM_WIDTH,
    max_hops: int = DEFAULT_MAX_HOPS,
    passive_available: int = 0,
    include_keystone_branch: bool = True,
    on_progress: Callable[[SearchState, int, int], None] | None = None,
) -> OptimizationOutcome:
    """Run deterministic greedy or beam search over passive tree frontiers with soft/hard constraints."""
    weapon_set_blocked = spec_state.weapon_set_1 | spec_state.weapon_set_2
    weapon_set_used = max(len(spec_state.weapon_set_1), len(spec_state.weapon_set_2))
    seed_normal = seed_evaluated.normal_nodes

    probe = compute_tree_gain(seed_evaluated, seed_evaluated, objective, path_cost=1)
    ranking_mode = probe.ranking_mode
    main_skill_unset = probe.main_skill_unset
    pen_scale = _penalty_scale(seed_evaluated.stats, ranking_mode)

    def _make_state(
        ev: EvaluatedTree,
        acquired_major: tuple[int, ...],
    ) -> SearchState:
        gain_res = compute_tree_gain(seed_evaluated, ev, objective, path_cost=1)
        assessment = assess_constraints(ev, ev.normal_nodes, ev.calc, constraint_spec)
        penalty = constraint_spec.soft_penalty_per_pct * assessment.deficit_pct_units * pen_scale
        return SearchState(
            evaluated=ev,
            assessment=assessment,
            total_gain=gain_res.gain,
            state_score=gain_res.gain - penalty,
            points_spent_since_seed=max(0, len(ev.normal_nodes) - len(seed_normal)),
            acquired_major=acquired_major,
        )

    seed_state = _make_state(seed_evaluated, ())
    all_states: dict[TreeCacheKey, SearchState] = {seed_state.cache_key: seed_state}
    best_so_far = seed_state
    if on_progress is not None:
        on_progress(best_so_far, evaluator.real_evaluations, evaluator.cache_hits)

    beam: list[SearchState] = [seed_state]
    expanded_keys: set[TreeCacheKey] = set()
    truncated = False
    truncation_reason: str | None = None
    cancelled = False

    def _build_candidates_for(state: SearchState) -> list[FrontierCandidate]:
        normal_set = set(state.evaluated.normal_nodes)
        remaining = passive_available - (len(normal_set) + weapon_set_used)
        if remaining <= 0:
            return []

        base_frontier = compute_frontier(
            allocated_normal=normal_set,
            class_info=class_info,
            index=index,
            max_hops=max_hops,
            blocked_nodes=weapon_set_blocked,
            exclude_nodes=set(constraint_spec.exclude_nodes),
        )
        affordable = [c for c in base_frontier if c.path_cost <= remaining]
        seen_paths: set[tuple[int, ...]] = {c.path for c in affordable}

        forced_required: list[FrontierCandidate] = []
        sources = normal_set | {class_info.start_node_id}
        forbidden = weapon_set_blocked | (set(constraint_spec.exclude_nodes) - sources)
        for req_id in state.assessment.missing_required_nodes:
            path = deterministic_shortest_path(sources, req_id, class_info.start_node_id, index, forbidden)
            if path is None or len(path) == 0 or len(path) > remaining:
                continue
            if path not in seen_paths:
                node = index.nodes[req_id]
                forced_required.append(
                    FrontierCandidate(
                        node_id=req_id,
                        name=node.name,
                        node_type=node.node_type,
                        path=path,
                        path_cost=len(path),
                        radius_expanded=len(path) > max_hops,
                    )
                )
                seen_paths.add(path)

        prioritized = prioritize_frontier_for_repair(affordable, state.assessment, index)
        combined = forced_required + prioritized
        return combined[:DEFAULT_STEP_CANDIDATE_CAP]

    try:
        while beam:
            next_pool: dict[TreeCacheKey, tuple[SearchState, float, bool, bool]] = {}

            for parent in beam:
                if parent.cache_key in expanded_keys:
                    continue
                expanded_keys.add(parent.cache_key)
                cands = _build_candidates_for(parent)
                if not cands:
                    continue

                for cand in cands:
                    await asyncio.sleep(0)
                    child_normal = set(parent.evaluated.normal_nodes) | set(cand.path)
                    try:
                        child_ev = await evaluator.evaluate(child_normal, manual_overrides)
                    except TreeRejectedError:
                        continue

                    new_majors = list(parent.acquired_major)
                    acquired_new_ks = False
                    acquired_req_ks = False
                    for nid in cand.path:
                        if nid not in parent.evaluated.normal_nodes:
                            node = index.nodes.get(nid)
                            if node is not None and node.node_type in ("notable", "keystone"):
                                new_majors.append(nid)
                            if node is not None and node.node_type == "keystone":
                                acquired_new_ks = True
                                if nid in constraint_spec.require_nodes:
                                    acquired_req_ks = True

                    child_state = _make_state(child_ev, tuple(new_majors))
                    prev_global = all_states.get(child_state.cache_key)
                    if prev_global is None or child_state.acquired_major < prev_global.acquired_major:
                        all_states[child_state.cache_key] = child_state

                    if _best_state_rank_key(child_state) < _best_state_rank_key(best_so_far):
                        best_so_far = child_state
                    if on_progress is not None:
                        on_progress(best_so_far, evaluator.real_evaluations, evaluator.cache_hits)

                    step_score = (child_state.state_score - parent.state_score) / max(1, cand.path_cost)
                    existing = next_pool.get(child_state.cache_key)
                    if existing is None or (
                        -step_score,
                        child_state.acquired_major,
                    ) < (-existing[1], existing[0].acquired_major):
                        next_pool[child_state.cache_key] = (
                            child_state,
                            step_score,
                            acquired_new_ks,
                            acquired_req_ks,
                        )

            if not next_pool:
                break

            entries = list(next_pool.values())
            if method == "greedy":
                parent = beam[0]
                entries.sort(
                    key=lambda e: (
                        -e[1],
                        -e[0].state_score,
                        len(e[0].evaluated.normal_nodes),
                        _cache_key_sort(e[0].cache_key),
                    )
                )
                best_child, best_step_score, _, _ = entries[0]
                reduced_deficit = (
                    best_child.assessment.deficit_pct_units < parent.assessment.deficit_pct_units - 1e-9
                )
                if best_step_score <= 0.0 and not reduced_deficit:
                    break
                beam = [best_child]
            else:
                entries.sort(
                    key=lambda e: (
                        -e[0].score_per_point,
                        -e[0].state_score,
                        -e[1],
                        len(e[0].evaluated.normal_nodes),
                        _cache_key_sort(e[0].cache_key),
                    )
                )
                selected: list[SearchState] = []
                selected_keys: set[TreeCacheKey] = set()

                if include_keystone_branch and beam_width >= 1:
                    ks_entries = [e for e in entries if e[2]]
                    if ks_entries:
                        ks_entries.sort(
                            key=lambda e: (
                                0 if e[3] else 1,
                                -e[0].score_per_point,
                                -e[0].state_score,
                                _cache_key_sort(e[0].cache_key),
                            )
                        )
                        ks_state = ks_entries[0][0]
                        selected.append(ks_state)
                        selected_keys.add(ks_state.cache_key)

                for st, _, _, _ in entries:
                    if len(selected) >= beam_width:
                        break
                    if st.cache_key not in selected_keys:
                        selected.append(st)
                        selected_keys.add(st.cache_key)

                selected.sort(
                    key=lambda s: (
                        -s.score_per_point,
                        -s.state_score,
                        _cache_key_sort(s.cache_key),
                    )
                )
                beam = selected
    except EvaluationBudgetExhausted as exc:
        truncated = True
        truncation_reason = exc.reason
    except EvaluationCancelled:
        cancelled = True
        truncated = True
        truncation_reason = "cancelled"

    final_best = _select_best_state(list(all_states.values()))
    pareto = extract_pareto(list(all_states.values()), objective, max_items=3)

    warnings = ranking_warnings(ranking_mode, main_skill_unset)
    if truncated and truncation_reason:
        warnings.append(f"Search stopped early due to {truncation_reason}; returning best evaluated tree.")

    return OptimizationOutcome(
        best_state=final_best,
        hard_satisfied=final_best.assessment.hard_satisfied,
        evaluated_count=evaluator.real_evaluations,
        cache_hits=evaluator.cache_hits,
        ranking_mode=ranking_mode,
        main_skill_unset=main_skill_unset,
        pareto=pareto,
        truncated=truncated,
        truncation_reason=truncation_reason,
        cancelled=cancelled,
        elapsed_seconds=evaluator.elapsed_seconds(),
        warnings=warnings,
        constraints_applied=constraint_spec.to_summary(_pob_active_penalty(seed_evaluated.stats)),
    )
