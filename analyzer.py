import statistics
import urllib.parse
from dataclasses import dataclass
from typing import Any, Optional


ITEM_MARKET_FEE_RATE = 0.05
CRASH_GUARD_DIVERGENCE_RATIO = 0.90  # If live median is >10% below Torn MV, anchor to live median


@dataclass(frozen=True)
class FlipDeal:
    item_id: int
    item_name: str
    listed_price: int
    amount: int
    total_cost: int
    market_value: int
    target_price: int
    discount_pct: float
    bazaar_profit_per_unit: int
    bazaar_total_profit: int
    imarket_fee_per_unit: int
    imarket_profit_per_unit: int
    imarket_total_profit: int
    is_high_mug_risk: bool
    mug_risk_reason: Optional[str]
    market_url: str
    origin: str = "itemmarket"  # "itemmarket" or "bazaar"
    seller_id: Optional[int] = None
    seller_name: Optional[str] = None
    active_median: int = 0
    reference_price: int = 0
    bazaar_floor: Optional[int] = None
    price_divergence_warning: Optional[str] = None
    pricelist_price: Optional[int] = None


def _compute_active_median(listings: list[dict[str, Any]], price_key: str, qty_key: str) -> int:
    """Compute live median price from the top 5 sorted listings (ignoring single-unit baits when possible)."""
    valid = [
        (int(x.get(price_key) or 0), int(x.get(qty_key) or 0))
        for x in listings
        if int(x.get(price_key) or 0) > 0 and int(x.get(qty_key) or 0) > 0
    ]
    if not valid:
        return 0
    valid.sort(key=lambda pair: pair[0])

    multi_unit = [p for p, q in valid if q > 1]
    pool = multi_unit if len(multi_unit) >= 3 else [p for p, _ in valid]
    sample = pool[: min(5, len(pool))]
    return int(statistics.median(sample)) if sample else 0


def _resolve_reference_anchor(
    market_value: int,
    active_median: int,
    crash_guard: bool,
) -> tuple[int, Optional[str]]:
    """
    Determine the safe reference anchor.
    If crash_guard is enabled and the live top-5 median has dropped >10% below Torn's
    stale market_value, anchor to active_median to prevent false-positive crash spam.
    """
    if market_value <= 0:
        return active_median, None
    if crash_guard and active_median > 0 and active_median < int(market_value * CRASH_GUARD_DIVERGENCE_RATIO):
        drop_pct = ((market_value - active_median) / market_value) * 100.0
        warning = (
            f"Live median (${active_median:,}) is {drop_pct:.1f}% below Torn MV (${market_value:,}) "
            f"— anchored to live median"
        )
        return active_median, warning
    return market_value, None


def evaluate_flip_listings(
    item_id: int,
    item_name: str,
    market_value: int,
    market_payload: dict[str, Any],
    min_profit_pct: float = 3.0,
    max_price: Optional[int] = None,
    min_profit: int = 0,
    enable_mug_risk_warning: bool = True,
    crash_guard: bool = True,
    bazaar_floor: Optional[int] = None,
    pricelist_price: Optional[int] = None,
) -> list[FlipDeal]:
    """
    Evaluate Torn API v2 Item Market listings for 0%-tax Bazaar flipping.

    Default target: listed_price <= reference_price * (1 - min_profit_pct / 100).
    If max_price is specified (> 0), listed_price <= max_price is used as the ceiling.
    Also computes 5%-tax Item Market resale profit, applies stale-MV crash guard,
    attaches live Weav3r Bazaar floor, and flags mugger traps.
    """
    imarket = market_payload.get("itemmarket") or {}
    v2_item = imarket.get("item") or {}
    resolved_name = str(v2_item.get("name") or item_name)
    effective_market_value = market_value if market_value > 0 else int(v2_item.get("average_price") or 0)

    listings = imarket.get("listings") or []
    active_median = _compute_active_median(listings, "price", "amount")
    reference_price, divergence_warning = _resolve_reference_anchor(
        effective_market_value, active_median, crash_guard
    )

    if reference_price <= 0:
        return []

    if max_price is not None and max_price > 0:
        target_price = int(max_price)
    else:
        target_price = int(reference_price * (1.0 - min_profit_pct / 100.0))

    if target_price <= 0:
        return []

    encoded_name = urllib.parse.quote(resolved_name)
    market_url = (
        f"https://www.torn.com/page.php?sid=ItemMarket#/market/view=search"
        f"&itemID={item_id}&itemName={encoded_name}"
    )

    deals: list[FlipDeal] = []
    imarket_fee_per_unit = int(reference_price * ITEM_MARKET_FEE_RATE)

    using_pricelist_ceiling = (
        pricelist_price is not None and pricelist_price > 0 and max_price == pricelist_price
    )

    for listing in listings:
        price = int(listing.get("price") or 0)
        amount = int(listing.get("amount") or 0)
        if price <= 0 or amount <= 0:
            continue
        if using_pricelist_ceiling:
            if price >= target_price:
                continue
        elif price > target_price:
            continue

        bazaar_profit_per_unit = reference_price - price
        if max_price is None and bazaar_profit_per_unit <= 0:
            continue

        bazaar_total_profit = bazaar_profit_per_unit * amount
        profit_check_total = (
            (pricelist_price - price) * amount if using_pricelist_ceiling else bazaar_total_profit
        )
        if min_profit > 0 and profit_check_total < min_profit:
            continue

        imarket_profit_per_unit = (reference_price - imarket_fee_per_unit) - price
        imarket_total_profit = imarket_profit_per_unit * amount
        discount_pct = ((reference_price - price) / reference_price) * 100.0

        is_mug_risk = False
        mug_reason = None
        if enable_mug_risk_warning and amount <= 3 and discount_pct >= 5.0:
            is_mug_risk = True
            mug_reason = (
                f"Low qty ({amount} unit{'s' if amount > 1 else ''}) "
                f"at {discount_pct:.1f}% below reference — possible mugger trap"
            )

        deals.append(
            FlipDeal(
                item_id=item_id,
                item_name=resolved_name,
                listed_price=price,
                amount=amount,
                total_cost=price * amount,
                market_value=effective_market_value or reference_price,
                target_price=target_price,
                discount_pct=discount_pct,
                bazaar_profit_per_unit=bazaar_profit_per_unit,
                bazaar_total_profit=bazaar_total_profit,
                imarket_fee_per_unit=imarket_fee_per_unit,
                imarket_profit_per_unit=imarket_profit_per_unit,
                imarket_total_profit=imarket_total_profit,
                is_high_mug_risk=is_mug_risk,
                mug_risk_reason=mug_reason,
                market_url=market_url,
                origin="itemmarket",
                active_median=active_median,
                reference_price=reference_price,
                bazaar_floor=bazaar_floor,
                price_divergence_warning=divergence_warning,
                pricelist_price=pricelist_price,
            )
        )

    deals.sort(key=lambda d: (d.listed_price, -d.amount))
    return deals


