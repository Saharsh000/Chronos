"""Pet system: `.petshop` / `.buypet` / `.pets` / `.pet` / `.equip` /
`.megaquest`, and pet food: `.foodshop` / `.buyfood` / `.feed` /
`.sellfood`.

Pets are a one-time-per-species unlock (like the coin shop's titles -
see cogs/economy.py) bought with the same shared coin balance,
requiring `config.PET_UNLOCK_LEVEL`. Whichever pet you `.equip` is the
one that passively earns XP while you study (see credit_progress in
database.py) and the one `.feed` feeds. See utils/pets.py and
utils/food.py for the full catalogs.
"""
from __future__ import annotations

import asyncio
import io
import logging
from typing import Any, Optional

import discord
from discord.ext import commands

import config
from utils import embeds
from utils import emojis
from utils import food as food_catalog
from utils import pets as pet_catalog
from utils.mega_ui import (
    MegaQuestButton,
    build_mega_prompt_embed,
    build_mega_prompt_view,
    format_mega_progress,
)
from utils.stats_card import render_food_shop_card_sync
from utils.views import ChronosView, ShopPaginator
from utils.xp import progress_bar

log = logging.getLogger("pets")

# Items per shop / collection page — 4 keeps sprites visible without towering walls of embeds.
PETS_PER_PAGE = 4
OWNED_PETS_PER_PAGE = 4
FOODS_PER_PAGE = 8


