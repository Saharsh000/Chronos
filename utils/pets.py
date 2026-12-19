"""Pet species catalog, evolution chains, Mega Quest definitions, pricing,
and the pet XP/level curve.

Pure and content-only (like `utils/economy.py`'s SHOP_ITEMS or
`utils/xp.py`'s TIERS) - no database access here. Sprites are pulled at
render time from PokeAPI/sprites (no images are stored in this repo):
  - PokeAPI animated Gen 5 sprites for base/mid/final stages
  - PokeAPI high-resolution 2D official artwork for Mega/Primal stages

Pet leveling is completely separate from a user's own study level/XP
(see `utils/xp.py`) - it uses its own linear curve (see
`xp_required_for_level` below) and its own `xp`/`level` columns on the
`user_pets` table (see database.py).
"""
from __future__ import annotations

from functools import lru_cache
from typing import Any, Optional

_POKE_BASE = "https://raw.githubusercontent.com/PokeAPI/sprites/master/sprites/pokemon"

MEGA_LEVEL = 75


def _anim(dex_id: int) -> str:
    return f"{_POKE_BASE}/versions/generation-v/black-white/animated/{dex_id}.gif"


def _mega(form_id: int) -> str:
    """High-resolution 2D official artwork for Mega/Primal forms."""
    return f"{_POKE_BASE}/other/official-artwork/{form_id}.png"


def _stage(name: str, sprite: str, level: int, badge: str) -> dict[str, Any]:
    return {"name": name, "sprite": sprite, "level": level, "badge": badge}


# --------------------------------------------------------------------- #
# Tiers - base price + display color/emoji, used to "color code" shop
# and pet embeds consistently.
# --------------------------------------------------------------------- #
TIER_INFO: dict[str, dict[str, Any]] = {
    "common":    {"label": "Common",    "base_price": 2500,   "color": 0x8895B3, "emoji": "\u26AA"},
    "uncommon":  {"label": "Uncommon",  "base_price": 6000,   "color": 0x34D399, "emoji": "\U0001F7E2"},
    "rare":      {"label": "Rare",      "base_price": 12000,  "color": 0x22D3EE, "emoji": "\U0001F535"},
    "epic":      {"label": "Epic",      "base_price": 25000,  "color": 0xA78BFA, "emoji": "\U0001F7E3"},
    "legendary": {"label": "Legendary", "base_price": 200000, "color": 0xFBBF24, "emoji": "\U0001F7E1"},
    "event":     {"label": "Seasonal Event", "base_price": 0, "color": 0xFF7518, "emoji": "\U0001F383"},
}
TIER_ORDER: list[str] = ["common", "uncommon", "rare", "epic", "legendary"]

BADGE_LABELS = {"base": "Base", "mid": "Stage 2", "final": "Final", "mega": "Mega"}

# --------------------------------------------------------------------- #
# Mega Evolution Quests (unlocked at Level 75)
# --------------------------------------------------------------------- #
MEGA_QUESTS: dict[str, dict[str, Any]] = {
    "x": {
        "choice": "x",
        "quest_type": "deep_focus",
        "target": 120 * 60,  # 2 hours (120m) in one uninterrupted subject session
        "secondary_type": "trivia_correct",
        "secondary_target": 5,  # plus 5 correct JEE Trivia questions
        "label": "Trial of Endurance",
        "short": "2h + 5 Trivia",
        "description": (
            "Complete **2 hours (120m)** in a **single uninterrupted subject session** "
            "(`.start phy`/`chem`/`math`) **AND** answer **5 JEE Trivia questions correctly** (`.trivia`) "
            "\u2014 stopping early or AFK-timing out resets the 2h timer"
        ),
    },
    "y": {
        "choice": "y",
        "quest_type": "trivia_correct",
        "target": 10,
        "secondary_type": None,
        "secondary_target": 0,
        "label": "Trial of Mastery",
        "short": "10 Trivia",
        "description": "Answer **10 JEE Trivia questions correctly** (`.trivia`)",
    },
}

# Single-Mega species (e.g. Diancie, Venusaur, Rayquaza) only have one Mega form,
# so they get one direct Mega Trial instead of an X/Y choice.
SINGLE_MEGA_QUEST: dict[str, Any] = {
    "choice": "single",
    "quest_type": "trivia_correct",
    "target": 10,
    "secondary_type": None,
    "secondary_target": 0,
    "label": "Mega Trial",
    "short": "10 Trivia",
    "description": "Answer **10 JEE Trivia questions correctly** (`.trivia`)",
}

