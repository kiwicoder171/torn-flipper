import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from analyzer import evaluate_bazaar_listings, evaluate_flip_listings
from item_catalog import ItemCatalog, TornItem, parse_torn_items_payload
from key_pool import KeyPool, SAFE_MAX_RPM, SAFE_MIN_RPM
from torn_api import TornApiException
from watcher import FlipWatcher
from weav3r import Weav3rItemSummary, Weav3rPricelistItem


def test_key_pool_clamps_rpm_and_toggles(tmp_path):
    storage = tmp_path / "keys.json"
    pool = KeyPool(storage_path=storage)

    e1 = pool.set_key(101, "Alice", 1001, "KEY_A", max_rpm=120)
    assert e1.max_rpm == SAFE_MAX_RPM
    assert e1.active is True

    e2 = pool.set_key(202, "Bob", 1002, "KEY_B", max_rpm=1)
    assert e2.max_rpm == SAFE_MIN_RPM

    pool.pause_key(101)
    assert pool.active_count() == 1
    assert [e.discord_id for e in pool.active_entries()] == [202]

    reloaded = KeyPool(storage_path=storage)
    assert reloaded.get_entry(101).active is False
    assert reloaded.get_entry(202).active is True

    reloaded.resume_key(101)
    assert reloaded.active_count() == 2
    assert reloaded.remove_key(202) is True
    assert reloaded.active_count() == 1


def test_key_pool_load_balances_across_active_keys():
    async def run():
        pool = KeyPool()
        pool.set_key(1, "Alice", 11, "KEY_1", max_rpm=30)
        pool.set_key(2, "Bob", 22, "KEY_2", max_rpm=30)

        k1 = await pool.acquire_next_key()
        k2 = await pool.acquire_next_key()
        assert k1 is not None and k2 is not None
        assert {k1.discord_id, k2.discord_id} == {1, 2}

        pool.pause_key(1)
        k3 = await pool.acquire_next_key()
        assert k3 is not None and k3.discord_id == 2

    asyncio.run(run())


def test_item_catalog_parse_search_and_find(tmp_path):
    payload = {
        "items": [
            {
                "id": 206,
                "name": "Xanax",
                "type": "Drug",
                "value": {"market_price": 840000},
                "is_tradable": True,
            },
            {
                "id": 366,
                "name": "Erotic DVD",
                "type": "Booster",
                "value": {"market_price": 4500000},
                "is_tradable": True,
            },
            {
                "id": 999,
                "name": "Untradable Token",
                "type": "Special",
                "value": {"market_price": 100},
                "is_tradable": False,
            },
        ]
    }
    parsed = parse_torn_items_payload(payload)
    assert set(parsed.keys()) == {206, 366, 999}
    assert parsed[206].market_value == 840000

    async def run():
        cat = ItemCatalog(storage_path=tmp_path / "catalog.json")
        cat.seed_items(list(parsed.values()))
        matches = await cat.search_items("xan")
        assert [m.item_id for m in matches] == [206]

        untradable = await cat.search_items("Untradable")
        assert untradable == []

        by_id = await cat.find_item("366")
        assert by_id is not None and by_id.name == "Erotic DVD"

    asyncio.run(run())


def test_evaluate_flip_listings_bazaar_vs_imarket_and_mug_risk():
    payload = {
        "itemmarket": {
            "item": {"name": "Xanax", "average_price": 840000},
            "listings": [
                {"price": 830000, "amount": 10},  # Only 1.2% off -> below 3% target (814,800)
                {"price": 810000, "amount": 10},  # 3.57% off -> valid, no mug risk (qty 10)
                {"price": 750000, "amount": 2},   # 10.7% off, qty 2 -> valid + mug risk warning
            ],
        }
    }

    deals = evaluate_flip_listings(
        item_id=206,
        item_name="Xanax",
        market_value=840000,
        market_payload=payload,
        min_profit_pct=3.0,
        bazaar_floor=815000,
    )
    assert [d.listed_price for d in deals] == [750000, 810000]

    mug_deal = deals[0]
    assert mug_deal.is_high_mug_risk is True
    assert mug_deal.mug_risk_reason is not None
    assert mug_deal.bazaar_floor == 815000
    assert mug_deal.bazaar_profit_per_unit == 840000 - 750000
    assert mug_deal.imarket_fee_per_unit == int(840000 * 0.05)
    assert mug_deal.imarket_profit_per_unit == (840000 - 42000) - 750000

    safe_deal = deals[1]
    assert safe_deal.is_high_mug_risk is False
    assert safe_deal.bazaar_profit_per_unit == 30000
    assert safe_deal.bazaar_total_profit == 300000
    assert safe_deal.imarket_profit_per_unit == -12000


