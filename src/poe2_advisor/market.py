import math
import re
from collections import Counter
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlencode

from pydantic import BaseModel, Field, FiniteFloat

from .codec import InputError
from .http_cache import Limited, cached
from .listing import item_text, plain
from .runtime import runtime_dir


class Filter(BaseModel):
    text: str
    min: FiniteFloat | None = None
    max: FiniteFloat | None = None


class Price(BaseModel):
    amount: FiniteFloat = Field(gt=0)
    currency: str


class Listing(BaseModel):
    id: str
    price: Price
    price_exalted: FiniteFloat = Field(gt=0)
    item_text: str
    seller: str
    listed_at: str
    trade_url: str
    rate_source: str | None = None


class MarketResult(BaseModel):
    listings: list[Listing] = Field(default_factory=list)
    excluded: dict[str, int] = Field(default_factory=dict)
    truncated: bool = False
    reason: str | None = None
    retry_after: int | None = None
    rates: dict = Field(default_factory=dict)
    total_matches: int | None = None
    fetched_count: int = 0


CATEGORIES = {
    "Helmet": "armour.helmet",
    "Body Armour": "armour.chest",
    "Gloves": "armour.gloves",
    "Boots": "armour.boots",
    "Amulet": "accessory.amulet",
    "Belt": "accessory.belt",
    "Jewel": "jewel",
}
for prefix, category, count in (
    ("Ring", "accessory.ring", 2),
    ("Charm", "flask.charm", 3),
    ("Flask", "flask", 5),
):
    CATEGORIES.update({f"{prefix} {i}": category for i in range(1, count + 1)})
# Offhands may be a weapon, shield, quiver or focus. The engine checks the exact slot.
CATEGORIES.update({"Weapon 1": "weapon", "Weapon 1 Swap": "weapon", "Weapon 2": None, "Weapon 2 Swap": None})
CATEGORIES.update({"Flask 1": "flask.life", "Flask 2": "flask.mana"})
OFFHANDS = {
    "Shield",
    "Focus",
    "Buckler",
    "Quiver",
    "Sceptre",
    "One Hand Mace",
    "One Hand Sword",
    "One Hand Axe",
    "Two Hand Mace",
    "Two Hand Sword",
    "Two Hand Axe",
    "Claw",
    "Flail",
    "Dagger",
}


@lru_cache(maxsize=2)
def base_types(directory):
    if not directory.is_dir():
        raise InputError(
            "stat_mapping_unresolved", "Missing PoB2 base catalogue.", "Run: poe2-advisor setup pob2"
        )
    bases = {}
    for file in directory.glob("*.lua"):
        bases.update(
            re.findall(r'itemBases\["([^"]+)"\] = \{\s*type = "([^"]+)"', file.read_text(encoding="utf-8"))
        )
    return bases


def base_name(line):
    bases = base_types(runtime_dir() / "Data" / "Bases")
    if line in bases:
        return line
    return max((name for name in bases if name in line), key=len, default=None)


def weapon_category(text):
    for line in text.splitlines()[1:3]:
        name = base_name(line.strip())
        if name:
            kind = base_types(runtime_dir() / "Data" / "Bases")[name]
            if kind in ("Shield", "Focus", "Buckler", "Quiver"):
                return "armour." + kind.lower()
            if kind in ("Bow", "Crossbow", "Wand", "Sceptre", "Spear", "Talisman"):
                return "weapon." + kind.lower()
            return None
    return None


def key(text):
    text = plain(text).casefold().strip()
    return " ".join(re.sub(r"[+]?[-+]?\d+(?:\.\d+)?|\+#", "#", text).split())


ALIASES = {"movement_speed": "#% increased Movement Speed", "life": "# to maximum Life"}


@lru_cache(maxsize=2)
def stat_table(path: Path):
    if not path.is_file():
        raise InputError(
            "stat_mapping_unresolved", "Local trade stat table is missing.", "Run: poe2-advisor setup pob2"
        )
    entries = {}
    pattern = r'\["id"\] = "([^"]+)",\s*\["text"\] = "([^"\n]+)",'
    for stat_id, text in re.findall(pattern, path.read_text(encoding="utf-8")):
        entries[stat_id] = stat_id
        if stat_id.startswith(("pseudo.", "explicit.")):
            label = key(text)
            if label not in entries or stat_id.startswith("explicit."):
                # Ambiguous explicit descriptions require an explicit ID.
                old = entries.get(label, "")
                entries[label] = (
                    "" if label in entries and (not old or old.startswith("explicit.")) else stat_id
                )
    return entries


