import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Optional

import aiohttp

logger = logging.getLogger("TornFlipper.Weav3r")


@dataclass(frozen=True)
class Weav3rItemSummary:
    item_id: int
    item_name: str
    lowest_price: Optional[int]
    bazaar_average: Optional[int]
    market_price: Optional[int]
    total_bazaars: int = 0


class Weav3rClient:
    """
    Zero-quota live Torn Bazaar price client backed by https://weav3r.dev/api/marketplace.
    Gracefully returns None / empty dicts if the upstream service is unreachable.
    """

    SUMMARY_URL = "https://weav3r.dev/api/marketplace"
    ITEM_URL = "https://weav3r.dev/api/marketplace/{item_id}"

    def __init__(
        self,
        session: Optional[aiohttp.ClientSession] = None,
        cache_ttl_seconds: float = 60.0,
        timeout_seconds: float = 8.0,
    ):
        self._external_session = session is not None
        self._session = session
        self.cache_ttl_seconds = cache_ttl_seconds
        self.timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        self._cache: dict[int, Weav3rItemSummary] = {}
        self._last_fetch: float = 0.0
        self._lock = asyncio.Lock()

    async def get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self.timeout)
        return self._session

    async def close(self) -> None:
        if not self._external_session and self._session and not self._session.closed:
            await self._session.close()

    async def get_all_summaries(self, force: bool = False) -> dict[int, Weav3rItemSummary]:
        now = time.monotonic()
        if not force and self._cache and (now - self._last_fetch) < self.cache_ttl_seconds:
            return self._cache

        async with self._lock:
            now = time.monotonic()
            if not force and self._cache and (now - self._last_fetch) < self.cache_ttl_seconds:
                return self._cache

            try:
                session = await self.get_session()
                async with session.get(self.SUMMARY_URL) as resp:
                    if resp.status != 200:
                        logger.warning("Weav3r summary HTTP %s", resp.status)
                        return self._cache
                    data = await resp.json()

                parsed: dict[int, Weav3rItemSummary] = {}
                for raw in data.get("items") or []:
                    iid = raw.get("item_id")
                    if iid is None or int(iid) <= 0:
                        continue
                    item_id = int(iid)
                    parsed[item_id] = Weav3rItemSummary(
                        item_id=item_id,
                        item_name=str(raw.get("item_name") or f"Item #{item_id}"),
                        lowest_price=int(raw["lowest_price"]) if raw.get("lowest_price") else None,
                        bazaar_average=int(raw["bazaar_average"]) if raw.get("bazaar_average") else None,
                        market_price=int(raw["market_price"]) if raw.get("market_price") else None,
                        total_bazaars=int(raw.get("total_bazaars") or 0),
                    )
                if parsed:
                    self._cache = parsed
                    self._last_fetch = time.monotonic()
            except Exception as exc:
                logger.warning("Weav3r summary fetch failed: %s", exc)

            return self._cache

    async def get_summary(self, item_id: int) -> Optional[Weav3rItemSummary]:
        summaries = await self.get_all_summaries()
        return summaries.get(item_id)

    async def fetch_bazaar_listings(self, item_id: int) -> Optional[dict[str, Any]]:
        """Fetch live Bazaar listings for a specific item from Weav3r (0 Torn API quota)."""
        try:
            session = await self.get_session()
            url = self.ITEM_URL.format(item_id=item_id)
            async with session.get(url) as resp:
                if resp.status != 200:
                    return None
                return await resp.json()
        except Exception as exc:
            logger.warning("Weav3r item %s fetch failed: %s", item_id, exc)
            return None
