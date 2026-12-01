from typing import Literal

from pydantic import BaseModel

from .build import ELEMENTS, Build
from .settings import Settings


class Finding(BaseModel):
    severity: Literal["warning", "info"]
    code: str
    detail: str
    current: float | str
    target: float | str
    target_source: Literal["advisor_rule", "advisor_config", "pob_saved_stats"]


def audit(build: Build, settings: Settings) -> list[Finding]:
    findings = []
    stats = build.stats
    ci = "Chaos Inoculation" in build.keystones
    eb = "Eldritch Battery" in build.keystones
    mom = "Mind Over Matter" in build.keystones

    def record(code, detail, current, target, severity="warning", target_source="advisor_rule"):
        findings.append(
            Finding(
                code=code,
                detail=detail,
                current=current,
                target=target,
                severity=severity,
                target_source=target_source,
            )
        )

    for element in ELEMENTS:
        current = stats.resistances[element]
        if current is None:
            continue
        if current < 75:
            record(
                f"{element}_resistance_below_cap",
                f"{element.title()} resistance is {75 - current:g} points short.",
                current,
                75,
            )
        penalty = stats.config_summary.inputs.get("resistancePenalty")
        overcap = build.saved.get(f"{element.title()}ResistOverCap")
        if type(penalty) in (int, float) and -60 < penalty <= 0 and overcap is not None:
            projected = current + max(0, overcap) - (60 + penalty)
            if projected < 75:
                record(
                    f"{element}_endgame_shortfall",
                    "Projected resistance at the endgame penalty.",
                    projected,
                    75,
                )
    chaos = stats.resistances["chaos"]
    if not ci and chaos is not None and chaos < 0:
        record("negative_chaos_resistance", "Chaos resistance is negative.", chaos, 0)

    band = max(
        (b for b in settings.bands if build.level and b.min_level <= build.level),
        key=lambda b: b.min_level,
        default=None,
    )
    if band:
        if not ci and stats.life is not None and stats.life < band.life:
            record(
                "low_life",
                "Life is below the level-band guideline.",
                stats.life,
                band.life,
                "info" if eb or mom else "warning",
                "advisor_config",
            )
        if stats.energy_shield is not None and 0 < stats.energy_shield < band.energy_shield:
            record(
                "low_energy_shield",
                "Energy shield is below the level-band guideline.",
                stats.energy_shield,
                band.energy_shield,
                "info" if eb else "warning",
                "advisor_config",
            )
        for kind, value in (stats.max_hit | stats.max_hit_by_element).items():
            if kind == "elemental" or (kind == "chaos" and ci):
                continue
            if value is not None and value < band.max_hit:
                record(
                    f"low_{kind}_max_hit",
                    f"{kind.title()} max hit is below the level-band guideline.",
                    value,
                    band.max_hit,
                    "info" if mom else "warning",
                    "advisor_config",
                )
    for attr in ("Str", "Dex", "Int"):
        current, required = build.saved.get(attr), build.saved.get(f"Req{attr}")
        if current is not None and required is not None and current < required:
            record(
                f"insufficient_{attr.lower()}",
                f"{attr} requirement exceeds the available attribute.",
                current,
                required,
                target_source="pob_saved_stats",
            )
    spirit = stats.spirit_unreserved
    if spirit is not None and spirit < 0:
        record("spirit_overreserved", "Reserved Spirit exceeds total Spirit.", spirit, 0)
    elif spirit is not None and spirit > 0:
        record("unused_spirit", "Spirit available for reservation.", spirit, 0, "info")
    if build.skill_enabled_in_set is False:
        record(
            "weapon_set_mismatch",
            "Main skill is disabled in the active weapon set.",
            f"set {build.weapon_set}",
            "main skill enabled",
        )
    return findings
