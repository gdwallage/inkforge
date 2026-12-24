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

    series_type = str(om.get("series_type") or meta.get("series_type") or "fiction").strip().lower()
    if series_type in ("non_fiction", "blog", "photography_blog"):
        nf_bible: Dict[str, Any] = {
            "series_id": series_id,
            "series_type": series_type,
            "book_number": book_num,
            "title": title,
            "author_persona": auth_info.get("pen_name") or "Author",
            "genre": str(om.get("genre") or auth_info.get("genre") or "Non-Fiction"),
            "domain_focus": str(om.get("primary_setting") or setting),
            "pov_lock": {
                "mode": "FIRST_PERSON_PRACTITIONER" if is_first_person else pov_raw,
                "author": auth_info.get("pen_name") or pov_raw,
            },
            "tense_lock": f"{tense}_tense_consistent",
            "negative_constraints": [
                "NO word-count notes, scene labels, or prompt instructions in output.",
                "NO duplicate or repeated paragraphs.",
                "NO fictional characters, invented scenes, or romance/thriller tropes — keep strictly factual and practitioner-grounded.",
                "NO corporate buzzword filler or Hallmark/AI wrap-up endings ('in conclusion', 'only time will tell', 'unlock the full potential').",
            ],
        }
        return json.dumps(nf_bible, indent=2, ensure_ascii=False)

    bible: Dict[str, Any] = {
        "series_id": series_id,
        "series_type": "fiction",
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


_ECHO_STOPWORDS = {
    "the", "and", "that", "this", "with", "from", "into", "over", "under", "was",
    "were", "have", "has", "had", "for", "not", "but", "she", "her", "his", "him",
    "they", "them", "their", "you", "your", "said", "asked", "told", "out", "off",
    "back", "down", "there", "here", "when", "what", "where", "which", "who",
    "would", "could", "should", "been", "being", "about", "like", "just", "then",
}

_ABSTRACT_ENDING_PATTERNS = [
    re.compile(r"\b(?:everything|nothing)\s+would\s+ever\s+be\s+the\s+same\b", re.IGNORECASE),
    re.compile(r"\bready\s+(?:to\s+face|for)\s+(?:whatever|the\s+future|what\s+came)\b", re.IGNORECASE),
    re.compile(r"\bfor\s+the\s+first\s+time\s+in\s+(?:a\s+long\s+time|years|months)\b", re.IGNORECASE),
    re.compile(r"\b(?:somehow|deep\s+down)\s*,?\s+(?:i|she|he)\s+knew\b", re.IGNORECASE),
    re.compile(r"\ba\s+quiet\s+(?:promise|certainty|understanding)\b", re.IGNORECASE),
]


def _extract_chapter_text(chapter: Dict[str, Any]) -> str:
    return str(chapter.get("text") or chapter.get("body") or chapter.get("markdown") or "")


def audit_cross_chapter_echoes(
    chapters: List[Dict[str, Any]],
    min_words: int = 7,
    max_results: int = 20,
) -> List[Dict[str, Any]]:
    """Detect repeated n-gram phrases/lines occurring in 2+ distinct chapters."""
    if min_words < 4:
        min_words = 4
    phrase_locs: Dict[str, List[str]] = {}
    for idx, ch in enumerate(chapters, start=1):
        label = str(ch.get("slug") or ch.get("chapter_number") or f"ch{idx}")
        tokens = re.findall(r"[a-z0-9']+", _extract_chapter_text(ch).lower())
        seen_in_ch = set()
        for i in range(0, max(0, len(tokens) - min_words + 1)):
            gram = tokens[i : i + min_words]
            content_words = [t for t in gram if len(t) > 2 and t not in _ECHO_STOPWORDS]
            if len(content_words) < max(3, min_words // 2):
                continue
            phrase = " ".join(gram)
            if phrase in seen_in_ch:
                continue
            seen_in_ch.add(phrase)
            phrase_locs.setdefault(phrase, []).append(label)

    # Keep only phrases appearing in at least 2 distinct chapters, preferring longest/most frequent
    repeated = [
        {"phrase": phrase, "chapters": locs, "count": len(locs)}
        for phrase, locs in phrase_locs.items()
        if len(locs) >= 2
    ]
    repeated.sort(key=lambda r: (-r["count"], r["phrase"]))

    # Collapse overlapping adjacent n-grams that share the exact same chapter set
    deduped: List[Dict[str, Any]] = []
    seen_sigs: List[Tuple[Tuple[str, ...], str]] = []
    for item in repeated:
        sig_ch = tuple(item["chapters"])
        p = item["phrase"]
        words = p.split()
        # Skip if 5+ word prefix/suffix already reported for same chapter list
        is_overlap = any(
            ch_t == sig_ch and (" ".join(words[:5]) in prev_p or " ".join(words[-5:]) in prev_p)
            for ch_t, prev_p in seen_sigs
        )
        if is_overlap:
            continue
        seen_sigs.append((sig_ch, p))
        deduped.append(item)
        if len(deduped) >= max_results:
            break
    return deduped


def audit_prop_wardrobe_drift(
    text: str,
    locked_props: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """Flag sentences using forbidden variants of locked Story Bible props/wardrobe."""
    if not text or not locked_props:
        return []
    findings: List[Dict[str, Any]] = []
    lines = text.splitlines()
    for prop_key, spec in locked_props.items():
        if not isinstance(spec, dict):
            continue
        canonical = str(spec.get("canonical") or "").strip()
        forbidden = spec.get("forbidden") or []
        if isinstance(forbidden, str):
            forbidden = [x.strip() for x in forbidden.split(",") if x.strip()]
        if not forbidden:
            continue
        context_terms = spec.get("context_terms") or []
        if isinstance(context_terms, str):
            context_terms = [x.strip() for x in context_terms.split(",") if x.strip()]

        for line_no, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            low = line.lower()
            if context_terms and not any(
                re.search(rf"\b{re.escape(str(ct).lower())}\b", low) for ct in context_terms
            ):
                continue
            for term in forbidden:
                t_str = str(term).strip()
                if not t_str:
                    continue
                if re.search(rf"\b{re.escape(t_str.lower())}\b", low):
                    findings.append({
                        "prop": prop_key,
                        "canonical": canonical,
                        "forbidden_term": t_str,
                        "line": line_no,
                        "snippet": line.strip()[:140],
                    })
    return findings


def audit_chapter_pacing(
    chapters: List[Dict[str, Any]],
    target_min_words: int = 1500,
    target_max_words: int = 6000,
    max_climax_chapters: Optional[int] = None,
) -> Dict[str, Any]:
    """Audit word-count bounds, abstract summary endings, and optional climax frequency."""
    out_of_bounds: List[Dict[str, Any]] = []
    abstract_endings: List[Dict[str, Any]] = []
    climax_chapters: List[str] = []

    for idx, ch in enumerate(chapters, start=1):
        label = str(ch.get("slug") or ch.get("chapter_number") or f"ch{idx}")
        text = _extract_chapter_text(ch).strip()
        wc = len(text.split())
        if target_min_words and wc < target_min_words:
            out_of_bounds.append({"chapter": label, "word_count": wc, "issue": "too_short", "bound": target_min_words})
        elif target_max_words and wc > target_max_words:
            out_of_bounds.append({"chapter": label, "word_count": wc, "issue": "too_long", "bound": target_max_words})

        # Check final ~400 chars for Hallmark/abstract summary wrap-ups
        tail = text[-400:] if text else ""
        tail_low = tail.lower()
        hits = [c for c in _CLICHE_ENDINGS if c in tail_low]
        for pat in _ABSTRACT_ENDING_PATTERNS:
            m = pat.search(tail)
            if m:
                hits.append(m.group(0))
        if hits:
            abstract_endings.append({"chapter": label, "hits": sorted(set(hits))})

        if ch.get("is_climax") or ch.get("has_climax"):
            climax_chapters.append(label)

    climax_exceeded = (
        max_climax_chapters is not None and len(climax_chapters) > max_climax_chapters
    )
    return {
        "out_of_bounds": out_of_bounds,
        "abstract_endings": abstract_endings,
        "climax_chapters": climax_chapters,
        "climax_exceeded": climax_exceeded,
        "clean": (not out_of_bounds and not abstract_endings and not climax_exceeded),
    }


def audit_manuscript_continuity(
    chapters: List[Dict[str, Any]],
    story_bible: Optional[Dict[str, Any]] = None,
    protagonist_name: str = "",
    target_min_words: int = 1500,
    target_max_words: int = 6000,
) -> Dict[str, Any]:
    """Run unified post-draft QA across all chapters against a locked Story Bible."""
    bible = story_bible or {}
    pacing_cfg = bible.get("pacing_and_heat_bounds") or {}
    min_w = int(pacing_cfg.get("target_min_words", target_min_words))
    max_w = int(pacing_cfg.get("target_max_words", target_max_words))
    max_climaxes = pacing_cfg.get("max_climax_chapters")
    locked_props = bible.get("props_and_wardrobe") or {}
    forbidden_names = bible.get("forbidden_character_names") or []
    if isinstance(forbidden_names, str):
        forbidden_names = [x.strip() for x in forbidden_names.split(",") if x.strip()]

    chapter_reports: List[Dict[str, Any]] = []
    prop_drift_all: List[Dict[str, Any]] = []
    forbidden_name_hits: List[Dict[str, Any]] = []

    for idx, ch in enumerate(chapters, start=1):
        label = str(ch.get("slug") or ch.get("chapter_number") or f"ch{idx}")
        text = _extract_chapter_text(ch)
        qa = audit_prose_issues(text, protagonist_name=protagonist_name)
        qa["chapter"] = label
        chapter_reports.append(qa)

        for drift in audit_prop_wardrobe_drift(text, locked_props):
            drift["chapter"] = label
            prop_drift_all.append(drift)

        for fname in forbidden_names:
            fn = str(fname).strip()
            if not fn:
                continue
            matches = len(re.findall(rf"\b{re.escape(fn)}\b", text))
            if matches:
                forbidden_name_hits.append({"chapter": label, "name": fn, "count": matches})

    echoes = audit_cross_chapter_echoes(chapters)
    pacing = audit_chapter_pacing(
        chapters,
        target_min_words=min_w,
        target_max_words=max_w,
        max_climax_chapters=max_climaxes,
    )

    chapters_clean = all(r["clean"] for r in chapter_reports)
    return {
        "chapter_reports": chapter_reports,
        "cross_chapter_echoes": echoes,
        "prop_wardrobe_drift": prop_drift_all,
        "forbidden_name_hits": forbidden_name_hits,
        "pacing": pacing,
        "clean": (
            chapters_clean
            and len(echoes) == 0
            and len(prop_drift_all) == 0
            and len(forbidden_name_hits) == 0
            and pacing["clean"]
        ),
    }
