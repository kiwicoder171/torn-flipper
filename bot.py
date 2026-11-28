import json
import logging
import os
import urllib.parse
from pathlib import Path
from typing import Optional

import discord
from discord import app_commands
from dotenv import load_dotenv

from analyzer import FlipDeal, ITEM_MARKET_FEE_RATE
from item_catalog import ItemCatalog
from key_pool import KeyPool, SAFE_DEFAULT_MAX_RPM, SAFE_MAX_RPM, SAFE_MIN_RPM
from torn_api import TornApiClient, TornApiException
from watcher import FlipWatcher
from weav3r import Weav3rClient

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("TornFlipper")

BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "data"
PRESETS_PATH = BASE_DIR / "presets.json"
DEFAULT_RPM = int(os.getenv("DEFAULT_KEY_MAX_RPM", str(SAFE_DEFAULT_MAX_RPM)))
SCAN_INTERVAL = float(os.getenv("SCAN_INTERVAL_SECONDS", "3.0"))
DEFAULT_MIN_PROFIT_PCT = float(os.getenv("DEFAULT_MIN_PROFIT_PCT", "3.0"))


def load_presets(presets_path: Path = PRESETS_PATH) -> dict[str, list[dict]]:
    if not presets_path.exists():
        return {}
    return json.loads(presets_path.read_text(encoding="utf-8"))


def item_market_url(item_id: int, item_name: str) -> str:
    encoded = urllib.parse.quote(item_name)
    return f"https://www.torn.com/page.php?sid=ItemMarket#/market/view=search&itemID={item_id}&itemName={encoded}"


def weav3r_bazaar_url(item_id: int) -> str:
    return f"https://weav3r.dev/item/{item_id}"


def weav3r_pricelist_url(trader_id: int) -> str:
    return f"https://weav3r.dev/pricelist/{trader_id}"


DEFAULT_PRICELIST_TRADER_ID = 2982905
DEFAULT_PRICELIST_NAME = "Cloud's Bazaar Pricelist"


def pricelist_label(trader_id: Optional[int]) -> str:
    if not trader_id:
        return "Off (Torn MV)"
    if trader_id == DEFAULT_PRICELIST_TRADER_ID:
        return f"{DEFAULT_PRICELIST_NAME} (#{trader_id})"
    return f"Weav3r Pricelist (#{trader_id})"


class DealActionView(discord.ui.View):
    """Persistent interactive buttons on deal alerts so faction members can mark listings snagged or gone."""

    def __init__(
        self,
        watcher: FlipWatcher,
        item_market_link: Optional[str] = None,
        bazaar_link: Optional[str] = None,
        bazaar_label: str = "Bazaars",
    ) -> None:
        super().__init__(timeout=None)
        self.watcher = watcher
        if item_market_link:
            self.add_item(
                discord.ui.Button(
                    label="Item Market",
                    emoji="🛒",
                    style=discord.ButtonStyle.link,
                    url=item_market_link,
                )
            )
        if bazaar_link:
            self.add_item(
                discord.ui.Button(
                    label=bazaar_label,
                    emoji="🏪",
                    style=discord.ButtonStyle.link,
                    url=bazaar_link,
                )
            )

    def _disable_all(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button) and child.style != discord.ButtonStyle.link:
                child.disabled = True

    @discord.ui.button(
        label="Snagged",
        emoji="✅",
        style=discord.ButtonStyle.success,
        custom_id="tf_deal_snagged",
    )
    async def snagged_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self.watcher.record_snag()
        self._disable_all()
        embed = interaction.message.embeds[0] if interaction.message and interaction.message.embeds else None
        if embed:
            embed.color = discord.Color.light_grey()
            embed.add_field(name="Status", value=f"✅ Snagged by {interaction.user.mention}", inline=False)
            await interaction.response.edit_message(embed=embed, view=self)
        else:
            await interaction.response.edit_message(view=self)

    @discord.ui.button(
        label="Gone",
        emoji="❌",
        style=discord.ButtonStyle.secondary,
        custom_id="tf_deal_gone",
    )
    async def gone_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self._disable_all()
        embed = interaction.message.embeds[0] if interaction.message and interaction.message.embeds else None
        if embed:
            embed.color = discord.Color.dark_grey()
            embed.add_field(name="Status", value=f"❌ Marked gone by {interaction.user.mention}", inline=False)
            await interaction.response.edit_message(embed=embed, view=self)
        else:
            await interaction.response.edit_message(view=self)


def is_officer_authorized(interaction: discord.Interaction, admin_role_id: Optional[int]) -> bool:
    """Allow everyone if no admin_role_id is set; otherwise require that role or Manage Server/Admin."""
    if not admin_role_id:
        return True
    member = interaction.user
    if not isinstance(member, discord.Member):
        return False
    perms = member.guild_permissions
    if perms.administrator or perms.manage_guild:
        return True
    return any(role.id == admin_role_id for role in member.roles)


