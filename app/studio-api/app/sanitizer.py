"""Manuscript hygiene, deduplication, Story Bible JSON builder, and prose QA audits.

Shared between Studio API (ghostwriter, editor, ensemble) and Publisher (reader/EPUB/PDF).
"""
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_META_LINE_PATTERNS = [
    # Word count / token notes
    re.compile(r"^\s*\*{0,2}(?:rewritten\s+|revised\s+)?(?:scene\s+\d+\s+)?word\s+count\s*[:\-–].*$", re.IGNORECASE),
    re.compile(r"^\s*\(\s*~?\s*\d[\d,]*\s*(?:words?|w)\s*\)\s*$", re.IGNORECASE),
    re.compile(r"^\s*(?:the\s+)?end\s+of\s+(?:chapter|segment|part|scene)\b.*$", re.IGNORECASE),
    re.compile(r"^\s*(?:={2,}|-{3,})\s*(?:END|START|BEGIN)(?:\s+OF\s+(?:SEGMENT|PART|CHAPTER|SCENE|SECTION))?[^=\n-]{0,30}(?:={2,}|-{3,})\s*$", re.IGNORECASE),
    # Scene rewrite / revision scaffolding headers
    re.compile(r"^\s*\*{0,2}(?:rewritten|revised|expanded|merged)\s+scene\s+\d+.*$", re.IGNORECASE),
    re.compile(r"^\s*#{1,6}\s*(?:rewritten|revised|expanded|merged)\s+scene\s+\d+.*$", re.IGNORECASE),
    re.compile(r"^\s*#{1,6}\s*(?:compare|improvements|notes\s+on\s+changes|editorial\s+notes)\s*$", re.IGNORECASE),
    # Stitch / outline / prompt labels leaked into prose
    re.compile(r"^\s*IMMEDIATELY\s+FOLLOWING\s+CHAPTER\s+ON\s+DISK.*$", re.IGNORECASE),
    re.compile(r"^\s*(?:PREVIOUS|NEXT)\s+CHAPTER\s+ON\s+DISK.*$", re.IGNORECASE),
    re.compile(r"^\s*\*{0,2}(?:Sensory\s+detail|Internal\s+monologue|Author\s+note|Author\s+Direction|Task|POV\s+note|Beat\s+note|Stage\s+direction|Weave\s+findings)s?\s*[:\-–].*$", re.IGNORECASE),
    re.compile(r"^\s*Here\s+(?:is|are)\s+(?:the\s+)?(?:rewritten|revised|updated|key\s+changes|expanded)\s+.*[:.]\s*$", re.IGNORECASE),
]

_INLINE_PROMPT_TAG_RE = re.compile(
    r"\[/?(?:SYSTEM_PROMPT|SYSTEM|SYS|USER_PROMPT|USER|ASSISTANT|INST|PROMPT|BEGIN|CONTINUE|END(?:\s+OF\s+(?:SEGMENT|PART|CHAPTER|SCENE|SECTION|OUTPUT|TEXT))?(?:\s*\d+)?)\s*\]"
    r"|<\|[^>]{1,40}\|>",
    re.IGNORECASE,
)
_INLINE_WORDCOUNT_RE = re.compile(r"\s*\(\s*~?\s*\d[\d,]*\s*(?:words?|w)\s*\)", re.IGNORECASE)

_META_BLOCK_PATTERNS = [
    # HTML comments
    re.compile(r"<!--[\s\S]*?-->\s*", re.IGNORECASE),
    # Planning / beat / outline headings and their block body up to next H2 or EOF
    re.compile(
        r"(?:^|\n)##\s*(?:Scene\s+Focus|Scene\s+Beats\s*&\s*Plot|Chapter\s+Outline|Beat\s+Sheet|Beat\s+Plan|Novella\s+Premise)\s*\n+[^\n]*(?:\n+(?!##\s)[^\n]*)*",
        re.IGNORECASE,
    ),
]

_CLICHE_ENDINGS = [
    "whatever came next",
    "exactly where she was meant to be",
    "courage, curiosity, and an open heart",
    "promise of a fresh start",
    "face the future",
    "new chapter in her life",
    "anything was possible",
    "heart full of hope",
    "turned the page to",
    "a sense of contentment wash over",
    "no challenge too great",
    "no obstacle insurmountable",
    "we would face it together",
    "face whatever lay ahead",
    "found my person",
]