def test_crash_guard_anchors_to_live_median_during_market_drop():
    # Torn MV is stale at $100,000, but live market crashed to ~$70,000
    payload = {
        "itemmarket": {
            "item": {"name": "Crashed Flower", "average_price": 100000},
            "listings": [
                {"price": 69500, "amount": 10},  # Only 0.7% below live median (70k) -> should NOT alert
                {"price": 70000, "amount": 20},
                {"price": 70000, "amount": 15},
                {"price": 71000, "amount": 10},
                {"price": 72000, "amount": 10},
            ],
        }
    }
    deals = evaluate_flip_listings(
        item_id=999,
        item_name="Crashed Flower",
        market_value=100000,
        market_payload=payload,
        min_profit_pct=3.0,
        crash_guard=True,
    )
    assert deals == []

    # A genuine dip below the crashed 70k median (e.g. 65k = -7.1%) SHOULD alert with crash warning
    payload["itemmarket"]["listings"].insert(0, {"price": 65000, "amount": 10})
    deals2 = evaluate_flip_listings(
        item_id=999,
        item_name="Crashed Flower",
        market_value=100000,
        market_payload=payload,
        min_profit_pct=3.0,
        crash_guard=True,
    )
    assert len(deals2) == 1
    assert deals2[0].listed_price == 65000
    assert deals2[0].reference_price == 70000
    assert deals2[0].price_divergence_warning is not None


def test_evaluate_bazaar_listings_from_weav3r():
    weav3r_payload = {
        "item_id": 206,
        "item_name": "Xanax",
        "market_price": 840000,
        "listings": [
            {"player_id": 12345, "player_name": "CheapSeller", "quantity": 10, "price": 800000},
            {"player_id": 67890, "player_name": "NormalSeller", "quantity": 20, "price": 835000},
        ],
    }
    deals = evaluate_bazaar_listings(
        item_id=206,
        item_name="Xanax",
        market_value=840000,
        weav3r_payload=weav3r_payload,
        min_profit_pct=3.0,
    )
    assert len(deals) == 1
    d = deals[0]
    assert d.origin == "bazaar"
    assert d.seller_id == 12345
    assert d.seller_name == "CheapSeller"
    assert d.market_url == "https://www.torn.com/bazaar.php?userId=12345"
    assert d.bazaar_total_profit == 400000


def test_evaluate_flip_listings_custom_max_price_and_min_profit():
    payload = {
        "itemmarket": {
            "listings": [
                {"price": 50000, "amount": 1},
                {"price": 50000, "amount": 5},
            ]
        }
    }
    deals = evaluate_flip_listings(
        item_id=281,
        item_name="Lion Plushie",
        market_value=53000,
        market_payload=payload,
        max_price=50000,
        min_profit=10000,
    )
    assert len(deals) == 1
    assert deals[0].amount == 5
    assert deals[0].bazaar_total_profit == 15000


class FakeTornApi:
    INVALID_KEY_CODES = {1, 2, 10, 18}

    def __init__(self, payload=None, error=None):
        self.payload = payload or {}
        self.error = error

    async def fetch_item_market(self, item_id: int, key_entry):
        if self.error:
            if self.error.code in self.INVALID_KEY_CODES:
                key_entry.active = False
            raise self.error
        return self.payload


class FakeWeav3r:
    def __init__(self, summary: Weav3rItemSummary, bz_payload=None, pricelist=None):
        self.summary = summary
        self.bz_payload = bz_payload
        self.pricelist = pricelist or {}

    async def get_all_summaries(self, force: bool = False):
        return {self.summary.item_id: self.summary}

    async def fetch_bazaar_listings(self, item_id: int):
        return self.bz_payload

    async def get_pricelist(self, trader_id: int, force: bool = False):
        return self.pricelist


