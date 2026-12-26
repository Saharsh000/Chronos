"""Work Shift challenges for the reworked `.work` / `.grind` command.

Replaces the old instant "free money" button with quick 5-15 second
JEE/Coaching-TA mini-shifts across 4 rotating stations:
  1. Physics Desk       (procedural mechanics/circuits/optics mental math)
  2. Chem Lab Bench     (procedural pH/stoichiometry/organic checks)
  3. Maths Sprint       (procedural determinants/logs/combinatorics/calc)
  4. Coaching Grader    (spot-the-flaw / concept verification audits)
"""
from __future__ import annotations

import random
from collections import deque
from dataclasses import dataclass
from typing import Callable, Optional

HISTORY_CAPACITY = 20
_USER_HISTORY: dict[int, deque[str]] = {}


@dataclass(frozen=True)
class WorkTask:
    id: str
    role: str
    emoji: str
    subject: str
    prompt: str
    options: tuple[str, str, str, str]
    correct_index: int
    explanation: str

    def to_dict(self, include_answer: bool = True) -> dict:
        data = {
            "id": self.id,
            "role": self.role,
            "emoji": self.emoji,
            "subject": self.subject,
            "prompt": self.prompt,
            "options": list(self.options),
        }
        if include_answer:
            data["correct_index"] = self.correct_index
            data["explanation"] = self.explanation
        return data


def _shuffle_options(correct_val: str, distractors: list[str]) -> tuple[tuple[str, str, str, str], int]:
    """Combine correct_val with 3 unique distractors and return shuffled 4-tuple + correct_index."""
    pool: list[str] = []
    seen = {correct_val}
    for d in distractors:
        if d not in seen:
            seen.add(d)
            pool.append(d)
        if len(pool) == 3:
            break
    while len(pool) < 3:
        pool.append(f"None ({len(pool) + 1})")
    items = [correct_val, *pool[:3]]
    random.shuffle(items)
    idx = items.index(correct_val)
    return (items[0], items[1], items[2], items[3]), idx


# --------------------------------------------------------------------- #
# Procedural generators (fresh numbers every shift — zero memorization)
# --------------------------------------------------------------------- #
def _gen_kinetic_energy() -> WorkTask:
    m = random.choice([2, 3, 4, 5, 6, 8, 10])
    v = random.choice([4, 6, 8, 10, 12, 14])
    ke = (m * v * v) // 2
    d1 = m * v * v
    d2 = (m * v) // 2
    d3 = ke + m * v
    opts, idx = _shuffle_options(f"{ke} J", [f"{d1} J", f"{d2} J", f"{d3} J"])
    return WorkTask(
        id="phy_ke",
        role="Physics Lab TA",
        emoji="⚡",
        subject="Physics",
        prompt=f"Grade this sheet fast: a **{m} kg** block moves at **{v} m/s**. What is its kinetic energy?",
        options=opts,
        correct_index=idx,
        explanation=f"KE = ½mv² = ½ × {m} × {v}² = {ke} J.",
    )


def _gen_capacitor_energy() -> WorkTask:
    c_uF = random.choice([2, 4, 6, 8, 10, 12])
    v = random.choice([10, 20, 30, 50])
    energy_uJ = (c_uF * v * v) // 2
    if energy_uJ >= 1000 and energy_uJ % 1000 == 0:
        unit, scale = "mJ", 1000
    else:
        unit, scale = "µJ", 1
    ans = energy_uJ // scale
    d1 = (c_uF * v * v) // scale
    d2 = (c_uF * v) // 2
    d3 = ans + (10 if unit == "mJ" else 50)
    opts, idx = _shuffle_options(f"{ans} {unit}", [f"{d1} {unit}", f"{d2} {unit}", f"{d3} {unit}"])
    return WorkTask(
        id="phy_cap",
        role="Electrostatics Bench",
        emoji="🔋",
        subject="Physics",
        prompt=f"Verify capacitor energy before testing: **{c_uF} µF** charged to **{v} V**. Stored energy?",
        options=opts,
        correct_index=idx,
        explanation=f"U = ½CV² = ½ × {c_uF} µF × ({v} V)² = {ans} {unit}.",
    )


