import os
import tomllib
from importlib.resources import files
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Band(BaseModel):
    model_config = ConfigDict(extra="forbid")
    min_level: int = Field(ge=1, le=100)
    life: int = Field(ge=0)
    energy_shield: int = Field(ge=0)
    max_hit: int = Field(ge=0)


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    patch: str = Field(min_length=1)
    league: str = Field(min_length=1)
    bands: list[Band]
    calc_timeout: float = Field(default=30, gt=0, allow_inf_nan=False)
    online_only: bool = True
    indexed: Literal["1day", "3days", "1week", "2weeks", "1month"] = "1week"
    contact: str = ""
    dps_loss_limit: float = Field(default=0.10, ge=0, le=1)
    ehp_loss_limit: float = Field(default=0.15, ge=0, le=1)


def read_settings() -> Settings:
    values = tomllib.loads(files("poe2_advisor").joinpath("defaults.toml").read_text(encoding="utf-8"))
    if path := os.getenv("POE2_ADVISOR_CONFIG"):
        with Path(path).open("rb") as config:
            values.update(tomllib.load(config))
    if contact := os.getenv("POE2_ADVISOR_CONTACT"):
        values["contact"] = contact
    return Settings.model_validate(values)