class TornFlipperBot(discord.Client):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.key_pool = KeyPool(storage_path=DATA_DIR / "keys.json")
        self.torn_api = TornApiClient()
        self.weav3r = Weav3rClient()
        self.catalog = ItemCatalog(
            torn_api=self.torn_api,
            key_pool=self.key_pool,
            storage_path=DATA_DIR / "catalog.json",
        )
        self.watcher = FlipWatcher(
            key_pool=self.key_pool,
            catalog=self.catalog,
            torn_api=self.torn_api,
            weav3r=self.weav3r,
            storage_path=DATA_DIR / "flip_state.json",
            scan_interval=SCAN_INTERVAL,
            on_deal=self.handle_deal,
            on_notice=self.handle_notice,
        )

    async def setup_hook(self) -> None:
        self.add_view(DealActionView(self.watcher))
        synced = await self.tree.sync()
        logger.info("Synced %d global command(s): %s", len(synced), [c.name for c in synced])
        if self.key_pool.active_count() > 0 and self.catalog.is_stale():
            await self.catalog.refresh()
        if self.watcher.pricelist_trader_id:
            loaded = await self.weav3r.get_pricelist(self.watcher.pricelist_trader_id)
            logger.info(
                "Preloaded Weav3r pricelist #%s: %d item(s).",
                self.watcher.pricelist_trader_id,
                len(loaded),
            )
        if self.watcher.watching and self.watcher.alert_channel_id:
            self.watcher.start(self.watcher.alert_channel_id)

    async def close(self) -> None:
        self.watcher.stop()
        await self.weav3r.close()
        await self.torn_api.close()
        await super().close()

    async def handle_deal(self, deal: FlipDeal) -> None:
        channel_id = self.watcher.resolve_channel_id(deal)
        if not channel_id:
            return
        channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
        if not isinstance(channel, discord.abc.Messageable):
            return

        color = discord.Color.orange() if deal.is_high_mug_risk else (
            discord.Color.teal() if deal.origin == "bazaar" else discord.Color.green()
        )

        bazaar_sign = "+" if deal.bazaar_profit_per_unit >= 0 else "-"
        imarket_sign = "+" if deal.imarket_profit_per_unit >= 0 else "-"
        origin_tag = (
            f"🏪 Bazaar ({deal.seller_name})" if deal.origin == "bazaar" else "💰 Item Market"
        )

        embed = discord.Embed(
            title=f"{origin_tag}: {deal.item_name} (x{deal.amount:,})",
            url=deal.market_url,
            color=color,
        )
        embed.add_field(
            name="Listed Price",
            value=f"**${deal.listed_price:,}** (-{deal.discount_pct:.1f}%)",
            inline=True,
        )
        embed.add_field(
            name="Torn Market Value",
            value=f"${deal.market_value:,}",
            inline=True,
        )
        embed.add_field(
            name="Total Cost",
            value=f"${deal.total_cost:,}",
            inline=True,
        )
        embed.add_field(
            name="Bazaar Flip (0% fee)",
            value=(
                f"**{bazaar_sign}${abs(deal.bazaar_profit_per_unit):,}/ea**\n"
                f"({bazaar_sign}${abs(deal.bazaar_total_profit):,} total)"
            ),
            inline=True,
        )
        embed.add_field(
            name="Item Market Flip (5% fee)",
            value=(
                f"{imarket_sign}${abs(deal.imarket_profit_per_unit):,}/ea\n"
                f"({imarket_sign}${abs(deal.imarket_total_profit):,} total)"
            ),
            inline=True,
        )
        if deal.bazaar_floor:
            embed.add_field(
                name="Live Bazaar Floor",
                value=f"${deal.bazaar_floor:,}",
                inline=True,
            )
        if deal.pricelist_price:
            pl_diff = deal.pricelist_price - deal.listed_price
            pl_total = pl_diff * deal.amount
            pl_sign = "+" if pl_diff >= 0 else "-"
            embed.add_field(
                name=pricelist_label(self.watcher.pricelist_trader_id),
                value=(
                    f"**${deal.pricelist_price:,}**\n"
                    f"({pl_sign}${abs(pl_diff):,}/ea • {pl_sign}${abs(pl_total):,} total)"
                ),
                inline=True,
            )
        if deal.price_divergence_warning:
            embed.add_field(
                name="📉 Crash Guard Active",
                value=deal.price_divergence_warning,
                inline=False,
            )
        if deal.is_high_mug_risk and deal.mug_risk_reason:
            embed.add_field(name="⚠️ Mug Risk", value=deal.mug_risk_reason, inline=False)

        im_link = item_market_url(deal.item_id, deal.item_name)
        bz_link = deal.market_url if deal.origin == "bazaar" else weav3r_bazaar_url(deal.item_id)
        bz_label = "Seller Bazaar" if deal.origin == "bazaar" else "Browse Bazaars"
        quick_links = [f"[🛒 Item Market]({im_link})", f"[🏪 {bz_label}]({bz_link})"]
        if self.watcher.pricelist_trader_id:
            quick_links.append(f"[📋 Pricelist]({weav3r_pricelist_url(self.watcher.pricelist_trader_id)})")
        embed.add_field(
            name="Quick Links",
            value=" • ".join(quick_links),
            inline=False,
        )

        link_hint = "Click title or buttons to open Torn"
        embed.set_footer(text=f"{link_hint} • Manual buy only")

        view = DealActionView(
            self.watcher,
            item_market_link=im_link,
            bazaar_link=bz_link,
            bazaar_label=bz_label,
        )
        await channel.send(
            embed=embed,
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def handle_notice(self, message: str) -> None:
        channel_id = self.watcher.alert_channel_id
        if not channel_id:
            return
        channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
        if isinstance(channel, discord.abc.Messageable):
            await channel.send(message)


bot = TornFlipperBot()


@bot.tree.command(name="help", description="Show all TornFlipper commands and how the faction market watcher works.")
async def help_command(interaction: discord.Interaction) -> None:
    embed = discord.Embed(
        title="💎 TornFlipper — Command Guide",
        description=(
            "Watches Torn's Item Market (and optionally live Bazaars via Weav3r) across **all Torn items** "
            "and pings subscribed faction members for **0%-tax Bazaar flipping**."
        ),
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name="🔑 API Key Pool (Private / Ephemeral — Public Only)",
        value=(
            "`/setkey <api_key> [max_rpm]` — Save & activate your Public Torn API key (default 35 req/min, max 50)\n"
            "`/stopkey` — Immediately pause your key from being used\n"
            "`/startkey` — Re-activate your paused key\n"
            "`/removekey` — Delete your key from the bot"
        ),
        inline=False,
    )
    embed.add_field(
        name="📦 Items & Instant Price Check",
        value=(
            "`/price <item>` — Live Item Market + Weav3r Bazaar floor + break-even flip math\n"
            "`/item add <item> [min_profit_pct] [max_price] [min_profit]` — Watch any Torn item\n"
            "`/item remove <item>` — Remove an item from the watch list\n"
            "`/item clear` — Clear all watched items (officer-gated if configured)\n"
            "`/item list` — View watched items, market values & target buy ceilings"
        ),
        inline=False,
    )
    embed.add_field(
        name="📡 Watcher, Presets, Routing & Pings",
        value=(
            "`/watch start` / `/watch stop` / `/watch status` — Control & inspect the watcher\n"
            "`/watch preset <tier>` — Load presets (`tier_1`, `tier_2`, `tier_3`, `drugs_boosters`, `war_meds`, `all`)\n"
            "`/watch stats` — Key-pool contributor leaderboard & faction deal stats\n"
            "`/watch config` — Set officer role lock, high-value channel routing, and Bazaar sniping\n"
            "`/catalog refresh` — Refresh Torn's item catalog & market values\n"
            "`/notify <True|False> [min_profit]` — Toggle pings & optional personal min-profit filter"
        ),
        inline=False,
    )
    embed.set_footer(text="Rate-limit safe: per-key cap ≤ 50 req/min • Public API key only • Manual buy only")
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="setkey", description="Register your Public Torn API key (private) with safe rate limiting.")
@app_commands.describe(
    api_key="Your Public-only Torn API key",
    max_rpm=f"Max requests/min for your key ({SAFE_MIN_RPM}-{SAFE_MAX_RPM}, default {DEFAULT_RPM})",
)
async def setkey(
    interaction: discord.Interaction,
    api_key: str,
    max_rpm: Optional[int] = None,
) -> None:
    await interaction.response.defer(ephemeral=True)
    ok, msg, profile = await bot.torn_api.verify_key(api_key.strip())
    if not ok or not profile:
        await interaction.followup.send(f"❌ Key verification failed: {msg}", ephemeral=True)
        return

    rpm = max_rpm if max_rpm is not None else DEFAULT_RPM
    entry = bot.key_pool.set_key(
        discord_id=interaction.user.id,
        torn_name=profile["name"],
        torn_id=profile["id"],
        api_key=api_key.strip(),
        max_rpm=rpm,
    )
    bot.watcher.set_subscriber(interaction.user.id, True)

    catalog_note = ""
    if bot.catalog.count() == 0:
        refreshed = await bot.catalog.refresh(force=True)
        if refreshed:
            catalog_note = f"\n📚 Cached **{bot.catalog.count():,}** Torn items for `/item add` autocomplete."

    await interaction.followup.send(
        f"✅ Saved & activated key for **{entry.torn_name} [{entry.torn_id}]** "
        f"(capped at **{entry.max_rpm} req/min** so you keep {100 - entry.max_rpm}+ req/min headroom).\n"
        f"You are also subscribed to faction flip pings (`/notify False` to mute or `/notify True 250000` for big deals only).{catalog_note}",
        ephemeral=True,
    )


