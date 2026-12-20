"""Coin shop catalog, mystery box rolls, and `.daily` reward math.

Kept pure/content-only (like `utils/xp.py`'s TIERS list) - no database
access here. `database.py` and `cogs/economy.py` do the I/O and call
into these helpers for the numbers.
"""
from __future__ import annotations

import random
from typing import Any, Optional

# --------------------------------------------------------------------- #
# Shop catalog
# --------------------------------------------------------------------- #
# type:
#   "consumable" - stacks in inventory, consumed by use (mystery_box) or
#                   automatically by the streak system (streak_freeze)
#   "boost"      - stacks in inventory as charges; `.use` activates one
#                   charge as a timed multiplier on studying
#   "title"      - one-time unlock; `.settitle` equips the unlocked text
SHOP_ITEMS: dict[str, dict[str, Any]] = {
    "mystery_box": {
        "name": "Mystery Box",
        "emoji": "\U0001F381",  # 🎁
        "price": 7500,
        "type": "consumable",
        "description": "A box of random goodies - Chronocoins, XP, or even a rare item. Open with `.openbox` (limit 5/day).",
    },
    "streak_freeze": {
        "name": "Streak Freeze",
        "emoji": "\U0001F9CA",  # 🧊
        "price": 12000,
        "type": "consumable",
        "description": "Automatically protects your study streak the next time you miss exactly one day.",
    },
    "xp_boost": {
        "name": "XP Boost",
        "emoji": "\u26A1",  # ⚡
        "price": 15000,
        "type": "boost",
        "effect_id": "xp_boost",
        "duration_minutes": 60,
        "multiplier": 2,
        "description": "`.use` to double the XP you earn from studying for the next 60 minutes.",
    },
    "coin_boost": {
        "name": "Chronocoin Boost",
        "emoji": "\U0001F4B0",  # 💰
        "price": 15000,
        "type": "boost",
        "effect_id": "coin_boost",
        "duration_minutes": 60,
        "multiplier": 2,
        "description": "`.use` to double the Chronocoins you earn from studying for the next 60 minutes.",
    },
    "title_scholar": {
        "name": "Title: The Scholar",
        "emoji": "\U0001F3F7\uFE0F",  # 🏷️
        "price": 30000,
        "type": "title",
        "title_text": "The Scholar",
        "description": "Unlocks a custom title to display on your `.stats` profile.",
    },
    "title_grinder": {
        "name": "Title: The Grinder",
        "emoji": "\U0001F3F7\uFE0F",
        "price": 30000,
        "type": "title",
        "title_text": "The Grinder",
        "description": "Unlocks a custom title to display on your `.stats` profile.",
    },
    "title_insomniac": {
        "name": "Title: Insomniac",
        "emoji": "\U0001F3F7\uFE0F",
        "price": 30000,
        "type": "title",
        "title_text": "Insomniac",
        "description": "Unlocks a custom title to display on your `.stats` profile.",
    },
    "title_legend": {
        "name": "Title: Legend",
        "emoji": "\U0001F3F7\uFE0F",
        "price": 75000,
        "type": "title",
        "title_text": "Legend",
        "description": "A prestige title for the truly dedicated.",
    },
    # Halloween Event Items (not listed in standard coin .shop)
    "sugar_rush": {
        "name": "Sugar Rush",
        "emoji": "\u26A1",
        "price": 0,
        "type": "boost",
        "effect_id": "xp_boost",
        "duration_minutes": 60,
        "multiplier": 2,
        "description": "Consumable from Halloween: double study XP for 60 minutes.",
    },
    "title_inorganic": {
        "name": "Title: Inorganic Nightmare",
        "emoji": "\U0001F9EA",
        "price": 0,
        "type": "title",
        "title_text": "Inorganic Nightmare",
        "description": "Exclusive JEE Halloween title for surviving qualitative analysis and p-block horrors.",
    },
    "title_shift1": {
        "name": "Title: The Shift 1 Phantom",
        "emoji": "\U0001F47B",
        "price": 0,
        "type": "title",
        "title_text": "The Shift 1 Phantom",
        "description": "Exclusive JEE Halloween title for braving the legendary 27 Jan Shift 1.",
    },
    "title_great_pumpkin": {
        "name": "Title: The Great Pumpkin",
        "emoji": "\U0001F451",
        "price": 0,
        "type": "title",
        "title_text": "The Great Pumpkin",
        "description": "Grand masterwork title unlocked by maxing out the Jack-o'-Lantern pass.",
    },
}

# Stable display order for `.shop`.
SHOP_ORDER: list[str] = [
    "mystery_box", "streak_freeze", "xp_boost", "coin_boost",
    "title_scholar", "title_grinder", "title_insomniac", "title_legend",
]


def resolve_item_id(text: str) -> Optional[str]:
    """Match user-typed text (id, or a loose name match) to a shop item id."""
    key = text.strip().lower().replace(" ", "_").replace("-", "_")
    aliases = {
        "chronocoin_boost": "coin_boost",
        "chronocoins_boost": "coin_boost",
    }
    if key in aliases:
        return aliases[key]
    if key in SHOP_ITEMS:
        return key
    for item_id, item in SHOP_ITEMS.items():
        if item["name"].lower() == text.strip().lower():
            return item_id
    return None