def _gen_joule_heating() -> WorkTask:
    current = random.choice([2, 3, 4, 5, 6])
    res = random.choice([3, 4, 5, 6, 8, 10])
    power = current * current * res
    d1 = current * res
    d2 = current * res * res
    d3 = power + current * res
    opts, idx = _shuffle_options(f"{power} W", [f"{d1} W", f"{d2} W", f"{d3} W"])
    return WorkTask(
        id="phy_power",
        role="Circuit Inspector",
        emoji="🔌",
        subject="Physics",
        prompt=f"A **{current} A** steady current flows through a **{res} Ω** resistor. Power dissipated?",
        options=opts,
        correct_index=idx,
        explanation=f"P = I²R = {current}² × {res} = {power} W.",
    )


def _gen_equivalent_resistance() -> WorkTask:
    pair = random.choice([(6, 3, 2), (12, 4, 3), (12, 6, 4), (20, 5, 4), (30, 15, 10), (60, 20, 15)])
    r1, r2, req = pair
    series = r1 + r2
    opts, idx = _shuffle_options(f"{req} Ω", [f"{series} Ω", f"{req + 1} Ω", f"{r1 - r2} Ω"])
    return WorkTask(
        id="phy_parallel_r",
        role="Circuit Inspector",
        emoji="🧲",
        subject="Physics",
        prompt=f"Quick bench check: **{r1} Ω** and **{r2} Ω** resistors are wired in **parallel**. Equivalent resistance?",
        options=opts,
        correct_index=idx,
        explanation=f"R_eq = ({r1}×{r2})/({r1}+{r2}) = {req} Ω.",
    )


def _gen_projectile_height() -> WorkTask:
    u = random.choice([20, 30, 40, 50, 60])
    h = (u * u) // 20
    opts, idx = _shuffle_options(f"{h} m", [f"{h * 2} m", f"{u} m", f"{h // 2 + 5} m"])
    return WorkTask(
        id="phy_proj",
        role="Mechanics Grader",
        emoji="🎯",
        subject="Physics",
        prompt=f"A ball is thrown straight up at **{u} m/s** (`g = 10 m/s²`). Maximum height reached?",
        options=opts,
        correct_index=idx,
        explanation=f"H = u²/(2g) = {u}²/20 = {h} m.",
    )


def _gen_lens_power() -> WorkTask:
    f_cm = random.choice([10, 20, 25, 40, 50, -20, -25, -50])
    power = round(100 / f_cm, 1)
    p_str = f"{power:+.1f} D".replace(".0 D", " D")
    wrong_sign = f"{-power:+.1f} D".replace(".0 D", " D")
    d2 = f"{round(power * 2, 1):+.1f} D".replace(".0 D", " D")
    d3 = f"{round(power / 2, 1):+.1f} D".replace(".0 D", " D")
    opts, idx = _shuffle_options(p_str, [wrong_sign, d2, d3])
    return WorkTask(
        id="phy_lens",
        role="Optics Lab Assistant",
        emoji="🔭",
        subject="Physics",
        prompt=f"Check the lens box label: focal length `f = {f_cm:+d} cm`. Optical power of the lens?",
        options=opts,
        correct_index=idx,
        explanation=f"P = 100 / f(cm) = 100 / ({f_cm}) = {p_str}.",
    )


def _gen_chem_ph() -> WorkTask:
    exp = random.choice([1, 2, 3, 4, 5])
    is_base = random.choice([False, True])
    if is_base:
        ph = 14 - exp
        formula = random.choice(["NaOH", "KOH"])
        opts, idx = _shuffle_options(f"pH {ph}", [f"pH {exp}", f"pH {ph - 1}", f"pH {7 + exp}"])
        explanation = f"Strong base {formula} gives [OH⁻] = 10⁻{exp} M → pOH = {exp} → pH = 14 − {exp} = {ph}."
    else:
        ph = exp
        formula = random.choice(["HCl", "HNO₃"])
        opts, idx = _shuffle_options(f"pH {ph}", [f"pH {14 - exp}", f"pH {exp + 2}", f"pH {max(0, exp - 1)}"])
        explanation = f"Strong acid {formula} gives [H⁺] = 10⁻{exp} M → pH = {ph}."
    return WorkTask(
        id="chem_ph",
        role="Chem Titration Desk",
        emoji="🧪",
        subject="Chemistry",
        prompt=f"Verify the buffer log: what is the pH of a **10⁻{exp} M {formula}** aqueous solution at 25 °C?",
        options=opts,
        correct_index=idx,
        explanation=explanation,
    )


