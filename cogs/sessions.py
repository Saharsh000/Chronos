"""Study/focus session commands (`.start` / `.stop`) and the AFK check-in system.

Sessions are controlled explicitly by the user - joining or leaving a
voice channel no longer starts or stops anything by itself. This
keeps "when does my time start/stop counting" fully predictable: it's
exactly `.start`, `.stop`, or an AFK timeout, never a side effect of
Discord's voice-state events.

Nothing here counts time with an in-memory counter. Every elapsed
value is `current_time - start_time` (or `- last_checkin` /
`- prompt_sent_at` / `- credited_seconds`), read fresh from the
database whenever it's needed. The `session_monitor` loop only
*polls* those stored timestamps - if the bot goes down entirely,
sessions simply keep their original `start_time` on disk and are
correct again the instant the bot restarts (see `_reconcile_sessions`).
"""
from __future__ import annotations

import asyncio
import io
import logging
import time
from typing import Optional

import discord
from discord.ext import commands, tasks

import config
from utils import embeds
from utils import emojis
from utils import lab as lab_catalog
from utils.mega_ui import build_mega_prompt_embed, build_mega_prompt_view, build_mega_unlocked_embed
from utils.stats_card import render_session_summary_card_sync
from utils.subjects import SUBJECT_ALIASES, SUBJECT_HINT, SUBJECT_INFO, detect_subject, normalize_subject_key
from utils.time_format import discord_timestamp, format_duration
from utils.xp import tier_for_level, xp_progress

log = logging.getLogger("sessions")