def test_watcher_scan_once_with_weav3r_bazaar_and_dedup():
    async def run():
        pool = KeyPool()
        pool.set_key(1, "Alice", 11, "KEY_1", max_rpm=35)
        cat = ItemCatalog()
        cat.seed_items([TornItem(item_id=206, name="Xanax", market_value=840000)])

        im_payload = {"itemmarket": {"listings": [{"price": 800000, "amount": 5}]}}
        bz_payload = {
            "item_id": 206,
            "item_name": "Xanax",
            "market_price": 840000,
            "listings": [
                {"player_id": 555, "player_name": "BazaarKing", "quantity": 10, "price": 795000},
                {"player_id": 556, "player_name": "Normal1", "quantity": 10, "price": 835000},
                {"player_id": 557, "player_name": "Normal2", "quantity": 10, "price": 838000},
            ],
        }
        weav3r = FakeWeav3r(
            Weav3rItemSummary(206, "Xanax", lowest_price=795000, bazaar_average=830000, market_price=840000),
            bz_payload=bz_payload,
        )
        deals_sent = []

        async def on_deal(deal):
            deals_sent.append(deal)

        watcher = FlipWatcher(
            key_pool=pool,
            catalog=cat,
            torn_api=FakeTornApi(payload=im_payload),
            weav3r=weav3r,
            on_deal=on_deal,
        )
        watcher.update_config(scan_bazaars=True)
        watcher.add_item(206, "Xanax", min_profit_pct=3.0)

        first = await watcher.scan_once()
        assert len(first) == 2
        assert {d.origin for d in first} == {"itemmarket", "bazaar"}
        assert watcher.deals_found_count == 2
        assert watcher.scans_completed == 1

        second = await watcher.scan_once()
        assert len(second) == 0

    asyncio.run(run())


def test_watcher_subscriber_filters_routing_and_legacy_migration(tmp_path):
    state_file = tmp_path / "flip_state.json"
    # Simulate legacy list-based subscribers format
    state_file.write_text(json.dumps({"subscribers": [100, 200], "alert_channel_id": 1111}), encoding="utf-8")

    watcher = FlipWatcher(
        key_pool=KeyPool(),
        catalog=ItemCatalog(),
        torn_api=FakeTornApi(),
        storage_path=state_file,
    )
    assert watcher.subscribers == {100: 0, 200: 0}

    # User 200 sets a $300k min profit filter
    watcher.set_subscriber(200, True, min_profit=300000)
    watcher.update_config(high_value_channel_id=9999, high_value_threshold=500000, admin_role_id=777)
    watcher.record_snag()

    small_deal = evaluate_flip_listings(
        206, "Xanax", 840000, {"itemmarket": {"listings": [{"price": 800000, "amount": 2}]}}
    )[0]  # $80k total profit
    big_deal = evaluate_flip_listings(
        206, "Xanax", 840000, {"itemmarket": {"listings": [{"price": 800000, "amount": 15}]}}
    )[0]  # $600k total profit

    assert watcher.matching_subscribers(small_deal) == [100]
    assert watcher.matching_subscribers(big_deal) == [100, 200]
    assert watcher.resolve_channel_id(small_deal) == 1111
    assert watcher.resolve_channel_id(big_deal) == 9999

    # Reload from disk and verify config + stats persisted
    reloaded = FlipWatcher(
        key_pool=KeyPool(),
        catalog=ItemCatalog(),
        torn_api=FakeTornApi(),
        storage_path=state_file,
    )
    assert reloaded.admin_role_id == 777
    assert reloaded.high_value_channel_id == 9999
    assert reloaded.deals_snagged_count == 1
    assert reloaded.subscribers == {100: 0, 200: 300000}