def _gen_chem_dilution() -> WorkTask:
    m1 = random.choice([2, 3, 4, 5, 6])
    v1 = random.choice([20, 25, 40, 50])
    factor = random.choice([2, 4, 5])
    v2 = v1 * factor
    m2 = (m1 * v1) / v2
    m2_fmt = f"{m2:g} M"
    d1 = f"{m1 * factor:g} M"
    d2 = f"{m2 * 2:g} M"
    d3 = f"{m2 / 2:g} M"
    opts, idx = _shuffle_options(m2_fmt, [d1, d2, d3])
    return WorkTask(
        id="chem_dilute",
        role="Stockroom Chemist",
        emoji="⚗️",
        subject="Chemistry",
        prompt=f"You dilute **{v1} mL** of **{m1} M HCl** with water up to a final volume of **{v2} mL**. Final molarity?",
        options=opts,
        correct_index=idx,
        explanation=f"M₁V₁ = M₂V₂ → ({m1})({v1}) = M₂({v2}) → M₂ = {m2_fmt}.",
    )


def _gen_maths_det() -> WorkTask:
    a, b, c, d = random.randint(2, 7), random.randint(1, 5), random.randint(1, 5), random.randint(2, 7)
    det = a * d - b * c
    opts, idx = _shuffle_options(
        str(det),
        [str(a * d + b * c), str(b * c - a * d), str(a * b - c * d)],
    )
    return WorkTask(
        id="math_det",
        role="Maths TA Desk",
        emoji="🧮",
        subject="Maths",
        prompt=f"Check this 2×2 determinant quickly: `det([[{a}, {b}], [{c}, {d}]])` = ?",
        options=opts,
        correct_index=idx,
        explanation=f"ad − bc = ({a})({d}) − ({b})({c}) = {det}.",
    )


def _gen_maths_log() -> WorkTask:
    base, power = random.choice([(2, 5), (2, 6), (2, 7), (3, 4), (3, 5), (4, 3), (5, 3), (5, 4)])
    val = base ** power
    opts, idx = _shuffle_options(str(power), [str(power + 1), str(power - 1), str(base * power)])
    return WorkTask(
        id="math_log",
        role="Maths TA Desk",
        emoji="📐",
        subject="Maths",
        prompt=f"Evaluate quickly for a student's homework: **log_{base}({val})** = ?",
        options=opts,
        correct_index=idx,
        explanation=f"{base}^{power} = {val}, so log_{base}({val}) = {power}.",
    )


def _gen_maths_ncr() -> WorkTask:
    pairs = [(5, 2, 10), (6, 2, 15), (6, 3, 20), (7, 2, 21), (7, 3, 35), (8, 2, 28), (9, 2, 36)]
    n, r, ans = random.choice(pairs)
    perm = ans * (2 if r == 2 else 6)
    opts, idx = _shuffle_options(str(ans), [str(perm), str(ans + r), str(n * r)])
    return WorkTask(
        id="math_ncr",
        role="Combinatorics Desk",
        emoji="🎲",
        subject="Maths",
        prompt=f"Grading sheet check: how many ways can you pick **{r}** problems out of **{n}** (`{n}C{r}`)?",
        options=opts,
        correct_index=idx,
        explanation=f"{n}C{r} = {ans}.",
    )


def _gen_maths_deriv() -> WorkTask:
    a = random.choice([2, 3, 4, 5])
    b = random.choice([2, 3, 4, 6])
    x = random.choice([1, 2, 3])
    # f(x) = a*x^2 - b*x  => f'(x) = 2ax - b
    ans = 2 * a * x - b
    opts, idx = _shuffle_options(
        str(ans),
        [str(a * x * x - b * x), str(2 * a * x + b), str(a * x - b)],
    )
    return WorkTask(
        id="math_deriv",
        role="Calculus Proofreader",
        emoji="📈",
        subject="Maths",
        prompt=f"If `f(x) = {a}x² − {b}x`, what is **`f'({x})`**?",
        options=opts,
        correct_index=idx,
        explanation=f"f'(x) = {2 * a}x − {b}, so f'({x}) = {2 * a}({x}) − {b} = {ans}.",
    )


