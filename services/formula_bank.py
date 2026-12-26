"""Local JEE Main & Advanced Formula / NCERT Statement Trivia Bank.

Loads all JSON question files from `data/formulas/*.json` (plus optional
`data/formula_bank.json`), aligns them with `data/syllabus.json` (89 chapters,
737 topics across Physics, Chemistry, and Mathematics), serves randomized
non-repeating questions filtered by subject / unit (section) / chapter /
topic / exam, and grades answers locally without external network calls.
"""
from __future__ import annotations

import json
import logging
import random
import threading
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Optional

from services.cja import get_chapter_by_id, get_subjects, get_syllabus

log = logging.getLogger("formula_bank")

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
FORMULAS_DIR = DATA_DIR / "formulas"
SINGLE_BANK_FILE = DATA_DIR / "formula_bank.json"

_LOCK = threading.RLock()
_QUESTIONS: Optional[list[dict[str, Any]]] = None
_ACTIVE_ANSWERS: dict[str, dict[str, Any]] = {}
_USER_HISTORY: dict[int, deque[str]] = {}
HISTORY_CAPACITY = 80
MAX_ACTIVE_ANSWERS = 2000


def _syllabus_indexes() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, str]]]:
    """Build lookup maps: chapters_by_id, subjects_by_id, topics_by_chapter[ch_id][top_id] = topic_name."""
    subjects_by_id: dict[str, dict[str, Any]] = {}
    chapters_by_id: dict[str, dict[str, Any]] = {}
    topics_by_ch: dict[str, dict[str, str]] = {}
    for s in get_subjects():
        sid = str(s.get("id", "")).lower()
        subjects_by_id[sid] = s
        for ch in s.get("chapters", []):
            cid = str(ch.get("id", "")).lower()
            chapters_by_id[cid] = ch
            topics_by_ch[cid] = {
                str(t.get("id", "")).lower(): str(t.get("name", t.get("id", "")))
                for t in ch.get("topics", [])
            }
    return subjects_by_id, chapters_by_id, topics_by_ch


def _normalize_options(raw_opts: Any) -> list[dict[str, str]]:
    """Accept dict {'A': '...', ...} or list [{'key': 'A', 'text': '...'}, ...]."""
    if isinstance(raw_opts, dict):
        return [
            {"key": str(k).strip().upper(), "text": str(v).strip()}
            for k, v in raw_opts.items()
            if str(k).strip().upper() in ("A", "B", "C", "D")
        ]
    if isinstance(raw_opts, list):
        out: list[dict[str, str]] = []
        for idx, item in enumerate(raw_opts):
            if isinstance(item, dict):
                key = str(item.get("key") or ("ABCD"[idx] if idx < 4 else "")).strip().upper()
                text = str(item.get("text", "")).strip()
            else:
                key = "ABCD"[idx] if idx < 4 else ""
                text = str(item).strip()
            if key in ("A", "B", "C", "D") and text:
                out.append({"key": key, "text": text})
        return out
    return []


def _should_keep_option_order(q: dict[str, Any], options: list[dict[str, str]]) -> bool:
    """Avoid shuffling A/B/C/D when option labels refer to Statement I/II, Assertion/Reason, or Both/Neither."""
    if q.get("shuffle_options") is False:
        return True
    q_type = str(q.get("type") or "").lower()
    if q_type in ("assertion_reason", "statements"):
        return True
    joined = " ".join(o["text"].lower() for o in options)
    markers = ("both a and b", "both statement", "neither", "assertion", "all of the above", "none of the above")
    return any(m in joined for m in markers)