# --------------------------------------------------------------------- #
# Species catalog (real Pokemon names only)
# --------------------------------------------------------------------- #
PETS: dict[str, dict[str, Any]] = {
    # ============ COMMON ============
    "bulbasaur": {"name": "Bulbasaur", "species": "Seed Pokemon", "tier": "common", "stage_type": "three",
        "desc": "Photosynthesizes your desk lamp into motivation.",
        "stages": [
            _stage("Bulbasaur", _anim(1), 1, "base"),
            _stage("Ivysaur", _anim(2), 16, "mid"),
            _stage("Venusaur", _anim(3), 36, "final"),
            _stage("Mega Venusaur", _mega(10033), 75, "mega"),
        ]},
    "squirtle": {"name": "Squirtle", "species": "Tiny Turtle Pokemon", "tier": "common", "stage_type": "three",
        "desc": "Carries your water bottle. Refuses to leave the library until you do.",
        "stages": [
            _stage("Squirtle", _anim(7), 1, "base"),
            _stage("Wartortle", _anim(8), 16, "mid"),
            _stage("Blastoise", _anim(9), 36, "final"),
            _stage("Mega Blastoise", _mega(10036), 75, "mega"),
        ]},
    "weedle": {"name": "Weedle", "species": "Hairy Bug Pokemon", "tier": "common", "stage_type": "three",
        "desc": "Shows up uninvited. Refuses to leave. Somehow useful anyway.",
        "stages": [
            _stage("Weedle", _anim(13), 1, "base"),
            _stage("Kakuna", _anim(14), 16, "mid"),
            _stage("Beedrill", _anim(15), 36, "final"),
            _stage("Mega Beedrill", _mega(10090), 75, "mega"),
        ]},
    "pidgey": {"name": "Pidgey", "species": "Tiny Bird Pokemon", "tier": "common", "stage_type": "three",
        "desc": "Perches on your shoulder. Judges your posture silently.",
        "stages": [
            _stage("Pidgey", _anim(16), 1, "base"),
            _stage("Pidgeotto", _anim(17), 16, "mid"),
            _stage("Pidgeot", _anim(18), 36, "final"),
            _stage("Mega Pidgeot", _mega(10073), 75, "mega"),
        ]},
    "slowpoke": {"name": "Slowpoke", "species": "Dopey Pokemon", "tier": "common", "stage_type": "two",
        "desc": "Takes 5 minutes to realize you asked a question. Still finishes first.",
        "stages": [
            _stage("Slowpoke", _anim(79), 1, "base"),
            _stage("Slowbro", _anim(80), 36, "final"),
            _stage("Mega Slowbro", _mega(10071), 75, "mega"),
        ]},
    "magikarp": {"name": "Magikarp", "species": "Fish Pokemon", "tier": "common", "stage_type": "two",
        "desc": "Useless for 35 levels. Absolute god after 36.",
        "stages": [
            _stage("Magikarp", _anim(129), 1, "base"),
            _stage("Gyarados", _anim(130), 36, "final"),
            _stage("Mega Gyarados", _mega(10041), 75, "mega"),
        ]},
    "houndour": {"name": "Houndour", "species": "Dark Pokemon", "tier": "common", "stage_type": "two",
        "desc": "Follows you to every study block. Breathes fire on distractions.",
        "stages": [
            _stage("Houndour", _anim(228), 1, "base"),
            _stage("Houndoom", _anim(229), 36, "final"),
            _stage("Mega Houndoom", _mega(10048), 75, "mega"),
        ]},

    # ============ UNCOMMON ============
    "abra": {"name": "Abra", "species": "Psi Pokemon", "tier": "uncommon", "stage_type": "three",
        "desc": "Teleports your distractions away. Occasionally teleports your notes too.",
        "stages": [
            _stage("Abra", _anim(63), 1, "base"),
            _stage("Kadabra", _anim(64), 16, "mid"),
            _stage("Alakazam", _anim(65), 36, "final"),
            _stage("Mega Alakazam", _mega(10037), 75, "mega"),
        ]},
    "ralts": {"name": "Ralts", "species": "Feeling Pokemon", "tier": "uncommon", "stage_type": "three",
        "desc": "Senses your emotions. Gently reminds you to drink water.",
        "stages": [
            _stage("Ralts", _anim(280), 1, "base"),
            _stage("Kirlia", _anim(281), 16, "mid"),
            _stage("Gardevoir", _anim(282), 36, "final"),
            _stage("Mega Gardevoir", _mega(10051), 75, "mega"),
        ]},
    "aron": {"name": "Aron", "species": "Iron Armor Pokemon", "tier": "uncommon", "stage_type": "three",
        "desc": "Eats iron filings. Makes an excellent paperweight.",
        "stages": [
            _stage("Aron", _anim(304), 1, "base"),
            _stage("Lairon", _anim(305), 16, "mid"),
            _stage("Aggron", _anim(306), 36, "final"),
            _stage("Mega Aggron", _mega(10053), 75, "mega"),
        ]},
    "electrike": {"name": "Electrike", "species": "Lightning Pokemon", "tier": "uncommon", "stage_type": "two",
        "desc": "Static builds up in its fur. Shocks you awake at 3 AM.",
        "stages": [
            _stage("Electrike", _anim(309), 1, "base"),
            _stage("Manectric", _anim(310), 36, "final"),
            _stage("Mega Manectric", _mega(10055), 75, "mega"),
        ]},
    "carvanha": {"name": "Carvanha", "species": "Savage Pokemon", "tier": "uncommon", "stage_type": "two",
        "desc": "Bites through your procrastination. Literally.",
        "stages": [
            _stage("Carvanha", _anim(318), 1, "base"),
            _stage("Sharpedo", _anim(319), 36, "final"),
            _stage("Mega Sharpedo", _mega(10070), 75, "mega"),
        ]},
    "numel": {"name": "Numel", "species": "Numb Pokemon", "tier": "uncommon", "stage_type": "two",
        "desc": "Stores magma in its hump. Warm study buddy in winter.",
        "stages": [
            _stage("Numel", _anim(322), 1, "base"),
            _stage("Camerupt", _anim(323), 36, "final"),
            _stage("Mega Camerupt", _mega(10087), 75, "mega"),
        ]},
    "swablu": {"name": "Swablu", "species": "Cotton Bird Pokemon", "tier": "uncommon", "stage_type": "two",
        "desc": "Soft, fluffy, and sings you to sleep.",
        "stages": [
            _stage("Swablu", _anim(333), 1, "base"),
            _stage("Altaria", _anim(334), 36, "final"),
            _stage("Mega Altaria", _mega(10067), 75, "mega"),
        ]},
    "shuppet": {"name": "Shuppet", "species": "Puppet Pokemon", "tier": "uncommon", "stage_type": "two",
        "desc": "Feeds on negative thoughts. Thrives during exam season.",
        "stages": [
            _stage("Shuppet", _anim(353), 1, "base"),
            _stage("Banette", _anim(354), 36, "final"),
            _stage("Mega Banette", _mega(10056), 75, "mega"),
        ]},

    # ============ RARE ============
    "bagon": {"name": "Bagon", "species": "Rock Head Pokemon", "tier": "rare", "stage_type": "three",
        "desc": "Dreams of flying. Settles for sitting on your desk and looking determined.",
        "stages": [
            _stage("Bagon", _anim(371), 1, "base"),
            _stage("Shelgon", _anim(372), 16, "mid"),
            _stage("Salamence", _anim(373), 36, "final"),
            _stage("Mega Salamence", _mega(10089), 75, "mega"),
        ]},
    "beldum": {"name": "Beldum", "species": "Iron Ball Pokemon", "tier": "rare", "stage_type": "three",
        "desc": "Hums quietly. Redirects paper clips. Weirdly calming.",
        "stages": [
            _stage("Beldum", _anim(374), 1, "base"),
            _stage("Metang", _anim(375), 16, "mid"),
            _stage("Metagross", _anim(376), 36, "final"),
            _stage("Mega Metagross", _mega(10076), 75, "mega"),
        ]},
    "snorunt": {"name": "Snorunt", "species": "Snow Hat Pokemon", "tier": "rare", "stage_type": "two",
        "desc": "Chills your coffee. Sits quietly in the corner. Ideal.",
        "stages": [
            _stage("Snorunt", _anim(361), 1, "base"),
            _stage("Glalie", _anim(362), 36, "final"),
            _stage("Mega Glalie", _mega(10074), 75, "mega"),
        ]},
    "sableye": {"name": "Sableye", "species": "Darkness Pokemon", "tier": "rare", "stage_type": "two",
        "desc": "Eats gemstones. Steals your highlighters. Offers nothing in return.",
        "stages": [
            _stage("Sableye", _anim(302), 1, "base"),
            _stage("Mega Sableye", _mega(10066), 75, "mega"),
        ]},
    "absol": {"name": "Absol", "species": "Disaster Pokemon", "tier": "rare", "stage_type": "two",
        "desc": "Appears before deadlines. Warns you. You ignore it. It tries again.",
        "stages": [
            _stage("Absol", _anim(359), 1, "base"),
            _stage("Mega Absol", _mega(10057), 75, "mega"),
        ]},
    "buneary": {"name": "Buneary", "species": "Rabbit Pokemon", "tier": "rare", "stage_type": "two",
        "desc": "Ears twitch when you solve a hard problem. Runs on carrots and momentum.",
        "stages": [
            _stage("Buneary", _anim(427), 1, "base"),
            _stage("Lopunny", _anim(428), 36, "final"),
            _stage("Mega Lopunny", _mega(10088), 75, "mega"),
        ]},
    "scyther": {"name": "Scyther", "species": "Mantis Pokemon", "tier": "rare", "stage_type": "two",
        "desc": "Slices through your to-do list. Efficient but scary.",
        "stages": [
            _stage("Scyther", _anim(123), 1, "base"),
            _stage("Scizor", _anim(212), 36, "final"),
            _stage("Mega Scizor", _mega(10046), 75, "mega"),
        ]},
    "heracross": {"name": "Heracross", "species": "Single Horn Pokemon", "tier": "rare", "stage_type": "two",
        "desc": "Lifts heavy textbooks without complaining. Shows off constantly.",
        "stages": [
            _stage("Heracross", _anim(214), 1, "base"),
            _stage("Mega Heracross", _mega(10047), 75, "mega"),
        ]},
    "onix": {"name": "Onix", "species": "Rock Snake Pokemon", "tier": "rare", "stage_type": "two",
        "desc": "Wraps around your desk. Blocks exits. Keeps you studying.",
        "stages": [
            _stage("Onix", _anim(95), 1, "base"),
            _stage("Steelix", _anim(208), 36, "final"),
            _stage("Mega Steelix", _mega(10072), 75, "mega"),
        ]},

    # ============ EPIC ============
    "gastly": {"name": "Gastly", "species": "Gas Pokemon", "tier": "epic", "stage_type": "three",
        "desc": "Haunts your skipped topics. Appears at 2am with a list.",
        "stages": [
            _stage("Gastly", _anim(92), 1, "base"),
            _stage("Haunter", _anim(93), 16, "mid"),
            _stage("Gengar", _anim(94), 36, "final"),
            _stage("Mega Gengar", _mega(10038), 75, "mega"),
        ]},
    "mareep": {"name": "Mareep", "species": "Wool Pokemon", "tier": "epic", "stage_type": "three",
        "desc": "Counts itself when you can't sleep. Very meta.",
        "stages": [
            _stage("Mareep", _anim(179), 1, "base"),
            _stage("Flaaffy", _anim(180), 16, "mid"),
            _stage("Ampharos", _anim(181), 36, "final"),
            _stage("Mega Ampharos", _mega(10045), 75, "mega"),
        ]},
    "larvitar": {"name": "Larvitar", "species": "Rock Skin Pokemon", "tier": "epic", "stage_type": "three",
        "desc": "Eats mountains for breakfast. Still complains about the workload.",
        "stages": [
            _stage("Larvitar", _anim(246), 1, "base"),
            _stage("Pupitar", _anim(247), 16, "mid"),
            _stage("Tyranitar", _anim(248), 36, "final"),
            _stage("Mega Tyranitar", _mega(10049), 75, "mega"),
        ]},
    "riolu": {"name": "Riolu", "species": "Emanation Pokemon", "tier": "epic", "stage_type": "two",
        "desc": "Trains harder than you do. Sets a bad example for work-life balance.",
        "stages": [
            _stage("Riolu", _anim(447), 1, "base"),
            _stage("Lucario", _anim(448), 36, "final"),
            _stage("Mega Lucario", _mega(10059), 75, "mega"),
        ]},
    "gible": {"name": "Gible", "species": "Land Shark Pokemon", "tier": "epic", "stage_type": "three",
        "desc": "Bites everything. Including your pens, your notes, and your resolve.",
        "stages": [
            _stage("Gible", _anim(443), 1, "base"),
            _stage("Gabite", _anim(444), 16, "mid"),
            _stage("Garchomp", _anim(445), 36, "final"),
            _stage("Mega Garchomp", _mega(10058), 75, "mega"),
        ]},
    "torchic": {"name": "Torchic", "species": "Chick Pokemon", "tier": "epic", "stage_type": "three",
        "desc": "Two days old. Already better at organic chemistry than you.",
        "stages": [
            _stage("Torchic", _anim(255), 1, "base"),
            _stage("Combusken", _anim(256), 16, "mid"),
            _stage("Blaziken", _anim(257), 36, "final"),
            _stage("Mega Blaziken", _mega(10050), 75, "mega"),
        ]},
    "treecko": {"name": "Treecko", "species": "Wood Gecko Pokemon", "tier": "epic", "stage_type": "three",
        "desc": "Climbs walls. Sits on your ceiling. Judges you from above.",
        "stages": [
            _stage("Treecko", _anim(252), 1, "base"),
            _stage("Grovyle", _anim(253), 16, "mid"),
            _stage("Sceptile", _anim(254), 36, "final"),
            _stage("Mega Sceptile", _mega(10065), 75, "mega"),
        ]},
    "mudkip": {"name": "Mudkip", "species": "Mud Fish Pokemon", "tier": "epic", "stage_type": "three",
        "desc": "Thrives in chaos. Feels nothing during exam week.",
        "stages": [
            _stage("Mudkip", _anim(258), 1, "base"),
            _stage("Marshtomp", _anim(259), 16, "mid"),
            _stage("Swampert", _anim(260), 36, "final"),
            _stage("Mega Swampert", _mega(10064), 75, "mega"),
        ]},

    # ============ LEGENDARY TRIO 1 - KANTO BIRDS ============
    "articuno": {"name": "Articuno", "species": "Legendary Bird", "tier": "legendary", "stage_type": "single",
        "desc": "Kanto Bird Trio. Cools the air around your desk. Excellent for hot days.",
        "stages": [_stage("Articuno", _anim(144), 1, "base")]},
    "zapdos": {"name": "Zapdos", "species": "Legendary Bird", "tier": "legendary", "stage_type": "single",
        "desc": "Kanto Bird Trio. Static crackles when you procrastinate.",
        "stages": [_stage("Zapdos", _anim(145), 1, "base")]},
    "moltres": {"name": "Moltres", "species": "Legendary Bird", "tier": "legendary", "stage_type": "single",
        "desc": "Kanto Bird Trio. Lights your fireplace. Warms your ambition.",
        "stages": [_stage("Moltres", _anim(146), 1, "base")]},

    # ============ LEGENDARY TRIO 2 - JOHTO BEASTS ============
    "raikou": {"name": "Raikou", "species": "Legendary Beast", "tier": "legendary", "stage_type": "single",
        "desc": "Johto Beast Trio. Runs across the clouds. Faster than your deadline.",
        "stages": [_stage("Raikou", _anim(243), 1, "base")]},
    "entei": {"name": "Entei", "species": "Legendary Beast", "tier": "legendary", "stage_type": "single",
        "desc": "Johto Beast Trio. Burns everything it touches - including your excuses.",
        "stages": [_stage("Entei", _anim(244), 1, "base")]},
    "suicune": {"name": "Suicune", "species": "Legendary Beast", "tier": "legendary", "stage_type": "single",
        "desc": "Johto Beast Trio. Purifies polluted water. Also purifies bad vibes.",
        "stages": [_stage("Suicune", _anim(245), 1, "base")]},

    # ============ LEGENDARY TRIO 3 - HOENN WEATHER ============
    "kyogre": {"name": "Kyogre", "species": "Legendary Sea", "tier": "legendary", "stage_type": "single",
        "desc": "Hoenn Weather Trio. Brings rain. Fills your water bottle automatically.",
        "stages": [
            _stage("Kyogre", _anim(382), 1, "base"),
            _stage("Primal Kyogre", _mega(10077), 75, "mega"),
        ]},
    "groudon": {"name": "Groudon", "species": "Legendary Land", "tier": "legendary", "stage_type": "single",
        "desc": "Hoenn Weather Trio. Raises continents. Also raises your GPA.",
        "stages": [
            _stage("Groudon", _anim(383), 1, "base"),
            _stage("Primal Groudon", _mega(10078), 75, "mega"),
        ]},
    "rayquaza": {"name": "Rayquaza", "species": "Legendary Sky", "tier": "legendary", "stage_type": "single",
        "desc": "Hoenn Weather Trio. Lives in the ozone layer. Drops by to check on you.",
        "stages": [
            _stage("Rayquaza", _anim(384), 1, "base"),
            _stage("Mega Rayquaza", _mega(10079), 75, "mega"),
        ]},

    # ============ EXTRA LEGENDARIES ============
    "mewtwo": {"name": "Mewtwo", "species": "Legendary Psychic", "tier": "legendary", "stage_type": "single",
        "desc": "Created in a lab. Has two megas. Still can't figure out your sleep schedule.",
        "stages": [
            _stage("Mewtwo", _anim(150), 1, "base"),
            _stage("Mega Mewtwo X", _mega(10043), 75, "mega"),
            _stage("Mega Mewtwo Y", _mega(10044), 75, "mega"),
        ]},
    "diancie": {"name": "Diancie", "species": "Mythical Rock", "tier": "legendary", "stage_type": "single",
        "desc": "A mutated Carbink. Shoots diamonds. Funds your study snacks.",
        "stages": [
            _stage("Diancie", _anim(719), 1, "base"),
            _stage("Mega Diancie", _mega(10075), 75, "mega"),
        ]},
    "charmander": {"name": "Charmander", "species": "Legendary Dragon", "tier": "legendary", "stage_type": "three",
        "desc": "Guards your study desk. Breathes fire on distractions. Loyal to the end.",
        "stages": [
            _stage("Charmander", _anim(4), 1, "base"),
            _stage("Charmeleon", _anim(5), 16, "mid"),
            _stage("Charizard", _anim(6), 36, "final"),
            _stage("Mega Charizard X", _mega(10034), 75, "mega"),
            _stage("Mega Charizard Y", _mega(10035), 75, "mega"),
        ]},

    # ============ SEASONAL EVENT EXCLUSIVE ============
    "pumpkaboo": {"name": "Pumpkaboo", "species": "Pumpkin Pokemon", "tier": "event", "stage_type": "two",
        "exclusive": True,
        "desc": "Carries wandering spirits. Grows warmer and brighter the more you study.",
        "stages": [
            _stage("Pumpkaboo", "https://raw.githubusercontent.com/PokeAPI/sprites/master/sprites/pokemon/other/showdown/710.gif", 1, "base"),
            _stage("Gourgeist", "https://raw.githubusercontent.com/PokeAPI/sprites/master/sprites/pokemon/other/showdown/711.gif", 36, "final"),
        ]},
}