def resolve(f: Filter, table) -> dict:
    stat = table.get(f.text) or table.get(key(ALIASES.get(f.text, f.text)))
    if not stat:
        raise InputError(
            "stat_mapping_unresolved",
            f"No unambiguous trade stat for {f.text!r}.",
            "Use the exact English stat template or its official stat ID.",
        )
    if f.min is not None and f.max is not None and f.min > f.max:
        raise InputError("invalid_filters", "Minimum exceeds maximum.", "Check the filter bounds.")
    return {"id": stat, "value": f.model_dump(exclude={"text"}, exclude_none=True)}


def combined_filters(filters):
    table = stat_table(runtime_dir() / "Data" / "TradeSiteStats.lua")
    by_id = {}
    for f in filters:
        resolved = resolve(f, table)
        bounds = by_id.setdefault(resolved["id"], {})
        for side, v in resolved["value"].items():
            compare = max if side == "min" else min
            bounds[side] = compare(v, bounds.get(side, v))
        if "min" in bounds and "max" in bounds and bounds["min"] > bounds["max"]:
            raise InputError(
                "invalid_filters", "Merged filter bounds do not intersect.", "Review the mandatory filters."
            )
    return [{"id": stat, "value": bounds} for stat, bounds in by_id.items()]


def iso(timestamp):
    return datetime.fromtimestamp(timestamp, UTC).isoformat()


def rates(league, contact):
    sources = {}
    league_path = quote(league, safe="")
    if contact:
        try:
            rows, at = cached(
                "https://api.poe2scout.com/poe2/Leagues",
                600,
                headers={"User-Agent": f"poe2-advisor/0.1 ({contact})"},
            )
            row = next((r for r in rows if r["Value"] == league), None)
            if row and row["BaseCurrencyApiId"] == "exalted":
                div, chaos_per_div = row["DivinePrice"], row["ChaosDivinePrice"]
                if div > 0 and chaos_per_div > 0:
                    sources["poe2scout"] = {
                        "exalted": 1.0,
                        "divine": div,
                        "chaos": div / chaos_per_div,
                        "at": iso(at),
                    }
        except (InputError, ValueError, TypeError, KeyError):
            pass
    try:
        url = (
            "https://poe.ninja/poe2/api/economy/exchange/current/overview?league="
            + league_path
            + "&type=Currency"
        )
        data, at = cached(url, 600)
        core = data["core"]
        relative = {core["primary"]: 1.0, **core["rates"]}
        if relative["exalted"] > 0:
            sources["poe.ninja"] = {
                k: relative["exalted"] / relative[k]
                for k in ("exalted", "divine", "chaos")
                if relative.get(k, 0) > 0
            }
            for row in data.get("lines", []):
                rate = row.get("primaryValue")
                if isinstance(rate, (int, float)) and math.isfinite(rate) and rate > 0:
                    sources["poe.ninja"].setdefault(row["id"], rate * relative["exalted"])
            sources["poe.ninja"]["at"] = iso(at)
    except (InputError, ValueError, TypeError, KeyError):
        pass
    if not sources:
        sources["exalted_unit"] = {"exalted": 1.0, "at": datetime.now(UTC).isoformat()}
    return {"used": next(iter(sources)), "sources": sources}


def public_rows(data):
    rows = []
    for entry in data["result"]:
        if not entry:
            rows.append({"error": "listing_removed"})
            continue
        try:
            listing = entry["listing"]
            seller = listing["account"]["name"]
            rows.append(
                {
                    "id": entry["id"],
                    "seller": seller,
                    "listed_at": listing["indexed"],
                    "base_type": entry["item"].get("baseType"),
                    "online": listing["account"].get("online") is not None,
                    "price": Price(**listing["price"]).model_dump(),
                    "item_text": item_text(entry["item"]),
                }
            )
        except (KeyError, ValueError, TypeError, IndexError):
            rows.append({"error": "listing_incomplete"})
    return rows