def test_watcher_auto_pauses_invalid_key_and_notifies():
    async def run():
        pool = KeyPool()
        pool.set_key(1, "Alice", 11, "BAD_KEY", max_rpm=35)
        cat = ItemCatalog()
        cat.seed_items([TornItem(item_id=206, name="Xanax", market_value=840000)])
        notices = []

        async def on_notice(msg: str):
            notices.append(msg)

        watcher = FlipWatcher(
            key_pool=pool,
            catalog=cat,
            torn_api=FakeTornApi(error=TornApiException(2, "Incorrect key")),
            on_notice=on_notice,
        )
        watcher.add_item(206, "Xanax")

        await watcher.scan_once()
        assert pool.active_count() == 0
        assert len(notices) == 1
        assert "Auto-paused" in notices[0]

    asyncio.run(run())


def test_presets_json_valid():
    presets_path = Path(__file__).resolve().parents[1] / "presets.json"
    data = json.loads(presets_path.read_text(encoding="utf-8"))
    assert set(data.keys()) == {"tier_1", "tier_2", "tier_3", "drugs_boosters", "war_meds"}
    assert len(data["drugs_boosters"]) == 14
    assert len(data["war_meds"]) == 11
    total = sum(len(v) for v in data.values())
    assert total == 46


def test_watcher_dedup_prevents_partial_buy_same_price_and_ttl_resends(monkeypatch):
    async def run():
        now = [1000.0]
        monkeypatch.setattr("watcher.time.monotonic", lambda: now[0])

        pool = KeyPool()
        pool.set_key(1, "Alice", 11, "KEY_1", max_rpm=35)
        cat = ItemCatalog()
        cat.seed_items([TornItem(item_id=206, name="Xanax", market_value=840000)])

        torn_api = FakeTornApi(
            payload={
                "itemmarket": {
                    "listings": [
                        {"price": 800000, "amount": 5},
                        {"price": 800000, "amount": 12},  # Same price, larger stack should win
                    ]
                }
            }
        )
        weav3r = FakeWeav3r(
            Weav3rItemSummary(206, "Xanax", lowest_price=795000, bazaar_average=830000, market_price=840000),
            bz_payload={
                "item_id": 206,
                "item_name": "Xanax",
                "market_price": 840000,
                "listings": [
                    {"player_id": 555, "player_name": "BazaarKing", "quantity": 28, "price": 795000},
                ],
            },
        )
        sent = []

        async def on_deal(deal):
            sent.append(deal)

        watcher = FlipWatcher(
            key_pool=pool,
            catalog=cat,
            torn_api=torn_api,
            weav3r=weav3r,
            dedup_ttl=600.0,
            on_deal=on_deal,
        )
        watcher.update_config(scan_bazaars=True)
        watcher.add_item(206, "Xanax", min_profit_pct=3.0)

        # Pass 1: 1 itemmarket alert (largest stack x12) + 1 bazaar alert (x28)
        first = await watcher.scan_once()
        assert len(first) == 2
        im_deal = next(d for d in first if d.origin == "itemmarket")
        assert im_deal.amount == 12

        # Pass 2: Partial buys reduce both quantities at the same prices -> NO duplicate alerts
        now[0] += 300.0
        torn_api.payload = {"itemmarket": {"listings": [{"price": 800000, "amount": 7}]}}
        weav3r.bz_payload["listings"] = [
            {"player_id": 555, "player_name": "BazaarKing", "quantity": 19, "price": 795000}
        ]
        assert await watcher.scan_once() == []

        # Pass 3: Another 400s later (700s total > 600s TTL), still active -> STILL suppressed by sliding refresh
        now[0] += 400.0
        assert await watcher.scan_once() == []

        # Pass 4: Seller drops price -> genuinely new deal DOES alert
        now[0] += 10.0
        weav3r.bz_payload["listings"] = [
            {"player_id": 555, "player_name": "BazaarKing", "quantity": 19, "price": 790000}
        ]
        fourth = await watcher.scan_once()
        assert len(fourth) == 1
        assert fourth[0].origin == "bazaar" and fourth[0].listed_price == 790000

        # Pass 5: Listings disappear for >600s, then a new listing at 800k appears -> alerts again
        now[0] += 10.0
        torn_api.payload = {"itemmarket": {"listings": []}}
        weav3r.bz_payload["listings"] = []
        assert await watcher.scan_once() == []

        now[0] += 650.0
        torn_api.payload = {"itemmarket": {"listings": [{"price": 800000, "amount": 4}]}}
        fifth = await watcher.scan_once()
        assert len(fifth) == 1
        assert fifth[0].origin == "itemmarket" and fifth[0].listed_price == 800000

    asyncio.run(run())