PETS_BY_TIER: dict[str, list[str]] = {
    tier: [sid for sid, p in PETS.items() if p["tier"] == tier] for tier in TIER_ORDER
}


def pet_cost(species_id: str) -> int:
    """Coin price to unlock a species - legendaries are a flat 50,000;
    everything else scales off its tier's base price depending on how
    long its evolution line is."""
    pet = PETS[species_id]
    if pet["tier"] == "event" or pet.get("exclusive"):
        return 0
    if pet["tier"] == "legendary":
        return 50000
    base = TIER_INFO[pet["tier"]]["base_price"]
    if pet["stage_type"] == "three":
        return base * 2
    return round(base * 1.5)


def mega_stages(species_id: str) -> list[dict[str, Any]]:
    """All Mega/Primal stages defined for `species_id`."""
    return [s for s in PETS[species_id]["stages"] if s["badge"] == "mega"]


def has_mega(species_id: str) -> bool:
    return bool(mega_stages(species_id))


def has_dual_mega(species_id: str) -> bool:
    return len(mega_stages(species_id)) > 1


def mega_target_for_choice(species_id: str, choice: str) -> Optional[dict[str, Any]]:
    """Return the Mega stage dict unlocked by quest `choice` ('x' or 'y').
    Dual-Mega species map 'x' -> index 0 (Mega X) and 'y' -> index 1
    (Mega Y); single-Mega species map both choices to their sole Mega
    form."""
    megas = mega_stages(species_id)
    if not megas:
        return None
    if len(megas) == 1:
        return megas[0]
    return megas[0] if choice == "x" else megas[1]


