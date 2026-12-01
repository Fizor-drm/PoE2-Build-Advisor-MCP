"""Run the v0.2 Phase 3 gate once. No credentials or persisted listing data."""

import argparse
import json
from urllib.parse import quote

import httpx

from poe2_advisor.listing import item_text
from poe2_advisor.settings import read_settings, trust_env

BASE = "https://www.pathofexile.com/api/trade2"


def describe(response):
    limits = {k: v for k, v in response.headers.items() if k.startswith("x-rate-limit") or k == "retry-after"}
    print(json.dumps({"http": response.status_code, "rate_headers": limits}))
    if response.is_error and "application/json" in response.headers.get("content-type", ""):
        print(json.dumps({"api_error": response.json().get("error")}))
    response.raise_for_status()
    return limits


def available(headers):
    rules = [r.strip().lower() for r in headers.get("x-rate-limit-rules", "").split(",") if r.strip()]
    if not rules or headers.get("retry-after"):
        return False
    for rule in rules:
        key = "x-rate-limit-" + rule
        if not headers.get(key) or not headers.get(key + "-state"):
            return False
        limits = {window: count for count, window, _ in triples(headers[key])}
        for count, window, penalty in triples(headers[key + "-state"]):
            if penalty or count + 1 >= limits.get(window, 0):
                return False
    return True


def triples(header):
    return [tuple(map(int, entry.strip().split(":"))) for entry in header.split(",")]


def run(league):
    query = {
        "query": {
            "status": {"option": "online"},
            "stats": [{"type": "and", "filters": []}],
            "filters": {
                "type_filters": {"filters": {"category": {"option": "armour.boots"}}},
                "trade_filters": {
                    "filters": {"indexed": {"option": "1week"}, "price": {"option": "exalted", "max": 100}}
                },
            },
        },
        "sort": {"price": "asc"},
    }
    with httpx.Client(
        trust_env=trust_env(), headers={"User-Agent": "poe2-advisor/0.1 (read-only trade2 spike)"}, timeout=10
    ) as client:
        print(f"Anonymous search: {league}", flush=True)
        response = client.post(f"{BASE}/search/poe2/{quote(league, safe='')}", json=query)
        headers = describe(response)
        search = response.json()
        ids = search["result"][:10]
        print(f"Search IDs selected: {len(ids)}")
        if not available(headers) or len(ids) < 10:
            raise ValueError("Gate pending: insufficient rate-limit headroom or fewer than 10 IDs.")
        items = client.get(f"{BASE}/fetch/{','.join(ids)}", params={"query": search["id"], "realm": "poe2"})
        describe(items)
        listings = items.json()["result"]
        print(f"Fetched: {len(listings)}")
        if len(listings) != 10:
            raise ValueError("Gate pending: partial batch.")
        sample = [row["item"] for row in listings if row["item"].get("identified")][:5]
        if len(sample) < 5:
            raise ValueError("Gate pending: fewer than five identified samples.")
        for item in sample:
            text = item_text(item)
            if not text.strip() or item["baseType"] not in text or "Rarity:" not in text:
                raise ValueError("Item text lacks the expected base or rarity.")
        print("Five identified item texts converted with matching bases.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--league", default=read_settings().league)
    args = parser.parse_args()
    try:
        run(args.league)
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
        parser.exit(1, f"{type(exc).__name__}: {exc}\n")