@bot.tree.command(name="stopkey", description="Immediately stop the bot from using your API key.")
async def stopkey(interaction: discord.Interaction) -> None:
    entry = bot.key_pool.pause_key(interaction.user.id, reason="Stopped by user")
    if not entry:
        await interaction.response.send_message("ℹ️ You don't have a registered API key.", ephemeral=True)
        return
    await interaction.response.send_message(
        f"⏸️ Stopped using your API key (**{entry.torn_name}**). "
        f"Active pool keys remaining: **{bot.key_pool.active_count()}**.\n"
        f"Use `/startkey` anytime to re-enable it.",
        ephemeral=True,
    )


@bot.tree.command(name="startkey", description="Re-activate your stored Torn API key for the faction pool.")
async def startkey(interaction: discord.Interaction) -> None:
    entry = bot.key_pool.resume_key(interaction.user.id)
    if not entry:
        await interaction.response.send_message(
            "ℹ️ No stored key found. Use `/setkey` to register one.", ephemeral=True
        )
        return
    await interaction.response.send_message(
        f"▶️ Re-activated your API key (**{entry.torn_name}**, cap **{entry.max_rpm} req/min**). "
        f"Active pool keys: **{bot.key_pool.active_count()}**.",
        ephemeral=True,
    )


@bot.tree.command(name="removekey", description="Delete your Torn API key from the bot completely.")
async def removekey(interaction: discord.Interaction) -> None:
    removed = bot.key_pool.remove_key(interaction.user.id)
    if not removed:
        await interaction.response.send_message("ℹ️ You don't have a stored API key.", ephemeral=True)
        return
    await interaction.response.send_message("🗑️ Your API key has been deleted.", ephemeral=True)