def stage_by_name(species_id: str, stage_name: str) -> Optional[dict[str, Any]]:
    for s in PETS[species_id]["stages"]:
        if s["name"] == stage_name:
            return s
    return None


def stage_for_level(
    species_id: str, level: int, mega_form: Optional[str] = None
) -> dict[str, Any]:
    """The evolution stage a pet displays as at a given level.

    Mega stages NEVER unlock from level alone: the pet stays at its
    highest non-Mega stage until its Level 75 Mega Quest is completed
    and `mega_form` is recorded on the pet's database row.
    """
    pet = PETS[species_id]
    stage = pet["stages"][0]
    for s in pet["stages"]:
        if s["badge"] == "mega":
            continue
        if level >= s["level"]:
            stage = s
    if mega_form and level >= MEGA_LEVEL:
        mega = stage_by_name(species_id, mega_form)
        if mega is not None:
            return mega
    return stage


def pre_mega_stage(species_id: str, level: int) -> dict[str, Any]:
    """The highest non-Mega stage reached at `level`."""
    return stage_for_level(species_id, level, mega_form=None)


def next_stage(
    species_id: str, level: int, mega_form: Optional[str] = None
) -> Optional[dict[str, Any]]:
    """The next not-yet-reached evolution stage, or None if already at
    the final/Mega stage."""
    current = stage_for_level(species_id, level, mega_form=mega_form)
    if current["badge"] == "mega":
        return None
    for s in PETS[species_id]["stages"]:
        if s["badge"] != "mega" and s["level"] > level:
            return s
    megas = mega_stages(species_id)
    if megas:
        return megas[0]
    return None


