from typing import Literal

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


class ToolResult[T: BaseModel](RootModel[T | Failure]):
    # The MCP output schema must describe a JSON object for both branches.
    model_config = ConfigDict(json_schema_extra={"type": "object"})
