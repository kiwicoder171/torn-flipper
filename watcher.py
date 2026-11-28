import asyncio
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from analyzer import FlipDeal, evaluate_bazaar_listings, evaluate_flip_listings
from item_catalog import ItemCatalog
from key_pool import KeyPool
from torn_api import TornApiClient, TornApiException
from weav3r import Weav3rClient

logger = logging.getLogger("TornFlipper.Watcher")


@dataclass
class WatchedItem:
    item_id: int
    item_name: str
    min_profit_pct: float = 3.0
    max_price: Optional[int] = None
    min_profit: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "item_name": self.item_name,
            "min_profit_pct": self.min_profit_pct,
            "max_price": self.max_price,
            "min_profit": self.min_profit,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WatchedItem":
        raw_max = data.get("max_price")
        return cls(
            item_id=int(data["item_id"]),
            item_name=str(data["item_name"]),
            min_profit_pct=float(data.get("min_profit_pct", 3.0)),
            max_price=int(raw_max) if raw_max is not None else None,
            min_profit=int(data.get("min_profit", 0)),
        )


class TTLCache:
    """
    In-memory sliding deduplication cache so identical listings aren't re-pinged.
    Active listings stay suppressed for as long as they remain on the market/bazaar
    (via touch/refresh on each scan) and remain suppressed for `ttl_seconds` after
    they disappear to absorb API/Weav3r cache flicker.
    """

    def __init__(self, ttl_seconds: float = 600.0):
        self.ttl_seconds = ttl_seconds
        self._store: dict[str, float] = {}

    def seen_recently(self, key: str, refresh: bool = False) -> bool:
        now = time.monotonic()
        self._purge(now)
        if key in self._store:
            if refresh:
                self._store[key] = now
            return True
        return False

    def mark(self, key: str) -> None:
        now = time.monotonic()
        self._purge(now)
        self._store[key] = now

    def _purge(self, now: float) -> None:
        expired = [k for k, ts in self._store.items() if (now - ts) >= self.ttl_seconds]
        for k in expired:
            del self._store[k]


