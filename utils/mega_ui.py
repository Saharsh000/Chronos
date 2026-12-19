"""Shared Discord UI components and embeds for Level 75 Mega Evolution Quests."""
from __future__ import annotations

import re
from typing import Any, Optional

import discord

from utils import embeds
from utils import pets as pet_catalog
from utils.xp import progress_bar


def _format_step(qtype: Optional[str], prog: int, target: int) -> str:
    if qtype == "deep_focus":
        return f"{prog // 60}m / {target // 60}m unbroken subject run"
    if qtype == "study_minutes":
        return f"{prog // 60}m / {target // 60}m studied"
    if qtype == "trivia_correct":
        return f"{prog} / {target} trivia solved"
    return f"{prog} / {target}"


def format_mega_progress(quest: dict[str, Any]) -> str:
    """Human-readable progress string for a Mega Quest (including optional secondary objective)."""
    part1 = _format_step(quest.get("quest_type"), quest.get("progress", 0), quest.get("target", 0))
    sec_target = quest.get("secondary_target") or 0
    if sec_target > 0:
        part2 = _format_step(quest.get("secondary_type"), quest.get("secondary_progress", 0), sec_target)
        done1 = "\u2705 " if quest.get("progress", 0) >= quest.get("target", 0) else ""
        done2 = "\u2705 " if quest.get("secondary_progress", 0) >= sec_target else ""
        return f"{done1}{part1} \u2022 {done2}{part2}"
    return part1


def build_mega_prompt_embed(
    species_id: str,
    level: int,
    quest: Optional[dict[str, Any]] = None,
    prefix: str = ".",
    is_rework: bool = False,
) -> discord.Embed:
    """Build the embed prompting a player to pick Path X/Y (dual-Mega)
    or showing their single Mega Trial (single-Mega species like Diancie)."""
    species = pet_catalog.PETS[species_id]
    tier = pet_catalog.TIER_INFO[species["tier"]]
    current_stage = pet_catalog.pre_mega_stage(species_id, level)
    dual = pet_catalog.has_dual_mega(species_id)
    target_x = pet_catalog.mega_target_for_choice(species_id, "x")
    target_y = pet_catalog.mega_target_for_choice(species_id, "y")
    assert target_x is not None and target_y is not None

    if not dual:
        sq = pet_catalog.SINGLE_MEGA_QUEST
        intro = (
            f"Mega Evolution now requires completing a study trial! Your **{current_stage['name']}** "
            f"(Lv. {level}) has reverted until you finish its trial.\n\n"
            if is_rework
            else f"Your **{current_stage['name']}** reached **Level {level}**!\n\n"
        )
        embed = embeds.base_embed(
            title=f"\u2728 Mega Trial \u2014 {target_x['name']}",
            description=(
                f"{intro}**{current_stage['name']}** has one Mega Evolution (**{target_x['name']}**).\n"
                f"**{sq['label']}:** {sq['description']}"
            ),
            color=tier["color"],
        )
        embed.set_thumbnail(url=target_x["sprite"])
        if quest and quest.get("status") == "active":
            bar = progress_bar(quest["progress"], max(1, quest["target"]))
            embed.add_field(
                name=f"\U0001F3AF Active Trial ({quest['target_form']})",
                value=f"{bar}\n{format_mega_progress(quest)}",
                inline=False,
            )
        embeds.set_footer(embed, f"Check progress anytime with {prefix}megaquest")
        return embed

    qx = pet_catalog.MEGA_QUESTS["x"]
    qy = pet_catalog.MEGA_QUESTS["y"]

    intro = (
        f"Mega Evolution now requires completing a study trial! Your **{current_stage['name']}** "
        f"(Lv. {level}) has reverted to its pre-Mega form until you complete its quest.\n\n"
        if is_rework
        else f"Your **{current_stage['name']}** reached **Level {level}** and is ready to Mega Evolve!\n\n"
    )

    embed = embeds.base_embed(
        title=f"\u2728 Mega Evolution Quest \u2014 {current_stage['name']}",
        description=f"{intro}Choose **Path X** or **Path Y** below. Your choice decides which Mega form it unlocks:",
        color=tier["color"],
    )
    embed.set_thumbnail(url=current_stage["sprite"])
    embed.add_field(
        name=f"\U0001F525 Path X \u2192 {target_x['name']}",
        value=f"**{qx['label']}:** {qx['description']}",
        inline=False,
    )
    embed.add_field(
        name=f"\u2600\uFE0F Path Y \u2192 {target_y['name']}",
        value=f"**{qy['label']}:** {qy['description']}",
        inline=False,
    )

    if quest and quest.get("status") == "active":
        sec_target = quest.get("secondary_target") or 0
        if sec_target > 0:
            r1 = min(1.0, quest["progress"] / max(1, quest["target"]))
            r2 = min(1.0, quest.get("secondary_progress", 0) / sec_target)
            bar = progress_bar(round((r1 + r2) * 50), 100)
        else:
            bar = progress_bar(quest["progress"], max(1, quest["target"]))
        embed.add_field(
            name=f"\U0001F3AF Active Trial ({quest['target_form']})",
            value=f"{bar}\n{format_mega_progress(quest)}",
            inline=False,
        )

    embeds.set_footer(
        embed,
        f"Pick below or {prefix}megaquest x / {prefix}megaquest y",
    )
    return embed