def _gen_maths_dot() -> WorkTask:
    ax, ay, az = random.randint(1, 5), random.randint(-4, 4), random.randint(1, 4)
    bx, by, bz = random.randint(1, 5), random.randint(1, 5), random.randint(-3, 4)
    dot = ax * bx + ay * by + az * bz
    d1 = ax * bx - ay * by + az * bz
    d2 = dot + random.choice([3, -4, 5])
    d3 = (ax + bx) + (ay + by) + (az + bz)
    opts, idx = _shuffle_options(str(dot), [str(d1), str(d2), str(d3)])
    return WorkTask(
        id="math_dot",
        role="Vector Audit",
        emoji="🧭",
        subject="Maths",
        prompt=f"Compute the dot product: **({ax}i {ay:+d}j {az:+d}k) · ({bx}i {by:+d}j {bz:+d}k)**",
        options=opts,
        correct_index=idx,
        explanation=f"({ax})({bx}) + ({ay})({by}) + ({az})({bz}) = {dot}.",
    )


_PROCEDURAL_GENERATORS: list[Callable[[], WorkTask]] = [
    _gen_kinetic_energy,
    _gen_capacitor_energy,
    _gen_joule_heating,
    _gen_equivalent_resistance,
    _gen_projectile_height,
    _gen_lens_power,
    _gen_chem_ph,
    _gen_chem_dilution,
    _gen_maths_det,
    _gen_maths_log,
    _gen_maths_ncr,
    _gen_maths_deriv,
    _gen_maths_dot,
]


