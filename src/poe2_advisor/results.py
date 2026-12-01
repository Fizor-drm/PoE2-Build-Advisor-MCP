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


class ToolResult[T: BaseModel](RootModel[T | Failure]):
    # The MCP output schema must describe a JSON object for both branches.
    model_config = ConfigDict(json_schema_extra={"type": "object"})
