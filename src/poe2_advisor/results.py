from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, RootModel

from .audit import Finding
from .build import ConfigSummary, Stats


class Metadata(BaseModel):
    patch: str
    league: str
    source: str


class Failure(Metadata):
    ok: Literal[False] = False
    error: str
    error_detail: str
    hint: str
    context: str | None = None


class Success(Metadata):
    ok: Literal[True] = True
    slot: str
    warnings: list[str]


class Loaded(Success):
    character_class: str | None = Field(alias="class")
    ascendancy: str | None
    level: int | None
    main_skill: str | None
    equipment_slots: list[str]
    config_summary: ConfigSummary


class Measured(Stats, Success):
    pass


class Audited(Success):
    findings: list[Finding]
    keystones_detected: list[str]


class Exported(Success):
    format: Literal["code", "xml"]
    code: str | None = None
    xml: str | None = None


class Evaluated(Success):
    equip_slot: str
    socket_mode: Literal["as_listed", "transfer_current"]
    baseline: dict[str, float | None]
    full_dps_delta: float | None
    total_ehp_delta: float | None
    life_delta: float | None
    es_delta: float | None
    spirit_unreserved_delta: float | None
    resistance_deltas: dict[str, float | None]
    max_hit_deltas: dict[str, float | None]
    breaks: list[str]


class Applied(Evaluated):
    stats: Stats


class PointBudget(BaseModel):
    used: int
    available: int


class PointBudgets(BaseModel):
    passive: PointBudget
    ascendancy: PointBudget
    weapon_set: PointBudget


class BudgetOverrides(BaseModel):
    act: int | None = None
    bonus_points: int | None = None
    bonus_spirit: int | None = None


class NodeOverrideEntry(BaseModel):
    attr: Literal["str", "dex", "int"]
    auto: bool


class TreeNodeSummary(BaseModel):
    id: int
    name: str
    type: str
    stats: list[str]
    connections: list[int]
    attribute_choice: bool
    ascendancy: str | None = None
    options: dict[str, list[str]] | None = None


class TreeLookupResult(Metadata):
    ok: Literal[True] = True
    pob_commit: str
    tree_version: str
    query: str
    total_matches: int
    nodes: list[TreeNodeSummary]
    warnings: list[str]


class Created(Success):
    character_class: str = Field(alias="class")
    ascendancy: str | None
    level: int
    name: str | None = None
    points: PointBudgets
    budget_overrides: BudgetOverrides
    spirit_cap: float | None
    gear_template: str
    weapon_type: str | None
    level_band: int | None
    config_summary: ConfigSummary
    stats: Stats


class LevelUpdated(Success):
    level: int
    points: PointBudgets
    budget_overrides: BudgetOverrides
    spirit_cap: float | None
    config_summary: ConfigSummary
    stats: Stats


class GearTemplateApplied(Success):
    gear_template: str
    weapon_type: str | None
    level_band: int | None
    equipped_slots: list[str]
    stats: Stats


class ConfigUpdated(Success):
    config_summary: ConfigSummary
    stats: Stats


class GemInput(BaseModel):
    name: str
    level: int = 1
    quality: int = 0
    enabled: bool = True


class SkillGroupInput(BaseModel):
    label: str = ""
    gems: list[GemInput]
    enabled: bool = True
    weapon_set: Literal[1, 2] | None = None


class MainSkillInfo(BaseModel):
    group_label: str
    group_index: int
    skill_name: str | None
    selection_method: Literal["explicit", "inferred"]


class SpiritSummary(BaseModel):
    reserved: float | None
    cap: float | None
    unreserved: float | None
    over_cap: bool


class SkillsUpdated(Success):
    main_skill: MainSkillInfo
    spirit: SpiritSummary
    stats: Stats


class TreeUpdated(Success):
    points: PointBudgets
    allocated_count: int
    node_overrides: dict[str, NodeOverrideEntry]
    path_nodes_added: list[int]
    nodes_cascade_removed: list[int]
    stats: Stats


class AllocatedNodeEntry(BaseModel):
    id: int
    name: str
    type: str
    override: NodeOverrideEntry | None = None


class KeystoneEntry(BaseModel):
    id: int
    name: str


class FrontierCandidateSummary(BaseModel):
    node_id: int
    name: str
    type: str
    stats: list[str]
    path: list[int]
    path_cost: int
    radius_expanded: bool
    on_path_to: list[int] = Field(default_factory=list)


class TreeInfoResult(Success):
    tree_version: str
    max_hops: int
    radius_expanded: bool
    points: PointBudgets
    allocated: list[AllocatedNodeEntry]
    node_overrides: dict[str, NodeOverrideEntry]
    keystones_allocated: list[KeystoneEntry]
    frontier: list[FrontierCandidateSummary]


class NeighborCandidateResult(BaseModel):
    node_id: int
    name: str
    type: str
    stats: list[str]
    path: list[int]
    path_cost: int
    radius_expanded: bool
    within_budget: bool
    gain: float
    gain_per_point: float
    full_dps_delta: float | None
    total_ehp_delta: float | None
    life_delta: float | None
    es_delta: float | None
    mana_delta: float | None
    movement_speed_delta: float | None
    spirit_unreserved_delta: float | None
    resistance_deltas: dict[str, float | None]
    max_hit_deltas: dict[str, float | None]
    node_overrides: dict[str, NodeOverrideEntry]
    breaks: list[str]