def test_watcher_weav3r_pricelist_ceiling_priority_and_fallback(tmp_path):
    async def run():
        pool = KeyPool()
        pool.set_key(1, "Alice", 11, "KEY_1", max_rpm=35)
        cat = ItemCatalog()
        cat.seed_items(
            [
                TornItem(item_id=206, name="Xanax", market_value=835000),
                TornItem(item_id=366, name="Erotic DVD", market_value=3900000),
                TornItem(item_id=999, name="Unlisted Item", market_value=100000),
            ]
        )

        payloads = {
            206: {"itemmarket": {"listings": [{"price": 809000, "amount": 5}, {"price": 815000, "amount": 5}]}},
            366: {"itemmarket": {"listings": [{"price": 3850000, "amount": 2}]}},
            999: {"itemmarket": {"listings": [{"price": 94000, "amount": 3}]}},
        }

        class MultiItemTornApi(FakeTornApi):
            async def fetch_item_market(self, item_id: int, key_entry):
                return payloads[item_id]

        weav3r = FakeWeav3r(
            Weav3rItemSummary(206, "Xanax", lowest_price=810000, bazaar_average=811000, market_price=835000),
            pricelist={
                206: Weav3rPricelistItem(item_id=206, name="Xanax", buy_price=810000),
                366: Weav3rPricelistItem(item_id=366, name="Erotic DVD", buy_price=3799687),
            },
        )
        state_file = tmp_path / "flip_state.json"
        watcher = FlipWatcher(
            key_pool=pool,
            catalog=cat,
            torn_api=MultiItemTornApi(),
            weav3r=weav3r,
            storage_path=state_file,
        )
        watcher.update_config(pricelist_trader_id=2982905)
        # 1) Auto pricelist ceiling ($810,000) -> 809,000 alerts, 815,000 does not
        watcher.add_item(206, "Xanax", min_profit_pct=5.0)
        # 2) Manual max_price ($3,860,000) overrides pricelist ($3,799,687) -> 3,850,000 alerts
        watcher.add_item(366, "Erotic DVD", min_profit_pct=5.0, max_price=3860000)
        # 3) Not on pricelist -> falls back to Torn MV ($100,000 * 0.95 = $95,000) -> 94,000 alerts
        watcher.add_item(999, "Unlisted Item", min_profit_pct=5.0)

        deals = await watcher.scan_once()
        by_id = {d.item_id: d for d in deals}
        assert set(by_id.keys()) == {206, 366, 999}
        assert by_id[206].listed_price == 809000
        assert by_id[206].target_price == 810000
        assert by_id[206].pricelist_price == 810000
        assert by_id[366].target_price == 3860000
        assert by_id[366].pricelist_price == 3799687
        assert by_id[999].target_price == 95000
        assert by_id[999].pricelist_price is None

        # Verify pricelist_trader_id persisted across reload
        reloaded = FlipWatcher(
            key_pool=pool, catalog=cat, torn_api=MultiItemTornApi(), storage_path=state_file
        )
        assert reloaded.pricelist_trader_id == 2982905

    asyncio.run(run())


