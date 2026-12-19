"""Developer-only commands, restricted to a single hardcoded Discord
user id (config.DEV_USER_ID) rather than any guild permission - the
dev can run these in any server the bot is a member of.
"""
from __future__ import annotations

import logging
from typing import Optional

import discord
from discord.ext import commands

import config
from utils import embeds
from utils.checks import is_dev
from utils.mega_ui import build_mega_unlocked_embed
from utils.subjects import SUBJECT_ALIASES, SUBJECT_HINT, SUBJECT_INFO, normalize_subject_key
from utils.time_format import format_duration, parse_duration
from utils.xp import tier_for_level
from cogs.trivia import format_academic_text, format_matching_text, format_question_presentation
import distexer
try:
    from distexer.formatters.text import format_fraction_bar
except ImportError:
    try:
        from distexer import format_fraction_bar
    except ImportError:
        def format_fraction_bar(num: str, den: str, prefix: str = "", suffix: str = "") -> str:
            n = num.strip()
            d = den.strip()
            p_str = (prefix.strip() + " ") if prefix.strip() else ""
            s_str = (" " + suffix.strip()) if suffix.strip() else ""
            width = max(len(n), len(d)) + 2
            bar = "─" * width
            pad_n = (width - len(n)) // 2
            top = " " * len(p_str) + " " * pad_n + n + " " * (width - len(n) - pad_n)
            mid = p_str + bar + s_str
            pad_d = (width - len(d)) // 2
            bot = " " * len(p_str) + " " * pad_d + d + " " * (width - len(d) - pad_d)
            return f"{top}\n{mid}\n{bot}"

log = logging.getLogger("dev")


