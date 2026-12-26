"""Validate `data/formulas/*.json` (and `data/formula_bank.json`) against `data/syllabus.json`.

Run after pasting Claude's generated JSON files:
    python3 scripts/validate_formula_db.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from services import formula_bank  # noqa: E402
from services.cja import get_subjects  # noqa: E402


def main() -> int:
    subjects = get_subjects()
    valid_chapters: dict[str, dict] = {}
    valid_topics: dict[str, set[str]] = {}
    for s in subjects:
        for ch in s.get("chapters", []):
            cid = ch["id"].lower()
            valid_chapters[cid] = ch
            valid_topics[cid] = {t["id"].lower() for t in ch.get("topics", [])}

    files: list[Path] = []
    if formula_bank.SINGLE_BANK_FILE.exists():
        files.append(formula_bank.SINGLE_BANK_FILE)
    if formula_bank.FORMULAS_DIR.exists():
        files.extend(sorted(formula_bank.FORMULAS_DIR.glob("*.json")))

    if not files:
        print("No formula JSON files found in data/formulas/ or data/formula_bank.json.")
        return 1

    errors: list[str] = []
    warnings: list[str] = []
    seen_ids: set[str] = set()
    by_chapter: dict[str, int] = {}

    for path in files:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            errors.append(f"{path.name}: invalid JSON ({e})")
            continue

        items = formula_bank._iter_raw_items(payload)
        if not items:
            warnings.append(f"{path.name}: contains 0 question objects")
            continue

        for idx, raw in enumerate(items, 1):
            qid = str(raw.get("id") or "").strip()
            if not qid:
                errors.append(f"{path.name} #{idx}: missing 'id'")
                continue
            if qid in seen_ids:
                errors.append(f"{path.name} #{idx} ({qid}): duplicate id")
            seen_ids.add(qid)

            ch_id = str(raw.get("chapter") or "").strip().lower()
            if ch_id not in valid_chapters:
                errors.append(f"{path.name} ({qid}): unknown chapter '{ch_id}'")
                continue

            ch_meta = valid_chapters[ch_id]
            by_chapter[ch_id] = by_chapter.get(ch_id, 0) + 1

            sub_id = str(raw.get("subject") or "").strip().lower()
            if sub_id != ch_meta.get("subject", "").lower():
                errors.append(f"{path.name} ({qid}): subject '{sub_id}' != '{ch_meta.get('subject')}' for {ch_id}")

            sec = str(raw.get("section") or "").strip()
            if sec and sec.lower() != ch_meta.get("section", "").lower():
                warnings.append(f"{path.name} ({qid}): section '{sec}' differs from syllabus '{ch_meta.get('section')}'")

            top_id = str(raw.get("topic") or "").strip().lower()
            if top_id and top_id not in valid_topics[ch_id]:
                warnings.append(f"{path.name} ({qid}): topic '{top_id}' not listed under '{ch_id}'")

            opts = formula_bank._normalize_options(raw.get("options"))
            if len(opts) != 4:
                errors.append(f"{path.name} ({qid}): expected 4 options (A-D), got {len(opts)}")
            ans = str(raw.get("answer") or "").strip().upper()
            if ans not in ("A", "B", "C", "D"):
                errors.append(f"{path.name} ({qid}): invalid answer '{ans}'")
            if not str(raw.get("question") or "").strip():
                errors.append(f"{path.name} ({qid}): empty question")
            if not str(raw.get("explanation") or "").strip():
                warnings.append(f"{path.name} ({qid}): empty explanation")

    print(f"Scanned {len(files)} file(s), {len(seen_ids)} unique questions.")
    print(f"Chapter coverage: {len(by_chapter)}/{len(valid_chapters)} syllabus chapters populated.")

    missing = [
        f"{ch['subject']} / {ch['section']} / {ch['id']}"
        for ch in valid_chapters.values()
        if ch["id"].lower() not in by_chapter
    ]
    if missing:
        print(f"Empty chapters ({len(missing)}):")
        for m in missing[:20]:
            print(f"  - {m}")
        if len(missing) > 20:
            print(f"  ... and {len(missing) - 20} more")

    if warnings:
        print(f"\nWarnings ({len(warnings)}):")
        for w in warnings[:15]:
            print(f"  ! {w}")
        if len(warnings) > 15:
            print(f"  ... and {len(warnings) - 15} more")

    if errors:
        print(f"\nErrors ({len(errors)}):")
        for e in errors[:25]:
            print(f"  X {e}")
        return 1

    print("\nValidation passed cleanly!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