# --------------------------------------------------------------------- #
# Mystery box rewards & anti-exploit limits
# --------------------------------------------------------------------- #
# Expected coin payout MUST stay strictly below mystery_box shop price (7,500)
# so buying & opening boxes cannot print infinite Chronocoins:
#   0.42 * 3,250 + 0.25 * 6,000 + 0.05 * 14,000 = 3,565 Chronocoins/box (~47.5% return).
MYSTERY_BOX_DAILY_OPEN_LIMIT = 5
MYSTERY_BOX_DAILY_BUY_LIMIT = 5
MYSTERY_BOX_MAX_INVENTORY = 10
MAX_SHOP_BUY_QUANTITY = 25
MYSTERY_BOX_DUPLICATE_TITLE_XP = 1500

# Each entry: relative weight + what it grants when rolled.
BOX_REWARDS: list[dict[str, Any]] = [
    {"weight": 42, "kind": "coins", "min": 2000,  "max": 4500},
    {"weight": 25, "kind": "coins", "min": 4500,  "max": 7500},
    {"weight": 18, "kind": "xp",    "min": 800,   "max": 2500},
    {"weight": 7,  "kind": "item",  "item_id": "streak_freeze", "qty": 1},
    {"weight": 5,  "kind": "coins", "min": 10000, "max": 18000},
    {"weight": 3,  "kind": "item",  "item_id": "title_legend",  "qty": 1},
]


def roll_mystery_box() -> dict[str, Any]:
    """Return a single resolved reward, e.g. {'kind': 'coins', 'amount': 3500}
    or {'kind': 'item', 'item_id': 'streak_freeze', 'qty': 1}."""
    weights = [r["weight"] for r in BOX_REWARDS]
    reward = random.choices(BOX_REWARDS, weights=weights, k=1)[0]
    if reward["kind"] in ("coins", "xp"):
        return {"kind": reward["kind"], "amount": random.randint(reward["min"], reward["max"])}
    return {"kind": "item", "item_id": reward["item_id"], "qty": reward["qty"]}


# --------------------------------------------------------------------- #
# Manually-logged milestone rewards (chapters/books/PYQs/revisions -
# see cogs/progress.py). Flat rewards, not random, since these are
# self-reported one-off events rather than continuous study time.
# --------------------------------------------------------------------- #
MILESTONE_REWARDS: dict[str, dict[str, int]] = {
    "chapter":  {"coins": 1200, "xp": 500},
    "subtopic": {"coins": 450,  "xp": 200},
    "book":     {"coins": 9000, "xp": 4000},
    "pyq":      {"coins": 1500, "xp": 600},
    "revision": {"coins": 6000, "xp": 2500},
}

# --------------------------------------------------------------------- #
# `.daily` reward formula
# --------------------------------------------------------------------- #
DAILY_COINS_MIN = 4500
DAILY_COINS_MAX = 9000
DAILY_XP_MIN = 50
DAILY_XP_MAX = 120
DAILY_STREAK_BONUS_PER_DAY = 300
DAILY_STREAK_BONUS_CAP_DAYS = 40  # streak coin-bonus caps at +12,000
DAILY_BOX_STREAK_INTERVAL = 5  # every 5th consecutive claim also grants a Mystery Box

# One-time milestone rewards layered on top of the normal roll, keyed
# by the streak count (after this claim) that triggers them. Each adds
# bonus coins and a Mystery Box; the bigger ones also throw in a
# specific item.
DAILY_MILESTONES: dict[int, dict[str, Any]] = {
    7:   {"coins": 15000,  "box": True, "item": None},
    14:  {"coins": 30000,  "box": True, "item": "xp_boost"},
    30:  {"coins": 75000,  "box": True, "item": "coin_boost"},
    60:  {"coins": 150000, "box": True, "item": "streak_freeze"},
    100: {"coins": 300000, "box": True, "item": "title_legend"},
}


def compute_daily_reward(streak_after_claim: int) -> dict[str, Any]:
    """Coins/XP/bonuses for a `.daily` claim landing on the given
    (already-incremented) streak count.

    Returns: base_coins, streak_bonus, coins (total), xp, bonus_box
    (bool), milestone (the DAILY_MILESTONES entry hit, or None).
    """
    base_coins = random.randint(DAILY_COINS_MIN, DAILY_COINS_MAX)
    streak_bonus = min(streak_after_claim, DAILY_STREAK_BONUS_CAP_DAYS) * DAILY_STREAK_BONUS_PER_DAY
    xp = random.randint(DAILY_XP_MIN, DAILY_XP_MAX)

    milestone = DAILY_MILESTONES.get(streak_after_claim)
    bonus_box = streak_after_claim > 0 and streak_after_claim % DAILY_BOX_STREAK_INTERVAL == 0
    if milestone and milestone.get("box"):
        bonus_box = True

    total_coins = base_coins + streak_bonus + (milestone["coins"] if milestone else 0)

    return {
        "base_coins": base_coins,
        "streak_bonus": streak_bonus,
        "coins": total_coins,
        "xp": xp,
        "bonus_box": bonus_box,
        "milestone": milestone,
    }