def search(
    league, budget, limit, settings, *, slot=None, filters=(), unique=None, base_type=None, category=None
):
    q = {"status": {"option": "online" if settings.online_only else "any"}, "filters": {}, "stats": []}
    if filters:
        q["stats"] = [{"type": "and", "filters": combined_filters(filters)}]
    if unique:
        q["name"] = unique
    if base_type:
        q["type"] = base_type
    category = category or CATEGORIES.get(slot)
    if category:
        q["filters"]["type_filters"] = {"filters": {"category": {"option": category}}}
    trade = {"indexed": {"option": settings.indexed}}
    if budget is not None:
        # Omitting a specific currency selects the trade site's exalted-equivalent maximum.
        trade["price"] = {"max": budget}
    q["filters"]["trade_filters"] = {"filters": trade}
    encoded = quote(league, safe="")
    base = "https://www.pathofexile.com/api/trade2"
    result = MarketResult()
    counts = Counter()
    try:
        data, _ = cached(
            f"{base}/search/poe2/{encoded}",
            60,
            policy="search",
            payload={"query": q, "sort": {"price": "asc"}},
            project=lambda d: {"id": d["id"], "ids": d["result"][:20], "total": d["total"]},
        )
        result.total_matches = data["total"]
        ids = data["ids"][:limit]
        if not ids:
            result.reason = "no_listings_found"
            return result
        result.rates = rates(league, settings.contact)
        days = {"1day": 1, "3days": 3, "1week": 7, "2weeks": 14, "1month": 30}[settings.indexed]
        now = datetime.now(UTC)
        query = urlencode({"query": data["id"], "realm": "poe2"})
        link = f"https://www.pathofexile.com/trade2/search/poe2/{encoded}/{quote(data['id'], safe='')}"
        for start in range(0, len(ids), 10):
            batch = ",".join(quote(i, safe="") for i in ids[start : start + 10])
            rows, _ = cached(f"{base}/fetch/{batch}?{query}", 60, policy="fetch", project=public_rows)
            result.fetched_count += len(rows)
            for row in rows:
                if "error" in row:
                    counts[row["error"]] += 1
                    continue
                if settings.online_only and not row["online"]:
                    counts["offline"] += 1
                    continue
                if (
                    slot
                    and slot.startswith("Weapon 2")
                    and not category
                    and base_types(runtime_dir() / "Data" / "Bases").get(row.get("base_type")) not in OFFHANDS
                ):
                    counts["incompatible_base"] += 1
                    continue
                try:
                    age_seconds = (now - datetime.fromisoformat(row["listed_at"])).total_seconds()
                except (TypeError, ValueError):
                    counts["invalid_listing_date"] += 1
                    continue
                if age_seconds > days * 86400:
                    counts["stale"] += 1
                    continue
                currency = row["price"]["currency"]
                source = next(
                    (name for name, table in result.rates["sources"].items() if currency in table), None
                )
                factor = result.rates["sources"].get(source, {}).get(currency)
                if not isinstance(factor, (int, float)):
                    counts["currency_rate_missing"] += 1
                    continue
                price = row["price"]["amount"] * factor
                if budget is not None and price > budget:
                    counts["over_budget"] += 1
                    continue
                result.listings.append(
                    Listing(**row, trade_url=link, price_exalted=price, rate_source=source)
                )
    except Limited as exc:
        result.truncated, result.reason, result.retry_after = True, exc.code, exc.seconds
    except InputError as exc:
        if not result.listings:
            raise
        result.truncated, result.reason = True, exc.code
    result.excluded = dict(counts)
    if not result.listings and not result.reason:
        result.reason = "no_qualifying_listings"
    return result


def percentile(prices, fraction):
    sorted_prices = sorted(prices)
    pos = (len(prices) - 1) * fraction
    low = math.floor(pos)
    return sorted_prices[low] + (sorted_prices[math.ceil(pos)] - sorted_prices[low]) * (pos - low)


def price_guard(rows):
    counts = Counter()
    distinct, seen = [], set()
    for row in sorted(rows, key=lambda r: r.price_exalted):
        signature = (row.seller.casefold(), row.item_text)
        if signature in seen:
            counts["duplicate_seller_item"] += 1
            continue
        seen.add(signature)
        distinct.append(row)
    if len(distinct) >= 10:
        floor = percentile([row.price_exalted for row in distinct], 0.1)
        kept = [row for row in distinct if row.price_exalted >= floor]
        if len(kept) < len(distinct):
            counts["below_p10"] = len(distinct) - len(kept)
        distinct = kept
    return distinct, dict(counts)


Objective = Literal["balanced", "dps", "ehp"]


def score_gain(dps, ehp, base_dps, base_ehp, price, objective):
    weight = {"balanced": 0.5, "dps": 0.8, "ehp": 0.2}[objective]
    mode = "relative" if base_dps and base_ehp and base_dps > 0 and base_ehp > 0 else "absolute"
    if mode == "relative":
        dps, ehp = dps / base_dps, ehp / base_ehp
    gain = weight * dps + (1 - weight) * ehp
    return gain, gain / max(1.0, price), mode