def evaluate_bazaar_listings(
    item_id: int,
    item_name: str,
    market_value: int,
    weav3r_payload: dict[str, Any],
    min_profit_pct: float = 3.0,
    max_price: Optional[int] = None,
    min_profit: int = 0,
    enable_mug_risk_warning: bool = True,
    crash_guard: bool = True,
    pricelist_price: Optional[int] = None,
) -> list[FlipDeal]:
    """
    Evaluate live Bazaar listings from Weav3r (0 Torn API quota) for Bazaar flipping.
    """
    resolved_name = str(weav3r_payload.get("item_name") or item_name)
    effective_mv = market_value if market_value > 0 else int(weav3r_payload.get("market_price") or 0)
    listings = weav3r_payload.get("listings") or []

    active_median = _compute_active_median(listings, "price", "quantity")
    reference_price, divergence_warning = _resolve_reference_anchor(effective_mv, active_median, crash_guard)
    if reference_price <= 0:
        return []

    if max_price is not None and max_price > 0:
        target_price = int(max_price)
    else:
        target_price = int(reference_price * (1.0 - min_profit_pct / 100.0))

    if target_price <= 0:
        return []

    valid_prices = [int(x.get("price") or 0) for x in listings if int(x.get("price") or 0) > 0]
    bazaar_floor = min(valid_prices) if valid_prices else None
    imarket_fee_per_unit = int(reference_price * ITEM_MARKET_FEE_RATE)
    deals: list[FlipDeal] = []

    using_pricelist_ceiling = (
        pricelist_price is not None and pricelist_price > 0 and max_price == pricelist_price
    )

    for listing in listings:
        price = int(listing.get("price") or 0)
        amount = int(listing.get("quantity") or 0)
        player_id = int(listing.get("player_id") or 0)
        player_name = str(listing.get("player_name") or f"Player [{player_id}]")
        if price <= 0 or amount <= 0 or player_id <= 0:
            continue
        if using_pricelist_ceiling:
            if price >= target_price:
                continue
        elif price > target_price:
            continue

        bazaar_profit_per_unit = reference_price - price
        if max_price is None and bazaar_profit_per_unit <= 0:
            continue

        bazaar_total_profit = bazaar_profit_per_unit * amount
        profit_check_total = (
            (pricelist_price - price) * amount if using_pricelist_ceiling else bazaar_total_profit
        )
        if min_profit > 0 and profit_check_total < min_profit:
            continue

        imarket_profit_per_unit = (reference_price - imarket_fee_per_unit) - price
        imarket_total_profit = imarket_profit_per_unit * amount
        discount_pct = ((reference_price - price) / reference_price) * 100.0

        is_mug_risk = False
        mug_reason = None
        if enable_mug_risk_warning and amount <= 3 and discount_pct >= 5.0:
            is_mug_risk = True
            mug_reason = (
                f"Low qty ({amount} unit{'s' if amount > 1 else ''}) "
                f"at {discount_pct:.1f}% below reference — possible Bazaar mugger trap"
            )

        deals.append(
            FlipDeal(
                item_id=item_id,
                item_name=resolved_name,
                listed_price=price,
                amount=amount,
                total_cost=price * amount,
                market_value=effective_mv or reference_price,
                target_price=target_price,
                discount_pct=discount_pct,
                bazaar_profit_per_unit=bazaar_profit_per_unit,
                bazaar_total_profit=bazaar_total_profit,
                imarket_fee_per_unit=imarket_fee_per_unit,
                imarket_profit_per_unit=imarket_profit_per_unit,
                imarket_total_profit=imarket_total_profit,
                is_high_mug_risk=is_mug_risk,
                mug_risk_reason=mug_reason,
                market_url=f"https://www.torn.com/bazaar.php?userId={player_id}",
                origin="bazaar",
                seller_id=player_id,
                seller_name=player_name,
                active_median=active_median,
                reference_price=reference_price,
                bazaar_floor=bazaar_floor,
                price_divergence_warning=divergence_warning,
                pricelist_price=pricelist_price,
            )
        )

    deals.sort(key=lambda d: (d.listed_price, -d.amount))
    return deals