def _normalize_entry(
    raw: dict[str, Any],
    subjects_by_id: dict[str, dict[str, Any]],
    chapters_by_id: dict[str, dict[str, Any]],
    topics_by_ch: dict[str, dict[str, str]],
) -> Optional[dict[str, Any]]:
    """Normalize a raw formula question JSON dict into Chronos's internal format."""
    if not isinstance(raw, dict):
        return None
    qid = str(raw.get("id") or "").strip()
    question_text = str(raw.get("question") or "").strip()
    options = _normalize_options(raw.get("options"))
    ans_key = str(raw.get("answer") or "").strip().upper()
    if not qid or not question_text or len(options) != 4 or ans_key not in {o["key"] for o in options}:
        return None

    ch_raw = raw.get("chapter")
    ch_id = str(ch_raw.get("id") if isinstance(ch_raw, dict) else (ch_raw or "")).strip().lower()
    ch_meta = chapters_by_id.get(ch_id) or get_chapter_by_id(ch_id)

    sub_raw = raw.get("subject")
    sub_id = str(sub_raw.get("id") if isinstance(sub_raw, dict) else (sub_raw or "")).strip().lower()
    if sub_id in ("math", "maths"):
        sub_id = "mathematics"
    elif sub_id in ("phy", "phys"):
        sub_id = "physics"
    elif sub_id == "chem":
        sub_id = "chemistry"
    if not sub_id and ch_meta:
        sub_id = str(ch_meta.get("subject", "")).lower()
    sub_meta = subjects_by_id.get(sub_id, {})

    sec_name = str(
        raw.get("section")
        or (ch_raw.get("section") if isinstance(ch_raw, dict) else None)
        or (ch_meta.get("section") if ch_meta else None)
        or "General"
    ).strip()

    top_raw = raw.get("topic")
    top_id = str(top_raw.get("id") if isinstance(top_raw, dict) else (top_raw or "")).strip().lower()
    top_name = (
        (top_raw.get("name") if isinstance(top_raw, dict) else None)
        or raw.get("topic_name")
        or topics_by_ch.get(ch_id, {}).get(top_id)
        or (top_id.replace("-", " ").title() if top_id else "Core Formula")
    )

    exam_val = raw.get("exam")
    if isinstance(exam_val, dict):
        exam_id = str(exam_val.get("id", "main")).lower()
    else:
        exam_id = str(exam_val or "main").lower()
    if exam_id not in ("main", "advanced"):
        exam_id = "main"
    exam_name = "JEE Advanced" if exam_id == "advanced" else "JEE Main"

    diff = str(raw.get("difficulty") or ("medium" if exam_id == "main" else "hard")).lower()
    if diff not in ("easy", "medium", "hard"):
        diff = "medium"

    category = str(raw.get("category") or "formula").strip().lower()
    cat_label = {
        "formula": "Formula Recall",
        "ncert_statement": "NCERT Statement",
        "condition_limit": "Conditions & Limits",
        "exception": "Exception & Trend",
        "reagent_test": "Reagent / Named Rxn",
        "theorem": "Theorem & Property",
        "graph_relation": "Graph & Scaling",
    }.get(category, "Formula Edition")

    return {
        "id": qid,
        "base_id": qid,
        "edition": "formula",
        "category": category,
        "exam": {"id": exam_id, "name": f"{exam_name} · Formula"},
        "subject": {"id": sub_id, "name": sub_meta.get("name", sub_id.capitalize())},
        "chapter": {
            "id": ch_id,
            "name": ch_meta.get("name", ch_id.replace("-", " ").title()) if ch_meta else ch_id.replace("-", " ").title(),
            "section": sec_name,
        },
        "topic": {"id": top_id or "core-formula", "name": str(top_name)},
        "type": {"id": "single", "name": cat_label, "instructions": "Choose the one correct option."},
        "difficulty": diff,
        "question": question_text,
        "options": options,
        "keep_order": _should_keep_option_order(raw, options),
        "answer_key": ans_key,
        "concept": str(raw.get("concept") or f"{cat_label}: {top_name}").strip(),
        "explanation": str(raw.get("explanation") or "Review this standard JEE formula/NCERT rule.").strip(),
    }