@bot.tree.command(name="notify", description="Toggle deal pings and optional personal minimum total profit filter.")
@app_commands.describe(
    enabled="True to receive @mention pings, False to mute",
    min_profit="Optional minimum total Bazaar profit ($) to ping you (e.g. 250000; 0 = all deals)",
)
async def notify(
    interaction: discord.Interaction,
    enabled: bool,
    min_profit: Optional[int] = None,
) -> None:
    bot.watcher.set_subscriber(interaction.user.id, enabled, min_profit=min_profit)
    if not enabled:
        await interaction.response.send_message("🔕 Muted faction flip deal pings.", ephemeral=True)
        return
    threshold = bot.watcher.subscribers.get(interaction.user.id, 0)
    filter_text = f" (only deals with **≥ ${threshold:,}** total Bazaar profit)" if threshold > 0 else " (all deals)"
    await interaction.response.send_message(
        f"🔔 Subscribed to faction flip deal pings{filter_text}.", ephemeral=True
    )


async def catalog_item_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    matches = await bot.catalog.search_items(current, limit=25)
    return [
        app_commands.Choice(
            name=f"{it.name} (${it.market_value:,})"[:100],
            value=str(it.item_id),
        )
        for it in matches
    ]


@bot.tree.command(name="price", description="Instant live price check: Item Market, Weav3r Bazaar floor & flip break-even.")
@app_commands.autocomplete(item=catalog_item_autocomplete)
@app_commands.describe(item="Item name or Torn Item ID")
async def price_command(interaction: discord.Interaction, item: str) -> None:
    await interaction.response.defer()
    cat_item = await bot.catalog.find_item(item)
    if cat_item:
        item_id, item_name, mv = cat_item.item_id, cat_item.name, cat_item.market_value
    elif item.strip().isdigit():
        item_id, item_name, mv = int(item.strip()), f"Item #{item.strip()}", 0
    else:
        await interaction.followup.send(f"❌ Item `{item}` not found in catalog.")
        return

    w_summary = await bot.weav3r.get_summary(item_id)
    w_bazaars = await bot.weav3r.fetch_bazaar_listings(item_id)
    listings_text = "*(No active pool key to query Item Market)*"

    key_entry = await bot.key_pool.acquire_next_key()
    if key_entry:
        try:
            payload = await bot.torn_api.fetch_item_market(item_id, key_entry)
            im = payload.get("itemmarket") or {}
            v2_item = im.get("item") or {}
            if v2_item.get("name"):
                item_name = str(v2_item["name"])
            if mv <= 0 and v2_item.get("average_price"):
                mv = int(v2_item["average_price"])
            top3 = (im.get("listings") or [])[:3]
            if top3:
                listings_text = "\n".join(
                    f"• **${int(x.get('price', 0)):,}** (x{int(x.get('amount', 0)):,})"
                    for x in top3
                )
            else:
                listings_text = "No active Item Market listings."
        except TornApiException as exc:
            listings_text = f"Torn API error: {exc.message}"
        except Exception as exc:
            listings_text = f"Fetch error: {exc}"

    im_link = item_market_url(item_id, item_name)
    all_bz_link = weav3r_bazaar_url(item_id)
    cheapest_bz_link: Optional[str] = None
    bazaar_lines: list[str] = []

    if w_bazaars and w_bazaars.get("listings"):
        for bz in (w_bazaars.get("listings") or [])[:3]:
            bz_price = int(bz.get("price") or 0)
            bz_qty = int(bz.get("quantity") or 0)
            pid = int(bz.get("player_id") or 0)
            pname = str(bz.get("player_name") or f"Player [{pid}]")
            if bz_price > 0 and pid > 0:
                seller_url = f"https://www.torn.com/bazaar.php?userId={pid}"
                if cheapest_bz_link is None:
                    cheapest_bz_link = seller_url
                bazaar_lines.append(f"• [**${bz_price:,}**]({seller_url}) (x{bz_qty:,}) — {pname}")

    embed = discord.Embed(
        title=f"🔎 Price Check: {item_name} (#{item_id})",
        url=im_link,
        color=discord.Color.blue(),
    )
    embed.add_field(name="Torn Market Value", value=f"**${mv:,}**" if mv > 0 else "Unknown", inline=True)
    if w_summary and w_summary.lowest_price:
        bz_avg = f"\nAvg: ${w_summary.bazaar_average:,}" if w_summary.bazaar_average else ""
        embed.add_field(
            name="Live Bazaar Floor (Weav3r)",
            value=f"**${w_summary.lowest_price:,}**{bz_avg}",
            inline=True,
        )
    if mv > 0:
        bz_3pct = int(mv * 0.97)
        im_breakeven = int(mv * (1.0 - ITEM_MARKET_FEE_RATE))
        embed.add_field(
            name="Flip Targets (vs MV)",
            value=f"Bazaar 3% target: ≤ **${bz_3pct:,}**\nItem Market 5% break-even: ≤ **${im_breakeven:,}**",
            inline=False,
        )
    embed.add_field(name="Lowest Item Market Listings", value=listings_text, inline=False)
    if bazaar_lines:
        embed.add_field(name="Lowest Live Bazaars", value="\n".join(bazaar_lines), inline=False)

    quick_links = [f"[🛒 Item Market]({im_link})"]
    if cheapest_bz_link:
        quick_links.append(f"[🏪 Cheapest Bazaar]({cheapest_bz_link})")
    quick_links.append(f"[🌐 All Bazaars]({all_bz_link})")
    embed.add_field(name="Quick Links", value=" • ".join(quick_links), inline=False)
    embed.set_footer(text="Click buttons or links to open Torn Item Market / Bazaar")

    link_view = discord.ui.View()
    link_view.add_item(discord.ui.Button(label="Item Market", emoji="🛒", style=discord.ButtonStyle.link, url=im_link))
    if cheapest_bz_link:
        link_view.add_item(
            discord.ui.Button(label="Cheapest Bazaar", emoji="🏪", style=discord.ButtonStyle.link, url=cheapest_bz_link)
        )
    link_view.add_item(discord.ui.Button(label="All Bazaars", emoji="🌐", style=discord.ButtonStyle.link, url=all_bz_link))

    await interaction.followup.send(embed=embed, view=link_view)