class SkippedNeighbor(BaseModel):
    node_id: int
    name: str
    path: list[int]
    path_cost: int
    reason: str


class NeighborsEvaluated(Success):
    objective: Literal["balanced", "dps", "ehp", "act_run"]
    ranking_mode: Literal["relative", "absolute"]
    baseline: dict[str, float | None]
    points: PointBudgets
    max_hops: int
    radius_expanded: bool
    evaluated_count: int
    cache_hits: int
    candidates_evaluated: int
    truncated_count: int
    max_recalcs: int = 40
    candidates: list[NeighborCandidateResult]
    skipped: list[SkippedNeighbor]


class OptimizeConstraintsInput(BaseModel):
    exclude_nodes: list[int] = Field(default_factory=list)
    require_nodes: list[int] = Field(default_factory=list)
    min_elemental_res: float | None = None
    min_chaos_res: float | None = None
    min_life: float | None = None
    min_es: float | None = None
    check_attributes: bool = True
    check_resistances: bool = True
    check_life_es: bool = True
    soft_penalty_weight: float = Field(default=0.02, ge=0.0)


class PathSummaryEntry(BaseModel):
    node_id: int
    name: str
    type: str


class OptimizedTree(BaseModel):
    nodes: list[int]
    node_overrides: dict[str, NodeOverrideEntry]
    points: PointBudgets


class ParetoEntry(BaseModel):
    nodes: list[int]
    node_overrides: dict[str, NodeOverrideEntry]
    points_used: int
    full_dps: float | None
    total_ehp: float | None
    movement_speed: float | None
    life: float | None
    energy_shield: float | None
    path_summary: list[PathSummaryEntry]


class OptimizeStarted(Success):
    job_id: str
    state: Literal["running", "paused", "done", "cancelled", "failed"]
    method: Literal["greedy", "beam"]
    objective: Literal["balanced", "dps", "ehp", "act_run"]
    beam_width: int
    max_evaluations: int
    max_seconds: float
    max_hops: int
    evaluation_mode: Literal["full_reload"] = "full_reload"


class OptimizeStatus(Success):
    job_id: str
    state: Literal["running", "paused", "done", "cancelled", "failed"]
    evaluated_count: int
    cache_hits: int
    max_evaluations: int
    max_seconds: float
    elapsed_seconds: float
    method: Literal["greedy", "beam"]
    objective: Literal["balanced", "dps", "ehp", "act_run"]
    evaluation_mode: Literal["full_reload"] = "full_reload"
    best_stats: Stats | None = None
    best_hard_satisfied: bool = False
    error: str | None = None


class OptimizeResult(Success):
    job_id: str
    state: Literal["done", "cancelled"]
    best_tree: OptimizedTree
    stats: Stats
    evaluated_count: int
    cache_hits: int
    method: Literal["greedy", "beam"]
    objective: Literal["balanced", "dps", "ehp", "act_run"]
    ranking_mode: Literal["relative", "absolute"]
    evaluation_mode: Literal["full_reload"] = "full_reload"
    constraints_applied: dict[str, Any]
    gear_template: str | None
    config_summary: ConfigSummary
    path_summary: list[PathSummaryEntry]
    optimality: Literal["best_of_evaluated"] = "best_of_evaluated"
    pareto: list[ParetoEntry]
    pareto_note: Literal["byproduct_of_search"] = "byproduct_of_search"
    truncated: bool
    truncation_reason: str | None = None
    elapsed_seconds: float


class OptimizeUnsatisfiable(Failure):
    error: Literal["constraints_unsatisfiable"] = "constraints_unsatisfiable"
    slot: str
    job_id: str
    state: Literal["done", "cancelled"]
    evaluated_count: int
    cache_hits: int
    method: Literal["greedy", "beam"]
    objective: Literal["balanced", "dps", "ehp", "act_run"]
    ranking_mode: Literal["relative", "absolute"]
    evaluation_mode: Literal["full_reload"] = "full_reload"
    constraints_applied: dict[str, Any]
    gear_template: str | None
    config_summary: ConfigSummary
    optimality: Literal["best_of_evaluated"] = "best_of_evaluated"
    closest_tree: OptimizedTree
    closest_stats: Stats
    deficit_breakdown: dict[str, float]
    constraint_violations: list[str]
    truncated: bool
    truncation_reason: str | None = None
    elapsed_seconds: float
    warnings: list[str]


class OptimizeCancelled(Success):
    job_id: str
    state: Literal["running", "paused", "done", "cancelled", "failed"]
    evaluated_count: int
    best_available: bool


class ToolResult[T: BaseModel](RootModel[T | Failure]):
    # The MCP output schema must describe a JSON object for both branches.
    model_config = ConfigDict(json_schema_extra={"type": "object"})


class OptimizeResultOutput(RootModel[OptimizeResult | OptimizeUnsatisfiable | Failure]):
    model_config = ConfigDict(json_schema_extra={"type": "object"})
