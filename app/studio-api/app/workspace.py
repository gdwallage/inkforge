import os
import re
import time
import yaml
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

WORKSPACE_DIR = Path(os.getenv("WORKSPACE_DIR", "/workspace"))
BOOKS_DIR = WORKSPACE_DIR / "books"
SKILLS_DIR = WORKSPACE_DIR / ".agents" / "skills"
PUBLISHED_DIR = WORKSPACE_DIR / "published"
AUTHORS_DIR = WORKSPACE_DIR / "authors"
MEDIA_DIR = Path(os.getenv("MEDIA_DIR", "/srv/media"))


def parse_frontmatter(raw: str) -> Tuple[Dict[str, Any], str]:
    if raw.startswith("---"):
        parts = raw.split("---", 2)
        if len(parts) >= 3:
            try:
                meta = yaml.safe_load(parts[1]) or {}
                if not isinstance(meta, dict):
                    meta = {}
                return meta, parts[2].lstrip("\n")
            except Exception:
                return {}, raw
    return {}, raw


def dump_frontmatter(meta: Dict[str, Any], body: str) -> str:
    if not meta:
        return body
    fm = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True).strip()
    return f"---\n{fm}\n---\n\n{body.lstrip()}"


_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", flags=re.DOTALL)
_WORD_TOKEN_RE = re.compile(r"\b[\w'-]+\b")


def word_count(text: str) -> int:
    # Strip HTML comments before counting words
    cleaned = _HTML_COMMENT_RE.sub("", text)
    return len(_WORD_TOKEN_RE.findall(cleaned))


def safe_subpath(base: Path, rel: str) -> Path:
    resolved = (base / rel).resolve()
    base_res = base.resolve()
    if resolved != base_res and base_res not in resolved.parents:
        raise ValueError("Invalid path traversal")
    return resolved


EXCLUDED_VENDOR_SKILLS = {
    "verse-craft", "interactive-fiction", "adaptation", "submission",
    "project-setup", "story-init", "story-maintenance", "md-validation",
    "shared-dao", "shared-workspace", "writing-sync", "writing-staffing",
    "qi-layer", "qi-maintenance", "atlas", "intent-modeling",
    "knowledge-layers", "explore-and-engage", "grill", "publishing",
}


_SKILLS_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}
_SKILLS_CACHE_TTL = float(os.getenv("SKILLS_CACHE_TTL", "60"))


def discover_skills(force_refresh: bool = False) -> List[Dict[str, Any]]:
    now = time.time()
    if not force_refresh and _SKILLS_CACHE["data"] is not None and (now - float(_SKILLS_CACHE["ts"])) < _SKILLS_CACHE_TTL:
        return _SKILLS_CACHE["data"]
    skills: List[Dict[str, Any]] = []
    if not SKILLS_DIR.exists():
        return skills

    seen_names: set[str] = set()
    # Sort custom skills first, then canonical vendor paths (ignoring mirror duplicates)
    candidates = sorted(
        SKILLS_DIR.rglob("SKILL.md"),
        key=lambda p: (
            1 if p.relative_to(SKILLS_DIR).as_posix().startswith("vendor/") else 0,
            1 if "/plugin/" in p.as_posix() or "/.claude/" in p.as_posix() else 0,
            p.as_posix(),
        ),
    )

    for skill_file in candidates:
        rel = skill_file.relative_to(SKILLS_DIR).as_posix()
        # Skip mirror duplicate folders inside vendor repos
        if "/.claude/skills/" in rel or "/plugin/opencode/skills/" in rel or "/plugin/claude/skills/" in rel:
            continue
        raw = skill_file.read_text(encoding="utf-8", errors="ignore")
        meta, body = parse_frontmatter(raw)
        is_vendor = rel.startswith("vendor/")
        parts = rel.split("/")
        source = parts[1] if is_vendor and len(parts) > 2 else "custom"
        name = str(meta.get("name") or skill_file.parent.name).strip()
        norm_name = name.lower().replace(" ", "-")
        if is_vendor and norm_name in EXCLUDED_VENDOR_SKILLS:
            continue
        if norm_name in seen_names:
            continue
        seen_names.add(norm_name)
        desc = meta.get("description") or ""
        skills.append({
            "id": rel,
            "name": name,
            "description": desc,
            "source": source,
            "custom": not is_vendor,
            "path": rel,
            "content": raw,
            "body": body,
        })
    _SKILLS_CACHE["ts"] = time.time()
    _SKILLS_CACHE["data"] = skills
    return skills


# Lightweight built-in AI-slop & Americanism linter (inspired by sloptrim + uk-midlands-realism)
SLOP_PATTERNS = [
    (r"\btestament to\b", "AI cliché: 'testament to'"),
    (r"\btapestry of\b", "AI cliché: 'tapestry of'"),
    (r"\bsent shivers down (her|his|their) spine\b", "AI cliché: 'shivers down spine'"),
    (r"\bunspoken understanding\b", "AI cliché: 'unspoken understanding'"),
    (r"\blittle did (she|he|they) know\b", "AI cliché: 'little did they know'"),
    (r"\beyes widened\b", "Overused beat: 'eyes widened'"),
    (r"\blet out a breath (she|he|they) didn'?t know\b", "AI cliché: 'breath didn't know holding'"),
    (r"\bdelve(d|s|ing)?\b", "AI tell: 'delve'"),
    (r"\bmoreover\b|\bfurthermore\b", "Stiff academic transition"),
    (r"\ba symphony of\b|\ba crescendo of\b", "AI cliché: musical metaphor"),
]

US_PATTERNS = [
    (r"\bsidewalk\b", "US term: use 'pavement'"),
    (r"\battorney\b", "US term: use 'solicitor' or 'barrister'"),
    (r"\bcell ?phone\b", "US term: use 'mobile'"),
    (r"\bfaucet\b", "US term: use 'tap'"),
    (r"\bapartment\b", "US term: use 'flat'"),
    (r"\btrash can\b|\bgarbage\b", "US term: use 'bin' / 'rubbish'"),
    (r"\bER\b", "US term: use 'A&E'"),
    (r"\bHOA\b", "US term: UK cul-de-sacs don't have HOAs"),
    (r"\bparking lot\b", "US term: use 'car park'"),
    (r"\bcolor\b|\bbehavior\b|\brealize\b|\borganize\b", "US spelling: prefer British -our/-ise"),
]


_COMPILED_SLOP_PATTERNS = [(re.compile(p, flags=re.IGNORECASE), label) for p, label in SLOP_PATTERNS]
_COMPILED_US_PATTERNS = [(re.compile(p), label) for p, label in US_PATTERNS]


def lint_prose(text: str) -> Dict[str, Any]:
    findings = []
    for regex, label in _COMPILED_SLOP_PATTERNS:
        for m in regex.finditer(text):
            findings.append({"category": "slop", "match": m.group(0), "note": label})
    for regex, label in _COMPILED_US_PATTERNS:
        for m in regex.finditer(text):
            findings.append({"category": "uk-voice", "match": m.group(0), "note": label})
    wc = max(word_count(text), 1)
    score = max(0, 100 - len(findings) * 6)
    return {
        "word_count": wc,
        "quality_score": score,
        "finding_count": len(findings),
        "findings": findings[:50],
    }