item_group = app_commands.Group(name="item", description="Manage watched Torn items for Bazaar flipping.")


async def watched_item_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    q = current.strip().lower()
    choices: list[app_commands.Choice[str]] = []
    for wi in bot.watcher.watched_items.values():
        if not q or q in wi.item_name.lower() or q in str(wi.item_id):
            choices.append(
                app_commands.Choice(
                    name=f"{wi.item_name} (#{wi.item_id})"[:100],
                    value=str(wi.item_id),
                )
            )
    return choices[:25]


@item_group.command(name="add", description="Add any Torn item to watch on the Item Market.")
@app_commands.autocomplete(item=catalog_item_autocomplete)
@app_commands.describe(
    item="Item name or Torn Item ID",
    min_profit_pct=f"Minimum Bazaar flip profit % below market value (default {DEFAULT_MIN_PROFIT_PCT}%)",
    max_price="Optional custom max buy price ($) overriding percentage target",
    min_profit="Optional minimum total Bazaar profit ($) per listing (default 0)",
)
async def item_add(
    interaction: discord.Interaction,
    item: str,
    min_profit_pct: float = DEFAULT_MIN_PROFIT_PCT,
    max_price: Optional[int] = None,
    min_profit: int = 0,
) -> None:
    await interaction.response.defer()
    cat_item = await bot.catalog.find_item(item)

    if cat_item:
        item_id = cat_item.item_id
        item_name = cat_item.name
        mv = cat_item.market_value
    elif item.strip().isdigit():
        item_id = int(item.strip())
        item_name = f"Item #{item_id}"
        mv = 0
    else:
        hint = (
            " Register a Public API key with `/setkey` first to load Torn's item catalog."
            if bot.catalog.count() == 0
            else ""
        )
        await interaction.followup.send(f"❌ Item `{item}` not found.{hint}")
        return

    wi = bot.watcher.add_item(
        item_id=item_id,
        item_name=item_name,
        min_profit_pct=max(0.0, min_profit_pct),
        max_price=max_price if max_price and max_price > 0 else None,
        min_profit=max(0, min_profit),
    )

    pl_item = None
    if wi.max_price is None and bot.watcher.pricelist_trader_id:
        pricelist = await bot.weav3r.get_pricelist(bot.watcher.pricelist_trader_id)
        pl_item = pricelist.get(wi.item_id)

    if wi.max_price is not None:
        ceiling_text = f"Custom Max Buy: **${wi.max_price:,}**"
    elif pl_item and pl_item.buy_price > 0:
        ceiling_text = (
            f"{pricelist_label(bot.watcher.pricelist_trader_id)} Ceiling: **${pl_item.buy_price:,}**"
        )
    elif mv > 0:
        target = int(mv * (1.0 - wi.min_profit_pct / 100.0))
        ceiling_text = f"Market Value: **${mv:,}** | Alert ceiling: **${target:,}** (`-{wi.min_profit_pct:.1f}%`)"
    else:
        ceiling_text = f"Target: **-{wi.min_profit_pct:.1f}%** below live market average"

    min_profit_text = f" | Min Batch Profit: **${wi.min_profit:,}**" if wi.min_profit > 0 else ""
    await interaction.followup.send(
        f"✅ Added **{wi.item_name}** (`#{wi.item_id}`) — {ceiling_text}{min_profit_text}"
    )