class Dev(commands.Cog, name="Dev"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.db = bot.db

    @commands.command(name="testsymbols", aliases=["formatdemo", "distexer", "mathtest", "symboldemo"])
    @is_dev()
    @commands.guild_only()
    async def test_symbols_cmd(self, ctx: commands.Context, category: Optional[str] = None) -> None:
        """[Dev only] Comprehensive debug test suite for distexer math formatting, symbols, and LaTeX rendering.

        Usage:
            .testsymbols         (runs complete test suite)
            .testsymbols [cat]   (cat: fractions, greek, calc, vectors, chem, logic, layout, image)
        """
        cat = category.lower().strip() if category else "all"

        # 1. Fractions & Horizontal Bars
        frac_quad_bar = format_fraction_bar('-b ± √(b² − 4ac)', '2a', prefix='x =')
        frac_lim_bar = format_fraction_bar('sin x', 'x', prefix='lim (x → 0)', suffix='= 1')
        raw_quad_disp = r"Solve: $$x = \frac{-b \pm \sqrt{b^2 - 4ac}}{2a}$$"
        raw_vulgar = r"$\frac{1}{2}, \frac{1}{3}, \frac{2}{3}, \frac{1}{4}, \frac{3}{4}, \frac{5}{8}, \frac{7}{8}$"
        raw_vars = r"$\frac{a}{b}, \frac{x+1}{x-1}$"
        frac_desc = (
            "### 1. Multiline Horizontal Fraction Bar (`format_fraction_bar`)\n"
            f"```\n{frac_quad_bar}\n```\n\n"
            "### 2. Limit with Horizontal Bar\n"
            f"```\n{frac_lim_bar}\n```\n\n"
            "### 3. Display Math Fraction (`$$...$$` with Horizontal Bar)\n"
            + format_academic_text(raw_quad_disp) + "\n\n"
            + "### 4. Vulgar & Script Fractions (Inline, No `/`)\n"
            + "• Standard: " + format_academic_text(raw_vulgar) + "\n"
            + "• Inline variables: " + format_academic_text(raw_vars)
        )

        # 2. Greek Letters & Typography
        raw_greek_lower = r"$\alpha, \beta, \gamma, \delta, \epsilon, \zeta, \eta, \theta, \iota, \kappa, \lambda, \mu, \nu, \xi, \pi, \rho, \sigma, \tau, \upsilon, \phi, \chi, \psi, \omega$"
        raw_greek_upper = r"$\Gamma, \Delta, \Theta, \Lambda, \Xi, \Pi, \Sigma, \Upsilon, \Phi, \Psi, \Omega$"
        raw_identity = r"For $\theta \in [0, \pi]$, $\sin^2\theta + \cos^2\theta = 1$."
        raw_degrees = r"Angle $\theta$ is $45^\circ\text{C}$ and $\beta$ is $5$."
        raw_enthalpy = r"Reaction enthalpy is $\Delta H = -393.5\text{ kJ/mol}$."
        greek_desc = (
            "### 1. Lowercase Greek Alphabet\n"
            + format_academic_text(raw_greek_lower) + "\n\n"
            + "### 2. Uppercase Greek Alphabet\n"
            + format_academic_text(raw_greek_upper) + "\n\n"
            + "### 3. Word Spacing & Degree Symbols (No Eaten Spaces)\n"
            + "• Identity: " + format_academic_text(raw_identity) + "\n"
            + "• Degrees: " + format_academic_text(raw_degrees) + "\n"
            + "• Enthalpy: " + format_academic_text(raw_enthalpy)
        )

        # 3. Calculus & Analysis
        raw_int_indef = r"$\int x^2\,dx = \frac{x^3}{3} + C$"
        raw_int_def = r"$\int_{0}^{\pi} \sin x\,dx = 2$"
        raw_int_multi = r"$\iint_D f(x,y)\,dA$ and $\oint_C \vec{F} \cdot d\vec{r}$"
        raw_deriv_tot = r"$\frac{dy}{dx}$ and $\frac{d^2y}{dx^2}$"
        raw_deriv_part = r"$\frac{\partial u}{\partial x} + \frac{\partial u}{\partial y} = 0$"
        raw_lim = r"$\lim_{x \to 0} \frac{\sin x}{x} = 1$"
        raw_sum = r"$\sum_{k=1}^n k^2 = \frac{n(n+1)(2n+1)}{6}$"
        raw_prod = r"$\prod_{i=1}^n i = n!$"
        calc_desc = (
            "### 1. Integrals & Contour Integrals\n"
            + "• Indefinite: " + format_academic_text(raw_int_indef) + "\n"
            + "• Definite: " + format_academic_text(raw_int_def) + "\n"
            + "• Multiple: " + format_academic_text(raw_int_multi) + "\n\n"
            + "### 2. Differentials & Derivatives\n"
            + "• Total: " + format_academic_text(raw_deriv_tot) + "\n"
            + "• Partial: " + format_academic_text(raw_deriv_part) + "\n\n"
            + "### 3. Limits, Sums & Products\n"
            + "• Limit: " + format_academic_text(raw_lim) + "\n"
            + "• Summation: " + format_academic_text(raw_sum) + "\n"
            + "• Product: " + format_academic_text(raw_prod)
        )

        # 4. Vectors & Physics
        raw_vec_pos = r"$\vec{r} = 3\hat{i} - 4\hat{j} + 5\hat{k}$"
        raw_vec_norm = r"$\hat{n} = \frac{\vec{A} \times \vec{B}}{|\vec{A} \times \vec{B}|}$"
        raw_vec_newton = r"$\vec{F} = m\vec{a} = \frac{d\vec{p}}{dt}$"
        raw_vec_torque = r"$\vec{\tau} = \vec{r} \times \vec{F}$"
        raw_const_c = r"$c = 3 \times 10^8\,\text{m/s}$"
        raw_const_g = r"$g = 9.8\,\text{m/s}^2$"
        raw_const_h = r"$h = 6.626 \times 10^{-34}\,\text{J}\cdot\text{s}$"
        vectors_desc = (
            "### 1. Unit Vectors (Precomposed Hat Glyphs)\n"
            + "• Position vector: " + format_academic_text(raw_vec_pos) + "\n"
            + "• Unit normal: " + format_academic_text(raw_vec_norm) + "\n\n"
            + "### 2. Physics Laws & Mechanics\n"
            + "• Newton's Second Law: " + format_academic_text(raw_vec_newton) + "\n"
            + "• Torque: " + format_academic_text(raw_vec_torque) + "\n\n"
            + "### 3. Physical Constants & Units\n"
            + "• Speed of light: " + format_academic_text(raw_const_c) + "\n"
            + "• Gravity: " + format_academic_text(raw_const_g) + "\n"
            + "• Planck constant: " + format_academic_text(raw_const_h)
        )

        # 5. Chemistry & Equilibrium
        raw_chem_cuso4 = r"$\ce{CuSO4 . 5H2O}$"
        raw_chem_mohr = r"$\ce{FeSO4 . (NH4)2SO4 . 6H2O}$"
        raw_chem_comb = r"$\ce{2H2 + O2 -> 2H2O}$"
        raw_chem_haber = r"$\ce{N2 + 3H2 <=> 2NH3}$"
        raw_chem_dissoc = r"$\ce{PCl5 <=> PCl3 + Cl2}$"
        raw_chem_fe = r"$\ce{Fe^{2+} + e- -> Fe^{3+}}$"
        raw_chem_caco3 = r"$\ce{CaCO3 ->[\Delta] CaO + CO2}$"
        chem_desc = (
            "### 1. Hydrated Salts & Hydration Dot (`·`)\n"
            + "• Copper sulfate: " + format_academic_text(raw_chem_cuso4) + "\n"
            + "• Mohr salt: " + format_academic_text(raw_chem_mohr) + "\n\n"
            + "### 2. Chemical Equilibrium & Reaction Arrows\n"
            + "• Combustion: " + format_academic_text(raw_chem_comb) + "\n"
            + "• Haber process: " + format_academic_text(raw_chem_haber) + "\n"
            + "• Dissociation: " + format_academic_text(raw_chem_dissoc) + "\n\n"
            + "### 3. Redox Ions & Heat Catalysts\n"
            + "• Oxidation: " + format_academic_text(raw_chem_fe) + "\n"
            + "• Thermal decomposition: " + format_academic_text(raw_chem_caco3)
        )

        # 6. Set Theory, Logic & Relations
        raw_logic_sets = r"$x \in \mathbb{R}$, $A \subset B$, $A \cap B = \emptyset$, $A \cup B = S$"
        raw_logic_quant = r"$\forall x \in \mathbb{R}, \; \exists y \text{ such that } x + y = 0$"
        raw_logic_impl = r"$P \implies Q$ and $P \iff Q$"
        raw_logic_rel = r"$a \le b$, $x \ge y$, $p \ne q$, $f(x) \approx g(x)$, $x \pm \sigma$"
        logic_desc = (
            "### 1. Set Theory & Membership\n"
            + "• Sets: " + format_academic_text(raw_logic_sets) + "\n\n"
            + "### 2. Logic Quantifiers & Implications\n"
            + "• Logic: " + format_academic_text(raw_logic_quant) + "\n"
            + "• Implication: " + format_academic_text(raw_logic_impl) + "\n\n"
            + "### 3. Inequalities & Relations\n"
            + "• Relations: " + format_academic_text(raw_logic_rel)
        )

        # 7. Structured Question Layouts
        raw_layout_ar = r"Assertion (A): Ice floats on water. Reason (R): Density of ice is less than liquid water."
        raw_layout_stmt = r"Statement I: Acceleration is rate of change of velocity. Statement II: Velocity is a scalar quantity."
        raw_layout_match = "Match the following:\nList-I:\nP. $NaCl$\nQ. $H_2SO_4$\nList-II:\n1. Common Salt\n2. Battery Acid"
        layout_desc = (
            "### 1. Assertion-Reason Format\n"
            + format_academic_text(raw_layout_ar) + "\n\n"
            + "### 2. Statement I & II Format\n"
            + format_question_presentation(format_academic_text(raw_layout_stmt)) + "\n\n"
            + "### 3. Matching Layout (List-I and List-II)\n"
            + format_matching_text(raw_layout_match)
        )

        categories_map = {
            "fractions": ("📊 Fractions & Horizontal Bars", frac_desc),
            "greek": ("🏛️ Greek Alphabet & Typography Spacing", greek_desc),
            "calc": ("📐 Calculus, Derivatives & Integrals", calc_desc),
            "vectors": ("⚡ Vectors, Physics & Coordinates", vectors_desc),
            "chem": ("🧪 Chemistry & Chemical Equilibrium", chem_desc),
            "logic": ("🔣 Set Theory, Logic & Relations", logic_desc),
            "layout": ("📋 Structured Question Layouts", layout_desc),
        }

        if cat in ("all", "overview"):
            await ctx.send(embed=embeds.success_embed(
                "Distexer Mathematical & Academic Symbol Test Suite",
                "Testing textbook equation rendering across Unicode text, multiline fraction bars, and LaTeX formula images.\n"
                "Use `.testsymbols [fractions|greek|calc|vectors|chem|logic|layout|image]` to test a specific section.",
            ))

        # Send matched category or all
        to_send = list(categories_map.items()) if cat == "all" else [(k, v) for k, v in categories_map.items() if cat in k]

        for key, (heading, body) in to_send:
            await ctx.send(embed=embeds.base_embed(title=heading, description=body))

        # 8. LaTeX Formula Image (via distexer MathRenderer)
        if cat in ("all", "image", "img", "render"):
            try:
                renderer = distexer.MathRenderer()
                png_buf = renderer.render(r"x = \frac{-b \pm \sqrt{b^2 - 4ac}}{2a}")
                file = discord.File(png_buf, filename="formula.png")
                img_embed = embeds.base_embed(
                    title="🖼️ Real LaTeX Formula Image (MathRenderer PNG)",
                    description=(
                        "**True textbook LaTeX rendering for complex equations:**\n"
                        "Rendered on-the-fly via `distexer.MathRenderer` without headless browsers.\n"
                        "Notice the authentic horizontal fraction bar separating numerator and denominator!"
                    ),
                    color=embeds.COLOR_SUCCESS,
                )
                img_embed.set_image(url="attachment://formula.png")
                await ctx.send(embed=img_embed, file=file)
            except Exception as e:
                await ctx.send(embed=embeds.error_embed(f"Formula image rendering fallback: {e}"))

        # 9. Full-Size Textbook Question Card Image (render_question_card)
        if cat in ("all", "card", "cardimage", "question", "textbook"):
            try:
                card_buf = distexer.render_question_card(
                    question=r"A body executes simple harmonic motion according to the equation $x(t) = A \cos\left(\omega t + \frac{\pi}{4}\right)$. At time $t = 0$, the ratio of its potential energy to total mechanical energy is:",
                    options=[
                        {"key": "A", "text": r"$\frac{1}{2}$"},
                        {"key": "B", "text": r"$\frac{1}{4}$"},
                        {"key": "C", "text": r"$\frac{1}{\sqrt{2}}$"},
                        {"key": "D", "text": r"$1$"},
                    ],
                    subject="Physics",
                    chapter="Oscillations & Simple Harmonic Motion",
                    fontsize=22,
                    dpi=200,
                )
                card_file = discord.File(card_buf, filename="question_card.png")
                card_embed = embeds.base_embed(
                    title="📖 Full Textbook Question Card (Large Image)",
                    description=(
                        "**Big, high-resolution textbook styling with authentic horizontal fraction bars.**\n"
                        "Rendered at full embed width — crystal clear on mobile and desktop without zooming!"
                    ),
                    color=embeds.COLOR_SUCCESS,
                )
                card_embed.set_image(url="attachment://question_card.png")
                await ctx.send(embed=card_embed, file=card_file)
            except Exception as e:
                await ctx.send(embed=embeds.error_embed(f"Question card rendering error: {e}"))

    @commands.command(name="addtime")
    @is_dev()
    @commands.guild_only()
    async def add_time_cmd(
        self, ctx: commands.Context, member: discord.Member, duration: str, subject: Optional[str] = None
    ) -> None:
        """[Dev only] Grant a user study time (+ proportional XP) directly.

        Usage: .addtime @user 3h [physics|chemistry|maths]
        """
        seconds = parse_duration(duration)
        if not seconds:
            await ctx.send(embed=embeds.error_embed(
                "Couldn't parse that duration. Try something like `3h`, `45m`, or `1h30m`."
            ))
            return

        subject_key = None
        if subject:
            subject_key = SUBJECT_ALIASES.get(normalize_subject_key(subject))
            if subject_key is None:
                await ctx.send(embed=embeds.error_embed(
                    f"Unknown subject `{subject}`. {SUBJECT_HINT}"
                ))
                return

        result = await self.db.grant_time(member.id, ctx.guild.id, seconds, subject_key)
        log.info(
            f"DEV GRANT     | {ctx.author} ({ctx.author.id}) granted {format_duration(seconds)} "
            f"to {member} ({member.id}) in guild {ctx.guild.id}"
            + (f" [subject={subject_key}]" if subject_key else "")
        )

        embed = embeds.success_embed(
            "Time granted",
            f"Added **{format_duration(seconds)}**, **{result['xp_earned']} XP**, and "
            f"**{result['coins_earned']} Chronocoins** to {member.mention}'s stats.",
        )
        if subject_key:
            info = SUBJECT_INFO[subject_key]
            embed.add_field(name="Subject", value=f"{info['emoji']} {info['label']}", inline=True)
        if result["leveled_up"]:
            effective_tiers = await self.db.get_effective_tiers(ctx.guild.id)
            tier = tier_for_level(result["new_level"], effective_tiers)
            embed.add_field(
                name="\U0001F389 Level Up!",
                value=f"Level {result['old_level']} \u2192 **Level {result['new_level']}** \u2014 {tier}",
                inline=False,
            )
        await ctx.send(embed=embed)

        mega_res = result.get("mega_quest_result")
        if mega_res and mega_res.get("completed"):
            await ctx.send(embed=build_mega_unlocked_embed(
                member.mention,
                mega_res["species_id"],
                mega_res["old_stage"],
                mega_res["new_stage"],
            ))

    @commands.command(name="addxp")
    @is_dev()
    @commands.guild_only()
    async def add_xp_cmd(self, ctx: commands.Context, member: discord.Member, amount: int) -> None:
        """[Dev only] Grant a user raw XP directly (no time change).

        Usage: .addxp @user 500  (use a negative number to remove XP)
        """
        if amount == 0:
            await ctx.send(embed=embeds.error_embed("Give a non-zero XP amount."))
            return

        result = await self.db.grant_xp(member.id, ctx.guild.id, amount)
        log.info(
            f"DEV XP GRANT  | {ctx.author} ({ctx.author.id}) gave {amount:+d} XP to "
            f"{member} ({member.id}) in guild {ctx.guild.id}"
        )

        embed = embeds.success_embed("XP granted", f"Added **{amount:+d} XP** to {member.mention}.")
        if result["leveled_up"]:
            effective_tiers = await self.db.get_effective_tiers(ctx.guild.id)
            tier = tier_for_level(result["new_level"], effective_tiers)
            embed.add_field(
                name="\U0001F389 Level Up!",
                value=f"Level {result['old_level']} \u2192 **Level {result['new_level']}** \u2014 {tier}",
                inline=False,
            )
        await ctx.send(embed=embed)

    @commands.command(name="addcoins", aliases=["addcoin", "addchronocoins", "addchronocoin"])
    @is_dev()
    @commands.guild_only()
    async def add_coins_cmd(self, ctx: commands.Context, member: discord.Member, amount: int) -> None:
        """[Dev only] Grant a user raw Chronocoins directly.

        Usage: .addcoins @user 500  (use a negative number to remove Chronocoins)
        """
        if amount == 0:
            await ctx.send(embed=embeds.error_embed("Give a non-zero Chronocoin amount."))
            return

        new_balance = await self.db.grant_coins(member.id, ctx.guild.id, amount)
        log.info(
            f"DEV COIN GRANT| {ctx.author} ({ctx.author.id}) gave {amount:+d} Chronocoins to "
            f"{member} ({member.id}) in guild {ctx.guild.id}"
        )
        await ctx.send(embed=embeds.success_embed(
            "Chronocoins granted",
            f"Added **{amount:+d} Chronocoins** to {member.mention}. New balance: **{new_balance:,} Chronocoins**.",
        ))

    @commands.command(name="removetime")
    @is_dev()
    @commands.guild_only()
    async def remove_time_cmd(
        self, ctx: commands.Context, member: discord.Member, duration: str, subject: Optional[str] = None
    ) -> None:
        """[Dev only] Subtract study time (+ proportional XP/coins at
        the average rate) from a user's stats. Everything floors at 0.

        Usage: .removetime @user 3h [physics|chemistry|maths]
        """
        seconds = parse_duration(duration)
        if not seconds:
            await ctx.send(embed=embeds.error_embed(
                "Couldn't parse that duration. Try something like `3h`, `45m`, or `1h30m`."
            ))
            return

        subject_key = None
        if subject:
            subject_key = SUBJECT_ALIASES.get(normalize_subject_key(subject))
            if subject_key is None:
                await ctx.send(embed=embeds.error_embed(
                    f"Unknown subject `{subject}`. {SUBJECT_HINT}"
                ))
                return

        result = await self.db.remove_time(member.id, ctx.guild.id, seconds, subject_key)
        log.info(
            f"DEV TIME REMOVE| {ctx.author} ({ctx.author.id}) removed {format_duration(result['seconds_removed'])} "
            f"from {member} ({member.id}) in guild {ctx.guild.id}"
        )

        embed = embeds.success_embed(
            "Time removed",
            f"Removed **{format_duration(result['seconds_removed'])}**, **{result['xp_removed']} XP**, and "
            f"**{result['coins_removed']} Chronocoins** from {member.mention}'s stats.",
        )
        if subject_key:
            info = SUBJECT_INFO[subject_key]
            embed.add_field(name="Subject", value=f"{info['emoji']} {info['label']}", inline=True)
        if result["leveled_down"]:
            effective_tiers = await self.db.get_effective_tiers(ctx.guild.id)
            tier = tier_for_level(result["new_level"], effective_tiers)
            embed.add_field(
                name="\U0001F4C9 Level Down",
                value=f"Level {result['old_level']} \u2192 **Level {result['new_level']}** \u2014 {tier}",
                inline=False,
            )
        await ctx.send(embed=embed)

    @commands.command(name="removexp")
    @is_dev()
    @commands.guild_only()
    async def remove_xp_cmd(self, ctx: commands.Context, member: discord.Member, amount: int) -> None:
        """[Dev only] Subtract raw XP directly (floors at 0).

        Usage: .removexp @user 500
        """
        if amount <= 0:
            await ctx.send(embed=embeds.error_embed("Give a positive XP amount to remove."))
            return

        result = await self.db.grant_xp(member.id, ctx.guild.id, -amount)
        log.info(
            f"DEV XP REMOVE | {ctx.author} ({ctx.author.id}) removed {amount} XP from "
            f"{member} ({member.id}) in guild {ctx.guild.id}"
        )
        embed = embeds.success_embed("XP removed", f"Removed **{amount} XP** from {member.mention}.")
        if result["new_level"] < result["old_level"]:
            effective_tiers = await self.db.get_effective_tiers(ctx.guild.id)
            tier = tier_for_level(result["new_level"], effective_tiers)
            embed.add_field(
                name="\U0001F4C9 Level Down",
                value=f"Level {result['old_level']} \u2192 **Level {result['new_level']}** \u2014 {tier}",
                inline=False,
            )
        await ctx.send(embed=embed)

    @commands.command(name="removecoins", aliases=["removecoin", "removechronocoins", "removechronocoin"])
    @is_dev()
    @commands.guild_only()
    async def remove_coins_cmd(self, ctx: commands.Context, member: discord.Member, amount: int) -> None:
        """[Dev only] Subtract Chronocoins directly (floors at 0).

        Usage: .removecoins @user 500
        """
        if amount <= 0:
            await ctx.send(embed=embeds.error_embed("Give a positive Chronocoin amount to remove."))
            return

        new_balance = await self.db.remove_coins(member.id, ctx.guild.id, amount)
        log.info(
            f"DEV COIN REMOVE| {ctx.author} ({ctx.author.id}) removed {amount} Chronocoins from "
            f"{member} ({member.id}) in guild {ctx.guild.id}"
        )
        await ctx.send(embed=embeds.success_embed(
            "Chronocoins removed",
            f"Removed **{amount} Chronocoins** from {member.mention}. New balance: **{new_balance:,} Chronocoins**.",
        ))

    @commands.command(name="addcandy")
    @is_dev()
    @commands.guild_only()
    async def add_candy_cmd(
        self, ctx: commands.Context, member: discord.Member, amount: int
    ) -> None:
        """[Dev only] Grant seasonal Candy to a user.
        
        Usage: .addcandy @user 500
        """
        new_balance = await self.db.add_candy(member.id, ctx.guild.id, amount)
        await ctx.send(
            embed=embeds.success_embed(
                "\U0001F36C Candy Granted",
                f"Gave **{amount:,} 🍬 Candy** to {member.mention}! New balance: **{new_balance:,} 🍬**.",
            )
        )

    @commands.command(name="addbox")
    @is_dev()
    @commands.guild_only()
    async def add_box_cmd(
        self, ctx: commands.Context, member: discord.Member, tier_query: str, quantity: int = 1
    ) -> None:
        """[Dev only] Grant Hallo-Boxes to a user directly.

        Usage: .addbox @user common / .addbox @user legendary 3
        """
        from utils import halloween as halloween_catalog
        box_id = halloween_catalog.resolve_box_id(tier_query)
        if not box_id:
            await ctx.send(embed=embeds.error_embed(f"Unknown box tier `{tier_query}`."))
            return

        box = halloween_catalog.get_box(box_id)
        await self.db.add_item(member.id, ctx.guild.id, box_id, quantity)
        await ctx.send(
            embed=embeds.success_embed(
                f"{box['emoji']} Hallo-Boxes Granted",
                f"Gave **\u00D7{quantity} {box['name']}** to {member.mention}!",
            )
        )

    @commands.command(name="addpasstime")
    @is_dev()
    @commands.guild_only()
    async def add_pass_time_cmd(
        self, ctx: commands.Context, member: discord.Member, minutes: int
    ) -> None:
        """[Dev only] Credit Halloween Season Pass study minutes to test carving progression.
        
        Usage: .addpasstime @user 120 (adds 2 hours of pass progress)
        """
        seconds = minutes * 60
        result = await self.db.credit_halloween_study(member.id, ctx.guild.id, seconds)
        pass_data = result["pass"]
        total_m = pass_data["study_seconds"] // 60
        unlocked = result.get("new_level_unlocked")
        unlocked_msg = f"\n🎉 **Unlocked Level {unlocked['level']}: {unlocked['level_name']}!**" if unlocked else ""
        await ctx.send(
            embed=embeds.success_embed(
                "🎃 Pass Progress Credited",
                f"Added **{minutes} minutes** of pass study time to {member.mention}.\n"
                f"Total event study time: **{total_m}m** ({total_m / 60:.1f}h).{unlocked_msg}",
            )
        )

    @commands.command(name="checkdb")
    @is_dev()
    async def check_db_cmd(self, ctx: commands.Context) -> None:
        """[Dev only] Inspect database row counts, active guild, and user balances."""
        tables = [
            "user_stats", "subject_stats", "sessions", "session_log",
            "user_currency", "user_inventory", "achievements_unlocked", "user_pets"
        ]
        counts = {}
        for t in tables:
            try:
                cur = await self.db.conn.execute(f"SELECT COUNT(*) as cnt FROM {t}")
                row = await cur.fetchone()
                counts[t] = row["cnt"] if row else 0
            except Exception as e:
                counts[t] = f"Err: {e}"

        cur_curr = await self.db.get_or_create_currency(ctx.author.id, ctx.guild.id)
        cur_stats = await self.db.get_or_create_user_stats(ctx.author.id, ctx.guild.id)
        pets = await self.db.get_owned_pets(ctx.author.id, ctx.guild.id)

        # Get all distinct guilds in database
        cur_g = await self.db.conn.execute("SELECT DISTINCT guild_id FROM user_currency")
        guild_ids = [str(r["guild_id"]) for r in await cur_g.fetchall()]
        guilds_str = ", ".join(guild_ids) if guild_ids else "None"

        embed = embeds.base_embed(
            title="\U0001F50D Database Diagnostics",
            description=f"**Current Server ID:** `{ctx.guild.id}`\n**Known Guild IDs in DB:** `{guilds_str}`",
            color=embeds.COLOR_INFO,
        )

        pet_names = [p.get("nickname", p.get("species_id", "Pet")) for p in pets]
        pets_str = ", ".join(pet_names) if pet_names else "None"

        embed.add_field(
            name="Your Profile in this Server",
            value=(
                f"\u25B8 **Level:** {cur_stats.get('level', 0)} ({cur_stats.get('xp', 0):,} XP)\n"
                f"\u25B8 **Chronocoins:** {cur_curr.get('coins', 0):,} (Lifetime: {cur_curr.get('lifetime_earned', 0):,})\n"
                f"\u25B8 **Streak:** {cur_stats.get('current_streak', 0)} days\n"
                f"\u25B8 **Pets:** {pets_str}"
            ),
            inline=False,
        )

        table_lines = [f"\u25B8 **{t}:** {counts[t]} rows" for t in tables]
        embed.add_field(name="Table Row Counts", value="\n".join(table_lines), inline=False)
        await ctx.send(embed=embed)

    @commands.command(name="forceseed")
    @is_dev()
    async def force_seed_cmd(self, ctx: commands.Context) -> None:
        """[Dev only] Force restore seed_data.sql and sync all data to the current server."""
        await ctx.send("\u23F3 Importing `seed_data.sql` and restoring all user data...")
        result = await self.db.force_seed(target_guild_id=ctx.guild.id)
        if not result.get("success"):
            await ctx.send(embed=embeds.error_embed(f"Force seed failed: {result.get('reason')}"))
            return

        cur_curr = await self.db.get_or_create_currency(ctx.author.id, ctx.guild.id)
        cur_stats = await self.db.get_or_create_user_stats(ctx.author.id, ctx.guild.id)
        pets = await self.db.get_owned_pets(ctx.author.id, ctx.guild.id)

        embed = embeds.success_embed(
            "\u2705 Database Seeded & Restored Successfully!",
            (
                f"**Target Server:** `{ctx.guild.id}`\n\n"
                f"\u25B8 **Your Balance:** {cur_curr.get('coins', 0):,} Chronocoins\n"
                f"\u25B8 **Your Level:** Level {cur_stats.get('level', 0)} ({cur_stats.get('xp', 0):,} XP)\n"
                f"\u25B8 **Your Streak:** {cur_stats.get('current_streak', 0)} days\n"
                f"\u25B8 **Your Pets:** {len(pets)} pet(s) active\n\n"
                f"**Database Totals:**\n"
                f"\u25B8 `user_stats`: {result['user_stats_count']} rows\n"
                f"\u25B8 `user_currency`: {result['user_currency_count']} rows\n"
                f"\u25B8 `sessions`: {result['sessions_count']} rows\n"
                f"\u25B8 `user_pets`: {result['user_pets_count']} rows\n"
                f"\u25B8 Rows synced to this server: {result.get('synced_rows_to_target', 0)}"
            ),
        )
        await ctx.send(embed=embed)

    @commands.command(name="syncguild")
    @is_dev()
    async def sync_guild_cmd(self, ctx: commands.Context, source_guild_id: Optional[int] = 1483039226693030083) -> None:
        """[Dev only] Copy all stats, coins, pets, and inventory from source guild to current guild."""
        total = await self.db.sync_guild_data(source_guild_id, ctx.guild.id)
        cur_curr = await self.db.get_or_create_currency(ctx.author.id, ctx.guild.id)
        await ctx.send(embed=embeds.success_embed(
            "Guild Data Synced",
            f"Synced **{total}** rows from `{source_guild_id}` to `{ctx.guild.id}`!\n"
            f"Your balance in this server is now **{cur_curr.get('coins', 0):,}** Chronocoins.",
        ))

    @commands.command(name="backupdb")
    @is_dev()
    async def backup_db_cmd(self, ctx: commands.Context) -> None:
        """[Dev only] Download the current SQLite database directly in Discord."""
        await self.db.conn.commit()
        await ctx.send(
            content="\U0001F4BE **Here is your live database backup:**",
            file=discord.File(config.DB_PATH, filename="chronos.sqlite3")
        )

    @commands.command(name="restoredb")
    @is_dev()
    async def restore_db_cmd(self, ctx: commands.Context) -> None:
        """[Dev only] Restore the SQLite database by attaching a .sqlite3 or .sql file."""
        if not ctx.message.attachments:
            await ctx.send(embed=embeds.error_embed("Please attach your `chronos.sqlite3` file to this command!"))
            return

        att = ctx.message.attachments[0]
        if not (att.filename.endswith(".sqlite3") or att.filename.endswith(".db")):
            await ctx.send(embed=embeds.error_embed("Attachment must be a `.sqlite3` or `.db` file."))
            return

        await self.db.close()
        await att.save(config.DB_PATH)
        await self.db.connect()

        await ctx.send(embed=embeds.success_embed(
            "Database Restored",
            f"Successfully restored `{config.DB_PATH}`! All progress, stats, and streaks are live.",
        ))

    @commands.command(name="skibidi", aliases=["announce_update"])
    @commands.guild_only()
    async def skibidi_cmd(self, ctx: commands.Context) -> None:
        """[Dev/Admin] Broadcast the major achievements expansion and UI overhaul update."""
        if ctx.author.id != config.DEV_USER_ID and not ctx.author.guild_permissions.administrator:
            await ctx.send(embed=embeds.error_embed("This announcement command is restricted to server administrators and the bot developer."))
            return

        try:
            await ctx.message.delete()
        except (discord.Forbidden, discord.HTTPException):
            pass

        p = ctx.prefix or "."

        embed = embeds.base_embed(
            title="⚡ CHRONOS MAJOR UPDATE · Overhaul & Achievements Expansion!",
            description=(
                "> **Welcome to the next evolution of Chronos.**\n"
                "> We've pushed several massive updates across recent builds: a complete **UI overhaul**, "
                "a colossal **Achievements Expansion (69 → 161 Badges)**, and seasonal event features.\n"
                "> Here is everything that just landed! 🚀\n"
            ),
            color=embeds.COLOR_LEVELUP,
        )

        embed.add_field(
            name="🏆 Huge Achievements Expansion (69 → 161 Badges!)",
            value=(
                "The badge system has received a massive expansion across **17 categories**!\n"
                "• **⏱️ Marathon Badges:** Single-session endurance feats from 1h up to 6h+ (`Focus Fortress`, `Absolute Unit`)\n"
                "• **🐾 Pet Companion Badges:** Adopt and level up your pets from `First Companion` to `Professor Oak` (15 pets)\n"
                "• **📚 Subject Mastery Badges:** Deep grinds up to 100 hours each in Physics, Chem, and Maths (`Einstein Mode`, `Periodic Legend`, `Euler's Heir`)\n"
                "• **🎃 Halloween Badges:** Candy milestones (`Candy Overlord`) and Jack-o'-Lantern pass progression (`The Great Pumpkin`)\n"
                "• **🔥 High-Tier Grind Badges:** Badges for 1-year study streaks, `Weekend Warrior`, `Triple Threat` (all 3 subjects in 1 day), and `JEE Sigma Mode` (12h daily grind!)\n"
                "• **💰 Scaled Chronocoin Payouts:** Every single newly-unlocked achievement immediately rewards a generous Chronocoin bonus!\n"
                f"*Check your badge book with `{p}achievements` or inspect specific categories with `{p}achievements <category>`.*"
            ),
            inline=False,
        )

        embed.add_field(
            name="✨ Complete Visual & UI Overhaul",
            value=(
                "Every single screen, card, and interaction in the bot has been redesigned from the ground up:\n"
                "• **🎨 Unified Embed System:** Clean typography, consistent brand color palettes, and crisp progress bars.\n"
                "• **📊 Refined Study & Stats Views:** Revamped `.stats`, `.profile`, `.session`, and `.balance` displaying both Chronocoins and Candy seamlessly.\n"
                "• **🛍️ Polished Collection & Shop Screens:** Modernized `.pets`, `.inventory`, and interactive `.candyshop` views.\n"
                "• **📑 Crystal-Clear Menus:** Streamlined `.help` keyword navigation and responsive buttons."
            ),
            inline=False,
        )

        embed.add_field(
            name="🎃 Halloween Seasonal Event Active",
            value=(
                "Don't forget the limited 10-day event currently running:\n"
                f"• `{p}pumpkin` — Level up your 1-per-account Jack-o'-Lantern season pass via study hours\n"
                f"• `{p}openbox <tier>` — Instantly open 100% drop-only Hallo-Boxes (no incubation!)\n"
                f"• `{p}candyshop` — Spend 🍬 Candy on the exclusive Pumpkaboo pet, limited titles, and Sugar Rush boosts!"
            ),
            inline=False,
        )

        embed.add_field(
            name="🚀 Commands to Try Right Now",
            value=(
                f"`{p}achievements` \u2014 View your unlocked & locked badges\n"
                f"`{p}balance` \u2014 Check your Chronocoins & Candy balances\n"
                f"`{p}pumpkin` \u2014 Check your Halloween Pass progress\n"
                f"`{p}help` \u2014 Browse the revamped command directory"
            ),
            inline=False,
        )

        avatar_url = ctx.bot.user.display_avatar.url if ctx.bot.user else None
        thumb_url = ctx.guild.icon.url if ctx.guild.icon else avatar_url
        if thumb_url:
            embed.set_thumbnail(url=thumb_url)
        embeds.set_footer(embed, "Chronos Study Bot · Keep grinding!")

        await ctx.send(content="@everyone", embed=embed)

    @commands.command(name="peg", aliases=["announce_beg", "begupdate"])
    @commands.guild_only()
    async def peg_cmd(self, ctx: commands.Context) -> None:
        """[Dev/Admin] Broadcast the major .beg 2.0 overhaul and JEE lore engine update."""
        if ctx.author.id != config.DEV_USER_ID and not ctx.author.guild_permissions.administrator:
            await ctx.send(embed=embeds.error_embed("This announcement command is restricted to server administrators and the bot developer."))
            return

        try:
            await ctx.message.delete()
        except (discord.Forbidden, discord.HTTPException):
            pass

        p = ctx.prefix or "."

        embed = embeds.base_embed(
            title="\U0001FA99 CHRONOS UPDATE \u00B7 The .beg 2.0 Lore Engine is LIVE!",
            description=(
                "> **Begging has never been so intellectually devastating.**\n"
                "> We've completely overhauled the `.beg` command from scratch! Gone are the generic 1-line messages. "
                "Introducing **The JEE Lore Engine**: 55+ bespoke academic encounters featuring iconic authors, "
                "feared professors, exam hall tragedies, and zero recycled lines.\n"
            ),
            color=0xF59E0B,
        )

        embed.add_field(
            name="\U0001F4DA 55+ Bespoke JEE Legends & Encounters",
            value=(
                "Every `.beg` roll now pits you against true academic royalty:\n"
                "\u2022 **Physics Pioneers:** Confront *Prof. H.C. Verma* (frictionless pulley monkeys), *I.E. Irodov* (Siberian differential equation frost), *D.C. Pandey*, *Halliday & Resnick*, and *David Morin*!\n"
                "\u2022 **Chemistry Titans:** Answer *J.D. Lee* on inert pair exceptions, *M.S. Chouhan* on Grignard reagents, *Peter Sykes* on curly arrows, and *Peter Atkins* on thermodynamic equilibrium!\n"
                "\u2022 **Mathematics Architects:** Classical geometry with *S.L. Loney (1893)*, improper integrals with *Vikas Gupta (The Black Book)*, and vectors with *G. Tewani*!\n"
                "\u2022 **Campus & Exam Lore:** Encounters with the *27th Jan Shift 1 Survivor*, the *Chief Hostel Warden*, *The Dummy School Registrar*, and the *OMR Scanner with a fatal row offset*!"
            ),
            inline=False,
        )

        embed.add_field(
            name="\U0001F9E0 Smart Anti-Repeat Sliding Window",
            value=(
                "\u2022 **Zero Repetition:** Chronos tracks an active **25-encounter memory window** per player. You'll cycle through diverse characters and dialogues without seeing repeats in a row!\n"
                "\u2022 **100% Satirical English:** Razor-sharp academic wit tailored strictly to the real competitive exam experience."
            ),
            inline=False,
        )

        embed.add_field(
            name="\u26A1 Jackpots & Seasonal Treat Drops",
            value=(
                "\u2022 **\U0001F3B0 Jackpot Rolls (8% Chance):** Impress legendary authors for an unexpected **up to 2.5x Chronocoin bounty**!\n"
                f"\u2022 **\U0001F383 Halloween Event Bonus:** A 25% chance on every beg to find a **Hallo-Box + \U0001F36C Candy**!\n"
                f"\u2022 **\u23F1\uFE0F Short Cooldown:** Quick to use between study pomodoro blocks."
            ),
            inline=False,
        )

        embed.add_field(
            name="\U0001F680 Try It Out Right Now",
            value=(
                f"`{p}beg` \u2014 Go beg an author or professor for mercy and Chronocoins\n"
                f"`{p}balance` \u2014 Check your updated Chronocoin & Candy balance\n"
                f"`{p}achievements` \u2014 Check your unlocked badges (161 badges live!)\n"
                f"`{p}pumpkin` \u2014 Track your Halloween Pass progress"
            ),
            inline=False,
        )

        avatar_url = ctx.bot.user.display_avatar.url if ctx.bot.user else None
        thumb_url = ctx.guild.icon.url if ctx.guild.icon else avatar_url
        if thumb_url:
            embed.set_thumbnail(url=thumb_url)
        embeds.set_footer(embed, "Chronos Study Bot · Study hard, beg harder!")

        await ctx.send(content="@everyone", embed=embed)

    @add_time_cmd.error
    @add_xp_cmd.error
    @add_coins_cmd.error
    @remove_time_cmd.error
    @remove_xp_cmd.error
    @remove_coins_cmd.error
    @add_candy_cmd.error
    @add_box_cmd.error
    @add_pass_time_cmd.error
    @check_db_cmd.error
    @force_seed_cmd.error
    @sync_guild_cmd.error
    @backup_db_cmd.error
    @restore_db_cmd.error
    async def dev_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.CheckFailure):
            await ctx.send(embed=embeds.error_embed("This command is restricted to the bot's developer."))
        elif isinstance(error, commands.MemberNotFound):
            await ctx.send(embed=embeds.error_embed("I couldn't find that member."))
        elif isinstance(error, commands.MissingRequiredArgument):
            await ctx.send(embed=embeds.error_embed(
                f"Usage: `{ctx.prefix}{ctx.command.name} @user <amount>` \u2014 see `{ctx.prefix}help`."
            ))
        elif isinstance(error, commands.BadArgument):
            await ctx.send(embed=embeds.error_embed(str(error)))
        else:
            raise error


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Dev(bot))