def format_evolution_chain(species_id: str) -> str:
    """Compact evolution chain for `.petshop <tier>`."""
    stages = PETS[species_id]["stages"]
    normal = [s["name"] for s in stages if s["badge"] != "mega"]
    megas = [s["name"] for s in stages if s["badge"] == "mega"]
    parts = list(normal)
    if len(megas) == 1:
        label = "Primal" if megas[0].lower().startswith("primal") else "Mega"
        parts.append(f"{label} (Lv. {MEGA_LEVEL})")
    elif len(megas) >= 2:
        parts.append(f"Mega X/Y (Lv. {MEGA_LEVEL})")
    if len(parts) == 1:
        return "Single stage"
    return " \u2192 ".join(parts[1:] if len(parts) > 2 else parts)


def resolve_species(text: str) -> Optional[str]:
    """Match user-typed text to a species id: the id itself, its real
    base name, or any of its evolution-stage names."""
    key = text.strip().lower().replace(" ", "_").replace("-", "_")
    if key in PETS:
        return key
    needle = text.strip().lower()
    for sid, p in PETS.items():
        if p["name"].lower() == needle:
            return sid
    for sid, p in PETS.items():
        if any(s["name"].lower() == needle for s in p["stages"]):
            return sid
    return None


# --------------------------------------------------------------------- #
# Pet XP/level curve - per project spec: leveling a pet from `level` to
# `level + 1` costs `30 + 10 * (level - 1)` XP. Kept as its own curve,
# fully independent of a user's own study level (utils/xp.py).
# --------------------------------------------------------------------- #
def xp_required_for_level(level: int) -> int:
    level = max(1, level)
    return 30 + 10 * (level - 1)


@lru_cache(maxsize=None)
def total_xp_for_level(level: int) -> int:
    """Cumulative XP required to *reach* `level`, starting from 0 at level 1."""
    if level <= 1:
        return 0
    return total_xp_for_level(level - 1) + xp_required_for_level(level - 1)


_MAX_LEVEL_LOOKUP = 500


def level_from_xp(xp: int) -> int:
    level = 1
    while level < _MAX_LEVEL_LOOKUP and total_xp_for_level(level + 1) <= xp:
        level += 1
    return level


def xp_progress(xp: int) -> tuple[int, int, int]:
    """Return (xp_into_current_level, xp_needed_for_next_level, level)."""
    level = level_from_xp(xp)
    floor = total_xp_for_level(level)
    ceiling = total_xp_for_level(level + 1)
    return xp - floor, ceiling - floor, level