@item_group.command(name="remove", description="Remove an item from the flip watch list.")
@app_commands.autocomplete(item=watched_item_autocomplete)
async def item_remove(interaction: discord.Interaction, item: str) -> None:
    target_id: Optional[int] = int(item) if item.strip().isdigit() else None
    if target_id is None:
        found = await bot.catalog.find_item(item)
        if found:
            target_id = found.item_id

    if target_id is None or target_id not in bot.watcher.watched_items:
        await interaction.response.send_message(f"ℹ️ `{item}` is not in the active watch list.")
        return

    removed_name = bot.watcher.watched_items[target_id].item_name
    bot.watcher.remove_item(target_id)
    await interaction.response.send_message(f"🗑️ Removed **{removed_name}** (`#{target_id}`) from the watch list.")


@item_group.command(name="clear", description="Clear all watched items (officer-gated if configured).")
async def item_clear(interaction: discord.Interaction) -> None:
    if not is_officer_authorized(interaction, bot.watcher.admin_role_id):
        await interaction.response.send_message(
            "🔒 Only officers/admins can clear the faction watch list.", ephemeral=True
        )
        return
    count = bot.watcher.clear_items()
    await interaction.response.send_message(f"🧹 Cleared **{count}** watched item(s).")


@item_group.command(name="list", description="Show active watched items and their target buy ceilings.")
async def item_list(interaction: discord.Interaction) -> None:
    if not bot.watcher.watched_items:
        await interaction.response.send_message(
            "📭 No watched items set. Use `/item add` or `/watch preset` to add some."
        )
        return

    await interaction.response.defer()
    pricelist = (
        await bot.weav3r.get_pricelist(bot.watcher.pricelist_trader_id)
        if bot.watcher.pricelist_trader_id
        else {}
    )
    lines = []
    for wi in list(bot.watcher.watched_items.values())[:25]:
        cat_item = bot.catalog.get_item_sync(wi.item_id)
        mv = cat_item.market_value if cat_item else 0
        pl_item = pricelist.get(wi.item_id)
        if wi.max_price is not None:
            target_str = f"Manual Max Buy `${wi.max_price:,}`"
        elif pl_item and pl_item.buy_price > 0:
            target_str = f"{pricelist_label(bot.watcher.pricelist_trader_id)}: `${pl_item.buy_price:,}`"
        elif mv > 0:
            target = int(mv * (1.0 - wi.min_profit_pct / 100.0))
            target_str = f"MV `${mv:,}` | Ceiling `${target:,}` (`-{wi.min_profit_pct:.1f}%`)"
        else:
            target_str = f"Target `-{wi.min_profit_pct:.1f}%`"
        lines.append(f"• **{wi.item_name}** (`#{wi.item_id}`) — {target_str}")

    extra = ""
    total = len(bot.watcher.watched_items)
    if total > 25:
        extra = f"\n…and **{total - 25}** more item(s)."

    embed = discord.Embed(
        title=f"📋 Watched Flip Items ({total})",
        description="\n".join(lines) + extra,
        color=discord.Color.blurple(),
    )
    await interaction.followup.send(embed=embed)


watch_group = app_commands.Group(name="watch", description="Control, preset, configure, or inspect the market watcher.")


@watch_group.command(name="start", description="Activate the market watcher in this channel using active pool keys.")
async def watch_start(interaction: discord.Interaction) -> None:
    bot.watcher.set_subscriber(interaction.user.id, True)
    if bot.key_pool.active_count() == 0:
        await interaction.response.send_message(
            "⚠️ No active API keys in the pool! At least one member needs `/setkey` or `/startkey` first.",
            ephemeral=True,
        )
        return
    if not bot.watcher.watched_items:
        await interaction.response.send_message(
            "⚠️ No items configured yet. Add items with `/item add` or `/watch preset`, then run `/watch start`."
        )
        return

    bot.watcher.start(interaction.channel_id)
    await interaction.response.send_message(
        f"🚀 **TornFlipper Watcher activated** in <#{interaction.channel_id}>!\n"
        f"• Active keys in pool: **{bot.key_pool.active_count()}** "
        f"(total safe capacity: **{bot.key_pool.total_rpm_capacity()} req/min**)\n"
        f"• Watching **{len(bot.watcher.watched_items)}** item(s) • Subscribers: **{len(bot.watcher.subscribers)}**"
    )


@watch_group.command(name="stop", description="Pause the market watcher for the faction (officer-gated if configured).")
async def watch_stop(interaction: discord.Interaction) -> None:
    if not is_officer_authorized(interaction, bot.watcher.admin_role_id):
        await interaction.response.send_message(
            "🔒 Only officers/admins can stop the faction watcher.", ephemeral=True
        )
        return
    bot.watcher.stop()
    await interaction.response.send_message("🛑 **TornFlipper Watcher paused.** Any member can run `/watch start` to resume.")