def test_watcher_anti_flood_blocks_zero_profit_and_caps_per_item():
    async def run():
        pool = KeyPool()
        pool.set_key(1, "Alice", 11, "KEY_1", max_rpm=35)
        cat = ItemCatalog()
        cat.seed_items([TornItem(item_id=66, name="Morphine", market_value=16720)])

        torn_api = FakeTornApi(payload={"itemmarket": {"listings": []}})
        weav3r = FakeWeav3r(
            Weav3rItemSummary(66, "Morphine", lowest_price=15000, bazaar_average=15500, market_price=16720),
            bz_payload={
                "item_id": 66,
                "item_name": "Morphine",
                "market_price": 16720,
                "listings": [
                    # $0 profit (price == buyPrice) -> blocked
                    {"player_id": 1, "player_name": "ZeroProfit", "quantity": 100, "price": 15886},
                    # Tiny $886 profit (< min_profit 10,000) -> blocked
                    {"player_id": 2, "player_name": "TinyStack", "quantity": 1, "price": 15000},
                    # 4 genuinely profitable stacks -> capped to top 2 cheapest
                    {"player_id": 3, "player_name": "SellerA", "quantity": 20, "price": 14500},
                    {"player_id": 4, "player_name": "SellerB", "quantity": 20, "price": 14600},
                    {"player_id": 5, "player_name": "SellerC", "quantity": 20, "price": 14700},
                    {"player_id": 6, "player_name": "SellerD", "quantity": 20, "price": 14800},
                ],
            },
            pricelist={66: Weav3rPricelistItem(item_id=66, name="Morphine", buy_price=15886)},
        )
        watcher = FlipWatcher(
            key_pool=pool,
            catalog=cat,
            torn_api=torn_api,
            weav3r=weav3r,
            max_deals_per_item=2,
        )
        watcher.update_config(scan_bazaars=True, pricelist_trader_id=2982905)
        watcher.add_item(66, "Morphine", min_profit_pct=4.0, min_profit=10000)

        first = await watcher.scan_once()
        assert [d.listed_price for d in first] == [14500, 14600]

        # Next scan must NOT drip-feed SellerC and SellerD
        second = await watcher.scan_once()
        assert second == []

    asyncio.run(run())


def test_key_pool_encrypts_at_rest_and_migrates_plaintext(tmp_path):
    from cryptography.fernet import Fernet

    enc_key = Fernet.generate_key().decode("utf-8")
    keys_file = tmp_path / "keys.json"

    # 1. Fresh write encrypts API key on disk
    pool = KeyPool(storage_path=keys_file, encryption_key=enc_key)
    pool.set_key(101, "Alice", 1001, "SUPER_SECRET_TORN_KEY_123", max_rpm=35)
    raw_disk = keys_file.read_text(encoding="utf-8")
    assert "SUPER_SECRET_TORN_KEY_123" not in raw_disk
    parsed = json.loads(raw_disk)
    assert parsed["encrypted"] is True and "ciphertext" in parsed

    reloaded = KeyPool(storage_path=keys_file, encryption_key=enc_key)
    assert reloaded.get_entry(101).api_key == "SUPER_SECRET_TORN_KEY_123"

    # 2. Legacy plaintext file auto-migrates to encrypted format on load
    legacy_file = tmp_path / "legacy_keys.json"
    legacy_file.write_text(
        json.dumps(
            {
                "keys": [
                    {
                        "discord_id": 202,
                        "torn_name": "Bob",
                        "torn_id": 2002,
                        "api_key": "LEGACY_PLAIN_KEY_456",
                        "active": True,
                        "max_rpm": 30,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    migrated = KeyPool(storage_path=legacy_file, encryption_key=enc_key)
    assert migrated.get_entry(202).api_key == "LEGACY_PLAIN_KEY_456"
    assert "LEGACY_PLAIN_KEY_456" not in legacy_file.read_text(encoding="utf-8")
    assert json.loads(legacy_file.read_text(encoding="utf-8"))["encrypted"] is True


def test_torn_api_uses_authorization_header_not_query_param():
    from torn_api import TornApiClient

    captured = []

    class FakeResp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def json(self):
            return {"profile": {"name": "Alice", "id": 11}, "itemmarket": {"listings": []}}

    class FakeSession:
        closed = False

        def get(self, url, headers=None):
            captured.append((url, headers))
            return FakeResp()

    async def run():
        client = TornApiClient(session=FakeSession())
        pool = KeyPool()
        entry = pool.set_key(1, "Alice", 11, "HEADER_ONLY_KEY", max_rpm=35)
        ok, _, _ = await client.verify_key("HEADER_ONLY_KEY")
        assert ok is True
        await client.fetch_item_market(206, entry)
        await client.fetch_item_catalog(entry)
        assert len(captured) == 3
        for url, headers in captured:
            assert "key=" not in url
            assert "HEADER_ONLY_KEY" not in url
            assert headers == {"Authorization": "ApiKey HEADER_ONLY_KEY"}

    asyncio.run(run())
