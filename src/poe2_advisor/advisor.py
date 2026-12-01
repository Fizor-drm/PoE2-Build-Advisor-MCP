import re
from collections import Counter
from datetime import UTC, datetime
from urllib.parse import quote, urlencode

from pydantic import BaseModel, Field

from .audit import audit
from .codec import InputError
from .http_cache import cached
from .market import (
    ALIASES,
    Filter,
    Listing,
    MarketResult,
    key,
    percentile,
    price_guard,
    score_gain,
)
from .results import Evaluated, Metadata


class SearchResult(Metadata, MarketResult):
    ok: bool = True


class PriceSummary(Metadata):
    ok: bool = True
    median: float | None
    p10: float | None
    p90: float | None
    currency: str = "exalted"
    sample_size: int
    fetched_count: int
    total_matches: int | None
    trend_7d: dict | None
    excluded: dict[str, int]
    truncated: bool
    retry_after: int | None
    rates: dict
    warnings: list[str]


class Recommendation(BaseModel):
    listing: Listing
    deltas: Evaluated
    score: float
    gain: float
    verdict: list[str]


class Upgrades(Metadata):
    ok: bool = True
    recommendations: list[Recommendation] = Field(default_factory=list)
    by_gain: list[Recommendation] = Field(default_factory=list)
    by_score: list[Recommendation] = Field(default_factory=list)
    excluded: dict[str, int] = Field(default_factory=dict)
    worsened_count: int = 0
    evaluated_count: int = 0
    truncated: bool = False
    reason: str | None = None
    retry_after: int | None = None
    ranking_mode: str | None = None
    rates: dict = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


def trend(name, league, contact):
    if not contact:
        raise InputError(
            "economy_contact_missing",
            "Configure POE2_ADVISOR_CONTACT for poe2scout.",
            "Set a public contact.",
        )
    endpoint = "https://api.poe2scout.com/poe2/Leagues/" + quote(league, safe="") + "/Items"
    headers = {"User-Agent": f"poe2-advisor/0.1 ({contact})"}
    catalog, _ = cached(endpoint, 600, headers=headers)
    matches = [row for row in catalog if (row.get("Name") or "").casefold() == name.casefold()]
    if len(matches) != 1:
        raise InputError(
            "no_unique_history", "No unambiguous poe2scout item history.", "Check the exact unique name."
        )
    query = urlencode({"dayCount": 7})
    history, at = cached(
        f"{endpoint}/{int(matches[0]['ItemId'])}/DailyStatsHistory?{query}", 600, headers=headers
    )
    daily = sorted(history["DailyStats"], key=lambda d: d["Time"])
    if not daily:
        raise InputError("no_unique_history", "No daily observations for this unique.", "Try another league.")
    return {
        "source": "poe2scout",
        "currency": history["BaseCurrencyApiId"],
        "at": datetime.fromtimestamp(at, UTC).isoformat(),
        "daily": daily,
        "change_pct": (daily[-1]["Close"] / daily[0]["Close"] - 1) * 100
        if len(daily) > 1 and daily[0]["Close"] > 0
        else None,
    }


def market_summary(market, name, settings):
    kept, exclusions = price_guard(market.listings)
    prices = [r.price_exalted for r in kept]
    warnings = ["Distribution uses the fetched price-sorted trade2 sample (up to 20 listings)."]
    if market.reason:
        warnings.append(market.reason)
    history = None
    try:
        if name:
            history = trend(name, settings.league, settings.contact)
    except InputError as exc:
        warnings.append(str(exc))
    return {
        "median": percentile(prices, 0.5) if prices else None,
        "p10": percentile(prices, 0.1) if prices else None,
        "p90": percentile(prices, 0.9) if prices else None,
        "sample_size": len(prices),
        "fetched_count": market.fetched_count,
        "total_matches": market.total_matches,
        "trend_7d": history,
        "excluded": dict(Counter(exclusions) + Counter(market.excluded)),
        "warnings": warnings,
        "truncated": market.truncated,
        "retry_after": market.retry_after,
        "rates": market.rates,
    }


def mods_for_keep(current, names):
    filters = []
    for name in names:
        template = ALIASES.get(name, name)
        values = []
        for line in current.splitlines():
            line = re.sub(r"^(?:\{[^}]*\})+", "", line.strip())
            if key(line) == key(template):
                match = re.search(r"[-+]?\d+(?:\.\d+)?", line)
                if match:
                    values.append(float(match[0]))
        if not values:
            raise InputError(
                "stat_mapping_unresolved",
                f"Cannot read kept mod {name!r} from current equipment.",
                "Use the English mod template from the equipped item.",
            )
        filters.append(Filter(text=template, min=max(values)))
    return filters


def candidate_filters(build, slot, required, keep, settings):
    filters = list(required)
    for finding in audit(build, settings):
        if finding.code.endswith("_resistance_below_cap"):
            element = finding.code.split("_", 1)[0]
            filters.append(Filter(text=f"pseudo.pseudo_total_{element}_resistance", min=1))
    preserved = mods_for_keep(build.equipped_text.get(slot, ""), keep)
    return filters + preserved, preserved


def matches_kept(item, preserved):
    for condition in preserved:
        try:
            actual = mods_for_keep(item, [condition.text])[0]
        except InputError:
            return False
        if actual.min < condition.min:
            return False
    return True


def assess(row, measured, objective, settings):
    dps, ehp = measured.full_dps_delta, measured.total_ehp_delta
    a, b = measured.baseline["full_dps"], measured.baseline["total_ehp"]
    if dps is None and ehp is None:
        return None, "no_measured_gain", None
    if measured.breaks:
        return None, measured.breaks[0], None
    if dps is not None and ehp is not None and dps < 0 and ehp < 0:
        return None, "both_worsened", None
    if a and a > 0 and dps is not None and dps / a < -settings.dps_loss_limit:
        return None, "dps_loss_limit", None
    if b and b > 0 and ehp is not None and ehp / b < -settings.ehp_loss_limit:
        return None, "ehp_loss_limit", None
    # Missing dimensions are excluded from the absolute ranking, with a warning
    # on the recommendation. The original measured deltas retain their nulls.
    gain, score, mode = score_gain(
        dps or 0,
        ehp or 0,
        a if dps is not None else None,
        b if ehp is not None else None,
        row.price_exalted,
        objective,
    )
    if gain <= 0:
        return None, "no_positive_gain", mode
    verdict = []
    if (dps is not None and dps < 0) or (ehp is not None and ehp < 0):
        verdict.append("mixed_tradeoff")
    return Recommendation(listing=row, deltas=measured, gain=gain, score=score, verdict=verdict), None, mode