@watch_group.command(name="preset", description="Load starter presets synced to Cloud's Bazaar Pricelist (Weav3r).")
@app_commands.choices(
    tier=[
        app_commands.Choice(name="Drugs & Boosters — Xanax, E-DVDs, FHCs, Energy Cans, DP (14 items)", value="drugs_boosters"),
        app_commands.Choice(name="War & Meds — Morphine, Blood Bags, Temps (11 items)", value="war_meds"),
        app_commands.Choice(name="Tier 1 — High-value Plushies & Flowers (10 items)", value="tier_1"),
        app_commands.Choice(name="Tier 2 — Mid-value Plushies & Flowers (9 items)", value="tier_2"),
        app_commands.Choice(name="Tier 3 — Budget Flowers (2 items)", value="tier_3"),
        app_commands.Choice(name="All Plushies & Flowers — 21 Museum items", value="all"),
    ]
)
async def watch_preset(interaction: discord.Interaction, tier: str) -> None:
    presets = load_presets()
    if not presets:
        await interaction.response.send_message("❌ `presets.json` not found.")
        return

    selected: list[dict] = []
    if tier == "all":
        for key in ("tier_1", "tier_2", "tier_3"):
            selected.extend(presets.get(key, []))
    else:
        selected.extend(presets.get(tier, []))

    if not selected:
        await interaction.response.send_message(f"ℹ️ No preset items found for `{tier}`.")
        return

    await interaction.response.defer()
    if not bot.watcher.pricelist_trader_id:
        bot.watcher.update_config(pricelist_trader_id=DEFAULT_PRICELIST_TRADER_ID)

    trader_id = bot.watcher.pricelist_trader_id
    pricelist = await bot.weav3r.get_pricelist(trader_id) if trader_id else {}
    matched_count = 0

    for entry in selected:
        item_id = int(entry["id"])
        on_pricelist = item_id in pricelist and pricelist[item_id].buy_price > 0
        if on_pricelist:
            matched_count += 1
        bot.watcher.add_item(
            item_id=item_id,
            item_name=str(entry["name"]),
            min_profit_pct=float(entry.get("min_profit_pct", DEFAULT_MIN_PROFIT_PCT)),
            max_price=None,
            min_profit=0 if on_pricelist else int(entry.get("min_profit", 0)),
        )

    pl_link = weav3r_pricelist_url(trader_id) if trader_id else ""
    pl_note = (
        f" — referencing [**{pricelist_label(trader_id)}**]({pl_link}) "
        f"(**{matched_count}/{len(selected)}** live ceilings synced)"
        if trader_id
        else ""
    )
    await interaction.followup.send(
        f"⚡ Loaded **{len(selected)}** preset item(s) from `{tier}`{pl_note}.\n"
        f"Total watched items: **{len(bot.watcher.watched_items)}**."
    )


@watch_group.command(name="status", description="Show watcher state, active pool keys (no secrets), and RPM usage.")
async def watch_status(interaction: discord.Interaction) -> None:
    entries = bot.key_pool.list_entries()
    key_lines = []
    for e in entries:
        state_icon = "🟢 Active" if e.active else "⏸️ Paused"
        used = e.limiter.used_calls()
        key_lines.append(
            f"• **{e.torn_name}** (<@{e.discord_id}>): {state_icon} — `{used}/{e.limiter.max_calls} req/min` (total: {e.calls_made:,})"
        )

    embed = discord.Embed(
        title="📡 TornFlipper Watcher Status",
        color=discord.Color.green() if bot.watcher.watching else discord.Color.light_grey(),
    )
    embed.add_field(name="Watcher", value="🟢 Running" if bot.watcher.watching else "🛑 Stopped", inline=True)
    embed.add_field(name="Watched Items", value=str(len(bot.watcher.watched_items)), inline=True)
    embed.add_field(name="Subscribers", value=str(len(bot.watcher.subscribers)), inline=True)
    embed.add_field(name="Catalog Cached", value=f"{bot.catalog.count():,} items", inline=True)
    embed.add_field(
        name="Bazaar Sniping (Weav3r)",
        value="🟢 Enabled" if bot.watcher.scan_bazaars else "⚪ Floor Only",
        inline=True,
    )
    hv_text = (
        f"<#{bot.watcher.high_value_channel_id}> (≥ ${bot.watcher.high_value_threshold:,})"
        if bot.watcher.high_value_channel_id
        else "Off (single channel)"
    )
    embed.add_field(name="High-Value Routing", value=hv_text, inline=True)
    pl_text = (
        f"🟢 [{pricelist_label(bot.watcher.pricelist_trader_id)}]({weav3r_pricelist_url(bot.watcher.pricelist_trader_id)})"
        if bot.watcher.pricelist_trader_id
        else "Off (Torn MV)"
    )
    embed.add_field(name="Pricelist Ceiling (Weav3r)", value=pl_text, inline=True)
    embed.add_field(
        name="API Key Pool",
        value="\n".join(key_lines) if key_lines else "No keys registered.",
        inline=False,
    )
    await interaction.response.send_message(embed=embed)


@watch_group.command(name="stats", description="View faction key-pool contributor leaderboard & deal statistics.")
async def watch_stats(interaction: discord.Interaction) -> None:
    entries = sorted(bot.key_pool.list_entries(), key=lambda e: e.calls_made, reverse=True)
    total_calls = sum(e.calls_made for e in entries)

    board_lines = []
    for idx, e in enumerate(entries[:15], start=1):
        share = (e.calls_made / total_calls * 100.0) if total_calls > 0 else 0.0
        status = "🟢" if e.active else "⏸️"
        board_lines.append(
            f"**#{idx}** {status} **{e.torn_name}** (<@{e.discord_id}>) — `{e.calls_made:,}` calls ({share:.1f}%)"
        )

    embed = discord.Embed(
        title="🏆 TornFlipper — Faction Stats & Key Contributors",
        color=discord.Color.gold(),
    )
    embed.add_field(name="Total Scans", value=f"{bot.watcher.scans_completed:,}", inline=True)
    embed.add_field(name="Deals Spotted", value=f"{bot.watcher.deals_found_count:,}", inline=True)
    embed.add_field(name="Deals Snagged ✅", value=f"{bot.watcher.deals_snagged_count:,}", inline=True)
    embed.add_field(
        name="Key Pool Contributors",
        value="\n".join(board_lines) if board_lines else "No keys registered yet.",
        inline=False,
    )
    await interaction.response.send_message(embed=embed)


