> 🧠 **Obsidian Hub**: [[_Brain/Projects/Torn|Torn]] · [[Antigravity/Torn/CONTEXT|Torn/CONTEXT.md]]

# TornFlipper — Faction Bazaar & Market Flipper Discord Bot

A 100% Torn-rule-compliant Discord bot that lets faction members pool **Public-only** Torn API keys safely, watch any Torn items on the Item Market (and optionally live Bazaars via Weav3r), and receive shared alerts whenever listings are priced profitably for **0%-tax Bazaar flipping**.

## Key Features
- **Per-User Rate-Limit Protection**: Each registered Public API key is capped by default at **35 req/min** (configurable `5–50 req/min`, hard-capped at 50) with smooth metronome spacing and automatic HTTP 429 / Error 5 throttling.
- **Full Torn Item Catalog + Live Weav3r Bazaar Floor (0 Torn API quota)**:
  - Caches `/v2/torn/items` (`market_value`) for autocomplete and baseline pricing.
  - Displays live Weav3r Bazaar floor prices on deal embeds and supports optional zero-quota Bazaar sniping (`/watch config scan_bazaars:True`).
  - **Stale-Price Crash Guard**: Anchors to the live top-5 median when the market drops >10% below Torn's daily `market_value`.
- **Faction UX & Anti-Spam**:
  - Interactive **✅ Snagged / ❌ Gone** buttons on every deal embed.
  - Per-user minimum profit filters (`/notify True 250000`).
  - On-demand `/price <item>` lookup with break-even math.
  - Starter faction presets (`drugs_boosters`, `war_meds`, `tier_1`, `tier_2`, `tier_3`).
  - Optional Officer role gate, High-Value channel routing, and `/watch stats` contributor leaderboard.

## Slash Commands
| Command | Description |
| :--- | :--- |
| `/setkey <api_key> [max_rpm]` | Privately register & activate your **Public-only** Torn API key. |
| `/stopkey` / `/startkey` / `/removekey` | Pause, resume, or delete your API key. |
| `/price <item>` | Instant live Item Market + Weav3r Bazaar floor + flip break-even check. |
| `/item add <item> [min_profit_pct] [max_price] [min_profit]` | Watch any Torn item (with catalog autocomplete). |
| `/item remove <item>` / `/item clear` / `/item list` | Manage watched items. |
| `/watch start` / `/watch stop` / `/watch status` | Control & inspect the watcher. |
| `/watch preset <tier>` | Load presets (`drugs_boosters`, `war_meds`, `tier_1`, `tier_2`, `tier_3`, `all`). |
| `/watch stats` | Key-pool contributor leaderboard & faction deal statistics. |
| `/watch config` | Configure officer role lock, high-value channel routing, and Bazaar sniping. |
| `/catalog refresh` | Refresh Torn's item catalog & market values. |
| `/notify <True\|False> [min_profit]` | Toggle `@mention` pings and optional personal min-profit filter. |
