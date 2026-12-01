import asyncio
from datetime import UTC, datetime

import httpx
import pytest

from poe2_advisor import market, server
from poe2_advisor.codec import InputError
from poe2_advisor.http_cache import cooldown
from poe2_advisor.market import Filter, Listing, price_guard, resolve, score_gain


def listing(i, price):
    return Listing(
        id=str(i),
        price={"amount": price, "currency": "exalted"},
        price_exalted=price,
        item_text="Rarity: RARE\nTest\nLaced Boots",
        seller=str(i),
        listed_at="2026-12-01T00:00:00Z",
        trade_url="https://www.pathofexile.com/trade2/search",
    )


def test_p10_threshold_uses_deduplicated_sample():
    rows = [listing(i, p) for i, p in enumerate([1] + [10] * 9)]
    assert len(price_guard(rows[:9])[0]) == 9
    kept, excluded = price_guard(rows[:9] + [rows[1]])
    assert len(kept) == 9 and excluded == {"duplicate_seller_item": 1}
    kept, excluded = price_guard(rows)
    assert len(kept) == 9 and excluded == {"below_p10": 1}
    assert len(price_guard([listing(i, 10) for i in range(10)])[0]) == 10


def test_ranking_uses_price_floor_and_absolute_fallback():
    assert score_gain(10, 20, 100, 200, 0.25, "balanced")[:2] == pytest.approx((0.1, 0.1))
    assert score_gain(10, 20, 0, 200, 2, "balanced")[2] == "absolute"


def test_unmapped_filter_is_rejected():
    with pytest.raises(InputError) as err:
        resolve(Filter(text="made up modifier", min=2), {})
    assert err.value.code == "stat_mapping_unresolved"


def test_near_limit_preserves_first_fetch_and_blocks_next_request(tmp_path, monkeypatch):
    from pathlib import Path

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(market, "rates", lambda *_: {"used": "unit", "sources": {"unit": {"exalted": 1}}})
    requests = []
    now = datetime.now(UTC).isoformat()

    def send(client, req, **kwargs):
        import json

        requests.append(req)
        if req.method == "POST":
            query = json.loads(req.content)["query"]
            assert query["status"]["option"] == "online"
            assert query["filters"]["trade_filters"]["filters"] == {
                "indexed": {"option": "1week"},
                "price": {"max": 12},
            }
            return httpx.Response(
                200, request=req, json={"id": "test", "total": 20, "result": [str(i) for i in range(20)]}
            )
        assert len(requests) == 2, "Exceeded the observed fetch quota"
        headers = {
            "X-Rate-Limit-Rules": "Ip",
            "X-Rate-Limit-Ip": "3:60:60",
            "X-Rate-Limit-Ip-State": "2:60:0",
        }
        rows = [
            {
                "id": str(i),
                "listing": {
                    "indexed": now,
                    "price": {"amount": 2, "currency": "exalted"},
                    "account": {"name": str(i), "online": {"league": "test"}},
                },
                "item": {"identified": True, "name": "", "typeLine": "Laced Boots", "rarity": "Normal"},
            }
            for i in range(10)
        ]
        return httpx.Response(200, request=req, headers=headers, json={"result": rows})

    monkeypatch.setattr(httpx.Client, "send", send)
    for _ in range(2):  # Another identical call consumes the same cached batch and rate-limit state.
        r = market.search("test", 12, 20, server.settings, slot="Boots")
        assert r.truncated and r.reason == "trade_rate_limited" and r.retry_after > 0
        assert len(r.listings) == 10
    assert len(requests) == 2


def test_retry_after_and_multiple_windows():
    headers = httpx.Headers(
        {
            "retry-after": "100",
            "X-Rate-Limit-Rules": "Ip",
            "X-Rate-Limit-Ip": "12:4:10,50:300:300",
            "X-Rate-Limit-Ip-State": "1:4:0,49:300:0",
        }
    )
    assert cooldown(headers, 429, 0) == 300


def test_empty_budget_and_no_listing_do_not_invent_upgrades(monkeypatch):
    async def run():
        await server.poe2_pob_load("<PathOfBuilding2><Build/></PathOfBuilding2>", "market")
        assert (await server.poe2_find_upgrades("market", "Boots", 0)).root.reason == "non_positive_budget"
        monkeypatch.setattr(
            server, "search", lambda *a, **kw: market.MarketResult(reason="no_listings_found")
        )
        r = (await server.poe2_find_upgrades("market", "Boots", 10)).root
        assert r.recommendations == [] and r.reason == "no_listings_found"

    asyncio.run(run())


def test_kept_mod_and_required_filters_pass_through(monkeypatch):
    from poe2_advisor.results import Evaluated

    async def run():
        xml = """<PathOfBuilding2><Build/><Items><Item id="1">Rarity: RARE
Test
Laced Boots
25% increased Movement Speed</Item><Slot name="Boots" itemId="1"/></Items></PathOfBuilding2>"""
        await server.poe2_pob_load(xml, "filter")
        rows = [listing(0, 4), listing(1, 5)]
        rows[0].item_text += "\n20% increased Movement Speed"
        rows[1].item_text += "\n30% increased Movement Speed"

        def stock(*args, filters, **kwargs):
            assert [(f.text, f.min) for f in filters] == [("life", 50), ("#% increased Movement Speed", 25)]
            return market.MarketResult(listings=rows)

        async def evaluate(slot, name, item_text, mode, *args, **kwargs):
            assert item_text == rows[1].item_text
            assert mode == "transfer_current"
            return Evaluated(
                **server.metadata("pob_recalculated"),
                slot=slot,
                warnings=[],
                equip_slot=name,
                socket_mode=mode,
                baseline={"full_dps": 100, "total_ehp": 200},
                full_dps_delta=10,
                total_ehp_delta=20,
                es_delta=0,
                life_delta=0,
                spirit_unreserved_delta=0,
                resistance_deltas={},
                max_hit_deltas={},
                breaks=[],
            )

        monkeypatch.setattr(server, "search", stock)
        monkeypatch.setattr(server, "change_item", evaluate)
        r = (
            await server.poe2_find_upgrades(
                "filter",
                "Boots",
                10,
                keep_mods=["movement_speed"],
                required_filters=[Filter(text="life", min=50)],
                socket_mode="transfer_current",
            )
        ).root
        assert r.excluded == {"keep_mods": 1} and r.evaluated_count == 1
        assert r.recommendations[0].deltas.socket_mode == "transfer_current"

    asyncio.run(run())