@watch_group.command(name="config", description="Configure officer role lock, high-value routing, Bazaar sniping & Weav3r pricelist.")
@app_commands.describe(
    admin_role="Optional role required for /item clear, /watch stop, and /watch config",
    clear_admin_role="Set True to remove the officer role lock",
    high_value_channel="Optional channel for high-profit deals",
    clear_high_value_channel="Set True to disable high-value channel routing",
    high_value_threshold="Minimum total Bazaar profit ($) to route to high_value_channel (default 500000)",
    scan_bazaars="Enable zero-quota live Bazaar sniping via Weav3r alongside Item Market",
    pricelist_trader_id="Weav3r trader ID (e.g. 2982905) to pull live buy-price ceilings from",
    clear_pricelist_trader="Set True to disable Weav3r pricelist ceilings and revert to Torn MV",
)
async def watch_config(
    interaction: discord.Interaction,
    admin_role: Optional[discord.Role] = None,
    clear_admin_role: bool = False,
    high_value_channel: Optional[discord.TextChannel] = None,
    clear_high_value_channel: bool = False,
    high_value_threshold: Optional[int] = None,
    scan_bazaars: Optional[bool] = None,
    pricelist_trader_id: Optional[int] = None,
    clear_pricelist_trader: bool = False,
) -> None:
    if not is_officer_authorized(interaction, bot.watcher.admin_role_id):
        await interaction.response.send_message(
            "🔒 Only officers/admins can modify watcher configuration.", ephemeral=True
        )
        return

    await interaction.response.defer()
    bot.watcher.update_config(
        admin_role_id=admin_role.id if admin_role else None,
        clear_admin_role=clear_admin_role,
        high_value_channel_id=high_value_channel.id if high_value_channel else None,
        clear_high_value_channel=clear_high_value_channel,
        high_value_threshold=high_value_threshold,
        scan_bazaars=scan_bazaars,
        pricelist_trader_id=pricelist_trader_id,
        clear_pricelist_trader=clear_pricelist_trader,
    )

    pl_loaded_note = ""
    if bot.watcher.pricelist_trader_id:
        loaded = await bot.weav3r.get_pricelist(bot.watcher.pricelist_trader_id, force=True)
        pl_loaded_note = f" ({len(loaded):,} items loaded)" if loaded else " (⚠️ fetch returned 0 items)"

    role_str = f"<@&{bot.watcher.admin_role_id}>" if bot.watcher.admin_role_id else "None (open)"
    hv_str = (
        f"<#{bot.watcher.high_value_channel_id}> (≥ ${bot.watcher.high_value_threshold:,})"
        if bot.watcher.high_value_channel_id
        else "Disabled"
    )
    bz_str = "🟢 Enabled" if bot.watcher.scan_bazaars else "⚪ Floor Only"
    pl_str = (
        f"🟢 [{pricelist_label(bot.watcher.pricelist_trader_id)}]({weav3r_pricelist_url(bot.watcher.pricelist_trader_id)}){pl_loaded_note}"
        if bot.watcher.pricelist_trader_id
        else "Off (Torn MV)"
    )

    await interaction.followup.send(
        f"⚙️ **Updated TornFlipper Config**\n"
        f"• Officer Role Lock: {role_str}\n"
        f"• High-Value Channel: {hv_str}\n"
        f"• Weav3r Bazaar Sniping: {bz_str}\n"
        f"• Weav3r Pricelist Ceiling: {pl_str}"
    )


catalog_group = app_commands.Group(name="catalog", description="Manage the cached Torn item catalog.")


@catalog_group.command(name="refresh", description="Refresh Torn's item catalog & market values using an active pool key.")
async def catalog_refresh(interaction: discord.Interaction) -> None:
    await interaction.response.defer(ephemeral=True)
    if bot.key_pool.active_count() == 0:
        await interaction.followup.send("⚠️ No active API keys in the pool. Register one with `/setkey` first.", ephemeral=True)
        return
    ok = await bot.catalog.refresh(force=True)
    if ok:
        await interaction.followup.send(
            f"✅ Refreshed Torn item catalog: **{bot.catalog.count():,}** items cached.",
            ephemeral=True,
        )
    else:
        await interaction.followup.send("❌ Failed to refresh Torn item catalog.", ephemeral=True)


bot.tree.add_command(item_group)
bot.tree.add_command(watch_group)
bot.tree.add_command(catalog_group)


def main() -> None:
    token = os.getenv("DISCORD_BOT_TOKEN")
    if not token:
        raise RuntimeError("DISCORD_BOT_TOKEN is not set. Copy .env.example to .env and add your bot token.")
    bot.run(token)


if __name__ == "__main__":
    main()