class Sessions(commands.Cog, name="Sessions"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.db = bot.db
        self._reconciled = False
        self.session_monitor.start()

    def cog_unload(self) -> None:
        self.session_monitor.cancel()

    def _emit(self, user_id: int, guild_id: int, kind: str, **data) -> None:
        """Tell Chronos Web (cogs/web.py) something happened to this user so
        any open browser tab can show it live. A no-op when the web cog isn't
        loaded - discord.py just finds no `on_chronos_web_event` listener."""
        try:
            self.bot.dispatch("chronos_web_event", user_id, guild_id, kind, data)
        except Exception:
            log.exception("Failed to dispatch web event")

    # ------------------------------------------------------------------ #
    # Startup reconciliation - detect active sessions from the database
    # ------------------------------------------------------------------ #
    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if self._reconciled:
            return
        self._reconciled = True
        await self._reconcile_sessions()
        log.info("Startup reconciliation complete - session commands are now active.")

    async def _reconcile_sessions(self) -> None:
        """Sessions live entirely in the database and are only ever ended
        by `.stop` or an AFK timeout - never by voice presence - so on
        restart there's nothing to repair, just something to report.
        """
        now = int(time.time())
        active_sessions = await self.db.get_all_active_sessions()
        log.info(f"Reconciling {len(active_sessions)} stored active session(s)...")
        for session in active_sessions:
            elapsed = now - session["start_time"]
            log.info(
                f"Resumed session #{session['session_id']} for user {session['user_id']} "
                f"in guild {session['guild_id']} ({format_duration(elapsed)} elapsed so far)."
            )

    # ------------------------------------------------------------------ #
    # Commands
    # ------------------------------------------------------------------ #
    @commands.command(name="start")
    @commands.guild_only()
    async def start_cmd(self, ctx: commands.Context, *, subject: Optional[str] = None) -> None:
        """Start a study/focus session.

        Optionally tag it with a subject: `.start physics` / `.start phy`
        / `.start p` (same idea for chemistry/`chem`/`c` and
        maths/`math`/`m`). This overrides the automatic detection from
        sitting in a Physics/Chemistry/Maths voice room - handy if
        you're not in one, or want to tag it differently.
        """
        existing = await self.db.get_active_session(ctx.author.id, ctx.guild.id)
        if existing:
            now = int(time.time())
            elapsed = now - existing["start_time"]
            await ctx.send(embed=embeds.error_embed(
                f"You already have a session running ({format_duration(elapsed)} so far). "
                f"Use `{ctx.prefix}stop` to end it first."
            ))
            return

        channel_id = ctx.author.voice.channel.id if ctx.author.voice and ctx.author.voice.channel else None
        guild_config = await self.db.get_guild_config(ctx.guild.id)
        resolved_subject = detect_subject(guild_config, channel_id)

        if subject:
            raw_clean = normalize_subject_key(subject)
            if raw_clean in ("oc", "organic"):
                # Special-case OC mode before subject resolution!
                unlock = await self.db.get_lab_unlock(ctx.author.id, ctx.guild.id)
                if not unlock:
                    chem_hours = await self.db.get_lab_chemistry_hours(ctx.author.id, ctx.guild.id)
                    curr = await self.db.get_or_create_currency(ctx.author.id, ctx.guild.id)
                    await ctx.send(embed=embeds.error_embed(
                        f"**The Lab is locked.**\n\n"
                        f"Requirements to unlock Organic Chemistry mode:\n"
                        f"• Chemistry study: **{chem_hours:.1f}h / 30.0h**\n"
                        f"• Chronocoins: **{curr['coins']:,} / {lab_catalog.LAB_UNLOCK_PRICE:,}**\n\n"
                        f"Use `{ctx.prefix}lab` to check your progress or unlock when eligible."
                    ))
                    return

                now = int(time.time())
                await self.db.start_session(ctx.author.id, ctx.guild.id, channel_id, "chemistry", now, track="oc")
                self._emit(ctx.author.id, ctx.guild.id, "session_started", subject="chemistry", track="oc", source="discord")

                log.info(
                    f"SESSION START (OC) | {ctx.author} ({ctx.author.id}) in guild '{ctx.guild.name}'"
                )

                embed = embeds.base_embed(
                    title="⚗️ Organic Chemistry Lab Session started",
                    description=(
                        f"Started {discord_timestamp(now, 'R')}. Lock in and synthesize!\n\n"
                        f"🧪 Tagged as **Chemistry (OC Track)** — element atoms (C, H, O, N, Cl, F, Br, I) "
                        f"will drop live while you study.\n"
                        f"Check `{ctx.prefix}session` or `{ctx.prefix}lab` to view your live element yields."
                    ),
                    color=embeds.COLOR_STUDY,
                )
                embeds.set_footer(embed, f"{ctx.prefix}session for live elements · {ctx.prefix}synth to craft")
                await ctx.send(embed=embed)
                return

            subject_key = SUBJECT_ALIASES.get(raw_clean)
            if subject_key is None:
                await ctx.send(embed=embeds.error_embed(
                    f"Unknown subject `{subject}`. {SUBJECT_HINT}"
                ))
                return
            resolved_subject = subject_key

        now = int(time.time())
        await self.db.start_session(ctx.author.id, ctx.guild.id, channel_id, resolved_subject, now)
        self._emit(ctx.author.id, ctx.guild.id, "session_started", subject=resolved_subject, source="discord")

        subject_note = ""
        if resolved_subject:
            info = SUBJECT_INFO[resolved_subject]
            subject_note = (
                f"\n{info['emoji']} Tagged as **{info['label']}** - this one "
                f"counts toward your subject stats too."
            )

        log.info(
            f"SESSION START | {ctx.author} ({ctx.author.id}) in guild '{ctx.guild.name}'"
            + (f" [subject={resolved_subject}]" if resolved_subject else "")
        )

        embed = embeds.base_embed(
            title="\U0001F4D6 Study session started",
            description=f"Started {discord_timestamp(now, 'R')}. Lock in and make it count.{subject_note}",
            color=embeds.COLOR_STUDY,
        )
        embeds.set_footer(embed, f"{ctx.prefix}session for a live check-in")
        await ctx.send(embed=embed)

    @commands.command(name="stop", aliases=["end"])
    @commands.guild_only()
    async def stop_cmd(self, ctx: commands.Context) -> None:
        """Stop your current study/focus session."""
        session = await self.db.get_active_session(ctx.author.id, ctx.guild.id)
        if not session:
            await ctx.send(embed=embeds.error_embed(
                f"You don't have an active session. Use `{ctx.prefix}start` to begin one."
            ))
            return

        now = int(time.time())
        result = await self.db.end_session(session["session_id"], now, "manual_stop")
        if not result:
            await ctx.send(embed=embeds.error_embed("That session was already closed."))
            return

        log.info(
            f"SESSION END   | user={result['user_id']} guild={result['guild_id']} "
            f"duration={format_duration(result['duration'])} xp+={result['xp_earned']} reason=manual_stop"
        )
        if result["leveled_up"]:
            log.info(f"LEVEL UP      | user={result['user_id']} -> level {result['new_level']}")
        self._emit(
            ctx.author.id, ctx.guild.id, "session_ended", source="discord", reason="manual_stop",
            duration=result["duration"], xp=result["xp_earned"], coins=result["coins_earned"],
            subject=result.get("subject"), leveled_up=result["leveled_up"],
            old_level=result["old_level"], new_level=result["new_level"],
        )

        user_stats = await self.db.get_or_create_user_stats(ctx.author.id, ctx.guild.id)
        effective_tiers = await self.db.get_effective_tiers(ctx.guild.id)
        cur_xp, next_xp, _ = xp_progress(user_stats.get("xp", 0))
        tier_name = tier_for_level(result["new_level"], effective_tiers)

        avatar_bytes = None
        try:
            avatar_bytes = await ctx.author.display_avatar.read()
        except Exception:
            pass

        loop = asyncio.get_running_loop()
        card_file = None
        try:
            card_bytes = await loop.run_in_executor(
                None,
                render_session_summary_card_sync,
                ctx.author.display_name,
                result["duration"],
                result["xp_earned"],
                result["coins_earned"],
                result.get("subject"),
                result["old_level"],
                result["new_level"],
                cur_xp,
                next_xp,
                tier_name,
                user_stats.get("current_streak", 1),
                avatar_bytes,
            )
            card_file = discord.File(io.BytesIO(card_bytes), filename="session_summary.png")
        except Exception:
            log.exception("Failed to render session summary card image")

        coin_e = emojis.coin(ctx.guild)
        xp_e = emojis.xp(ctx.guild)
        embed = embeds.base_embed(
            title="✅ Session complete",
            description=f"You focused for **{format_duration(result['duration'])}**. Nice work.",
            color=embeds.COLOR_SUCCESS,
        )
        if card_file:
            embed.set_image(url="attachment://session_summary.png")
        else:
            embed.add_field(name="⏱️ Focus time", value=format_duration(result["duration"]), inline=True)
            embed.add_field(name=f"{xp_e} XP gained", value=f"+{result['xp_earned']} XP", inline=True)
            embed.add_field(name=f"{coin_e} Chronocoins earned", value=f"+{result['coins_earned']} {coin_e}", inline=True)
            if result.get("subject"):
                info = SUBJECT_INFO[result["subject"]]
                embed.add_field(name="Subject", value=f"{info['emoji']} {info['label']}", inline=True)

        if result["leveled_up"]:
            t_emoji = emojis.tier(tier_name, ctx.guild)
            t_str = f"{t_emoji} **{tier_name}**" if t_emoji else f"**{tier_name}**"
            embed.add_field(
                name="🎉 Level Up!",
                value=f"Level {result['old_level']} → **Level {result['new_level']}** — {t_str}",
                inline=False,
            )

        if result.get("track") == "oc":
            elems_earned = result.get("credited_elements") or {}
            elem_strs = [f"**{e}**: +{qty}" for e, qty in elems_earned.items() if qty > 0]
            if elem_strs:
                elem_summary = " · ".join(elem_strs)
            else:
                elem_summary = "No elements earned (session under 1 credited minute)."
            embed.add_field(
                name="⚗️ Elements Harvested (OC Mode)",
                value=f"{elem_summary}\n*Use `{ctx.prefix}synth` or `{ctx.prefix}lab` to view & craft compounds.*",
                inline=False,
            )
        embeds.set_footer(embed, f"{ctx.prefix}stats to see your updated profile")
        if card_file:
            await ctx.send(file=card_file, embed=embed)
        else:
            await ctx.send(embed=embed)

        final_credit = result.get("final_credit")
        if final_credit:
            if final_credit.get("pet_result"):
                await self._announce_pet_progress(
                    ctx.author.id, ctx.guild.id, final_credit["pet_result"], fallback_channel=ctx.channel
                )
            mega_res = final_credit.get("mega_quest_result")
            if mega_res and mega_res.get("completed"):
                await self._announce_mega_completion(
                    ctx.author.id, ctx.guild.id, mega_res, fallback_channel=ctx.channel
                )

        if result.get("mega_quest_reset"):
            rst = result["mega_quest_reset"]
            await ctx.send(embed=embeds.warning_embed(
                "\U0001F525 Mega Trial Reset",
                (
                    f"Session ended at **{rst['progress'] // 60}m / {rst['target'] // 60}m**, so your "
                    f"**{rst['target_form']}** unbroken-session progress reset to `0m`."
                ),
            ))

        if result.get("streak_broken_from", 0) > 0:
            broken_from = result["streak_broken_from"]
            penalty = min(
                broken_from * config.STREAK_BREAK_COINS_PER_DAY,
                config.STREAK_BREAK_COINS_CAP
            )
            break_embed = embeds.base_embed(
                title="💔 Streak Lost!",
                description=(
                    f"<@{ctx.author.id}> lost their **{broken_from}-day** study streak "
                    f"and was penalized **{penalty} Chronocoins**.\n"
                    f"Study today to start building a new one!"
                ),
                color=embeds.COLOR_ERROR,
            )
            await ctx.send(embed=break_embed)

        newly_unlocked = await self.db.check_achievements(ctx.author.id, ctx.guild.id)
        if newly_unlocked:
            await ctx.send(embed=embeds.achievement_unlock_embed(ctx.author, newly_unlocked))

    # ------------------------------------------------------------------ #
    # Session monitor: incremental XP/time crediting + AFK check-in.
    # Polls, never counts.
    # ------------------------------------------------------------------ #
    @tasks.loop(seconds=config.SESSION_MONITOR_INTERVAL_SECONDS)
    async def session_monitor(self) -> None:
        if not self._reconciled:
            return
        now = int(time.time())
        checkin_interval = config.CHECKIN_INTERVAL_MINUTES * 60
        grace_period = config.AFK_GRACE_MINUTES * 60

        for session in await self.db.get_all_active_sessions():
            # Roll any newly-completed minutes into permanent stats right
            # away, so `.stats` reflects activity within about a minute
            # instead of only once the session ends.
            credit = await self.db.credit_progress(session["session_id"], now)
            if credit:
                self._emit_credit(credit)
                if credit.get("streak_broken_from", 0) > 0:
                    await self._announce_streak_break(credit)
                if credit["leveled_up"]:
                    await self._announce_level_up(credit)
                if credit.get("pet_result"):
                    await self._announce_pet_progress(credit["user_id"], credit["guild_id"], credit["pet_result"])
                mega_res = credit.get("mega_quest_result")
                if mega_res and mega_res.get("completed"):
                    await self._announce_mega_completion(credit["user_id"], credit["guild_id"], mega_res)
                # Halloween drop announcements — COMPLETELY COMMENTED OUT (event ended)
                # if credit.get("hallo_box_drop"):
                #     await self._announce_box_drop(credit["user_id"], credit["guild_id"], credit["hallo_box_drop"], credit.get("subject"))
                # if credit.get("pass_level_up"):
                #     await self._announce_pass_level(credit["user_id"], credit["guild_id"], credit["pass_level_up"])
                newly_unlocked = await self.db.check_achievements(credit["user_id"], credit["guild_id"], now)
                if newly_unlocked:
                    await self._announce_achievements(credit["user_id"], credit["guild_id"], newly_unlocked)

            if session["prompt_sent_at"] is None:
                if now - session["last_checkin"] >= checkin_interval:
                    await self._send_checkin_prompt(session, now)
            else:
                if now - session["prompt_sent_at"] >= grace_period:
                    await self._timeout_session(session, now)

    @session_monitor.before_loop
    async def before_session_monitor(self) -> None:
        await self.bot.wait_until_ready()

    def _emit_credit(self, credit: dict) -> None:
        """Mirror everything credit_progress() reports to the user's browser
        (the Discord announcements below still happen exactly as before)."""
        uid, gid = credit["user_id"], credit["guild_id"]
        self._emit(
            uid, gid, "progress", xp=credit["delta_xp"], coins=credit["delta_coins"],
            seconds=credit["delta_seconds"], candy=credit.get("candy_earned", 0),
        )
        if credit.get("track") == "oc" and credit.get("element_drops"):
            self._emit(
                uid, gid, "lab_elements_updated",
                elements=credit["element_drops"],
                capped=credit.get("capped_elements", []),
            )
        if credit.get("streak_broken_from", 0) > 0:
            self._emit(uid, gid, "streak_broken", lost=credit["streak_broken_from"])
        if credit["leveled_up"]:
            self._emit(uid, gid, "level_up", old_level=credit["old_level"], new_level=credit["new_level"])
        pet = credit.get("pet_result")
        if pet and (pet["evolved"] or pet["leveled_up"]):
            self._emit(
                uid, gid, "pet_evolved" if pet["evolved"] else "pet_level_up",
                nickname=pet["nickname"], species_id=pet["species_id"], new_level=pet["new_level"],
                new_stage=pet["new_stage"]["name"],
            )
        # if credit.get("hallo_box_drop"):
        #     self._emit(uid, gid, "box_drop", box_id=credit["hallo_box_drop"])
        # if credit.get("pass_level_up"):
        #     lvl = credit["pass_level_up"]
        #     self._emit(uid, gid, "pass_level", level=lvl["level"], name=lvl["level_name"])

    async def _announce_streak_break(self, credit: dict) -> None:
        broken_from = credit.get("streak_broken_from", 0)
        if broken_from <= 0:
            return
            
        guild_config = await self.db.get_guild_config(credit["guild_id"])
        channel_id = guild_config.get("checkin_channel_id")
        channel = self.bot.get_channel(channel_id) if channel_id else None
        if channel is None:
            return
            
        penalty = min(
            broken_from * config.STREAK_BREAK_COINS_PER_DAY,
            config.STREAK_BREAK_COINS_CAP
        )
        embed = embeds.base_embed(
            title="💔 Streak Lost!",
            description=(
                f"<@{credit['user_id']}> lost their **{broken_from}-day** study streak "
                f"and was penalized **{penalty} Chronocoins**.\n"
                f"Study today to start building a new one!"
            ),
            color=embeds.COLOR_ERROR,
        )
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            pass

    async def _announce_level_up(self, credit: dict) -> None:
        log.info(f"LEVEL UP      | user={credit['user_id']} -> level {credit['new_level']} (mid-session)")
        guild_config = await self.db.get_guild_config(credit["guild_id"])
        channel_id = guild_config.get("checkin_channel_id")
        channel = self.bot.get_channel(channel_id) if channel_id else None
        if channel is None:
            return
        effective_tiers = await self.db.get_effective_tiers(credit["guild_id"])
        tier = tier_for_level(credit["new_level"], effective_tiers)
        t_emoji = emojis.tier(tier, self.bot.get_guild(credit["guild_id"]))
        t_str = f"{t_emoji} **{tier}**" if t_emoji else f"**{tier}**"
        embed = embeds.base_embed(
            title="🎉 Level Up!",
            description=f"<@{credit['user_id']}> reached **Level {credit['new_level']}** — {t_str}!",
            color=embeds.COLOR_LEVELUP,
        )
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            pass

    async def _send_pet_message(
        self,
        user_id: int,
        guild_id: int,
        embed: discord.Embed,
        view: Optional[discord.ui.View] = None,
        mention_user: bool = False,
        fallback_channel: Optional[discord.abc.Messageable] = None,
    ) -> bool:
        guild_config = await self.db.get_guild_config(guild_id)
        channel_id = guild_config.get("checkin_channel_id")
        channel = self.bot.get_channel(channel_id) if channel_id else None
        target = channel or fallback_channel
        content = f"<@{user_id}>" if mention_user else None

        if target is not None:
            try:
                await target.send(content=content, embed=embed, view=view)
                return True
            except discord.HTTPException:
                pass

        guild = self.bot.get_guild(guild_id)
        member = guild.get_member(user_id) if guild else None
        if member is not None:
            try:
                await member.send(embed=embed, view=view)
                return True
            except discord.HTTPException:
                pass
        return False

    async def _announce_pet_progress(
        self,
        user_id: int,
        guild_id: int,
        pet_result: dict,
        fallback_channel: Optional[discord.abc.Messageable] = None,
    ) -> None:
        """Announce a mid-session pet level-up, evolution, or Level 75 Mega Quest prompt."""
        if pet_result["evolved"] or pet_result["leveled_up"]:
            if pet_result["evolved"]:
                log.info(
                    f"PET EVOLVE    | user={user_id} pet={pet_result['species_id']} -> "
                    f"{pet_result['new_stage']['name']} (mid-session)"
                )
                embed = embeds.base_embed(
                    title="\u2728 Pet Evolved!",
                    description=(
                        f"<@{user_id}>'s **{pet_result['old_stage']['name']}** evolved into "
                        f"**{pet_result['new_stage']['name']}**!"
                    ),
                    color=embeds.COLOR_LEVELUP,
                )
                embed.set_thumbnail(url=pet_result["new_stage"]["sprite"])
            else:
                log.info(f"PET LEVEL UP  | user={user_id} pet={pet_result['species_id']} -> level {pet_result['new_level']} (mid-session)")
                embed = embeds.base_embed(
                    title="\U0001F43E Pet Level Up!",
                    description=(
                        f"<@{user_id}>'s **{pet_result['new_stage']['name']}** reached "
                        f"**Level {pet_result['new_level']}**!"
                    ),
                    color=embeds.COLOR_LEVELUP,
                )
            await self._send_pet_message(user_id, guild_id, embed, fallback_channel=fallback_channel)

        if pet_result.get("mega_prompt_needed"):
            sid = pet_result["species_id"]
            quest = await self.db.get_mega_quest(user_id, guild_id, sid)
            prompt_embed = build_mega_prompt_embed(
                sid, pet_result["new_level"], quest=quest, prefix=config.PREFIX
            )
            view = build_mega_prompt_view(user_id, guild_id, sid)
            if await self._send_pet_message(
                user_id, guild_id, prompt_embed, view=view, mention_user=True, fallback_channel=fallback_channel
            ):
                await self.db.mark_mega_prompt_sent(user_id, guild_id, sid)

    async def _announce_mega_completion(
        self,
        user_id: int,
        guild_id: int,
        mega_result: dict,
        fallback_channel: Optional[discord.abc.Messageable] = None,
    ) -> None:
        log.info(
            f"MEGA EVOLVE   | user={user_id} pet={mega_result['species_id']} -> "
            f"{mega_result['new_stage']['name']}"
        )
        self._emit(
            user_id, guild_id, "pet_evolved",
            nickname=mega_result["old_stage"]["name"],
            species_id=mega_result["species_id"],
            new_level=mega_result["new_stage"]["level"],
            new_stage=mega_result["new_stage"]["name"],
        )
        embed = build_mega_unlocked_embed(
            f"<@{user_id}>",
            mega_result["species_id"],
            mega_result["old_stage"],
            mega_result["new_stage"],
        )
        await self._send_pet_message(
            user_id, guild_id, embed, mention_user=True, fallback_channel=fallback_channel
        )

    async def _announce_achievements(self, user_id: int, guild_id: int, newly_unlocked: list) -> None:
        log.info(
            f"ACHIEVEMENT   | user={user_id} guild={guild_id} unlocked: "
            + ", ".join(a.id for a in newly_unlocked)
        )
        self._emit(
            user_id, guild_id, "achievement",
            items=[{"id": a.id, "name": a.name, "emoji": a.emoji, "description": a.description,
                    "reward_coins": a.reward_coins} for a in newly_unlocked],
        )
        guild_config = await self.db.get_guild_config(guild_id)
        channel_id = guild_config.get("checkin_channel_id")
        channel = self.bot.get_channel(channel_id) if channel_id else None
        if channel is None:
            return
        guild = self.bot.get_guild(guild_id)
        member = guild.get_member(user_id) if guild else None
        if member is None:
            return
        try:
            await channel.send(embed=embeds.achievement_unlock_embed(member, newly_unlocked))
        except discord.HTTPException:
            pass

    async def _announce_box_drop(self, user_id: int, guild_id: int, box_id: str, subject: Optional[str]) -> None:
        from utils import halloween as halloween_catalog
        box = halloween_catalog.get_box(box_id)
        if not box:
            return

        guild_config = await self.db.get_guild_config(guild_id)
        channel_id = guild_config.get("checkin_channel_id")
        channel = self.bot.get_channel(channel_id) if channel_id else None
        if channel is None:
            return

        subject_str = f" while studying {subject.capitalize()}" if subject else " while studying"
        embed = embeds.base_embed(
            title=f"{box['emoji']} Hallo-Box Discovered!",
            description=(
                f"<@{user_id}> found a **{box['name']}**{subject_str}!\n"
                f"No incubation needed! Open it instantly with `{config.PREFIX}openbox {box['tier']}`!"
            ),
            color=box["color"],
        )
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            pass

    async def _announce_pass_level(self, user_id: int, guild_id: int, level_info: dict[str, Any]) -> None:
        guild_config = await self.db.get_guild_config(guild_id)
        channel_id = guild_config.get("checkin_channel_id")
        channel = self.bot.get_channel(channel_id) if channel_id else None
        if channel is None:
            return

        lvl = level_info["level"]
        lvl_name = level_info["level_name"]
        emoji = level_info["emoji"]
        embed = embeds.base_embed(
            title=f"{emoji} Jack-o'-Lantern Leveled Up!",
            description=(
                f"<@{user_id}> reached **Level {lvl}: {lvl_name}** on their personal Jack-o'-Lantern pass!\n"
                f"Claim your seasonal rewards now with `{config.PREFIX}pumpkin`!"
            ),
            color=0xFF7518,
        )
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            pass

    async def _send_checkin_prompt(self, session: dict, now: int) -> None:
        guild = self.bot.get_guild(session["guild_id"])
        if guild is None:
            return
        member = guild.get_member(session["user_id"])
        if member is None:
            return

        guild_config = await self.db.get_guild_config(session["guild_id"])
        channel_id = guild_config.get("checkin_channel_id")
        channel = self.bot.get_channel(channel_id) if channel_id else None
        if channel is None and member.voice and member.voice.channel:
            channel = member.voice.channel

        embed = embeds.base_embed(
            title="\U0001F44B Still studying?",
            description=(
                f"{member.mention} you've been in a session for a while. React with "
                f"{config.CHECKIN_EMOJI} within **{config.AFK_GRACE_MINUTES} minutes** "
                f"to keep your session going."
            ),
            color=embeds.COLOR_WARNING,
        )

        msg = None
        destination = channel
        try:
            if destination is not None:
                msg = await destination.send(content=member.mention, embed=embed)
            else:
                msg = await member.send(embed=embed)
                destination = msg.channel
        except discord.HTTPException as exc:
            log.error(f"Failed to send AFK check-in prompt to {member}: {exc}")
            return

        try:
            await msg.add_reaction(config.CHECKIN_EMOJI)
        except discord.HTTPException:
            pass

        await self.db.set_prompt_sent(session["session_id"], msg.id, destination.id, now)
        log.info(f"AFK PROMPT    | sent to {member} ({member.id}) in guild {guild.id}")
        self._emit(
            session["user_id"], session["guild_id"], "afk_prompt",
            sent_at=now, grace_seconds=config.AFK_GRACE_MINUTES * 60,
        )

    async def _timeout_session(self, session: dict, now: int) -> None:
        # End the session at the moment the prompt was sent - that's the
        # last time we can confirm they were actually still there.
        end_time = session["prompt_sent_at"]
        result = await self.db.end_session(session["session_id"], end_time, "afk_timeout")
        if not result:
            return
        log.info(
            f"AFK TIMEOUT   | user={result['user_id']} guild={result['guild_id']} "
            f"no response - session closed ({format_duration(result['duration'])} counted)"
        )

        newly_unlocked = await self.db.check_achievements(result["user_id"], result["guild_id"], end_time)
        self._emit(
            result["user_id"], result["guild_id"], "session_ended", source="afk", reason="afk_timeout",
            duration=result["duration"], xp=result["xp_earned"], coins=result["coins_earned"],
            subject=result.get("subject"), leveled_up=result["leveled_up"],
            old_level=result["old_level"], new_level=result["new_level"],
        )

        guild_config = await self.db.get_guild_config(session["guild_id"])
        channel_id = session.get("prompt_channel_id") or guild_config.get("checkin_channel_id")
        channel = self.bot.get_channel(channel_id) if channel_id else None

        embed = embeds.base_embed(
            title="\U0001F4A4 Session ended \u2014 no response",
            description=(
                f"<@{result['user_id']}> didn't check in, so their session was closed.\n"
                f"Counted **{format_duration(result['duration'])}** and **{result['xp_earned']} XP** "
                f"up to their last confirmed activity."
            ),
            color=embeds.COLOR_ERROR,
        )
        if result["leveled_up"]:
            embed.add_field(
                name="\U0001F389 Level Up!",
                value=f"Level {result['old_level']} \u2192 **Level {result['new_level']}**",
                inline=False,
            )
        if result.get("mega_quest_reset"):
            rst = result["mega_quest_reset"]
            embed.add_field(
                name="\U0001F525 Mega Trial Reset",
                value=(
                    f"Unbroken-session progress for **{rst['target_form']}** reset from "
                    f"**{rst['progress'] // 60}m** back to `0m`."
                ),
                inline=False,
            )

        if channel is not None:
            try:
                await channel.send(embed=embed)
                if newly_unlocked:
                    await self._announce_achievements(result["user_id"], result["guild_id"], newly_unlocked)
                return
            except discord.HTTPException:
                pass

        guild = self.bot.get_guild(session["guild_id"])
        member = guild.get_member(session["user_id"]) if guild else None
        if member:
            try:
                await member.send(embed=embed)
            except discord.HTTPException:
                pass

    # ------------------------------------------------------------------ #
    # Reaction-based check-in confirmation
    # ------------------------------------------------------------------ #
    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        if self.bot.user and payload.user_id == self.bot.user.id:
            return
        if str(payload.emoji) != config.CHECKIN_EMOJI:
            return

        session = await self.db.get_session_by_prompt_message(payload.message_id)
        if not session or session["user_id"] != payload.user_id:
            return

        now = int(time.time())
        await self.db.update_checkin(session["session_id"], now)
        log.info(f"AFK CONFIRM   | user={session['user_id']} guild={session['guild_id']} checked in")
        self._emit(session["user_id"], session["guild_id"], "afk_confirmed", source="discord")

        channel = self.bot.get_channel(payload.channel_id)
        if channel is None:
            try:
                user = await self.bot.fetch_user(payload.user_id)
                channel = await user.create_dm()
            except discord.HTTPException:
                channel = None
        if channel is None:
            return
        try:
            message = await channel.fetch_message(payload.message_id)
            await message.edit(
                embed=embeds.base_embed(
                    title="\u2705 Still here!",
                    description="Your session continues. Keep it up!",
                    color=embeds.COLOR_SUCCESS,
                )
            )
            await message.clear_reactions()
        except discord.HTTPException:
            pass


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Sessions(bot))
