import math

from .build import Build
from .codec import InputError

SLOTS = [
    "Helmet",
    "Body Armour",
    "Gloves",
    "Boots",
    "Amulet",
    "Belt",
    "Jewel",
    "Weapon 1",
    "Weapon 2",
    "Weapon 1 Swap",
    "Weapon 2 Swap",
    "Ring 1",
    "Ring 2",
    *(f"Flask {i}" for i in range(1, 6)),
    *(f"Charm {i}" for i in range(1, 4)),
]


def normalize(value: str, socket: int | None) -> tuple[str, str]:
    folded = "".join(value.casefold().split())
    for name in SLOTS:
        if name.lower().replace(" ", "") == folded:
            if name == "Jewel":
                if socket is None or socket <= 0:
                    raise InputError(
                        "unknown_equip_slot", "Jewel needs an allocated tree socket ID.", "Set jewel_socket."
                    )
                return name, f"Jewel {socket}"
            return name, name
    raise InputError(
        "unknown_equip_slot", "Unknown equipment slot.", "Use a PoB2 slot name such as Weapon 1 Swap."
    )


def delta(a: float | None, b: float | None) -> float | None:
    if a is None or b is None:
        return None
    diff = b - a
    return diff if math.isfinite(diff) else None


def differences(before: Build, after: Build) -> dict:
    a, b = before.stats, after.stats
    breaks = []
    for name, old in a.resistances.items():
        new = b.resistances[name]
        if new is not None and old is not None and new < min(old, 75):
            breaks.append(f"{name}_resistance_decreased_below_cap")
    for name in ("Str", "Dex", "Int"):
        old = delta(before.saved.get(f"Req{name}"), before.saved.get(name))
        new = delta(after.saved.get(f"Req{name}"), after.saved.get(name))
        if old is not None and new is not None and new < min(old, 0):
            breaks.append(f"insufficient_{name.lower()}")
    if b.spirit_unreserved is not None and b.spirit_unreserved < 0:
        breaks.append("spirit_overreserved")
    before_hits = a.max_hit | a.max_hit_by_element
    after_hits = b.max_hit | b.max_hit_by_element
    return {
        "baseline": {"full_dps": a.full_dps, "total_ehp": a.total_ehp},
        "full_dps_delta": delta(a.full_dps, b.full_dps),
        "total_ehp_delta": delta(a.total_ehp, b.total_ehp),
        "life_delta": delta(a.life, b.life),
        "es_delta": delta(a.energy_shield, b.energy_shield),
        "spirit_unreserved_delta": delta(a.spirit_unreserved, b.spirit_unreserved),
        "resistance_deltas": {k: delta(v, b.resistances[k]) for k, v in a.resistances.items()},
        "max_hit_deltas": {k: delta(v, after_hits[k]) for k, v in before_hits.items()},
        "breaks": breaks,
    }