def _norm_para(p: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", p.lower()).strip()


def _is_near_dup(norm_a: str, norm_b: str, threshold: float = 0.86) -> bool:
    if not norm_a or not norm_b:
        return False
    if norm_a == norm_b:
        return True
    if len(norm_a) < 80 or len(norm_b) < 80:
        return False
    ta = set(norm_a.split())
    tb = set(norm_b.split())
    if not ta or not tb:
        return False
    inter = len(ta & tb)
    union = len(ta | tb)
    return (inter / union) >= threshold


def dedupe_paragraphs(text: str, seen_norms: Optional[List[str]] = None) -> Tuple[str, int]:
    """Remove exact and near-duplicate paragraphs (>= 60 chars) while preserving order and headings."""
    seen = list(seen_norms) if seen_norms is not None else []
    out: List[str] = []
    removed = 0
    for block in re.split(r"\n\s*\n", text.strip()):
        blk = block.strip()
        if not blk:
            continue
        if blk.startswith("#") or blk in ("---", "***", "* * *"):
            out.append(blk)
            continue
        norm = _norm_para(blk)
        if len(norm) >= 60 and any(_is_near_dup(norm, prev) for prev in seen):
            removed += 1
            continue
        if len(norm) >= 60:
            seen.append(norm)
        out.append(blk)
    return "\n\n".join(out).strip(), removed


def sanitize_prose(text: str, strip_duplicate_paras: bool = True, strip_chapter_heading: bool = False) -> str:
    """Strip leaked LLM scaffolding, prompt labels, word-count notes, and duplicate paragraphs."""
    if not text:
        return ""
    s = text.replace("\r\n", "\n")
    for pat in _META_BLOCK_PATTERNS:
        s = pat.sub("\n", s)

    kept_lines: List[str] = []
    for line in s.splitlines():
        if strip_chapter_heading and re.match(r"^\s*#{1,6}\s+", line):
            continue
        if any(p.match(line) for p in _META_LINE_PATTERNS):
            continue
        line = _INLINE_PROMPT_TAG_RE.sub("", line)
        line = _INLINE_WORDCOUNT_RE.sub("", line)
        if not line.strip() and kept_lines and not kept_lines[-1].strip():
            continue
        kept_lines.append(line.rstrip())

    s = "\n".join(kept_lines)
    # Remove trailing meta instruction sentences that occasionally sit inline
    s = re.sub(r"\*?\s*Weave\s+findings\s+into\s+relevant\s+scenes[^.\n]*\.?\s*\*?", "", s, flags=re.IGNORECASE)
    # Collapse excessive blank lines
    s = re.sub(r"\n{3,}", "\n\n", s).strip()

    if strip_duplicate_paras:
        s, _ = dedupe_paragraphs(s)
    return s


def dedupe_append_prose(existing_body: str, new_segment: str) -> Tuple[str, int]:
    """Sanitize `new_segment` and append only non-duplicate paragraphs not already in `existing_body`."""
    existing_clean = sanitize_prose(existing_body, strip_duplicate_paras=True)
    seg_clean = sanitize_prose(new_segment, strip_duplicate_paras=True, strip_chapter_heading=True)
    existing_norms = [
        _norm_para(b) for b in re.split(r"\n\s*\n", existing_clean)
        if len(_norm_para(b)) >= 60 and not b.strip().startswith("#")
    ]
    seg_deduped, removed = dedupe_paragraphs(seg_clean, seen_norms=existing_norms)
    if not seg_deduped:
        return existing_clean, removed
    combined = (existing_clean.rstrip() + "\n\n" + seg_deduped.lstrip()).strip()
    return combined, removed


def build_story_bible_json(
    series_id: str,
    book_dir: Path,
    meta: Dict[str, Any],
    auth_info: Dict[str, Any],
    outline_meta: Optional[Dict[str, Any]] = None,
    outline_body: str = "",
) -> str:
    """Build a compact, strict JSON Story Bible block injected into every chapter prompt."""
    om = outline_meta or {}
    pov_raw = str(meta.get("pov") or auth_info.get("pen_name") or "Protagonist").strip()
    is_first_person = (
        "1st" in pov_raw.lower()
        or "first" in pov_raw.lower()
        or "'i'" in pov_raw.lower()
        or "\"i\"" in pov_raw.lower()
        or "1st" in outline_body[:1500].lower()
    )
    book_num = om.get("book_number") or 1
    title = om.get("title") or book_dir.name
    setting = auth_info.get("setting") or "Specified series setting"
    love_interest = str(om.get("love_interest") or "").strip()
    locked_cast = om.get("locked_cast") or []
    if isinstance(locked_cast, str):
        locked_cast = [c.strip() for c in locked_cast.split(",") if c.strip()]
    forbidden_names = om.get("forbidden_character_names") or om.get("forbidden_names") or []
    if isinstance(forbidden_names, str):
        forbidden_names = [c.strip() for c in forbidden_names.split(",") if c.strip()]
    series_arc_phase = str(om.get("series_arc_phase") or f"Book {book_num} of an ongoing series").strip()
    tense = str(om.get("tense") or "past").strip()

    bible: Dict[str, Any] = {
        "series_id": series_id,
        "book_number": book_num,
        "book_title": title,
        "author_persona": auth_info.get("pen_name") or "Author",
        "genre": str(om.get("genre") or auth_info.get("genre") or "Fiction"),
        "setting_lock": str(om.get("primary_setting") or setting),
        "love_interest_lock": love_interest or "See outline.md (do NOT swap names mid-book)",
        "locked_cast": locked_cast,
        "forbidden_character_names": forbidden_names,
        "pov_lock": {
            "mode": "STRICT_FIRST_PERSON_I" if is_first_person else pov_raw,
            "protagonist": auth_info.get("pen_name") or pov_raw,
            "rule": (
                f"Write EXCLUSIVELY in 1st-person ('I', 'me', 'my'). NEVER refer to {auth_info.get('pen_name') or 'the narrator'} in 3rd-person ('she', 'her', or by name as narrator)."
                if is_first_person else f"Stay strictly inside {pov_raw}'s POV."
            ),
        },
        "tense_lock": f"{tense}_tense_consistent",
        "series_arc_rule": (
            f"{series_arc_phase}. Do NOT prematurely resolve the overarching series arc."
        ),
        "negative_constraints": [
            "NO word-count notes, scene labels, 'Rewritten Scene', 'Revised Scene', or prompt instructions in output.",
            "NO duplicate or repeated paragraphs, and do NOT restart earlier beats from the outline.",
            "NO character-name swaps (do NOT introduce other series paramours listed in forbidden_character_names).",
            "NO genre bleed (do NOT inject thriller/murder cliffhangers into vanilla romance/erotica scenes).",
            "NO weather crutch openers/closers (avoid repeating 'rain tapping/pattering on the skylight/window').",
            "NO Hallmark/motivational summary endings ('ready to face whatever came next', 'open heart', 'exactly where she was meant to be'). End on concrete physical detail, dialogue, or tension.",
        ],
    }
    return json.dumps(bible, indent=2, ensure_ascii=False)


def audit_prose_issues(text: str, protagonist_name: str = "") -> Dict[str, Any]:
    """Fast heuristic QA check flagging leaked artifacts, duplicate paragraphs, POV drift, and cliché endings."""
    leaked: List[str] = []
    for line in text.splitlines():
        if any(p.match(line) for p in _META_LINE_PATTERNS):
            leaked.append(line.strip()[:120])

    _, dup_count = dedupe_paragraphs(text)

    low = text.lower()
    cliches = [c for c in _CLICHE_ENDINGS if c in low]
    weather_hits = len(re.findall(r"\brain\s+(?:tapped|tapping|pattered|pattering|pounded|pounding|drummed|drumming)\b", low))

    pov_drift_hits = 0
    if protagonist_name:
        first_tok = protagonist_name.split()[0]
        if first_tok and len(first_tok) > 2:
            pov_drift_hits = len(re.findall(
                rf"\b{re.escape(first_tok)}\s+(?:felt|woke|nodded|smiled|breathed|bit|stood|looked|moved|walked|knew|thought|realized|realised|couldn't|pulled|pushed|gasped|moaned|arched|turned)\b",
                text,
            ))

    return {
        "word_count": len(text.split()),
        "duplicate_paragraphs": dup_count,
        "leaked_artifacts_count": len(leaked),
        "leaked_artifacts_sample": leaked[:10],
        "pov_drift_hits": pov_drift_hits,
        "cliche_endings": cliches,
        "rain_weather_crutch_hits": weather_hits,
        "clean": (dup_count == 0 and len(leaked) == 0 and pov_drift_hits == 0 and len(cliches) == 0),
    }