# --------------------------------------------------------------------- #
# Curated JEE / TA Audit questions (options get shuffled dynamically)
# --------------------------------------------------------------------- #
_STATIC_BANK: list[tuple[str, str, str, str, str, str, list[str], str]] = [
    (
        "audit_plank", "Grader Audit", "📏", "Physics",
        "A student wrote `[M L² T⁻²]` as the dimensional formula for **Planck's constant h**. What is the true dimension of `h`?",
        "[M L² T⁻¹]", ["[M L² T⁻²]", "[M L T⁻¹]", "[M L² T⁻³]"],
        "h = E / ν → [M L² T⁻²] / [T⁻¹] = [M L² T⁻¹].",
    ),
    (
        "audit_sf6", "Chem Lab Bench", "🔬", "Chemistry",
        "Identify the **hybridization** and geometry of sulfur in **SF₆** before logging the reagent card:",
        "sp³d², Octahedral", ["sp³d, Trigonal bipyramidal", "sp³d², Square planar", "sp³, Tetrahedral"],
        "Sulfur forms 6 sigma bonds with 0 lone pairs → steric number 6 → sp³d² octahedral.",
    ),
    (
        "audit_ozonolysis", "Organic Bench", "🧬", "Chemistry",
        "Reductive ozonolysis (`O₃, Zn/H₂O`) of **2-butene** yields which single carbonyl product?",
        "Ethanal (CH₃CHO)", ["Propanone", "Methanal (HCHO)", "Ethanoic acid"],
        "Cleaving CH₃-CH=CH-CH₃ at the double bond gives 2 equivalents of CH₃CHO.",
    ),
    (
        "audit_cannizzaro", "Organic Bench", "⚗️", "Chemistry",
        "Which aldehyde undergoes the **Cannizzaro reaction** with conc. NaOH?",
        "Benzaldehyde (C₆H₅CHO)", ["Acetaldehyde (CH₃CHO)", "Propanal", "Butanal"],
        "Cannizzaro requires an aldehyde with **no α-hydrogen** (HCHO or C₆H₅CHO).",
    ),
    (
        "audit_quantum", "Quantum Checker", "⚛️", "Chemistry",
        "Spot the **invalid** quantum number set `(n, l, m, s)` submitted on an answer script:",
        "(3, 3, -1, +½)", ["(3, 2, -2, -½)", "(4, 0, 0, +½)", "(2, 1, 0, -½)"],
        "`l` must be strictly less than `n` (`0 ≤ l ≤ n−1`), so `n=3, l=3` is impossible.",
    ),
    (
        "audit_escape", "Astrophysics Desk", "🚀", "Physics",
        "How does escape velocity `v_e` from a planet relate to low-orbit speed `v_o` near its surface?",
        "v_e = √2 · v_o", ["v_e = 2 · v_o", "v_e = v_o / √2", "v_e = √3 · v_o"],
        "v_e = √(2gR) and v_o = √(gR), hence v_e = √2 · v_o.",
    ),
    (
        "audit_carnot", "Thermo Bench", "🔥", "Physics",
        "A Carnot engine operates between **600 K** and **300 K**. What is its maximum theoretical efficiency?",
        "50%", ["25%", "66.7%", "100%"],
        "η = 1 − T_cold/T_hot = 1 − 300/600 = 0.5 = 50%.",
    ),
    (
        "audit_wheatstone", "Circuit Inspector", "🎛️", "Physics",
        "In a balanced **Wheatstone bridge**, what current flows through the central galvanometer branch?",
        "0 A", ["I / 2", "I / 4", "Depends on battery EMF"],
        "At balance, potentials across the galvanometer terminals are equal, so I_g = 0 A.",
    ),
    (
        "audit_bernoulli", "Fluids Desk", "🌊", "Physics",
        "Along a horizontal streamline in ideal incompressible flow, if fluid speed **increases**, static pressure:",
        "Decreases", ["Increases", "Remains constant", "Becomes zero"],
        "By Bernoulli's equation P + ½ρv² = constant (horizontal), higher v lowers static P.",
    ),
    (
        "audit_sinx", "Calculus Proofreader", "📉", "Maths",
        "Quick standard limit check: what is `lim(x → 0) (1 − cos x) / x²`?",
        "1/2", ["1", "0", "2"],
        "1 − cos x ≈ x²/2 as x → 0, so the limit equals 1/2.",
    ),
    (
        "audit_amgm", "Inequality Desk", "⚖️", "Maths",
        "For any real `x > 0`, what is the **minimum** value of `x + 9/x`?",
        "6", ["3", "9", "4.5"],
        "By AM ≥ GM: (x + 9/x)/2 ≥ √(x · 9/x) = 3 → minimum sum = 6 at x = 3.",
    ),
    (
        "audit_eigen", "Matrix Audit", "📊", "Maths",
        "For two perpendicular non-zero vectors **a** and **b**, what is the value of `|a × b|`?",
        "|a||b|", ["0", "½|a||b|", "|a| + |b|"],
        "θ = 90°, so sin θ = 1 and |a × b| = |a||b|.",
    ),
    (
        "audit_lucas", "Chem Lab Bench", "🧪", "Chemistry",
        "Which alcohol gives immediate turbidity at room temperature with **Lucas reagent** (`conc. HCl + ZnCl₂`)?",
        "tert-Butyl alcohol (3°)", ["Ethanol (1°)", "Isopropyl alcohol (2°)", "Methanol"],
        "3° alcohols form the most stable carbocation, reacting almost instantaneously.",
    ),
    (
        "audit_noble", "Inorganic Desk", "💎", "Chemistry",
        "Spot the **molecular shape** of **XeF₄** correctly:",
        "Square planar", ["Tetrahedral", "See-saw", "Trigonal bipyramidal"],
        "XeF₄ has 4 bond pairs + 2 lone pairs (sp³d²) → square planar.",
    ),
]


def generate_work_task(user_id: int) -> WorkTask:
    """Return a fresh WorkTask, avoiding repeating the user's recent task IDs."""
    history = _USER_HISTORY.setdefault(user_id, deque(maxlen=HISTORY_CAPACITY))

    # 70% procedural dynamic problems (infinite variation), 30% curated JEE audits
    prefer_procedural = random.random() < 0.70
    if prefer_procedural:
        candidates = [g for g in _PROCEDURAL_GENERATORS]
        random.shuffle(candidates)
        for gen in candidates:
            task = gen()
            if task.id not in history:
                history.append(task.id)
                return task
        task = random.choice(_PROCEDURAL_GENERATORS)()
        history.append(task.id)
        return task

    shuffled_static = list(_STATIC_BANK)
    random.shuffle(shuffled_static)
    for row in shuffled_static:
        tid, role, emoji, subject, prompt, correct, wrongs, expl = row
        if tid not in history:
            opts, idx = _shuffle_options(correct, wrongs)
            history.append(tid)
            return WorkTask(
                id=tid, role=role, emoji=emoji, subject=subject,
                prompt=prompt, options=opts, correct_index=idx, explanation=expl,
            )

    task = random.choice(_PROCEDURAL_GENERATORS)()
    history.append(task.id)
    return task