class FlipWatcher:
    """
    Background market watcher coordinating KeyPool, ItemCatalog, TornApiClient,
    and optional Weav3rClient to spot 0%-tax Bazaar flip deals.
    """

    def __init__(
        self,
        key_pool: KeyPool,
        catalog: ItemCatalog,
        torn_api: TornApiClient,
        weav3r: Optional[Weav3rClient] = None,
        storage_path: Optional[Path] = None,
        scan_interval: float = 3.0,
        dedup_ttl: float = 600.0,
        max_deals_per_item: int = 2,
        on_deal: Optional[Callable[[FlipDeal], Awaitable[None]]] = None,
        on_notice: Optional[Callable[[str], Awaitable[None]]] = None,
    ):
        self.key_pool = key_pool
        self.catalog = catalog
        self.torn_api = torn_api
        self.weav3r = weav3r
        self.storage_path = storage_path
        self.scan_interval = scan_interval
        self.dedup_cache = TTLCache(ttl_seconds=dedup_ttl)
        self.max_deals_per_item = max(1, int(max_deals_per_item))
        self.on_deal = on_deal
        self.on_notice = on_notice

        self.watching: bool = False
        self.alert_channel_id: Optional[int] = None
        self.high_value_channel_id: Optional[int] = None
        self.high_value_threshold: int = 500_000
        self.admin_role_id: Optional[int] = None
        self.scan_bazaars: bool = False
        self.pricelist_trader_id: Optional[int] = None

        self.watched_items: dict[int, WatchedItem] = {}
        # Maps discord_id -> personal minimum total Bazaar profit ($) for @mention pings
        self.subscribers: dict[int, int] = {}

        # Faction stats
        self.scans_completed: int = 0
        self.deals_found_count: int = 0
        self.deals_snagged_count: int = 0

        self._task: Optional[asyncio.Task] = None
        self._stop_event = asyncio.Event()

        if self.storage_path and self.storage_path.exists():
            self._load()

    def add_item(
        self,
        item_id: int,
        item_name: str,
        min_profit_pct: float = 3.0,
        max_price: Optional[int] = None,
        min_profit: int = 0,
    ) -> WatchedItem:
        wi = WatchedItem(
            item_id=item_id,
            item_name=item_name,
            min_profit_pct=min_profit_pct,
            max_price=max_price,
            min_profit=min_profit,
        )
        self.watched_items[item_id] = wi
        self._save()
        return wi

    def remove_item(self, item_id: int) -> bool:
        if item_id not in self.watched_items:
            return False
        del self.watched_items[item_id]
        self._save()
        return True

    def clear_items(self) -> int:
        count = len(self.watched_items)
        self.watched_items.clear()
        self._save()
        return count

    def set_subscriber(self, discord_id: int, enabled: bool, min_profit: Optional[int] = None) -> None:
        if enabled:
            existing = self.subscribers.get(discord_id, 0)
            self.subscribers[discord_id] = max(0, min_profit) if min_profit is not None else existing
        else:
            self.subscribers.pop(discord_id, None)
        self._save()

    def matching_subscribers(self, deal: FlipDeal) -> list[int]:
        """Return sorted Discord IDs of subscribers whose personal min_profit filter matches this deal."""
        return sorted(
            uid
            for uid, threshold in self.subscribers.items()
            if deal.bazaar_total_profit >= threshold
        )

    def resolve_channel_id(self, deal: FlipDeal) -> Optional[int]:
        """Route high-value deals to high_value_channel_id when configured, else alert_channel_id."""
        if (
            self.high_value_channel_id
            and deal.bazaar_total_profit >= self.high_value_threshold
        ):
            return self.high_value_channel_id
        return self.alert_channel_id

    def update_config(
        self,
        admin_role_id: Optional[int] = None,
        clear_admin_role: bool = False,
        high_value_channel_id: Optional[int] = None,
        clear_high_value_channel: bool = False,
        high_value_threshold: Optional[int] = None,
        scan_bazaars: Optional[bool] = None,
        pricelist_trader_id: Optional[int] = None,
        clear_pricelist_trader: bool = False,
    ) -> None:
        if clear_admin_role:
            self.admin_role_id = None
        elif admin_role_id is not None:
            self.admin_role_id = admin_role_id

        if clear_high_value_channel:
            self.high_value_channel_id = None
        elif high_value_channel_id is not None:
            self.high_value_channel_id = high_value_channel_id

        if high_value_threshold is not None:
            self.high_value_threshold = max(0, int(high_value_threshold))

        if scan_bazaars is not None:
            self.scan_bazaars = bool(scan_bazaars)

        if clear_pricelist_trader:
            self.pricelist_trader_id = None
        elif pricelist_trader_id is not None and pricelist_trader_id > 0:
            self.pricelist_trader_id = int(pricelist_trader_id)

        self._save()

    def record_snag(self) -> None:
        self.deals_snagged_count += 1
        self._save()

    def start(self, channel_id: int) -> None:
        self.alert_channel_id = channel_id
        self.watching = True
        self._save()
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._run_loop())

    def stop(self) -> None:
        self.watching = False
        self._save()
        self._stop_event.set()

    async def scan_once(self) -> list[FlipDeal]:
        """Run one scan pass across all watched items."""
        if not self.watched_items:
            return []
        if self.key_pool.active_count() == 0:
            return []

        weav3r_summaries = await self.weav3r.get_all_summaries() if self.weav3r else {}
        pricelist = (
            await self.weav3r.get_pricelist(self.pricelist_trader_id)
            if (self.weav3r and self.pricelist_trader_id)
            else {}
        )
        found_deals: list[FlipDeal] = []

        for w_item in list(self.watched_items.values()):
            if not self.watching and self._stop_event.is_set():
                break

            cat_item = await self.catalog.get_item(w_item.item_id)
            market_value = cat_item.market_value if cat_item else 0
            resolved_name = cat_item.name if cat_item else w_item.item_name
            w_summary = weav3r_summaries.get(w_item.item_id)
            bazaar_floor = w_summary.lowest_price if w_summary else None
            pl_entry = pricelist.get(w_item.item_id)
            pl_price = pl_entry.buy_price if (pl_entry and pl_entry.buy_price > 0) else None
            effective_max_price = (
                w_item.max_price
                if (w_item.max_price is not None and w_item.max_price > 0)
                else pl_price
            )

            key_entry = await self.key_pool.acquire_next_key()
            if not key_entry:
                break

            try:
                payload = await self.torn_api.fetch_item_market(w_item.item_id, key_entry)
            except TornApiException as exc:
                if exc.code in self.torn_api.INVALID_KEY_CODES and self.on_notice:
                    await self.on_notice(
                        f"⚠️ Auto-paused <@{key_entry.discord_id}>'s API key (`{key_entry.torn_name}`): {exc.message}"
                    )
                continue
            except Exception as exc:
                logger.warning("Market fetch failed for item %s: %s", w_item.item_id, exc)
                continue

            self.scans_completed += 1
            deals = evaluate_flip_listings(
                item_id=w_item.item_id,
                item_name=resolved_name,
                market_value=market_value,
                market_payload=payload,
                min_profit_pct=w_item.min_profit_pct,
                max_price=effective_max_price,
                min_profit=w_item.min_profit,
                bazaar_floor=bazaar_floor,
                pricelist_price=pl_price,
            )

            # Optional zero-quota live Bazaar sniping via Weav3r
            if self.scan_bazaars and self.weav3r and bazaar_floor:
                target_est = (
                    effective_max_price
                    if (effective_max_price and effective_max_price > 0)
                    else int(market_value * (1.0 - w_item.min_profit_pct / 100.0))
                )
                if target_est > 0 and bazaar_floor <= target_est:
                    bz_payload = await self.weav3r.fetch_bazaar_listings(w_item.item_id)
                    if bz_payload:
                        deals.extend(
                            evaluate_bazaar_listings(
                                item_id=w_item.item_id,
                                item_name=resolved_name,
                                market_value=market_value,
                                weav3r_payload=bz_payload,
                                min_profit_pct=w_item.min_profit_pct,
                                max_price=effective_max_price,
                                min_profit=w_item.min_profit,
                                pricelist_price=pl_price,
                            )
                        )

            deals.sort(key=lambda d: (d.listed_price, -d.amount))
            sent_for_item = 0
            for deal in deals:
                if deal.origin == "bazaar":
                    dedup_key = f"bazaar:{deal.item_id}:{deal.seller_id or 0}:{deal.listed_price}"
                else:
                    dedup_key = f"itemmarket:{deal.item_id}:{deal.listed_price}"

                if self.dedup_cache.seen_recently(dedup_key, refresh=True):
                    continue
                if sent_for_item >= self.max_deals_per_item:
                    self.dedup_cache.mark(dedup_key)
                    continue
                if self.on_deal:
                    try:
                        await self.on_deal(deal)
                    except Exception as exc:
                        logger.error("Failed to dispatch deal alert (%s): %s", dedup_key, exc)
                        continue
                self.dedup_cache.mark(dedup_key)
                found_deals.append(deal)
                sent_for_item += 1
                self.deals_found_count += 1

        if found_deals:
            self._save()

        return found_deals

    async def _run_loop(self) -> None:
        logger.info("FlipWatcher loop started.")
        while self.watching and not self._stop_event.is_set():
            try:
                await self.scan_once()
            except Exception as exc:
                logger.error("Unexpected error in FlipWatcher loop: %s", exc)

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.scan_interval)
            except asyncio.TimeoutError:
                pass
        logger.info("FlipWatcher loop stopped.")

    def _load(self) -> None:
        if not self.storage_path or not self.storage_path.exists():
            return
        try:
            raw = json.loads(self.storage_path.read_text(encoding="utf-8"))
            self.alert_channel_id = raw.get("alert_channel_id")
            self.high_value_channel_id = raw.get("high_value_channel_id")
            self.high_value_threshold = int(raw.get("high_value_threshold", 500_000))
            self.admin_role_id = raw.get("admin_role_id")
            self.scan_bazaars = bool(raw.get("scan_bazaars", False))
            raw_pl = raw.get("pricelist_trader_id")
            self.pricelist_trader_id = int(raw_pl) if raw_pl else None
            self.watching = bool(raw.get("watching", False))
            self.scans_completed = int(raw.get("scans_completed", 0))
            self.deals_found_count = int(raw.get("deals_found_count", 0))
            self.deals_snagged_count = int(raw.get("deals_snagged_count", 0))

            raw_subs = raw.get("subscribers", {})
            if isinstance(raw_subs, list):
                self.subscribers = {int(uid): 0 for uid in raw_subs}
            elif isinstance(raw_subs, dict):
                self.subscribers = {int(k): int(v) for k, v in raw_subs.items()}

            for item in raw.get("watched_items", []):
                wi = WatchedItem.from_dict(item)
                self.watched_items[wi.item_id] = wi
        except Exception:
            pass

    def _save(self) -> None:
        if not self.storage_path:
            return
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "alert_channel_id": self.alert_channel_id,
            "high_value_channel_id": self.high_value_channel_id,
            "high_value_threshold": self.high_value_threshold,
            "admin_role_id": self.admin_role_id,
            "scan_bazaars": self.scan_bazaars,
            "pricelist_trader_id": self.pricelist_trader_id,
            "watching": self.watching,
            "scans_completed": self.scans_completed,
            "deals_found_count": self.deals_found_count,
            "deals_snagged_count": self.deals_snagged_count,
            "subscribers": {str(k): v for k, v in sorted(self.subscribers.items())},
            "watched_items": [wi.to_dict() for wi in self.watched_items.values()],
        }
        self.storage_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