def count_pet_shop_pages(tier: str) -> int:
    total = len(pet_catalog.PETS_BY_TIER.get(tier, []))
    return max(1, -(-total // PETS_PER_PAGE))


def count_food_shop_pages(tier: str) -> int:
    total = len(food_catalog.FOODS_BY_TIER.get(tier, []))
    return max(1, -(-total // FOODS_PER_PAGE))


def build_pet_shop_page(
    tier: str, page: int, owned_ids: set[str], prefix: str, coins: int, level: int,
) -> list[discord.Embed]:
    """Header embed + 4 compact sprite cards per shop page."""
    info = pet_catalog.TIER_INFO[tier]
    species_ids = pet_catalog.PETS_BY_TIER[tier]
    total_pages = count_pet_shop_pages(tier)
    page = max(0, min(page, total_pages - 1))
    window = species_ids[page * PETS_PER_PAGE:(page + 1) * PETS_PER_PAGE]

    owned_here = sum(1 for sid in species_ids if sid in owned_ids)
    gate = "" if level >= config.PET_UNLOCK_LEVEL else (
        f" \u00B7 \u26A0\uFE0F Need **Lv. {config.PET_UNLOCK_LEVEL}** to buy"
    )
    header = embeds.base_embed(
        title=f"{info['emoji']} Pet Shop \u2014 {info['label']} ({owned_here}/{len(species_ids)})",
        description=f"\U0001FA99 **{coins:,}** \u00B7 `{prefix}buypet <name>` \u00B7 \u2B50 owned{gate}",
        color=info["color"],
    )
    embeds.set_footer(header, f"Page {page + 1}/{total_pages}", f"{prefix}buypet <name>")

    cards = [header]
    for species_id in window:
        species = pet_catalog.PETS[species_id]
        price = pet_catalog.pet_cost(species_id)
        chain = pet_catalog.format_evolution_chain(species_id)
        owned = species_id in owned_ids
        affordable = coins >= price
        mark = " \u2B50" if owned else ("" if affordable else " \U0001F512")
        cards.append(embeds.card_embed(
            title=f"{species['name']} \u2014 {price:,} \U0001FA99{mark}",
            description=chain,
            color=info["color"] if (owned or affordable) else embeds.COLOR_MUTED,
            thumbnail=species["stages"][0]["sprite"],
        ))
    return cards


def build_food_shop_page(
    tier: str, page: int, prefix: str, coins: int, owned: dict[str, int],
) -> list[discord.Embed]:
    """Header embed + one card per food for a single shop page."""
    info = food_catalog.FOOD_TIER_INFO[tier]
    food_ids = food_catalog.FOODS_BY_TIER[tier]
    total_pages = count_food_shop_pages(tier)
    page = max(0, min(page, total_pages - 1))
    window = food_ids[page * FOODS_PER_PAGE:(page + 1) * FOODS_PER_PAGE]

    header = embeds.base_embed(
        title=f"{info['emoji']} Food Shop \u2014 {info['label']}",
        description=(
            f"\U0001FA99 **{coins:,}** Chronocoins\n"
            f"Buy with `{prefix}buyfood <name> [qty]` \u00B7 feed with `{prefix}feed <name> [qty]`"
        ),
        color=info["color"],
    )
    embeds.set_footer(header, f"Page {page + 1}/{total_pages}", f"{prefix}buyfood <name> [quantity]")

    cards = [header]
    for food_id in window:
        f = food_catalog.FOODS[food_id]
        have = owned.get(food_id, 0)
        have_text = f" \u00B7 you have **{have}**" if have else ""
        affordable = coins >= f["cost"]
        cards.append(embeds.card_embed(
            title=f"{f['name']} \u2014 {f['cost']:,} Chronocoins",
            description=f"+{f['xp']:,} pet XP{have_text}",
            color=info["color"] if affordable else embeds.COLOR_MUTED,
            thumbnail=f["sprite"],
        ))
    return cards


def _pet_embed_color(species_id: str) -> int:
    return pet_catalog.TIER_INFO[pet_catalog.PETS[species_id]["tier"]]["color"]


def _pet_line(species_id: str, pet_row: dict) -> str:
    species = pet_catalog.PETS[species_id]
    tier = pet_catalog.TIER_INFO[species["tier"]]
    stage = pet_catalog.stage_for_level(
        species_id, pet_row["level"], mega_form=pet_row.get("mega_form")
    )
    star = "\u2B50 " if pet_row["equipped"] else ""
    quest_ready = (
        " \u2728"
        if pet_row["level"] >= pet_catalog.MEGA_LEVEL
        and pet_catalog.has_mega(species_id)
        and not pet_row.get("mega_form")
        else ""
    )
    return f"{star}{tier['emoji']} **{stage['name']}** \u2014 Lv. {pet_row['level']}{quest_ready}"


class OwnedPetsView(ChronosView):
    """Compact sprite-card paginator for `.pets` (4 pets per page)."""

    def __init__(self, author_id: int, pages: list[list[discord.Embed]]) -> None:
        super().__init__(author_id)
        self.pages = pages
        self.page = 0
        self._sync()

    def _sync(self) -> None:
        self.prev_button.disabled = self.page <= 0
        self.next_button.disabled = self.page >= len(self.pages) - 1
        self.page_label.label = f"Page {self.page + 1}/{len(self.pages)}"

    async def _turn(self, interaction: discord.Interaction, delta: int) -> None:
        self.page = max(0, min(len(self.pages) - 1, self.page + delta))
        self._sync()
        await interaction.response.edit_message(embeds=self.pages[self.page], view=self)

    @discord.ui.button(emoji="\u25C0\uFE0F", style=discord.ButtonStyle.secondary)
    async def prev_button(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._turn(interaction, -1)

    @discord.ui.button(label="Page 1/1", style=discord.ButtonStyle.secondary, disabled=True)
    async def page_label(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        pass

    @discord.ui.button(emoji="\u25B6\uFE0F", style=discord.ButtonStyle.secondary)
    async def next_button(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._turn(interaction, 1)


class FoodShopView(discord.ui.View):
    """Interactive visual shop view for browsing and purchasing pet food."""

    def __init__(
        self,
        bot: commands.Bot,
        ctx: commands.Context,
        tier: str = "snack",
        page: int = 0,
        user_coins: int = 0,
        owned_food: Optional[dict[str, int]] = None,
        per_page: int = 6,
    ) -> None:
        super().__init__(timeout=180)
        self.bot = bot
        self.ctx = ctx
        self.tier = tier.lower()
        self.page = page
        self.user_coins = user_coins
        self.owned_food = owned_food or {}
        self.per_page = per_page
        self.message: Optional[discord.Message] = None
        self._update_components()

    @property
    def tier_food_ids(self) -> list[str]:
        return food_catalog.FOODS_BY_TIER.get(self.tier, [])

    @property
    def total_pages(self) -> int:
        return max(1, (len(self.tier_food_ids) + self.per_page - 1) // self.per_page)

    def _update_components(self) -> None:
        self.clear_items()

        # Row 0: Tier Select Dropdown
        tier_select = discord.ui.Select(
            placeholder="Select Food Tier...",
            min_values=1,
            max_values=1,
            row=0,
            options=[
                discord.SelectOption(
                    label="Snack Tier (40 - 65 Pet XP)",
                    value="snack",
                    description="Everyday snacks (100 - 150 coins)",
                    emoji="🍪",
                    default=(self.tier == "snack"),
                ),
                discord.SelectOption(
                    label="Meal Tier (200 - 260 Pet XP)",
                    value="meal",
                    description="Hearty dishes & meals (450 - 570 coins)",
                    emoji="🍛",
                    default=(self.tier == "meal"),
                ),
                discord.SelectOption(
                    label="Feast Tier (800 - 1,000 Pet XP)",
                    value="feast",
                    description="Massive feasts for rapid leveling (1,600 - 2,000 coins)",
                    emoji="🍗",
                    default=(self.tier == "feast"),
                ),
                discord.SelectOption(
                    label="Golden Tier (3,000 - 4,000 Pet XP)",
                    value="golden",
                    description="Mythic royal delicacies (5,500 - 7,000 coins)",
                    emoji="✨",
                    default=(self.tier == "golden"),
                ),
            ],
        )
        tier_select.callback = self._tier_select_callback
        self.add_item(tier_select)

        # Rows 1 & 2: Quick buy buttons for items on current page (up to 3 per row)
        start_idx = self.page * self.per_page
        page_ids = self.tier_food_ids[start_idx : start_idx + self.per_page]

        for i, fid in enumerate(page_ids):
            row = 1 if i < 3 else 2
            food = food_catalog.FOODS[fid]
            short_name = food["name"]
            if len(short_name) > 13:
                short_name = short_name[:11] + ".."

            t_emoji = food_catalog.FOOD_TIER_INFO[food["tier"]]["emoji"]
            btn = discord.ui.Button(
                emoji=t_emoji,
                label=f"Buy {short_name}",
                style=discord.ButtonStyle.secondary,
                row=row,
            )
            btn.callback = self._create_buy_callback(fid, food)
            self.add_item(btn)

        # Row 3: Pagination buttons
        if self.total_pages > 1:
            btn_first = discord.ui.Button(
                emoji="⏮️",
                style=discord.ButtonStyle.secondary,
                disabled=(self.page == 0),
                row=3,
            )
            btn_first.callback = self._first_callback
            self.add_item(btn_first)

            btn_prev = discord.ui.Button(
                emoji="◀️",
                label="Prev",
                style=discord.ButtonStyle.primary,
                disabled=(self.page == 0),
                row=3,
            )
            btn_prev.callback = self._prev_callback
            self.add_item(btn_prev)

            btn_page = discord.ui.Button(
                label=f"Page {self.page + 1} / {self.total_pages}",
                style=discord.ButtonStyle.secondary,
                disabled=True,
                row=3,
            )
            self.add_item(btn_page)

            btn_next = discord.ui.Button(
                emoji="▶️",
                label="Next",
                style=discord.ButtonStyle.primary,
                disabled=(self.page >= self.total_pages - 1),
                row=3,
            )
            btn_next.callback = self._next_callback
            self.add_item(btn_next)

            btn_last = discord.ui.Button(
                emoji="⏭️",
                style=discord.ButtonStyle.secondary,
                disabled=(self.page >= self.total_pages - 1),
                row=3,
            )
            btn_last.callback = self._last_callback
            self.add_item(btn_last)

    def _create_buy_callback(self, fid: str, food: dict[str, Any]):
        async def callback(interaction: discord.Interaction) -> None:
            await self._buy_food_callback(interaction, fid, food)
        return callback

    async def _tier_select_callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message("Only the command caller can switch tiers.", ephemeral=True)
            return
        select = interaction.data["values"][0]
        self.tier = select
        self.page = 0
        await interaction.response.defer()
        await self._render_page()

    async def _first_callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message("Only the command caller can use pagination.", ephemeral=True)
            return
        await interaction.response.defer()
        self.page = 0
        await self._render_page()

    async def _prev_callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message("Only the command caller can use pagination.", ephemeral=True)
            return
        await interaction.response.defer()
        if self.page > 0:
            self.page -= 1
        await self._render_page()

    async def _next_callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message("Only the command caller can use pagination.", ephemeral=True)
            return
        await interaction.response.defer()
        if self.page < self.total_pages - 1:
            self.page += 1
        await self._render_page()

    async def _last_callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message("Only the command caller can use pagination.", ephemeral=True)
            return
        await interaction.response.defer()
        self.page = self.total_pages - 1
        await self._render_page()

    async def _buy_food_callback(self, interaction: discord.Interaction, fid: str, food: dict[str, Any]) -> None:
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message(f"Use `{self.ctx.prefix}foodshop` to open your own food bakery!", ephemeral=True)
            return

        result = await self.bot.db.buy_food(interaction.user.id, self.ctx.guild.id, fid, qty=1)
        if not result["success"]:
            reasons = {
                "not_found": "That food doesn't exist.",
                "insufficient_funds": f"❌ You don't have enough Chronocoins! You have **{self.user_coins:,}**, but this costs **{food['cost']:,}**.",
            }
            await interaction.response.send_message(reasons.get(result.get("reason"), "Purchase failed."), ephemeral=True)
            return

        self.user_coins = max(0, self.user_coins - food["cost"])
        self.owned_food[fid] = self.owned_food.get(fid, 0) + 1

        await interaction.response.defer()
        await self._render_page()

        await interaction.followup.send(
            f"✅ Purchased 1x **{food['name']}** for **{food['cost']:,} Chronocoins**!\n"
            f"🍖 Feed it to your active pet with `{self.ctx.prefix}feed {fid}` (+{food['xp']:,} Pet XP)\n"
            f"🪙 **New Balance:** `{self.user_coins:,}` Chronocoins",
            ephemeral=True,
        )

        newly = await self.bot.db.check_achievements(self.ctx.author.id, self.ctx.guild.id)
        if newly:
            await self.ctx.send(embed=embeds.achievement_unlock_embed(self.ctx.author, newly))

    async def _render_page(self) -> None:
        self._update_components()
        loop = asyncio.get_running_loop()
        card_bytes = await loop.run_in_executor(
            None,
            render_food_shop_card_sync,
            self.tier,
            self.user_coins,
            self.owned_food,
            self.page,
            self.per_page,
        )
        coin_e = emojis.coin(self.ctx.guild)
        tier_info = food_catalog.FOOD_TIER_INFO[self.tier]
        embed = embeds.base_embed(
            title=f"🏪 Chronos Pet Bakery — {tier_info['emoji']} {tier_info['label']} Tier",
            description=(
                f"{coin_e} **{self.user_coins:,} Chronocoins available**\n"
                f"Use the menu to switch food tiers or click buttons below to purchase!"
            ),
            color=tier_info["color"],
        )
        embeds.set_footer(
            embed,
            f"Tier: {tier_info['label']} • Page {self.page + 1}/{self.total_pages} • {self.ctx.prefix}feed <food> [qty]"
        )
        file = discord.File(io.BytesIO(card_bytes), filename="foodshop.png")
        embed.set_image(url="attachment://foodshop.png")
        if self.message:
            await self.message.edit(embed=embed, attachments=[file], view=self)

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except Exception:
                pass


class Pets(commands.Cog, name="Pets"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.db = bot.db
        self._mega_prompts_dispatched = False

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(MegaQuestButton)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if self._mega_prompts_dispatched:
            return
        self._mega_prompts_dispatched = True
        await self._dispatch_pending_mega_prompts()

    async def _dispatch_pending_mega_prompts(self) -> None:
        """Send Mega Quest prompts on startup for any Level 75+ Mega-capable
        pets that have not yet been prompted (including pre-update Megas
        reverted by database migration)."""
        pending = await self.db.get_unprompted_mega_pets()
        if not pending:
            return
        log.info(f"Dispatching {len(pending)} pending Mega Evolution quest prompt(s)...")
        for row in pending:
            guild = self.bot.get_guild(row["guild_id"])
            if guild is None:
                continue
            member = guild.get_member(row["user_id"])
            if member is None:
                continue

            species_id = row["species_id"]
            quest = await self.db.ensure_mega_quest(row["user_id"], row["guild_id"], species_id)
            embed = build_mega_prompt_embed(
                species_id,
                row["level"],
                quest=quest,
                prefix=config.PREFIX,
                is_rework=True,
            )
            view = build_mega_prompt_view(row["user_id"], row["guild_id"], species_id)

            guild_config = await self.db.get_guild_config(guild.id)
            channel_id = guild_config.get("checkin_channel_id")
            channel = self.bot.get_channel(channel_id) if channel_id else None

            sent = False
            if channel is not None:
                try:
                    await channel.send(content=member.mention, embed=embed, view=view)
                    sent = True
                except discord.HTTPException:
                    pass
            if not sent:
                try:
                    await member.send(embed=embed, view=view)
                    sent = True
                except discord.HTTPException:
                    pass

            if sent:
                await self.db.mark_mega_prompt_sent(row["user_id"], row["guild_id"], species_id)
                log.info(f"MEGA PROMPT   | sent startup prompt for '{species_id}' to {member} in guild {guild.id}")
            await asyncio.sleep(0.25)

    async def _announce_achievements(self, ctx: commands.Context) -> None:
        newly = await self.db.check_achievements(ctx.author.id, ctx.guild.id)
        if newly:
            await ctx.send(embed=embeds.achievement_unlock_embed(ctx.author, newly))

    async def _resolve_owned(self, ctx: commands.Context, text: str) -> Optional[dict]:
        """Match typed text against the caller's owned pets by species id
        or any real stage name (e.g. Charmander, Charizard, Mega Charizard X)."""
        species_id = pet_catalog.resolve_species(text)
        if not species_id:
            return None
        return await self.db.get_pet(ctx.author.id, ctx.guild.id, species_id)

    # ------------------------------------------------------------------ #
    # .petshop
    # ------------------------------------------------------------------ #
    @commands.command(name="petshop", aliases=["pshop"])
    @commands.guild_only()
    async def petshop_cmd(self, ctx: commands.Context, tier: Optional[str] = None) -> None:
        """Browse buyable pets in an interactive, paginated menu.

        `.petshop` opens at the Common tier; `.petshop <tier>` jumps
        straight to that tier. Use the dropdown to switch tiers and the
        arrows to page through them.
        """
        tier_key = "common"
        if tier is not None:
            candidate = tier.strip().lower()
            if candidate not in pet_catalog.TIER_INFO:
                await ctx.send(embed=embeds.error_embed(
                    f"Unknown tier `{tier}`. Try one of: {', '.join(pet_catalog.TIER_ORDER)}."
                ))
                return
            tier_key = candidate

        owned_ids = {p["species_id"] for p in await self.db.get_owned_pets(ctx.author.id, ctx.guild.id)}
        currency = await self.db.get_or_create_currency(ctx.author.id, ctx.guild.id)
        stats = await self.db.get_or_create_user_stats(ctx.author.id, ctx.guild.id)

        def build(tier_name: str, page: int) -> list[discord.Embed]:
            return build_pet_shop_page(
                tier_name, page, owned_ids, ctx.prefix,
                coins=currency["coins"], level=stats["level"],
            )

        view = ShopPaginator(
            author_id=ctx.author.id,
            tiers=[
                (key, pet_catalog.TIER_INFO[key]["label"], pet_catalog.TIER_INFO[key]["emoji"])
                for key in pet_catalog.TIER_ORDER
            ],
            initial_tier=tier_key,
            build_page=build,
            count_pages=count_pet_shop_pages,
        )
        view.message = await ctx.send(embeds=view.embeds(), view=view)

    # ------------------------------------------------------------------ #
    # .buypet
    # ------------------------------------------------------------------ #
    @commands.command(name="buypet")
    @commands.guild_only()
    async def buypet_cmd(self, ctx: commands.Context, *, name: str) -> None:
        """Buy (permanently unlock) a pet species from `.petshop`."""
        species_id = pet_catalog.resolve_species(name)
        if species_id is None:
            await ctx.send(embed=embeds.error_embed(
                f"Couldn't find that pet. Check `{ctx.prefix}petshop <tier>` for names."
            ))
            return

        result = await self.db.buy_pet(ctx.author.id, ctx.guild.id, species_id)
        if not result["success"]:
            reasons = {
                "already_owned": "You already own that pet.",
                "not_found": "That pet doesn't exist.",
                "level_too_low": f"You need to be Level {config.PET_UNLOCK_LEVEL}+ to buy a pet.",
                "insufficient_funds": "You don't have enough Chronocoins for that.",
            }
            await ctx.send(embed=embeds.error_embed(reasons.get(result["reason"], "Purchase failed.")))
            return

        species = pet_catalog.PETS[species_id]
        note = f"\nEquipped automatically since it's your first pet!" if result["auto_equipped"] else (
            f"\nEquip it with `{ctx.prefix}equip {species['name']}`."
        )
        log.info(
            f"PET BUY       | {ctx.author} ({ctx.author.id}) bought '{species_id}' "
            f"in guild {ctx.guild.id} for {result['price']}"
        )
        embed = embeds.success_embed(
            "Pet unlocked!",
            f"You got **{species['name']}** ({species['species']}) for **{result['price']:,} Chronocoins**.{note}",
        )
        embed.color = _pet_embed_color(species_id)
        embed.set_thumbnail(url=species["stages"][0]["sprite"])
        await ctx.send(embed=embed)
        await self._announce_achievements(ctx)

    # ------------------------------------------------------------------ #
    # .pets
    # ------------------------------------------------------------------ #
    @commands.command(name="pets")
    @commands.guild_only()
    async def pets_cmd(self, ctx: commands.Context, member: Optional[discord.Member] = None) -> None:
        """See your (or someone else's) owned pets."""
        target = member or ctx.author
        owned = await self.db.get_owned_pets(target.id, ctx.guild.id)

        if not owned:
            embed = embeds.base_embed(
                title=f"\U0001F43E {target.display_name}'s Pets",
                description=f"No pets yet - check out `{ctx.prefix}petshop`.",
                color=embeds.COLOR_PETS,
            )
            embed.set_thumbnail(url=target.display_avatar.url)
            await ctx.send(embed=embed)
            return

        owned_sorted = sorted(owned, key=lambda r: (not r["equipped"], -r["level"], r["acquired_at"]))
        chunks = [
            owned_sorted[i : i + OWNED_PETS_PER_PAGE]
            for i in range(0, len(owned_sorted), OWNED_PETS_PER_PAGE)
        ]
        has_pending_mega = any(
            r["level"] >= pet_catalog.MEGA_LEVEL
            and pet_catalog.has_mega(r["species_id"])
            and not r.get("mega_form")
            for r in owned_sorted
        )
        pages: list[list[discord.Embed]] = []
        for idx, chunk in enumerate(chunks, start=1):
            mega_tip = f" \u2022 \u2728 `{ctx.prefix}megaquest`" if has_pending_mega else ""
            header = embeds.base_embed(
                title=f"\U0001F43E {target.display_name}'s Pets ({len(owned_sorted)})",
                description=f"`{ctx.prefix}pet <name>` \u2022 `{ctx.prefix}equip <name>`{mega_tip}",
                color=embeds.COLOR_PETS,
            )
            if len(chunks) > 1:
                embeds.set_footer(header, f"Page {idx}/{len(chunks)}")

            cards = [header]
            for row in chunk:
                species_id = row["species_id"]
                species = pet_catalog.PETS[species_id]
                tier = pet_catalog.TIER_INFO[species["tier"]]
                stage = pet_catalog.stage_for_level(
                    species_id, row["level"], mega_form=row.get("mega_form")
                )
                star = "\u2B50 " if row["equipped"] else ""
                quest_mark = (
                    " \u2728"
                    if row["level"] >= pet_catalog.MEGA_LEVEL
                    and pet_catalog.has_mega(species_id)
                    and not row.get("mega_form")
                    else ""
                )
                cards.append(embeds.card_embed(
                    title=f"{star}{tier['emoji']} {stage['name']} \u2014 Lv. {row['level']}{quest_mark}",
                    description=f"{pet_catalog.BADGE_LABELS[stage['badge']]} \u00B7 {species['species']}",
                    color=tier["color"],
                    thumbnail=stage["sprite"],
                ))
            pages.append(cards)

        if len(pages) == 1:
            await ctx.send(embeds=pages[0])
        else:
            view = OwnedPetsView(ctx.author.id, pages)
            view.message = await ctx.send(embeds=pages[0], view=view)

    # ------------------------------------------------------------------ #
    # .pet
    # ------------------------------------------------------------------ #
    @commands.command(name="pet")
    @commands.guild_only()
    async def pet_cmd(self, ctx: commands.Context, *, name: Optional[str] = None) -> None:
        """View one pet's stats in detail. Defaults to your equipped pet."""
        if name is None:
            row = await self.db.get_equipped_pet(ctx.author.id, ctx.guild.id)
            if row is None:
                await ctx.send(embed=embeds.error_embed(
                    f"You don't have a pet equipped. `{ctx.prefix}pets` to see what you own, "
                    f"or `{ctx.prefix}petshop` to get one."
                ))
                return
        else:
            row = await self._resolve_owned(ctx, name)
            if row is None:
                await ctx.send(embed=embeds.error_embed(f"You don't own a pet called `{name}`."))
                return

        species_id = row["species_id"]
        species = pet_catalog.PETS[species_id]
        tier = pet_catalog.TIER_INFO[species["tier"]]
        stage = pet_catalog.stage_for_level(species_id, row["level"], mega_form=row.get("mega_form"))
        into, needed, _ = pet_catalog.xp_progress(row["xp"])
        bar = progress_bar(into, needed)

        embed = embeds.base_embed(
            title=f"{tier['emoji']} {stage['name']}",
            color=tier["color"],
        )
        embed.set_image(url=stage["sprite"])
        embed.add_field(name="Archetype", value=species["species"], inline=True)
        embed.add_field(name="Tier", value=tier["label"], inline=True)
        embed.add_field(name="Level", value=str(row["level"]), inline=True)
        embed.add_field(name="Stage", value=f"{stage['name']} ({pet_catalog.BADGE_LABELS[stage['badge']]})", inline=True)
        embed.add_field(name="XP", value=f"{bar}\n{into:,} / {needed:,} XP", inline=False)

        if row["level"] >= pet_catalog.MEGA_LEVEL and pet_catalog.has_mega(species_id) and not row.get("mega_form"):
            quest = await self.db.ensure_mega_quest(ctx.author.id, ctx.guild.id, species_id)
            if quest and quest["status"] == "active":
                next_val = (
                    f"\u2728 Mega Trial ({quest['target_form']}): **{format_mega_progress(quest)}** "
                    f"\u2022 `{ctx.prefix}megaquest`"
                )
            else:
                next_val = f"\u2728 Mega Quest ready! Run `{ctx.prefix}megaquest` to choose Path X or Y."
            embed.add_field(name="Mega Evolution", value=next_val, inline=False)
        else:
            nxt = pet_catalog.next_stage(species_id, row["level"], mega_form=row.get("mega_form"))
            if nxt:
                if nxt["badge"] == "mega":
                    next_val = f"Mega Evolution Quest unlocks at Lv. {nxt['level']}"
                else:
                    next_val = f"{nxt['name']} at Lv. {nxt['level']}"
                embed.add_field(name="Next Evolution", value=next_val, inline=False)
            else:
                embed.add_field(name="Next Evolution", value="Fully evolved!", inline=False)

        if row["equipped"]:
            embeds.set_footer(embed, "\u2B50 Equipped")
        else:
            embeds.set_footer(embed, f"{ctx.prefix}equip {stage['name']} to switch")

        await ctx.send(embed=embed)

    # ------------------------------------------------------------------ #
    # .equip
    # ------------------------------------------------------------------ #
    @commands.command(name="equip")
    @commands.guild_only()
    async def equip_cmd(self, ctx: commands.Context, *, name: str) -> None:
        """Equip an owned pet - only your equipped pet earns XP while
        studying and gets fed by `.feed`."""
        row = await self._resolve_owned(ctx, name)
        if row is None:
            await ctx.send(embed=embeds.error_embed(
                f"You don't own a pet called `{name}`. Check `{ctx.prefix}pets`."
            ))
            return
        await self.db.equip_pet(ctx.author.id, ctx.guild.id, row["species_id"])
        stage = pet_catalog.stage_for_level(
            row["species_id"], row["level"], mega_form=row.get("mega_form")
        )
        await ctx.send(embed=embeds.success_embed("Pet equipped", f"**{stage['name']}** is now your active pet."))

    # ------------------------------------------------------------------ #
    # .megaquest
    # ------------------------------------------------------------------ #
    @commands.command(name="megaquest", aliases=["mega", "mq"])
    @commands.guild_only()
    async def megaquest_cmd(
        self, ctx: commands.Context, *, args: Optional[str] = None
    ) -> None:
        """View or choose a Level 75 Mega Evolution Quest.

        Usage:
          `.megaquest`             - view active/ready Mega Quests
          `.megaquest <x|y>`       - choose Path X or Path Y
          `.megaquest <pet>`       - view/prompt a specific pet
          `.megaquest <x|y> <pet>` - choose Path X or Y for a specific pet
        """
        choice: Optional[str] = None
        pet_text: Optional[str] = None
        if args:
            tokens = args.strip().split()
            if tokens[0].lower() in ("x", "y"):
                choice = tokens[0].lower()
                pet_text = " ".join(tokens[1:]).strip() or None
            elif len(tokens) > 1 and tokens[-1].lower() in ("x", "y"):
                choice = tokens[-1].lower()
                pet_text = " ".join(tokens[:-1]).strip() or None
            else:
                pet_text = args.strip()

        target_row: Optional[dict] = None
        if pet_text:
            target_row = await self._resolve_owned(ctx, pet_text)
            if target_row is None:
                await ctx.send(embed=embeds.error_embed(f"You don't own a pet called `{pet_text}`."))
                return
            sid = target_row["species_id"]
            if not pet_catalog.has_mega(sid):
                await ctx.send(embed=embeds.error_embed(
                    f"**{pet_catalog.PETS[sid]['name']}** doesn't have a Mega Evolution."
                ))
                return
            if target_row["level"] < pet_catalog.MEGA_LEVEL:
                stage = pet_catalog.stage_for_level(sid, target_row["level"])
                await ctx.send(embed=embeds.error_embed(
                    f"**{stage['name']}** is Level {target_row['level']} \u2014 Mega Quests unlock at **Level {pet_catalog.MEGA_LEVEL}**."
                ))
                return
            if target_row.get("mega_form"):
                await ctx.send(embed=embeds.info_embed(
                    "Already Mega Evolved",
                    f"Your **{pet_catalog.PETS[sid]['name']}** is already **{target_row['mega_form']}**!",
                ))
                return
        else:
            eligible = await self.db.get_user_mega_quests(ctx.author.id, ctx.guild.id)
            if not eligible:
                await ctx.send(embed=embeds.info_embed(
                    "No Pending Mega Quests",
                    f"You don't have any Level {pet_catalog.MEGA_LEVEL}+ pets waiting to Mega Evolve.\n"
                    f"Level a Mega-capable pet to **Lv. {pet_catalog.MEGA_LEVEL}** to unlock its Mega Quest!",
                ))
                return
            if len(eligible) == 1:
                target_row = eligible[0]
            elif choice is not None:
                equipped_eligible = [r for r in eligible if r["equipped"]]
                if equipped_eligible:
                    target_row = equipped_eligible[0]
                else:
                    names = ", ".join(
                        pet_catalog.pre_mega_stage(r["species_id"], r["level"])["name"]
                        for r in eligible
                    )
                    await ctx.send(embed=embeds.error_embed(
                        f"You have multiple pets ready for a Mega Quest ({names}). "
                        f"Specify which one: `{ctx.prefix}megaquest {choice} <pet>`."
                    ))
                    return
            else:
                lines = []
                for r in eligible:
                    pre = pet_catalog.pre_mega_stage(r["species_id"], r["level"])["name"]
                    if r["status"] == "active":
                        status_txt = f"Active ({r['target_form']}): **{format_mega_progress(r)}**"
                    else:
                        status_txt = f"Ready to choose! (`{ctx.prefix}megaquest {pre}`)"
                    lines.append(f"\u2022 **{pre}** (Lv. {r['level']}) \u2014 {status_txt}")
                await ctx.send(embed=embeds.info_embed(
                    "\u2728 Your Mega Quests",
                    "\n".join(lines),
                ))
                return

        species_id = target_row["species_id"]
        if choice is None or not pet_catalog.has_dual_mega(species_id):
            quest = await self.db.ensure_mega_quest(ctx.author.id, ctx.guild.id, species_id)
            embed = build_mega_prompt_embed(species_id, target_row["level"], quest=quest, prefix=ctx.prefix)
            view = build_mega_prompt_view(ctx.author.id, ctx.guild.id, species_id)
            await ctx.send(embed=embed, view=view)
            await self.db.mark_mega_prompt_sent(ctx.author.id, ctx.guild.id, species_id)
            return

        result = await self.db.choose_mega_quest(ctx.author.id, ctx.guild.id, species_id, choice)
        if not result["success"]:
            await ctx.send(embed=embeds.error_embed("Couldn't start that Mega Quest."))
            return

        quest = result["quest"]
        qdef = pet_catalog.MEGA_QUESTS[choice]
        target_stage = pet_catalog.mega_target_for_choice(species_id, choice)
        pre_stage = pet_catalog.pre_mega_stage(species_id, target_row["level"])
        if result.get("already_active"):
            embed = embeds.info_embed(
                "Mega Quest In Progress",
                (
                    f"**{pre_stage['name']}** is already on **{qdef['label']}** for **{quest['target_form']}**.\n"
                    f"Progress: **{format_mega_progress(quest)}**"
                ),
            )
        else:
            switch_note = " (switched paths; progress reset to 0)" if result.get("switched") else ""
            embed = embeds.success_embed(
                f"Mega Quest Started{switch_note}!",
                (
                    f"**{pre_stage['name']}** will Mega Evolve into **{quest['target_form']}** once you complete:\n"
                    f"\u2022 **{qdef['label']}:** {qdef['description']}"
                ),
            )
        if target_stage is not None:
            embed.set_thumbnail(url=target_stage["sprite"])
        await ctx.send(embed=embed)

    # ------------------------------------------------------------------ #
    # .foodshop
    # ------------------------------------------------------------------ #
    @commands.command(name="foodshop", aliases=["fshop"])
    @commands.guild_only()
    async def foodshop_cmd(
        self,
        ctx: commands.Context,
        tier_or_page: Optional[str] = None,
        page_arg: Optional[int] = None,
    ) -> None:
        """Browse pet food with high-res visual catalog cards, tier dropdown, and quick-buy buttons.

        Usage:
            .foodshop
            .foodshop meal
            .foodshop feast 2
        """
        tier_key = "snack"
        page = 0

        if tier_or_page is not None:
            candidate = tier_or_page.strip().lower()
            if candidate in food_catalog.FOOD_TIER_INFO:
                tier_key = candidate
                if page_arg is not None:
                    page = max(0, page_arg - 1)
            elif candidate.isdigit():
                page = max(0, int(candidate) - 1)

        currency = await self.db.get_or_create_currency(ctx.author.id, ctx.guild.id)
        owned_food = await self.db.get_food_inventory(ctx.author.id, ctx.guild.id)

        view = FoodShopView(
            bot=self.bot,
            ctx=ctx,
            tier=tier_key,
            page=page,
            user_coins=currency.get("coins", 0),
            owned_food=owned_food,
            per_page=6,
        )

        coin_e = emojis.coin(ctx.guild)
        tier_info = food_catalog.FOOD_TIER_INFO[view.tier]
        embed = embeds.base_embed(
            title=f"🏪 Chronos Pet Bakery — {tier_info['emoji']} {tier_info['label']} Tier",
            description=(
                f"{coin_e} **{view.user_coins:,} Chronocoins available**\n"
                f"Use the menu to switch food tiers or click buttons below to purchase!"
            ),
            color=tier_info["color"],
        )
        embeds.set_footer(
            embed,
            f"Tier: {tier_info['label']} • Page {view.page + 1}/{view.total_pages} • {ctx.prefix}feed <food> [qty]"
        )

        loop = asyncio.get_running_loop()
        try:
            card_bytes = await loop.run_in_executor(
                None,
                render_food_shop_card_sync,
                view.tier,
                view.user_coins,
                view.owned_food,
                view.page,
                view.per_page,
            )
            file = discord.File(io.BytesIO(card_bytes), filename="foodshop.png")
            embed.set_image(url="attachment://foodshop.png")
            msg = await ctx.send(file=file, embed=embed, view=view)
            view.message = msg
        except Exception as e:
            log.error("Failed to render visual food shop card", exc_info=e)
            def build(tier_name: str, p: int) -> list[discord.Embed]:
                return build_food_shop_page(
                    tier_name, p, ctx.prefix, coins=currency["coins"], owned=owned_food,
                )
            old_view = ShopPaginator(
                author_id=ctx.author.id,
                tiers=[
                    (key, food_catalog.FOOD_TIER_INFO[key]["label"], food_catalog.FOOD_TIER_INFO[key]["emoji"])
                    for key in food_catalog.FOOD_TIER_ORDER
                ],
                initial_tier=tier_key,
                build_page=build,
                count_pages=count_food_shop_pages,
            )
            old_view.message = await ctx.send(embeds=old_view.embeds(), view=old_view)

    # ------------------------------------------------------------------ #
    # .buyfood
    # ------------------------------------------------------------------ #
    @commands.command(name="buyfood")
    @commands.guild_only()
    async def buyfood_cmd(self, ctx: commands.Context, *, item: str) -> None:
        """Buy pet food: `.buyfood <name> [quantity]`."""
        food_id, qty = self._parse_food_arg(item)
        if food_id is None:
            await ctx.send(embed=embeds.error_embed(
                f"Couldn't find that food. Check `{ctx.prefix}foodshop <tier>` for names."
            ))
            return

        result = await self.db.buy_food(ctx.author.id, ctx.guild.id, food_id, qty)
        if not result["success"]:
            reasons = {
                "not_found": "That food doesn't exist.",
                "insufficient_funds": "You don't have enough Chronocoins for that.",
            }
            await ctx.send(embed=embeds.error_embed(reasons.get(result["reason"], "Purchase failed.")))
            return

        f = food_catalog.FOODS[food_id]
        qty_text = f" \u00D7{result['qty']}" if result["qty"] > 1 else ""
        embed = embeds.success_embed(
            "Purchased!",
            f"**{f['name']}**{qty_text} for **{result['total_price']:,} Chronocoins**.\n"
            f"Feed it to your equipped pet with `{ctx.prefix}feed {f['name']}`.",
        )
        embed.color = food_catalog.FOOD_TIER_INFO[f["tier"]]["color"]
        await ctx.send(embed=embed)
        await self._announce_achievements(ctx)

    # ------------------------------------------------------------------ #
    # .feed
    # ------------------------------------------------------------------ #
    @commands.command(name="feed")
    @commands.guild_only()
    async def feed_cmd(self, ctx: commands.Context, *, item: str) -> None:
        """Feed owned food to your equipped pet: `.feed <name> [quantity]`."""
        food_id, qty = self._parse_food_arg(item)
        if food_id is None:
            await ctx.send(embed=embeds.error_embed(
                f"Couldn't find that food. Check `{ctx.prefix}inventory` for what you own."
            ))
            return

        result = await self.db.feed_pet(ctx.author.id, ctx.guild.id, food_id, qty)
        if not result["success"]:
            reasons = {
                "not_found": "That food doesn't exist.",
                "no_pet_equipped": f"You don't have a pet equipped. `{ctx.prefix}equip <name>` first.",
                "not_owned": f"You don't have enough of that. Buy some with `{ctx.prefix}buyfood`.",
            }
            await ctx.send(embed=embeds.error_embed(reasons.get(result["reason"], "Feeding failed.")))
            return

        f = food_catalog.FOODS[food_id]
        qty_text = f" \u00D7{result['qty']}" if result["qty"] > 1 else ""
        total_xp = f["xp"] * result["qty"]

        embed = embeds.base_embed(
            title="\U0001F37D\uFE0F Fed!",
            description=f"**{result['old_stage']['name']}** ate **{f['name']}**{qty_text} and gained **{total_xp:,} XP**!",
            color=embeds.COLOR_SUCCESS,
        )
        if result["evolved"]:
            embed.add_field(
                name="\u2728 Evolved!",
                value=f"{result['old_stage']['name']} \u2192 **{result['new_stage']['name']}**!",
                inline=False,
            )
        elif result["leveled_up"]:
            embed.add_field(
                name="\U0001F389 Level Up!",
                value=f"Level {result['old_level']} \u2192 **Level {result['new_level']}**",
                inline=False,
            )
        embed.set_thumbnail(url=result["new_stage"]["sprite"])
        log.info(
            f"PET FEED      | {ctx.author} ({ctx.author.id}) fed '{food_id}' x{result['qty']} "
            f"to '{result['species_id']}' in guild {ctx.guild.id}"
        )
        await ctx.send(embed=embed)

        if result.get("mega_prompt_needed"):
            sid = result["species_id"]
            quest = await self.db.get_mega_quest(ctx.author.id, ctx.guild.id, sid)
            prompt_embed = build_mega_prompt_embed(
                sid, result["new_level"], quest=quest, prefix=ctx.prefix
            )
            view = build_mega_prompt_view(ctx.author.id, ctx.guild.id, sid)
            await ctx.send(content=ctx.author.mention, embed=prompt_embed, view=view)
            await self.db.mark_mega_prompt_sent(ctx.author.id, ctx.guild.id, sid)

    # ------------------------------------------------------------------ #
    # .sellfood
    # ------------------------------------------------------------------ #
    @commands.command(name="sellfood")
    @commands.guild_only()
    async def sellfood_cmd(self, ctx: commands.Context, *, item: str) -> None:
        """Sell owned food back for half its price: `.sellfood <name> [quantity]`."""
        food_id, qty = self._parse_food_arg(item)
        if food_id is None:
            await ctx.send(embed=embeds.error_embed(
                f"Couldn't find that food. Check `{ctx.prefix}inventory` for what you own."
            ))
            return

        result = await self.db.sell_food(ctx.author.id, ctx.guild.id, food_id, qty)
        if not result["success"]:
            reasons = {
                "not_found": "That food doesn't exist.",
                "not_owned": "You don't own that much of it.",
            }
            await ctx.send(embed=embeds.error_embed(reasons.get(result["reason"], "Sale failed.")))
            return

        f = food_catalog.FOODS[food_id]
        qty_text = f" \u00D7{result['qty']}" if result["qty"] > 1 else ""
        await ctx.send(embed=embeds.success_embed(
            "Sold!",
            f"Sold **{f['name']}**{qty_text} for **{result['refund']:,} Chronocoins**. "
            f"New balance: {result['new_balance']:,} Chronocoins.",
        ))

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #
    @staticmethod
    def _parse_food_arg(text: str) -> tuple[Optional[str], int]:
        """Parse "<food name> [qty]" the same way cogs/economy.py's
        `.buy` parses "<item> [qty]" - a trailing integer is treated as
        a quantity if what remains still resolves to a food."""
        text = text.strip()
        qty = 1
        tokens = text.split()
        if len(tokens) > 1 and tokens[-1].isdigit():
            candidate_qty = int(tokens[-1])
            candidate_text = " ".join(tokens[:-1])
            if candidate_qty > 0 and food_catalog.resolve_food(candidate_text) is not None:
                text = candidate_text
                qty = candidate_qty
        return food_catalog.resolve_food(text), qty

    @petshop_cmd.error
    @buypet_cmd.error
    @pets_cmd.error
    @pet_cmd.error
    @equip_cmd.error
    @megaquest_cmd.error
    @foodshop_cmd.error
    @buyfood_cmd.error
    @feed_cmd.error
    @sellfood_cmd.error
    async def pets_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        usage = {
            "buypet": f"`{ctx.prefix}buypet <pet name>`",
            "equip": f"`{ctx.prefix}equip <pet name>`",
            "megaquest": f"`{ctx.prefix}megaquest [x|y] [pet name]`",
            "buyfood": f"`{ctx.prefix}buyfood <food name> [quantity]`",
            "feed": f"`{ctx.prefix}feed <food name> [quantity]`",
            "sellfood": f"`{ctx.prefix}sellfood <food name> [quantity]`",
        }
        if isinstance(error, commands.MissingRequiredArgument):
            hint = usage.get(ctx.command.name, f"`{ctx.prefix}{ctx.command.name}`")
            await ctx.send(embed=embeds.error_embed(f"Usage: {hint}"))
        elif isinstance(error, commands.NoPrivateMessage):
            await ctx.send(embed=embeds.error_embed("That command only works inside a server."))
        else:
            raise error


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Pets(bot))