def _iter_raw_items(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for key in ("questions", "formulas", "items", "entries", "data"):
            val = payload.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return []


def load_formula_bank(force: bool = False) -> list[dict[str, Any]]:
    """Load and index all Formula Edition questions from `data/formulas/*.json` and `data/formula_bank.json`."""
    global _QUESTIONS
    with _LOCK:
        if _QUESTIONS is not None and not force:
            return _QUESTIONS

        subjects_by_id, chapters_by_id, topics_by_ch = _syllabus_indexes()
        files: list[Path] = []
        if SINGLE_BANK_FILE.exists():
            files.append(SINGLE_BANK_FILE)
        if FORMULAS_DIR.exists():
            files.extend(sorted(FORMULAS_DIR.glob("*.json")))

        seen_ids: set[str] = set()
        loaded: list[dict[str, Any]] = []
        for path in files:
            try:
                raw_json = json.loads(path.read_text(encoding="utf-8"))
            except Exception as e:
                log.warning("Failed to parse formula file %s: %s", path, e)
                continue
            for item in _iter_raw_items(raw_json):
                norm = _normalize_entry(item, subjects_by_id, chapters_by_id, topics_by_ch)
                if norm is None:
                    continue
                if norm["id"] in seen_ids:
                    continue
                seen_ids.add(norm["id"])
                loaded.append(norm)

        _QUESTIONS = loaded
        log.info("Loaded %d Formula Edition trivia questions from %d file(s).", len(loaded), len(files))
        return _QUESTIONS


def reload_formula_bank() -> int:
    """Reload formula JSON files from disk and return the question count."""
    return len(load_formula_bank(force=True))


def get_formula_stats() -> dict[str, Any]:
    """Return Formula Edition counts grouped by subject, unit (section), chapter, and exam."""
    qs = load_formula_bank()
    by_subject: dict[str, int] = {}
    by_section: dict[str, dict[str, int]] = {}
    by_chapter: dict[str, int] = {}
    by_exam: dict[str, int] = {"main": 0, "advanced": 0}
    topics_seen: set[str] = set()

    for q in qs:
        sid = q["subject"]["id"]
        sec = q["chapter"]["section"]
        cid = q["chapter"]["id"]
        tid = q["topic"]["id"]
        ex = q["exam"]["id"]
        by_subject[sid] = by_subject.get(sid, 0) + 1
        by_section.setdefault(sid, {})[sec] = by_section.get(sid, {}).get(sec, 0) + 1
        if cid:
            by_chapter[cid] = by_chapter.get(cid, 0) + 1
        if tid:
            topics_seen.add(f"{cid}:{tid}")
        if ex in by_exam:
            by_exam[ex] += 1

    return {
        "total": len(qs),
        "by_subject": by_subject,
        "by_section": by_section,
        "by_chapter": by_chapter,
        "by_exam": by_exam,
        "chapters": len(by_chapter),
        "topics": len(topics_seen),
    }


def _match_questions(
    subject: Optional[str] = None,
    section: Optional[str] = None,
    chapter: Optional[str] = None,
    topic: Optional[str] = None,
    exam: Optional[str] = None,
) -> list[dict[str, Any]]:
    qs = load_formula_bank()
    sub_f = subject.strip().lower() if subject else None
    sec_f = section.strip().lower() if section else None
    ch_f = chapter.strip().lower() if chapter else None
    top_f = topic.strip().lower() if topic else None
    ex_f = exam.strip().lower() if exam and exam.strip().lower() in ("main", "advanced") else None

    out = []
    for q in qs:
        if sub_f and q["subject"]["id"].lower() != sub_f:
            continue
        if sec_f and q["chapter"]["section"].lower() != sec_f:
            continue
        if ch_f and q["chapter"]["id"].lower() != ch_f:
            continue
        if top_f and q["topic"]["id"].lower() != top_f:
            continue
        if ex_f and q["exam"]["id"].lower() != ex_f:
            continue
        out.append(q)
    return out


def _prepare_round(entry: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Produce a public question payload (no answer) and its matching local answer record."""
    opts = [{"key": o["key"], "text": o["text"]} for o in entry["options"]]
    correct_text = next((o["text"] for o in opts if o["key"] == entry["answer_key"]), "")
    correct_key = entry["answer_key"]

    if not entry.get("keep_order"):
        texts = [o["text"] for o in opts]
        random.shuffle(texts)
        opts = [{"key": k, "text": txt} for k, txt in zip(("A", "B", "C", "D"), texts)]
        correct_key = next(o["key"] for o in opts if o["text"] == correct_text)

    round_id = f"frm_{entry['base_id']}_{uuid.uuid4().hex[:8]}"
    marks_correct = 4

    public_q = {
        "id": round_id,
        "base_id": entry["base_id"],
        "edition": "formula",
        "category": entry["category"],
        "exam": dict(entry["exam"]),
        "subject": dict(entry["subject"]),
        "chapter": dict(entry["chapter"]),
        "topic": dict(entry["topic"]),
        "type": dict(entry["type"]),
        "difficulty": entry["difficulty"],
        "marking": {"correct": marks_correct, "incorrect": -1},
        "question": entry["question"],
        "options": opts,
        "verified": True,
    }
    answer_record = {
        "result": "correct",
        "correct": True,
        "marks": marks_correct,
        "marking": {"correct": marks_correct, "incorrect": -1},
        "answer": {"options": [correct_key], "integer": None, "display": correct_key},
        "explanation": entry["explanation"],
        "concept": entry["concept"],
    }
    return public_q, answer_record


def get_question(
    subject: Optional[str] = None,
    section: Optional[str] = None,
    chapter: Optional[str] = None,
    topic: Optional[str] = None,
    exam: Optional[str] = None,
    user_id: Optional[int] = None,
) -> Optional[dict[str, Any]]:
    """Pick a Formula Edition question matching filters and register its round answer key."""
    candidates = _match_questions(subject=subject, section=section, chapter=chapter, topic=topic, exam=exam)
    if not candidates:
        return None

    chosen: dict[str, Any]
    if user_id is not None:
        hist = _USER_HISTORY.setdefault(user_id, deque(maxlen=HISTORY_CAPACITY))
        fresh = [q for q in candidates if q["base_id"] not in hist]
        chosen = random.choice(fresh if fresh else candidates)
        hist.append(chosen["base_id"])
    else:
        chosen = random.choice(candidates)

    public_q, answer_record = _prepare_round(chosen)
    with _LOCK:
        if len(_ACTIVE_ANSWERS) >= MAX_ACTIVE_ANSWERS:
            # Evict oldest half of ephemeral round keys
            for old_key in list(_ACTIVE_ANSWERS.keys())[: MAX_ACTIVE_ANSWERS // 2]:
                _ACTIVE_ANSWERS.pop(old_key, None)
        _ACTIVE_ANSWERS[public_q["id"]] = answer_record
    return public_q


def is_formula_question(question_id: str) -> bool:
    return str(question_id).startswith("frm_") or str(question_id) in _ACTIVE_ANSWERS


def check_answer(
    question_id: str,
    answer: Optional[str | int] = None,
    answer_record: Optional[dict[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    """Grade a Formula Edition round answer locally (or reveal if answer is None)."""
    with _LOCK:
        rec = answer_record or _ACTIVE_ANSWERS.get(str(question_id))
    if not rec:
        return None

    if answer is None or answer == "NONE" or answer == "":
        return {
            "result": "unattempted",
            "correct": False,
            "marks": 0,
            "marking": rec["marking"],
            "answer": rec["answer"],
            "explanation": rec["explanation"],
            "concept": rec["concept"],
        }

    picked = str(answer).strip().upper()
    is_correct = picked in rec["answer"]["options"]
    return {
        "result": "correct" if is_correct else "incorrect",
        "correct": is_correct,
        "marks": rec["marking"]["correct"] if is_correct else rec["marking"]["incorrect"],
        "marking": rec["marking"],
        "answer": rec["answer"],
        "explanation": rec["explanation"],
        "concept": rec["concept"],
    }


def get_answer_record(question_id: str) -> Optional[dict[str, Any]]:
    with _LOCK:
        rec = _ACTIVE_ANSWERS.get(str(question_id))
        return dict(rec) if rec else None