def build_mega_prompt_view(user_id: int, guild_id: int, species_id: str) -> Optional["MegaQuestView"]:
    """Only dual-Mega species (Charizard, Mewtwo) need X/Y choice buttons."""
    if not pet_catalog.has_dual_mega(species_id):
        return None
    return MegaQuestView(user_id, guild_id, species_id)


def build_mega_unlocked_embed(
    owner_mention: str,
    species_id: str,
    old_stage: dict[str, Any],
    new_stage: dict[str, Any],
) -> discord.Embed:
    """Celebratory embed shown when a Mega Quest finishes and evolves the pet."""
    embed = embeds.base_embed(
        title="\u2728 Mega Evolution Unlocked!",
        description=(
            f"{owner_mention}'s **{old_stage['name']}** completed its Mega Trial and "
            f"Mega Evolved into **{new_stage['name']}**!"
        ),
        color=embeds.COLOR_LEVELUP,
    )
    embed.set_image(url=new_stage["sprite"])
    return embed


class MegaQuestButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"megaquest:(?P<user_id>\d+):(?P<guild_id>\d+):(?P<species_id>[a-z0-9_]+):(?P<choice>[xy])",
):
    """Persistent button allowing a pet's owner to select Quest X or Y."""

    def __init__(self, user_id: int, guild_id: int, species_id: str, choice: str) -> None:
        self.user_id = user_id
        self.guild_id = guild_id
        self.species_id = species_id
        self.choice = choice

        dual = pet_catalog.has_dual_mega(species_id)
        target_stage = pet_catalog.mega_target_for_choice(species_id, choice)
        qdef = pet_catalog.MEGA_QUESTS[choice]
        if dual and target_stage is not None:
            label = f"Path {choice.upper()}: {target_stage['name']} ({qdef['short']})"
        else:
            label = f"Trial {choice.upper()}: {qdef['short']}"

        style = discord.ButtonStyle.primary if choice == "x" else discord.ButtonStyle.success
        emoji = "\U0001F525" if choice == "x" else "\U0001F4DA"
        super().__init__(
            discord.ui.Button(
                label=label[:80],
                style=style,
                emoji=emoji,
                custom_id=f"megaquest:{user_id}:{guild_id}:{species_id}:{choice}",
            )
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> "MegaQuestButton":
        return cls(
            user_id=int(match.group("user_id")),
            guild_id=int(match.group("guild_id")),
            species_id=match.group("species_id"),
            choice=match.group("choice"),
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                embed=embeds.error_embed("Only this Pok\u00e9mon's trainer can choose its Mega Quest!"),
                ephemeral=True,
            )
            return

        db = interaction.client.db  # type: ignore[attr-defined]
        result = await db.choose_mega_quest(self.user_id, self.guild_id, self.species_id, self.choice)
        if not result["success"]:
            reasons = {
                "already_mega": f"Already Mega Evolved into **{result.get('mega_form', 'Mega')}**!",
                "level_too_low": f"This Pok\u00e9mon needs to reach Level {pet_catalog.MEGA_LEVEL} first.",
                "not_owned": "You no longer own this Pok\u00e9mon.",
                "no_mega": "This Pok\u00e9mon doesn't have a Mega Evolution.",
            }
            await interaction.response.send_message(
                embed=embeds.error_embed(reasons.get(result["reason"], "Couldn't start that Mega Quest.")),
                ephemeral=True,
            )
            return

        quest = result["quest"]
        qdef = pet_catalog.MEGA_QUESTS[self.choice]
        target_stage = pet_catalog.mega_target_for_choice(self.species_id, self.choice)
        pre_stage = pet_catalog.pre_mega_stage(self.species_id, pet_catalog.MEGA_LEVEL)

        if result.get("already_active"):
            msg = (
                f"**{pre_stage['name']}** is already on **{qdef['label']}** for **{quest['target_form']}**.\n"
                f"Progress: **{format_mega_progress(quest)}**"
            )
            reply_embed = embeds.info_embed("Mega Quest In Progress", msg)
        else:
            switch_note = " (switched paths; progress reset to 0)" if result.get("switched") else ""
            reply_embed = embeds.success_embed(
                f"Mega Quest Started{switch_note}!",
                (
                    f"**{pre_stage['name']}** will Mega Evolve into **{quest['target_form']}** once you complete:\n"
                    f"\u2022 **{qdef['label']}:** {qdef['description']}"
                ),
            )
        if target_stage is not None:
            reply_embed.set_thumbnail(url=target_stage["sprite"])

        await interaction.response.send_message(embed=reply_embed, ephemeral=True)

        if interaction.message is not None:
            try:
                pet = await db.get_pet(self.user_id, self.guild_id, self.species_id)
                if pet and not pet.get("mega_form"):
                    updated = build_mega_prompt_embed(self.species_id, pet["level"], quest=quest)
                    await interaction.message.edit(embed=updated)
            except discord.HTTPException:
                pass


class MegaQuestView(discord.ui.View):
    """Persistent two-button view offering Path X and Path Y."""

    def __init__(self, user_id: int, guild_id: int, species_id: str) -> None:
        super().__init__(timeout=None)
        self.add_item(MegaQuestButton(user_id, guild_id, species_id, "x"))
        self.add_item(MegaQuestButton(user_id, guild_id, species_id, "y"))
