import difflib
import html as html_lib
import re
import json
import os
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
import redis
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import io
import zipfile
from bs4 import BeautifulSoup
from pypdf import PdfReader
from docx import Document as DocxDocument

from .db import get_conn, init_db
from .publisher import build_illustrated_book_pdf, rebuild_published_snapshot
from .sanitizer import audit_prose_issues, build_story_bible_json, dedupe_append_prose, sanitize_prose
from .substack import (
    fetch_substack_feed,
    format_chapter_for_substack,
    ingest_substack_post,
    load_saved_feeds,
    remove_feed,
    save_feed,
)
from .workspace import (
    AUTHORS_DIR,
    BOOKS_DIR,
    MEDIA_DIR,
    PUBLISHED_DIR,
    SKILLS_DIR,
    WORKSPACE_DIR,
    discover_skills,
    dump_frontmatter,
    lint_prose,
    parse_frontmatter,
    safe_subpath,
    word_count,
)

LITELLM_BASE_URL = os.getenv("LITELLM_BASE_URL", "http://litellm:4000/v1").rstrip("/")
LITELLM_API_KEY = os.getenv("LITELLM_API_KEY", "sk-local-gateway-key")
REDIS_URL = os.getenv("REDIS_URL", "redis://databases_redis:6379/3")
GITHUB_REPO = os.getenv("GITHUB_REPO", "gdwallage/inkforge")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
GIT_AUTHOR_NAME = os.getenv("GIT_AUTHOR_NAME", "Gary Wallage")
GIT_AUTHOR_EMAIL = os.getenv("GIT_AUTHOR_EMAIL", "gary@garywallage.uk")
GIT_AUTO_PULL_SECONDS = int(os.getenv("GIT_AUTO_PULL_SECONDS", "60"))
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "https://books.wallage.org.uk")
TTS_BASE_URL = os.getenv("TTS_BASE_URL", "http://tts:8880/v1").rstrip("/")
VIBEVOICE_BASE_URL = os.getenv("VIBEVOICE_BASE_URL", "http://vibevoice:8881/v1").rstrip("/")
VIBEVOICE_GPU_URL = os.getenv("VIBEVOICE_GPU_URL", "http://192.168.1.5:8881/v1").rstrip("/")
AUDIOBOOKS_DIR = Path(os.getenv("AUDIOBOOKS_DIR", "/srv/audiobooks"))
PUBLISHED_AUDIO_DIR = PUBLISHED_DIR / "audio"
PUBLISHED_AUDIO_DIR.mkdir(parents=True, exist_ok=True)

_GIT_LOCKS: Dict[str, threading.Lock] = {}


def slugify(s: str) -> str:
    out = "".join(c if c.isalnum() or c == "-" else "-" for c in str(s).lower()).strip("-")
    while "--" in out:
        out = out.replace("--", "-")
    return out or "item"
_GIT_LOCKS_GUARD = threading.Lock()

# Single-flight TTL cache for expensive full-table scans on the 25 GB research_chunks table.
# HTTP requests NEVER block on a 25 GB sequential scan; a single background thread refreshes
# with max_parallel_workers_per_gather = 0 at most once every CHUNK_STATS_CACHE_SECONDS.
_CHUNK_STATS_CACHE_TTL = int(os.getenv("CHUNK_STATS_CACHE_SECONDS", "600"))
_CHUNK_STATS_CACHE: Dict[str, Tuple[float, Tuple[int, int]]] = {}
_CHUNK_STATS_REFRESHING: set[str] = set()
_CHUNK_STATS_LOCK = threading.Lock()


def _refresh_chunk_counts_bg(key: str, series_id: Optional[str]) -> None:
    try:
        with get_conn() as conn:
            try:
                conn.execute("SET LOCAL max_parallel_workers_per_gather = 0")
            except Exception:
                pass
            if series_id is None:
                row = conn.execute("SELECT COUNT(*), COUNT(embedding) FROM research_chunks").fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*), COUNT(embedding) FROM research_chunks WHERE series_id = %s",
                    (series_id,),
                ).fetchone()
            val = (int((row[0] if row else 0) or 0), int((row[1] if row else 0) or 0))
            with _CHUNK_STATS_LOCK:
                _CHUNK_STATS_CACHE[key] = (time.monotonic(), val)
    except Exception:
        pass
    finally:
        with _CHUNK_STATS_LOCK:
            _CHUNK_STATS_REFRESHING.discard(key)


def _get_cached_chunk_counts(conn, series_id: Optional[str] = None) -> Tuple[int, int]:
    """Return (total_chunks, embedded_chunks) immediately without blocking HTTP threads on 25 GB scans."""
    key = series_id if series_id is not None else "__all__"
    now = time.monotonic()
    need_refresh = False
    cached_val: Optional[Tuple[int, int]] = None
    with _CHUNK_STATS_LOCK:
        cached = _CHUNK_STATS_CACHE.get(key)
        if cached:
            cached_val = cached[1]
            if (now - cached[0]) >= _CHUNK_STATS_CACHE_TTL and key not in _CHUNK_STATS_REFRESHING:
                need_refresh = True
                _CHUNK_STATS_REFRESHING.add(key)
        elif key not in _CHUNK_STATS_REFRESHING:
            need_refresh = True
            _CHUNK_STATS_REFRESHING.add(key)
    if need_refresh:
        threading.Thread(target=_refresh_chunk_counts_bg, args=(key, series_id), daemon=True).start()
    if cached_val is not None:
        return cached_val
    # Fast non-blocking estimate from Postgres catalog stats while first background refresh runs.
    try:
        r = conn.execute("SELECT GREATEST(reltuples::bigint, 0) FROM pg_class WHERE relname = 'research_chunks'").fetchone()
        est = int(r[0]) if r and r[0] is not None else 0
        return (est, est)
    except Exception:
        return (0, 0)


def _git_lock(series_id: str) -> threading.Lock:
    with _GIT_LOCKS_GUARD:
        if series_id not in _GIT_LOCKS:
            _GIT_LOCKS[series_id] = threading.Lock()
        return _GIT_LOCKS[series_id]


def _pull_series_repo_sync(series_id: str) -> str:
    s_dir = safe_subpath(BOOKS_DIR, series_id)
    if not (s_dir / ".git").exists():
        return ""
    with _git_lock(series_id):
        repo_full = _series_repo_name(series_id)
        remote = f"https://x-access-token:{GITHUB_TOKEN}@github.com/{repo_full}.git" if GITHUB_TOKEN else "origin"
        return _run_git_in(s_dir, ["pull", "--rebase", "--autostash", remote, "main"])


async def _git_auto_pull_loop():
    while True:
        await asyncio.sleep(max(15, GIT_AUTO_PULL_SECONDS))
        try:
            if not BOOKS_DIR.exists():
                continue
            for d in sorted(BOOKS_DIR.iterdir()):
                if d.is_dir() and (d / ".git").exists():
                    try:
                        out = await asyncio.to_thread(_pull_series_repo_sync, d.name)
                        if out and "Already up to date" not in out:
                            print(f"[inkforge-git] Auto-pulled {d.name}: {out.splitlines()[0]}")
                    except Exception as e:
                        print(f"[inkforge-git] Auto-pull warning ({d.name}): {e}")
            if AUTHORS_DIR.exists() and (AUTHORS_DIR / ".git").exists():
                try:
                    out = await asyncio.to_thread(_pull_authors_repo_sync)
                    if out and "Already up to date" not in out:
                        print(f"[inkforge-git] Auto-pulled authors: {out.splitlines()[0]}")
                except Exception as e:
                    print(f"[inkforge-git] Auto-pull warning (authors): {e}")
        except Exception as e:
            print(f"[inkforge-git] Auto-pull loop warning: {e}")


def _normalize_model(m: Optional[str], default: str = "chat-large") -> str:
    s = str(m or "").strip()
    return default if (not s or s == "smart") else s


app = FastAPI(title="InkForge Studio API", version="1.0.0")
app.mount("/static", StaticFiles(directory="/app/static"), name="static")


@app.middleware("http")
async def _no_cache_ui_middleware(request: Request, call_next):
    resp = await call_next(request)
    p = request.url.path
    if p == "/" or p.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
    return resp


def get_redis():
    return redis.Redis.from_url(REDIS_URL, decode_responses=True)


@app.on_event("startup")
async def on_startup():
    def _bg_init():
        try:
            init_db()
        except Exception as e:
            print(f"[inkforge] DB init warning: {e}")
        try:
            rebuild_published_snapshot()
        except Exception as e:
            print(f"[inkforge] Initial publish snapshot warning: {e}")
    threading.Thread(target=_bg_init, daemon=True).start()
    if GIT_AUTO_PULL_SECONDS > 0:
        asyncio.create_task(_git_auto_pull_loop())
        print(f"[inkforge-git] Scheduled auto-pull every {GIT_AUTO_PULL_SECONDS}s")
    asyncio.create_task(_scheduler_loop())
    print("[inkforge-scheduler] Nightly job scheduler started")

    async def _auto_recover_on_startup():
        await asyncio.sleep(5)
        try:
            res = await recover_interrupted_jobs(include_errors=False)
            if res.get("recovered"):
                print(f"[inkforge-recover] Auto-restarted {res['recovered']} interrupted job(s): {res['job_ids']}")
        except Exception as e:
            print(f"[inkforge-recover] Auto-recovery warning: {e}")

    asyncio.create_task(_auto_recover_on_startup())
    asyncio.create_task(_image_queue_poller_loop())
    print("[inkforge-images] Async batch image queue poller started")
    asyncio.create_task(_kaggle_poller_loop())
    print("[inkforge-kaggle] Automated Kaggle GPU batch poller started")


EDGE_TTS_VOICES: Dict[str, str] = {
    "edge_libby": "en-GB-LibbyNeural",
    "edge_sonia": "en-GB-SoniaNeural",
    "edge_ryan": "en-GB-RyanNeural",
    "edge_maisie": "en-GB-MaisieNeural",
    "edge_thomas": "en-GB-ThomasNeural",
}


async def _synthesize_edge_tts_bytes(text: str, voice_key: str) -> bytes:
    """Free neural UK TTS via edge-tts (zero API key, zero GPU). Returns MP3 bytes or b'' if unavailable."""
    try:
        import edge_tts
        voice_name = EDGE_TTS_VOICES.get(voice_key, "en-GB-LibbyNeural")
        comm = edge_tts.Communicate(text, voice_name)
        buf = bytearray()
        async for chunk in comm.stream():
            if chunk.get("type") == "audio" and chunk.get("data"):
                buf.extend(chunk["data"])
        return bytes(buf)
    except Exception as e:
        print(f"[inkforge-tts] edge-tts unavailable/fallback ({voice_key}): {e}")
        return b""


@app.get("/health")
def health():
    return {"status": "ok", "service": "inkforge-studio"}


@app.get("/", response_class=HTMLResponse)
def index():
    html = Path("/app/static/index.html").read_text(encoding="utf-8")
    css_v = int(Path("/app/static/styles.css").stat().st_mtime)
    js_v = int(Path("/app/static/app.js").stat().st_mtime)
    html = html.replace("/static/styles.css", f"/static/styles.css?v={css_v}")
    html = html.replace("/static/app.js", f"/static/app.js?v={js_v}")
    return HTMLResponse(
        content=html,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.get("/api/me")
def get_me(request: Request):
    return {
        "username": request.headers.get("X-Authentik-Username") or request.headers.get("Remote-User") or "author",
        "email": request.headers.get("X-Authentik-Email") or "",
        "public_url": PUBLIC_BASE_URL,
        "github_repo": GITHUB_REPO,
    }


# ---------------------------------------------------------------------------
# LiteLLM Health & Models
# ---------------------------------------------------------------------------
@app.get("/api/llm/models")
async def llm_models():
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(
                f"{LITELLM_BASE_URL}/models",
                headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
            )
            r.raise_for_status()
            data = r.json()
            models = [m["id"] for m in data.get("data", [])]
            return {"online": True, "models": models}
    except Exception as e:
        return {"online": False, "models": ["auto", "creative", "chat-large", "chat-small"], "error": str(e)}


# ---------------------------------------------------------------------------
# Series, Books, Chapters & Knowledge Base
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Book Build & Augmentation Readiness Dashboard (% + RAG: Red / Amber / Green)
# ---------------------------------------------------------------------------
def _rag_from_pct(pct: int) -> str:
    if pct >= 75:
        return "green"
    if pct >= 40:
        return "amber"
    return "red"


@app.get("/api/dashboard")
def get_readiness_dashboard(series_id: str = "suburban-secrets", book_id: str = ""):
    s_dir = safe_subpath(BOOKS_DIR, series_id)
    if not s_dir.exists():
        raise HTTPException(404, "Series not found")

    # 1. Series Bible & Voice Guide
    bible_wc = word_count((s_dir / "series-bible.md").read_text(encoding="utf-8", errors="ignore")) if (s_dir / "series-bible.md").exists() else 0
    voice_wc = word_count((s_dir / "kb/style/voice-guide.md").read_text(encoding="utf-8", errors="ignore")) if (s_dir / "kb/style/voice-guide.md").exists() else 0
    idea_pct = min(100, int((min(bible_wc, 400) / 400) * 65 + (min(voice_wc, 150) / 150) * 35))

    # Helper for structured entity richness
    def score_entities(kind: str, required_fields: List[str], target_count: int) -> Dict[str, Any]:
        k_dir = s_dir / "kb" / kind
        items = []
        filled_ratios = []
        nested_count = 0
        if k_dir.exists():
            for f in sorted(k_dir.glob("*.md")):
                meta, body = parse_frontmatter(f.read_text(encoding="utf-8", errors="ignore"))
                if not meta.get("id"):
                    continue
                items.append(meta["id"])
                if meta.get("parent_id"):
                    nested_count += 1
                hits = sum(1 for rf in required_fields if str(meta.get(rf, "")).strip())
                if word_count(body) >= 25:
                    hits += 1
                filled_ratios.append(hits / (len(required_fields) + 1))
        count = len(items)
        avg_depth = int((sum(filled_ratios) / len(filled_ratios)) * 100) if filled_ratios else 0
        count_score = min(1.0, count / max(target_count, 1))
        pct = int((count_score * 0.55 + (avg_depth / 100.0) * 0.45) * 100) if count else 0
        return {"count": count, "target": target_count, "avg_depth_pct": avg_depth, "nested_count": nested_count, "pct": pct, "rag": _rag_from_pct(pct)}

    chars = score_entities("characters", ["public_face", "secret_life", "voice", "arc"], 6)
    locs = score_entities("locations", ["location_type", "atmosphere", "secrets_here"], 6)
    rels = score_entities("relationships", ["public_bond", "secret_dynamic", "power_balance"], 4)
    plots = score_entities("plotlines", ["scope", "characters", "locations", "payoff"], 4)

    # 2. Book Structure & Manuscript (Words / Print Pages @ 280 words/page)
    books_dirs = sorted([d for d in s_dir.iterdir() if d.is_dir() and d.name != "kb" and (d / "outline.md").exists()])
    target_book_dir = None
    if book_id:
        cand = s_dir / book_id
        if cand.exists():
            target_book_dir = cand
    if not target_book_dir and books_dirs:
        target_book_dir = books_dirs[0]

    book_title = target_book_dir.name if target_book_dir else "No Book Yet"
    target_words = 85000
    outline_wc = 0
    chapters_total = 0
    chapters_drafted = 0
    chapters_published = 0
    manuscript_words = 0
    if target_book_dir:
        om, ob = parse_frontmatter((target_book_dir / "outline.md").read_text(encoding="utf-8", errors="ignore"))
        book_title = om.get("title") or target_book_dir.name
        target_words = int(om.get("target_words") or 85000)
        outline_wc = word_count(ob)
        ch_dir = target_book_dir / "chapters"
        if ch_dir.exists():
            for cf in sorted(ch_dir.glob("*.md")):
                if cf.name.upper() == "README.MD":
                    continue
                cm, cb = parse_frontmatter(cf.read_text(encoding="utf-8", errors="ignore"))
                chapters_total += 1
                wc = word_count(cb)
                manuscript_words += wc
                if wc >= 250:
                    chapters_drafted += 1
                if cm.get("published"):
                    chapters_published += 1

    words_per_page = 280
    actual_pages = round(manuscript_words / words_per_page, 1)
    target_pages = round(target_words / words_per_page)
    recommended_chapters = max(20, round(target_words / 3500))

    # Structure readiness (outline + planned chapters) vs Manuscript completion
    struct_pct = min(100, int((min(outline_wc, 300) / 300) * 45 + (min(chapters_total, recommended_chapters) / recommended_chapters) * 55))
    manuscript_pct = min(100, int((manuscript_words / max(target_words, 1)) * 100))

    # 3. Reviews & Editorial (per-book reviews/*.md + any legacy kb/reviews/*.md)
    review_count = 0
    for bd in books_dirs:
        rdir = bd / "reviews"
        if rdir.exists():
            review_count += sum(1 for f in rdir.glob("*.md") if f.name.upper() != "README.MD")
    legacy_reviews_dir = s_dir / "kb/reviews"
    if legacy_reviews_dir.exists():
        review_count += sum(1 for f in legacy_reviews_dir.glob("*.md") if f.name.upper() != "README.MD")
    uploads_dir = s_dir / "kb/uploads"
    uploads_count = sum(1 for f in uploads_dir.glob("*.md") if f.name.upper() != "README.MD") if uploads_dir.exists() else 0

    has_cover = False
    has_ensemble = False
    audio_chapters = 0
    if target_book_dir:
        b_name = target_book_dir.name
        has_cover = (target_book_dir / "assets/cover.jpg").exists() or (PUBLISHED_DIR / "covers" / f"{b_name}.jpg").exists()
        has_ensemble = (target_book_dir / "reviews/ensemble-compare.md").exists()
        aud_dir = PUBLISHED_AUDIO_DIR / series_id / b_name
        if aud_dir.exists():
            audio_chapters = sum(1 for f in aud_dir.glob("*.mp3"))

    # 4. External Research & pgvector RAG (100% independent of author, series, or book)
    media_ready, media_queued, media_error, embedded_chunks, total_chunks = 0, 0, 0, 0, 0
    try:
        with get_conn() as conn:
            for st, cnt in conn.execute("SELECT status, COUNT(*) FROM media_items GROUP BY status").fetchall():
                if st == "ready": media_ready = cnt
                elif st in ("queued", "processing"): media_queued += cnt
                elif st == "error": media_error = cnt
            total_chunks, embedded_chunks = _get_cached_chunk_counts(conn)
    except Exception:
        pass
    research_pct = min(100, int((min(media_ready + uploads_count, 5) / 5) * 50 + (min(embedded_chunks, 40) / 40) * 50))

    # Overall AI-Ready-to-Write-Book Score (Collateral & Architecture Readiness)
    # Measures whether AI has enough deep collateral to ghostwrite a cohesive, publishable 85k-word novel!
    collateral_pct = int(
        idea_pct * 0.15
        + chars["pct"] * 0.20
        + locs["pct"] * 0.15
        + rels["pct"] * 0.15
        + plots["pct"] * 0.15
        + struct_pct * 0.15
        + research_pct * 0.05
    )
    collateral_rag = _rag_from_pct(collateral_pct)

    # Publish-Ready Score (includes actual manuscript word count & review passes)
    publish_pct = int(collateral_pct * 0.35 + manuscript_pct * 0.55 + min(100, review_count * 25) * 0.10)
    publish_rag = _rag_from_pct(publish_pct)

    pillars = [
        {"id": "idea", "title": "1 · Series Bible & Voice", "pct": idea_pct, "rag": _rag_from_pct(idea_pct), "detail": f"Bible: {bible_wc}w · Voice Guide: {voice_wc}w", "view": "idea"},
        {"id": "characters", "title": "2A · Characters", "pct": chars["pct"], "rag": chars["rag"], "detail": f"{chars['count']} cast · {chars['avg_depth_pct']}% collateral depth", "view": "characters"},
        {"id": "locations", "title": "2B · Nested Locations", "pct": locs["pct"], "rag": locs["rag"], "detail": f"{locs['count']} places ({locs['nested_count']} nested) · {locs['avg_depth_pct']}% depth", "view": "locations"},
        {"id": "relationships", "title": "2C · Relationships & History", "pct": rels["pct"], "rag": rels["rag"], "detail": f"{rels['count']} dynamics · {rels['avg_depth_pct']}% depth", "view": "relationships"},
        {"id": "plotlines", "title": "3 · Cross-Cutting Plotlines", "pct": plots["pct"], "rag": plots["rag"], "detail": f"{plots['count']} threads · {plots['avg_depth_pct']}% depth", "view": "plotlines"},
        {"id": "structure", "title": "3B · Book Outline & Chapter Plan", "pct": struct_pct, "rag": _rag_from_pct(struct_pct), "detail": f"{chapters_total}/{recommended_chapters} chapters planned · outline {outline_wc}w", "view": "idea"},
        {"id": "manuscript", "title": "4 · Manuscript Draft", "pct": manuscript_pct, "rag": _rag_from_pct(manuscript_pct), "detail": f"{manuscript_words:,} / {target_words:,} words ({actual_pages} / {target_pages} pages) · {chapters_drafted}/{chapters_total} ch drafted", "view": "authoring"},
        {"id": "research", "title": "0 · Research & RAG Vectors", "pct": research_pct, "rag": _rag_from_pct(research_pct), "detail": f"{media_ready} ready ({media_queued} queued) · {uploads_count} uploads · {embedded_chunks} vectors", "view": "research"},
    ]

    next_actions = []
    if idea_pct < 75:
        next_actions.append({"label": "Deepen Series Bible & Voice Guide", "view": "idea"})
    if chars["pct"] < 75:
        next_actions.append({"label": "Upload Character Biographies or elaborate Characters", "view": "characters"})
    if struct_pct < 75:
        next_actions.append({"label": "Expand Book Outline & AI-Plan Chapters (24+ chapters)", "view": "authoring"})
    if manuscript_pct < 75:
        next_actions.append({"label": f"Ghostwrite Chapters ({chapters_drafted}/{chapters_total} drafted — target ~{target_words:,}w / {target_pages} pages)", "view": "authoring"})
    if review_count < 3:
        next_actions.append({"label": "Run Stage 5 Editorial & Stage 6 Reader Reviews", "view": "review"})

    return {
        "series_id": series_id,
        "book_title": book_title,
        "ai_ready_to_write": {
            "pct": collateral_pct,
            "rag": collateral_rag,
            "verdict": (
                "GREEN — AI has deep enough ontology & structure to ghostwrite a full, cohesive novel."
                if collateral_rag == "green"
                else "AMBER — AI can draft chapters, but deepening weaker ontology pillars will improve continuity."
                if collateral_rag == "amber"
                else "RED — Add more Series Bible, Cast, Locations & Plotlines before full-book ghostwriting."
            ),
        },
        "publish_readiness": {
            "pct": publish_pct,
            "rag": publish_rag,
            "manuscript_words": manuscript_words,
            "target_words": target_words,
            "actual_pages": actual_pages,
            "target_pages": target_pages,
            "chapters_drafted": chapters_drafted,
            "chapters_total": chapters_total,
            "chapters_published": chapters_published,
            "reviews_completed": review_count,
            "has_cover": has_cover,
            "has_ensemble": has_ensemble,
            "audio_chapters": audio_chapters,
            "benchmarks": [
                {"label": "Novella", "words": "35,000–45,000w", "pages": "~125–160 pages"},
                {"label": "Tight Thriller", "words": "65,000–75,000w", "pages": "~230–270 pages"},
                {"label": "Full Commercial Thriller (Target)", "words": "80,000–90,000w", "pages": "~285–320 pages (24–28 ch)"},
            ],
        },
        "pillars": pillars,
        "next_actions": next_actions[:5],
    }


_SERIES_LIST_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}
_SERIES_LIST_CACHE_FILE = WORKSPACE_DIR / ".inkforge_series_cache.json"
_SERIES_LIST_TTL_SECONDS = float(os.environ.get("SERIES_LIST_CACHE_TTL", "120"))
_CHAPTER_META_CACHE: Dict[str, Tuple[int, int, Dict[str, Any]]] = {}
_SERIES_CACHE_LOCK = threading.Lock()
_SERIES_REFRESHING = False


def _load_series_cache_from_disk() -> None:
    try:
        if _SERIES_LIST_CACHE_FILE.exists():
            data = json.loads(_SERIES_LIST_CACHE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("series"), list):
                with _SERIES_CACHE_LOCK:
                    _SERIES_LIST_CACHE["data"] = data
                    _SERIES_LIST_CACHE["ts"] = 0.0  # Serve instantly, refresh in background
    except Exception:
        pass


_load_series_cache_from_disk()


def _invalidate_series_cache() -> None:
    with _SERIES_CACHE_LOCK:
        _SERIES_LIST_CACHE["ts"] = 0.0


def _build_series_list_payload() -> Dict[str, Any]:
    result = []
    if not BOOKS_DIR.exists():
        return {"series": result}
    for s_dir in sorted(BOOKS_DIR.iterdir()):
        if not s_dir.is_dir():
            continue
        bible_file = s_dir / "series-bible.md"
        meta, _ = parse_frontmatter(bible_file.read_text(encoding="utf-8", errors="ignore")) if bible_file.exists() else ({}, "")
        books = []
        for b_dir in sorted(s_dir.iterdir()):
            if not b_dir.is_dir() or b_dir.name == "kb":
                continue
            outline_file = b_dir / "outline.md"
            if not outline_file.exists():
                continue
            b_meta, _ = parse_frontmatter(outline_file.read_text(encoding="utf-8", errors="ignore"))
            ch_dir = b_dir / "chapters"
            chapters = []
            total_words = 0
            if ch_dir.exists():
                for idx_c, ch in enumerate(sorted(ch_dir.glob("*.md")), start=1):
                    entry, wc = _get_cached_chapter_entry(ch, idx_c)
                    total_words += wc
                    chapters.append(entry)
                chapters.sort(key=lambda c: (int(c.get("chapter_number") or 999), c.get("file") or ""))
            books.append({
                "book_id": b_dir.name,
                "book_number": b_meta.get("book_number", 1),
                "title": b_meta.get("title", b_dir.name),
                "target_words": b_meta.get("target_words", 85000),
                "total_words": total_words,
                "status": b_meta.get("status", "draft"),
                "published": bool(b_meta.get("published", False)),
                "adult_content": bool(b_meta.get("adult_content", True)),
                "blurb": b_meta.get("blurb", ""),
                "chapters": chapters,
            })
        books.sort(key=lambda b: (int(b.get("book_number") or 999), b.get("book_id") or ""))
        kb_files = []
        kb_dir = s_dir / "kb"
        if kb_dir.exists():
            for f in sorted(kb_dir.rglob("*.md")):
                if ".trash" in f.parts:
                    continue
                kb_files.append(f.relative_to(kb_dir).as_posix())
        s_type = str(meta.get("series_type") or "fiction").strip().lower()
        if s_type not in ("fiction", "non_fiction", "blog", "photography_blog"):
            s_type = "fiction"
        is_fiction = s_type == "fiction"
        result.append({
            "series_id": s_dir.name,
            "series_type": s_type,
            "uses_fiction_kb": is_fiction,
            "unit_label": "Post" if s_type == "blog" else ("Essay" if s_type == "photography_blog" else "Chapter"),
            "title": meta.get("title", s_dir.name),
            "genre": meta.get("genre", ""),
            "setting": meta.get("setting", ""),
            "books": books,
            "kb_files": kb_files,
        })
    payload = {"series": result}
    try:
        _SERIES_LIST_CACHE_FILE.write_text(json.dumps(payload), encoding="utf-8")
    except Exception:
        pass
    return payload


def _refresh_series_cache_bg() -> None:
    global _SERIES_REFRESHING
    try:
        payload = _build_series_list_payload()
        with _SERIES_CACHE_LOCK:
            _SERIES_LIST_CACHE["data"] = payload
            _SERIES_LIST_CACHE["ts"] = time.time()
    finally:
        with _SERIES_CACHE_LOCK:
            _SERIES_REFRESHING = False


def _schedule_series_cache_refresh() -> None:
    global _SERIES_REFRESHING
    with _SERIES_CACHE_LOCK:
        if _SERIES_REFRESHING:
            return
        _SERIES_REFRESHING = True
    threading.Thread(target=_refresh_series_cache_bg, daemon=True).start()


def _get_cached_chapter_entry(ch: Path, fallback_idx: int) -> Tuple[Dict[str, Any], int]:
    """Stat-keyed cache for chapter metadata/word_count so list_series doesn't re-read 1,600+ files."""
    key = str(ch)
    try:
        st = ch.stat()
        cached = _CHAPTER_META_CACHE.get(key)
        if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            entry = cached[2]
            return entry, int(entry.get("word_count") or 0)
        c_meta, c_body = parse_frontmatter(ch.read_text(encoding="utf-8", errors="ignore"))
        wc = word_count(c_body)
        entry = {
            "file": ch.name,
            "chapter_number": c_meta.get("chapter_number", fallback_idx),
            "title": c_meta.get("title", ch.stem),
            "pov": c_meta.get("pov", ""),
            "tone": c_meta.get("tone", ""),
            "heat_level": c_meta.get("heat_level", 0),
            "status": c_meta.get("status", "draft"),
            "published": bool(c_meta.get("published", False)),
            "word_count": wc,
        }
        _CHAPTER_META_CACHE[key] = (st.st_mtime_ns, st.st_size, entry)
        return entry, wc
    except Exception:
        return {
            "file": ch.name,
            "chapter_number": fallback_idx,
            "title": ch.stem,
            "pov": "",
            "tone": "",
            "heat_level": 0,
            "status": "draft",
            "published": False,
            "word_count": 0,
        }, 0


@app.get("/api/series")
def list_series(refresh: bool = False):
    now = time.time()
    with _SERIES_CACHE_LOCK:
        cached = _SERIES_LIST_CACHE["data"]
        age = now - float(_SERIES_LIST_CACHE["ts"])
    if cached is not None and not refresh:
        if age >= _SERIES_LIST_TTL_SECONDS:
            _schedule_series_cache_refresh()
        return cached
    if refresh and cached is not None:
        _schedule_series_cache_refresh()
        return cached
    payload = _build_series_list_payload()
    with _SERIES_CACHE_LOCK:
        _SERIES_LIST_CACHE["ts"] = time.time()
        _SERIES_LIST_CACHE["data"] = payload
    return payload


@app.get("/api/files")
def read_workspace_file(path: str):
    try:
        target = safe_subpath(BOOKS_DIR, path)
    except ValueError:
        raise HTTPException(400, "Invalid path")
    if not target.exists() or not target.is_file():
        raise HTTPException(404, "File not found")
    raw = target.read_text(encoding="utf-8", errors="ignore")
    meta, body = parse_frontmatter(raw)
    return {
        "path": path,
        "meta": meta,
        "body": body,
        "raw": raw,
        "lint": lint_prose(body),
    }


class SaveFileReq(BaseModel):
    path: str
    meta: Optional[Dict[str, Any]] = None
    body: Optional[str] = None
    raw: Optional[str] = None


@app.post("/api/files")
def save_workspace_file(req: SaveFileReq):
    try:
        target = safe_subpath(BOOKS_DIR, req.path)
    except ValueError:
        raise HTTPException(400, "Invalid path")
    target.parent.mkdir(parents=True, exist_ok=True)
    if req.raw is not None:
        content = req.raw
    else:
        content = dump_frontmatter(req.meta or {}, req.body or "")
    target.write_text(content, encoding="utf-8")
    _, body = parse_frontmatter(content)
    sid = req.path.strip("/").split("/")[0]
    if sid:
        _auto_commit_series_git(sid, f"Save {req.path}")
    return {"saved": True, "path": req.path, "lint": lint_prose(body)}


class CreateSeriesReq(BaseModel):
    title: str
    genre: str = "Fiction"
    setting: str = ""


def _github_owner() -> str:
    return GITHUB_REPO.split("/")[0] if "/" in GITHUB_REPO else "gdwallage"


def _series_repo_name(series_id: str) -> str:
    return f"{_github_owner()}/inkforge-{series_id}"


def _run_git_in(repo_dir: Path, args: List[str]) -> str:
    env = os.environ.copy()
    env["GIT_AUTHOR_NAME"] = GIT_AUTHOR_NAME
    env["GIT_AUTHOR_EMAIL"] = GIT_AUTHOR_EMAIL
    env["GIT_COMMITTER_NAME"] = GIT_AUTHOR_NAME
    env["GIT_COMMITTER_EMAIL"] = GIT_AUTHOR_EMAIL
    proc = subprocess.run(
        ["git", "-c", "gc.auto=0", "-c", f"safe.directory={repo_dir}", "-C", str(repo_dir)] + args,
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip())
    return proc.stdout.strip()


async def _ensure_series_github_repo(series_id: str, title: str = "") -> Dict[str, Any]:
    s_dir = safe_subpath(BOOKS_DIR, series_id)
    s_dir.mkdir(parents=True, exist_ok=True)
    repo_full = _series_repo_name(series_id)
    repo_short = repo_full.split("/")[-1]

    if not (s_dir / ".git").exists():
        _run_git_in(s_dir, ["init", "-b", "main"])

    # Create private GitHub repo via GitHub API if GITHUB_TOKEN is set
    created_remote = False
    if GITHUB_TOKEN:
        async with httpx.AsyncClient(timeout=20.0) as client:
            r = await client.post(
                "https://api.github.com/user/repos",
                headers={
                    "Authorization": f"Bearer {GITHUB_TOKEN}",
                    "Accept": "application/vnd.github+json",
                },
                json={
                    "name": repo_short,
                    "private": True,
                    "description": f"{title or series_id} — Private InkForge Book Series Repository",
                },
            )
            if r.status_code in (200, 201):
                created_remote = True

    remote_url = f"https://github.com/{repo_full}.git"
    try:
        _run_git_in(s_dir, ["remote", "set-url", "origin", remote_url])
    except Exception:
        _run_git_in(s_dir, ["remote", "add", "origin", remote_url])

    _run_git_in(s_dir, ["add", "."])
    st = _run_git_in(s_dir, ["status", "--porcelain"])
    if st.strip():
        _run_git_in(s_dir, ["commit", "-m", f"Initial commit for {title or series_id}"])

    pushed = False
    if GITHUB_TOKEN:
        auth_url = f"https://x-access-token:{GITHUB_TOKEN}@github.com/{repo_full}.git"
        try:
            _run_git_in(s_dir, ["push", "-u", auth_url, "HEAD:main"])
            pushed = True
        except Exception:
            pass

    return {"repo": repo_full, "url": f"https://github.com/{repo_full}", "created_remote": created_remote, "pushed": pushed}


@app.post("/api/series")
async def create_series(req: CreateSeriesReq):
    slug = "".join(c if c.isalnum() or c == "-" else "-" for c in req.title.lower()).strip("-")
    while "--" in slug:
        slug = slug.replace("--", "-")
    if not slug:
        raise HTTPException(400, "Invalid series title")
    s_dir = safe_subpath(BOOKS_DIR, slug)
    if s_dir.exists():
        raise HTTPException(409, "Series already exists")
    for sub in ["kb/characters", "kb/locations", "kb/relationships", "kb/plotlines", "kb/secrets", "kb/style", "kb/research"]:
        (s_dir / sub).mkdir(parents=True, exist_ok=True)
    meta = {
        "series_id": slug,
        "title": req.title,
        "genre": req.genre,
        "setting": req.setting,
        "status": "active",
    }
    (s_dir / ".gitignore").write_text("**/.diffs/\n**/.trash/\n*.diff.json\n", encoding="utf-8")
    (s_dir / "README.md").write_text(
        f"# {req.title}\n\n> *{req.genre}* · {req.setting}\n\n## Series Drivers\n- [Series Bible](series-bible.md)\n- [Ground Rules](kb/ground-rules/README.md)\n- [Story World & KB](kb/README.md)\n",
        encoding="utf-8",
    )
    (s_dir / "series-bible.md").write_text(
        dump_frontmatter(meta, f"# Series Bible: {req.title}\n\n"),
        encoding="utf-8",
    )
    gr_dir = s_dir / "kb/ground-rules"
    gr_dir.mkdir(parents=True, exist_ok=True)
    (gr_dir / "01-jurisdiction-and-boundaries.md").write_text(
        f"# 1. Jurisdiction & Character Boundaries — {req.title}\n\n"
        "- **Jurisdiction & Law:** Specify legal system (e.g. English & Welsh law).\n"
        "- **Character Boundaries:** Private citizens are NOT police and have no official investigative powers.\n"
        "- **Language & Realism:** Strict British English; authentic institutions, geography, and consequences.\n",
        encoding="utf-8",
    )
    (gr_dir / "README.md").write_text(
        f"# kb/ground-rules\n\n- [1. Jurisdiction & Character Boundaries](01-jurisdiction-and-boundaries.md)\n",
        encoding="utf-8",
    )
    git_info = {}
    try:
        git_info = await _ensure_series_github_repo(slug, req.title)
    except Exception as e:
        git_info = {"error": str(e)}
    return {"created": True, "series_id": slug, "github": git_info}


class UpdateSeriesReq(BaseModel):
    title: Optional[str] = None
    genre: Optional[str] = None
    setting: Optional[str] = None
    status: Optional[str] = None
    bible_body: Optional[str] = None


@app.get("/api/series/{series_id}")
def get_series_detail(series_id: str):
    s_dir = safe_subpath(BOOKS_DIR, series_id)
    if not s_dir.exists():
        raise HTTPException(404, "Series not found")
    bible_file = s_dir / "series-bible.md"
    meta, body = parse_frontmatter(bible_file.read_text(encoding="utf-8", errors="ignore")) if bible_file.exists() else ({}, "")
    return {
        "series_id": series_id,
        "title": meta.get("title", series_id),
        "genre": meta.get("genre", ""),
        "setting": meta.get("setting", ""),
        "status": meta.get("status", "active"),
        "bible_body": body,
    }


@app.get("/api/series/{series_id}/plan-docs")
def list_series_plan_docs(series_id: str):
    """List all Series-level multi-document files (Series Plan, Ground Rules, Voice/Style, Secrets, Timeline)."""
    s_dir = safe_subpath(BOOKS_DIR, series_id)
    if not s_dir.exists():
        raise HTTPException(404, "Series not found")

    docs: List[Dict[str, Any]] = []

    def _add_doc(fp: Path, group: str, fallback_title: str = ""):
        if not fp.exists() or not fp.is_file() or fp.name.upper() == "README.MD":
            return
        raw = fp.read_text(encoding="utf-8", errors="ignore")
        meta, body = parse_frontmatter(raw)
        title = str(meta.get("title") or meta.get("name") or "").strip()
        if not title:
            for line in body.splitlines():
                ls = line.strip()
                if ls.startswith("# "):
                    title = ls[2:].strip()
                    break
        if not title:
            title = fallback_title or fp.stem.replace("-", " ").title()
        rel = fp.relative_to(s_dir).as_posix()
        docs.append({
            "path": f"{series_id}/{rel}",
            "rel": rel,
            "group": group,
            "title": title,
            "words": word_count(body),
        })

    _add_doc(s_dir / "series-bible.md", "Series Plan", "Series Bible")
    for sub, grp in [
        ("kb/ground-rules", "Ground Rules"),
        ("kb/style", "Voice & Style"),
        ("kb/secrets", "Ledger & Anchors"),
        ("kb/timeline", "Ledger & Anchors"),
    ]:
        sub_dir = s_dir / sub
        if sub_dir.exists():
            for fp in sorted(sub_dir.glob("*.md")):
                _add_doc(fp, grp)
    return {"series_id": series_id, "docs": docs}


@app.patch("/api/series/{series_id}")
def update_series(series_id: str, req: UpdateSeriesReq):
    s_dir = safe_subpath(BOOKS_DIR, series_id)
    if not s_dir.exists():
        raise HTTPException(404, "Series not found")
    bible_file = s_dir / "series-bible.md"
    meta, body = parse_frontmatter(bible_file.read_text(encoding="utf-8", errors="ignore")) if bible_file.exists() else ({"series_id": series_id}, "")
    if req.title is not None:
        meta["title"] = req.title.strip()
    if req.genre is not None:
        meta["genre"] = req.genre.strip()
    if req.setting is not None:
        meta["setting"] = req.setting.strip()
    if req.status is not None:
        meta["status"] = req.status.strip()
    new_body = req.bible_body if req.bible_body is not None else body
    bible_file.write_text(dump_frontmatter(meta, new_body), encoding="utf-8")
    _auto_commit_series_git(series_id, f"Update series {series_id}")
    return {"ok": True, "series_id": series_id, "meta": meta}


@app.delete("/api/series/{series_id}")
def delete_series(series_id: str):
    s_dir = safe_subpath(BOOKS_DIR, series_id)
    if not s_dir.exists():
        raise HTTPException(404, "Series not found")
    trash_dir = BOOKS_DIR / ".trash"
    trash_dir.mkdir(parents=True, exist_ok=True)
    dest = trash_dir / f"{series_id}-{int(time.time())}"
    shutil.move(str(s_dir), str(dest))
    return {"ok": True, "trashed_to": dest.name}


class CreateBookReq(BaseModel):
    series_id: str
    book_number: int = 1
    title: str
    target_words: int = 85000
    adult_content: bool = True
    blurb: str = ""


@app.post("/api/books")
def create_book(req: CreateBookReq):
    slug = "".join(c if c.isalnum() or c == "-" else "-" for c in req.title.lower()).strip("-")
    while "--" in slug:
        slug = slug.replace("--", "-")
    book_id = f"book-{req.book_number}-{slug or 'untitled'}"
    b_dir = safe_subpath(BOOKS_DIR, f"{req.series_id}/{book_id}")
    if b_dir.exists():
        raise HTTPException(409, "Book already exists")
    (b_dir / "chapters").mkdir(parents=True, exist_ok=True)
    meta = {
        "book_id": book_id,
        "series_id": req.series_id,
        "book_number": req.book_number,
        "title": req.title,
        "target_words": req.target_words,
        "status": "draft",
        "published": False,
        "adult_content": req.adult_content,
        "blurb": req.blurb,
    }
    (b_dir / "outline.md").write_text(
        dump_frontmatter(meta, f"# Book {req.book_number}: {req.title} — Outline\n\n"),
        encoding="utf-8",
    )
    _scaffold_book_reviews(req.series_id, book_id)
    _auto_commit_series_git(req.series_id, f"Create book {book_id} with standardized review reports")
    return {"created": True, "book_id": book_id}


class CreateChapterReq(BaseModel):
    series_id: str
    book_id: str
    chapter_number: int
    title: str
    pov: str = "Gemma Lewis"
    tone: str = "Domestic Dark Comedy / Suburban Noir"
    heat_level: int = 1


@app.post("/api/chapters")
def create_chapter(req: CreateChapterReq):
    slug = "".join(c if c.isalnum() or c == "-" else "-" for c in req.title.lower()).strip("-")
    filename = f"{req.chapter_number:02d}-{slug or 'chapter'}.md"
    rel = f"{req.series_id}/{req.book_id}/chapters/{filename}"
    target = safe_subpath(BOOKS_DIR, rel)
    if target.exists():
        raise HTTPException(409, "Chapter already exists")
    meta = {
        "chapter_number": req.chapter_number,
        "title": req.title,
        "pov": req.pov,
        "tone": req.tone,
        "heat_level": req.heat_level,
        "status": "draft",
        "published": False,
        "active_secrets": [],
    }
    body = f"# Chapter {req.chapter_number}: {req.title}\n\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(dump_frontmatter(meta, body), encoding="utf-8")
    return {"created": True, "path": rel}


# ---------------------------------------------------------------------------
# Dynamic Books & Chapters Helpers + Full Add / Change / Move / Delete CRUD
# ---------------------------------------------------------------------------
def _slugify(s: str, max_len: int = 55) -> str:
    out = "".join(c if c.isalnum() or c == "-" else "-" for c in str(s or "").lower()).strip("-")
    while "--" in out:
        out = out.replace("--", "-")
    return (out[:max_len].strip("-")) or "item"


def _sorted_book_dirs(s_dir: Path) -> List[Tuple[int, Path, Dict[str, Any]]]:
    """Dynamically returns all books in a series sorted by frontmatter book_number (never hardcoded)."""
    books: List[Tuple[int, Path, Dict[str, Any]]] = []
    if not s_dir.exists():
        return books
    for d in s_dir.iterdir():
        if d.is_dir() and d.name not in {"kb", ".git"} and (d / "outline.md").exists():
            meta, _ = parse_frontmatter((d / "outline.md").read_text(encoding="utf-8", errors="ignore"))
            try:
                bnum = int(meta.get("book_number") or 999)
            except Exception:
                bnum = 999
            books.append((bnum, d, meta))
    books.sort(key=lambda x: (x[0], x[1].name))
    return books


def _sorted_chapter_files(b_dir: Path) -> List[Tuple[int, Path, Dict[str, Any]]]:
    """Dynamically returns all chapters in a book sorted by frontmatter chapter_number."""
    ch_dir = b_dir / "chapters"
    chapters: List[Tuple[int, Path, Dict[str, Any]]] = []
    if not ch_dir.exists():
        return chapters
    for f in ch_dir.glob("*.md"):
        if f.name.upper() == "README.MD":
            continue
        meta, _ = parse_frontmatter(f.read_text(encoding="utf-8", errors="ignore"))
        try:
            cnum = int(meta.get("chapter_number") or 999)
        except Exception:
            m = re.match(r"^(\d+)", f.stem)
            cnum = int(m.group(1)) if m else 999
        chapters.append((cnum, f, meta))
    chapters.sort(key=lambda x: (x[0], x[1].name))
    return chapters


def _archive_to_trash(s_dir: Path, target: Path, reason: str = "delete") -> str:
    """Safely copies a deleted book folder or chapter file into kb/.trash/ so Unpick or Undo can restore it."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    rel = target.relative_to(s_dir).as_posix()
    trash_root = s_dir / "kb" / ".trash" / f"{ts}-{_slugify(reason, 28)}-{_slugify(rel, 40)}"
    trash_root.parent.mkdir(parents=True, exist_ok=True)
    if target.is_dir():
        shutil.copytree(target, trash_root, dirs_exist_ok=True)
    elif target.is_file():
        trash_root.mkdir(parents=True, exist_ok=True)
        shutil.copy2(target, trash_root / target.name)
    return trash_root.relative_to(s_dir).as_posix()


def _load_ground_rules(s_dir: Path, limit: int = 2500) -> str:
    gr_dir = s_dir / "kb" / "ground-rules"
    if gr_dir.exists() and gr_dir.is_dir():
        parts = [
            f.read_text(encoding="utf-8", errors="ignore").strip()
            for f in sorted(gr_dir.glob("*.md"))
            if f.name.upper() != "README.MD"
        ]
        return "\n\n".join(p for p in parts if p)[:limit]
    gr = s_dir / "kb" / "ground-rules.md"
    return gr.read_text(encoding="utf-8", errors="ignore")[:limit] if gr.exists() else ""


def _append_structure_changelog(series_id: str, source: str, entries: List[str]):
    if not entries:
        return
    s_dir = safe_subpath(BOOKS_DIR, series_id)
    cl = s_dir / "CHANGELOG.md"
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    existing = cl.read_text(encoding="utf-8", errors="ignore") if cl.exists() else "# Series Changelog\n\n"
    block = f"\n## {ts} · {source}\n" + "\n".join(f"- {e}" for e in entries) + "\n"
    cl.write_text(existing.rstrip() + "\n" + block, encoding="utf-8")


def _update_chapter_heading(body: str, cnum: int, title: str) -> str:
    lines = body.splitlines()
    new_h1 = f"# Chapter {cnum}: {title}"
    for idx, ln in enumerate(lines[:5]):
        if ln.strip().startswith("# "):
            lines[idx] = new_h1
            return "\n".join(lines) + ("\n" if body.endswith("\n") else "")
    return f"{new_h1}\n\n{body.lstrip()}"


def _renumber_book_chapters(b_dir: Path) -> List[Dict[str, Any]]:
    """Renumbers all chapters in a book sequentially 1..N without filename collisions."""
    chapters = _sorted_chapter_files(b_dir)
    if not chapters:
        return []
    ch_dir = b_dir / "chapters"
    staged: List[Tuple[int, Path, Dict[str, Any], str]] = []
    # Phase 1: move to temp names so renumbering never collides
    for new_num, (_, fp, meta) in enumerate(chapters, start=1):
        raw = fp.read_text(encoding="utf-8", errors="ignore")
        m, body = parse_frontmatter(raw)
        tmp = ch_dir / f".tmp-renum-{new_num:03d}-{uuid.uuid4().hex[:6]}.md"
        fp.rename(tmp)
        staged.append((new_num, tmp, m, body))
    # Phase 2: write updated frontmatter/heading and final NN-slug.md name
    out = []
    for new_num, tmp, m, body in staged:
        title = str(m.get("title") or f"Chapter {new_num}").strip()
        m["chapter_number"] = new_num
        body = _update_chapter_heading(body, new_num, title)
        final_name = f"{new_num:02d}-{_slugify(title, 50)}.md"
        final_fp = ch_dir / final_name
        if final_fp.exists():
            final_fp = ch_dir / f"{new_num:02d}-{_slugify(title, 42)}-{new_num}.md"
        tmp.write_text(dump_frontmatter(m, body), encoding="utf-8")
        tmp.rename(final_fp)
        out.append({"chapter_number": new_num, "title": title, "file": final_fp.name})
    return out


def _build_live_structure_manifest(series_id: str, max_chars: int = 4500) -> str:
    """Returns a live, always-current manifest of ALL Books & Chapters on disk for AI prompts."""
    s_dir = safe_subpath(BOOKS_DIR, series_id)
    books = _sorted_book_dirs(s_dir)
    if not books:
        return "(No books exist in this series yet.)"
    lines = []
    for bnum, b_dir, bmeta in books:
        btitle = bmeta.get("title") or b_dir.name
        bstatus = bmeta.get("status") or "draft"
        chs = _sorted_chapter_files(b_dir)
        lines.append(f"- Book {bnum} [id={b_dir.name}] \"{btitle}\" (status={bstatus}, {len(chs)} chapters)")
        for cnum, cfp, cmeta in chs:
            raw = cfp.read_text(encoding="utf-8", errors="ignore")
            _, cbody = parse_frontmatter(raw)
            wc = word_count(cbody)
            ctitle = cmeta.get("title") or cfp.stem
            pov = cmeta.get("pov") or ""
            lines.append(f"    - Ch {cnum:02d} [{cfp.name}] \"{ctitle}\" (POV: {pov}, {wc} words)")
    text = "\n".join(lines)
    return text[:max_chars]


class UpdateBookReq(BaseModel):
    book_number: Optional[int] = None
    title: Optional[str] = None
    blurb: Optional[str] = None
    jacket_tease: Optional[str] = None
    target_words: Optional[int] = None
    status: Optional[str] = None
    published: Optional[bool] = None
    adult_content: Optional[bool] = None
    outline: Optional[str] = None


@app.get("/api/books/{series_id}/{book_id}")
def get_book_detail(series_id: str, book_id: str):
    b_dir = safe_subpath(BOOKS_DIR, f"{series_id}/{book_id}")
    outline_f = b_dir / "outline.md"
    if not outline_f.exists():
        raise HTTPException(404, "Book not found")
    meta, body = parse_frontmatter(outline_f.read_text(encoding="utf-8", errors="ignore"))
    return {"book_id": book_id, "series_id": series_id, "meta": meta, "outline": body}


@app.patch("/api/books/{series_id}/{book_id}")
def update_book(series_id: str, book_id: str, req: UpdateBookReq):
    b_dir = safe_subpath(BOOKS_DIR, f"{series_id}/{book_id}")
    outline_f = b_dir / "outline.md"
    if not outline_f.exists():
        raise HTTPException(404, "Book not found")
    meta, body = parse_frontmatter(outline_f.read_text(encoding="utf-8", errors="ignore"))
    changes = []
    if req.book_number is not None:
        meta["book_number"] = int(req.book_number)
        changes.append(f"book_number -> {req.book_number}")
    if req.title is not None and req.title.strip():
        meta["title"] = req.title.strip()
        changes.append(f"title -> {req.title.strip()}")
    if req.blurb is not None:
        meta["blurb"] = req.blurb
    if req.jacket_tease is not None:
        meta["jacket_tease"] = req.jacket_tease
    if req.target_words is not None:
        meta["target_words"] = int(req.target_words)
    if req.status is not None:
        meta["status"] = req.status
    if req.published is not None:
        meta["published"] = bool(req.published)
    if req.adult_content is not None:
        meta["adult_content"] = bool(req.adult_content)
    if req.outline is not None:
        body = req.outline
        changes.append("outline updated")
    outline_f.write_text(dump_frontmatter(meta, body), encoding="utf-8")
    if changes:
        _append_structure_changelog(series_id, "Manual Book Update", [f"Updated book `{book_id}`: {', '.join(changes)}"])
    return {"updated": True, "book_id": book_id, "meta": meta}


@app.delete("/api/books/{series_id}/{book_id}")
def delete_book(series_id: str, book_id: str):
    s_dir = safe_subpath(BOOKS_DIR, series_id)
    b_dir = safe_subpath(BOOKS_DIR, f"{series_id}/{book_id}")
    if not b_dir.exists() or not b_dir.is_dir():
        raise HTTPException(404, "Book not found")
    backup = _archive_to_trash(s_dir, b_dir, reason=f"delete-book-{book_id}")
    shutil.rmtree(b_dir)
    _append_structure_changelog(series_id, "Manual Book Delete", [f"Deleted book `{book_id}` (archived -> `{backup}`)"])
    return {"deleted": True, "book_id": book_id, "backup": backup}


@app.post("/api/books/{series_id}/{book_id}/renumber")
def renumber_book_chapters_endpoint(series_id: str, book_id: str):
    b_dir = safe_subpath(BOOKS_DIR, f"{series_id}/{book_id}")
    if not b_dir.exists():
        raise HTTPException(404, "Book not found")
    res = _renumber_book_chapters(b_dir)
    _append_structure_changelog(series_id, "Renumber Chapters", [f"Renumbered {len(res)} chapters in `{book_id}` sequentially 1..{len(res)}"])
    return {"renumbered": True, "book_id": book_id, "count": len(res), "chapters": res}


class UpdateChapterReq(BaseModel):
    series_id: str
    chapter_path: str  # relative to BOOKS_DIR, e.g. series/book/chapters/01-foo.md
    chapter_number: Optional[int] = None
    title: Optional[str] = None
    pov: Optional[str] = None
    tone: Optional[str] = None
    heat_level: Optional[int] = None
    status: Optional[str] = None
    body: Optional[str] = None
    target_book_id: Optional[str] = None  # if set, moves chapter into another book


@app.patch("/api/chapters")
def update_or_move_chapter(req: UpdateChapterReq):
    src = safe_subpath(BOOKS_DIR, req.chapter_path)
    if not src.exists() or not src.is_file():
        raise HTTPException(404, "Chapter not found")
    meta, body = parse_frontmatter(src.read_text(encoding="utf-8", errors="ignore"))
    changes = []
    if req.chapter_number is not None:
        meta["chapter_number"] = int(req.chapter_number)
        changes.append(f"chapter_number -> {req.chapter_number}")
    if req.title is not None and req.title.strip():
        meta["title"] = req.title.strip()
        changes.append(f"title -> {req.title.strip()}")
    if req.pov is not None:
        meta["pov"] = req.pov
    if req.tone is not None:
        meta["tone"] = req.tone
    if req.heat_level is not None:
        meta["heat_level"] = int(req.heat_level)
    if req.status is not None:
        meta["status"] = req.status
    if req.body is not None:
        body = req.body
        changes.append("body updated")

    cnum = int(meta.get("chapter_number") or 1)
    ctitle = str(meta.get("title") or src.stem).strip()
    body = _update_chapter_heading(body, cnum, ctitle)

    # Determine destination directory (same book or moved to target_book_id)
    dest_dir = src.parent
    if req.target_book_id:
        dest_dir = safe_subpath(BOOKS_DIR, f"{req.series_id}/{req.target_book_id}/chapters")
        dest_dir.mkdir(parents=True, exist_ok=True)
        changes.append(f"moved -> {req.target_book_id}")

    new_fname = f"{cnum:02d}-{_slugify(ctitle, 50)}.md"
    dest = dest_dir / new_fname
    if dest != src and dest.exists():
        dest = dest_dir / f"{cnum:02d}-{_slugify(ctitle, 42)}-{uuid.uuid4().hex[:4]}.md"

    dest.write_text(dump_frontmatter(meta, body), encoding="utf-8")
    if dest != src and src.exists():
        src.unlink()
    new_rel = dest.relative_to(BOOKS_DIR).as_posix()
    if changes:
        _append_structure_changelog(req.series_id, "Manual Chapter Update", [f"Updated `{req.chapter_path}` -> `{new_rel}` ({', '.join(changes)})"])
    return {"updated": True, "path": new_rel, "meta": meta}


class DeleteChapterReq(BaseModel):
    series_id: str
    chapter_path: str
    renumber: bool = True


@app.delete("/api/chapters")
def delete_chapter(req: DeleteChapterReq):
    s_dir = safe_subpath(BOOKS_DIR, req.series_id)
    target = safe_subpath(BOOKS_DIR, req.chapter_path)
    if not target.exists() or not target.is_file():
        raise HTTPException(404, "Chapter not found")
    b_dir = target.parent.parent
    backup = _archive_to_trash(s_dir, target, reason=f"delete-ch-{target.stem}")
    target.unlink()
    renum = _renumber_book_chapters(b_dir) if req.renumber else []
    _append_structure_changelog(req.series_id, "Manual Chapter Delete", [f"Deleted `{req.chapter_path}` (archived -> `{backup}`)"])
    return {"deleted": True, "path": req.chapter_path, "backup": backup, "renumbered_count": len(renum)}


# ---------------------------------------------------------------------------
# Skills Discovery & Custom Skill Editing
# ---------------------------------------------------------------------------
@app.get("/api/skills")
def get_skills():
    return {"skills": discover_skills()}


class SaveSkillReq(BaseModel):
    name: str
    description: str
    body: str


@app.post("/api/skills/custom")
def save_custom_skill(req: SaveSkillReq):
    slug = "".join(c if c.isalnum() or c == "-" else "-" for c in req.name.lower()).strip("-")
    if not slug or slug == "vendor":
        raise HTTPException(400, "Invalid skill name")
    target = SKILLS_DIR / slug / "SKILL.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    content = dump_frontmatter({"name": slug, "description": req.description}, req.body)
    target.write_text(content, encoding="utf-8")
    return {"saved": True, "id": f"{slug}/SKILL.md"}


# ---------------------------------------------------------------------------
# Top-Level Workflow Stage Skill Plan (Stages 0 -> 7)
# ---------------------------------------------------------------------------
def _default_stage_skills() -> Dict[str, List[str]]:
    tool_default = Path(__file__).resolve().parent / "default-workflow-plan.json"
    if tool_default.exists():
        try:
            data = json.loads(tool_default.read_text(encoding="utf-8"))
            if isinstance(data.get("stage_skills"), dict):
                return data["stage_skills"]
        except Exception:
            pass
    skills = discover_skills()
    def match(keywords: List[str], limit: int = 5) -> List[str]:
        out = []
        for s in skills:
            hay = f"{s['id']} {s['name']} {s['source']}".lower()
            if any(k in hay for k in keywords):
                out.append(s["id"])
            if len(out) >= limit:
                break
        return out

    return {
        "stage_1_idea": match(["story-init", "uk-midlands", "plan-novel", "premise", "concept"], 4),
        "stage_2_world": match(["crime-vice", "intimacy-erotica", "uk-midlands", "world", "character"], 5),
        "stage_3_plan": match(["plan-novel", "plot", "outline", "beat", "story-skills"], 5),
        "stage_4_author": match(["write-chapter", "scene-craft", "intimacy-erotica", "crime-vice", "uk-midlands"], 5),
        "stage_5_edit": match(["sepia", "humanizer", "sloptrim", "continuity", "line-edit", "editorial"], 6),
        "stage_6_review": match(["reader", "critique", "editorial-review", "revise-chapter"], 4),
    }


def _workflow_plan_file(series_id: str) -> Path:
    return safe_subpath(BOOKS_DIR, f"{series_id}/workflow-plan.json")


@app.get("/api/workflow/plan")
def get_workflow_plan(series_id: str = "suburban-secrets"):
    p = _workflow_plan_file(series_id)
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    plan = {"series_id": series_id, "stage_skills": _default_stage_skills()}
    return plan


class SaveWorkflowPlanReq(BaseModel):
    series_id: str = "suburban-secrets"
    stage_skills: Dict[str, List[str]]


@app.post("/api/workflow/plan")
def save_workflow_plan(req: SaveWorkflowPlanReq):
    p = _workflow_plan_file(req.series_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {"series_id": req.series_id, "stage_skills": req.stage_skills}
    p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return {"saved": True, **payload}


class ReaderReviewReq(BaseModel):
    series_id: str = "suburban-secrets"
    chapter_path: str
    persona: str = "Crime Thriller & Suburban Noir Reader"
    focus: str = "Evaluate pacing, hooks, dialogue authenticity (West Midlands UK), character believability, tension, and any plot/continuity friction."
    skill_ids: List[str] = []
    model: Optional[str] = None


RESEARCH_FIRST_GATE_ENABLED = os.environ.get("RESEARCH_FIRST_GATE", "0").strip().lower() in ("1", "true", "yes", "on")


def _get_research_backlog_status() -> Dict[str, Any]:
    """Reports research transcription & embedding backlog.

    When RESEARCH_FIRST_GATE=1 is explicitly enabled, blocks authoring/media jobs
    until research reaches 100%. By default (0), background research runs asynchronously
    in very-background mode without blocking author, bible, media, or ghostwriting work.
    """
    queued = processing = error = unembedded = 0
    try:
        with get_conn() as conn:
            for st_name, cnt in conn.execute("SELECT status, COUNT(*) FROM media_items GROUP BY status").fetchall():
                s = str(st_name or "").lower()
                if s in ("queued", "pending"):
                    queued += int(cnt)
                elif s in ("processing", "transcribing", "embedding"):
                    processing += int(cnt)
                elif s == "error":
                    error += int(cnt)
            total_c, embedded_c = _get_cached_chunk_counts(conn)
            unembedded = max(0, total_c - embedded_c)
    except Exception as e:
        if not RESEARCH_FIRST_GATE_ENABLED:
            return {
                "complete": True,
                "gate_enforced": False,
                "background_mode": True,
                "queued": 0,
                "processing": 0,
                "error": 0,
                "unembedded_chunks": 0,
                "message": "",
                "background_note": f"Background research status unavailable ({e}); authoring proceeds unblocked.",
            }
        return {
            "complete": False,
            "gate_enforced": True,
            "background_mode": False,
            "queued": 0,
            "processing": 0,
            "error": 0,
            "unembedded_chunks": 0,
            "message": f"Unable to verify research pipeline status ({e}); holding job until research status is confirmed.",
        }
    outstanding = queued + processing + error + unembedded
    research_done = outstanding == 0
    parts = []
    if queued:
        parts.append(f"{queued} queued")
    if processing:
        parts.append(f"{processing} processing")
    if error:
        parts.append(f"{error} error")
    if unembedded:
        parts.append(f"{unembedded} unembedded chunks")
    if not RESEARCH_FIRST_GATE_ENABLED:
        return {
            "complete": True,
            "research_complete": research_done,
            "gate_enforced": False,
            "background_mode": True,
            "queued": queued,
            "processing": processing,
            "error": error,
            "unembedded_chunks": unembedded,
            "message": "",
            "background_note": (
                f"Background research running silently ({', '.join(parts)})." if parts else "Background research 100% complete."
            ),
        }
    msg = ""
    if not research_done:
        msg = (
            "Research-First Business Rule: All research transcription and vector embedding must be 100% complete "
            f"before ghostwriting, review, or media creation jobs can run ({', '.join(parts)})."
        )
    return {
        "complete": research_done,
        "research_complete": research_done,
        "gate_enforced": True,
        "background_mode": False,
        "queued": queued,
        "processing": processing,
        "error": error,
        "unembedded_chunks": unembedded,
        "message": msg,
    }


def _assert_research_complete(action_label: str = "This job") -> None:
    if not RESEARCH_FIRST_GATE_ENABLED:
        return
    st = _get_research_backlog_status()
    if not st["complete"]:
        raise HTTPException(status_code=409, detail=f"{action_label} blocked — {st['message']}")


@app.post("/api/ai/reader-review")
async def run_reader_review(req: ReaderReviewReq):
    _assert_research_complete("Reader Review")
    target = safe_subpath(BOOKS_DIR, req.chapter_path)
    if not target.exists():
        raise HTTPException(404, "Chapter not found")
    raw = target.read_text(encoding="utf-8", errors="ignore")
    meta, body = parse_frontmatter(raw)
    selected_model = req.model if (req.model and req.model != "smart") else "chat-large"
    all_skills = {s["id"]: s for s in discover_skills()}
    skill_blocks = [
        f"## SKILL: {all_skills[sid]['name']}\n{all_skills[sid]['body'][:2500]}"
        for sid in req.skill_ids if sid in all_skills
    ]
    sys_parts = [
        f"You are simulating an attentive beta reader with persona: {req.persona}.",
        "Give candid, actionable, structured feedback: (1) What hooked you, (2) Where tension dipped or felt artificial/AI-written, (3) Character & UK voice authenticity, (4) Specific line/scene suggestions, (5) End with an explicit numeric rating on its own line: `**Score: X.X/10**` (0.0 to 10.0).",
    ]
    if skill_blocks:
        sys_parts.append("=== ACTIVE REVIEW SKILLS ===\n" + "\n\n".join(skill_blocks))
    sys_parts.append("=== SERIES CONTEXT ===\n" + _load_series_context(req.series_id, compact=True))

    last_err: Exception | None = None
    review_text = ""
    for attempt in range(2):
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(360.0, connect=15.0)) as client:
                resp = await client.post(
                    f"{LITELLM_BASE_URL}/chat/completions",
                    headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
                    json={
                        "model": selected_model,
                        "messages": [
                            {"role": "system", "content": "\n\n".join(sys_parts)},
                            {"role": "user", "content": f"Focus: {req.focus}\n\nChapter ({meta.get('title', target.stem)}):\n{body[:10000]}"},
                        ],
                        "temperature": 0.5,
                    },
                )
                resp.raise_for_status()
                review_text = resp.json()["choices"][0]["message"]["content"]
                last_err = None
                break
        except (httpx.TimeoutException, httpx.TransportError) as e:
            last_err = e
            if attempt == 0:
                await asyncio.sleep(2)
                continue
        except Exception as e:
            last_err = e
            break
    if last_err is not None:
        detail = f"{type(last_err).__name__}: {last_err}" if str(last_err) else repr(last_err)
        raise HTTPException(502, f"Reader review failed: {detail}")

    book_id_guess = next((p for p in Path(req.chapter_path).parts if p.startswith("book-")), "")
    if not book_id_guess and len(Path(req.chapter_path).parts) >= 2:
        book_id_guess = Path(req.chapter_path).parts[1]
    score_val = _extract_reader_score(review_text)
    saved_rel = _upsert_reader_book_report(
        series_id=req.series_id,
        book_id=book_id_guess,
        chapter_path=req.chapter_path,
        chapter_title=str(meta.get("title") or target.stem),
        chapter_stem=target.stem,
        persona=req.persona,
        review_text=review_text,
        score=score_val,
    )
    _auto_commit_series_git(req.series_id, f"Update reader review ({req.persona}) for {target.stem}")
    return {
        "review": review_text,
        "score": score_val,
        "saved_path": saved_rel,
        "lint": lint_prose(body),
    }


def _collect_linked_reviews(
    series_id: str,
    target_id: str = "",
    target_type: str = "",
    book_id: str = "",
    max_items: int = 5,
) -> List[Dict[str, str]]:
    """Collect open editorial/reader critiques side-linked to a chapter, book, character, location, or plotline."""
    rev_dir = safe_subpath(BOOKS_DIR, f"{series_id}/kb/reviews")
    if not rev_dir.exists():
        return []
    t_id = (target_id or "").strip()
    t_stem = Path(t_id).stem if t_id else ""
    t_name = Path(t_id).name if t_id else ""
    b_id = (book_id or "").strip()
    hits: List[Dict[str, str]] = []

    for f in sorted(rev_dir.glob("*.md")):
        try:
            raw = f.read_text(encoding="utf-8", errors="ignore")
            meta, body = parse_frontmatter(raw)
        except Exception:
            continue
        status = str(meta.get("status") or "open").strip().lower()
        if status in {"resolved", "closed", "done"}:
            continue

        m_tid = str(meta.get("target_id") or meta.get("chapter_path") or "").strip()
        m_ttype = str(meta.get("target_type") or "").strip().lower()
        m_bid = str(meta.get("book_id") or "").strip()
        m_targets = [str(x).strip() for x in (meta.get("targets") or []) if x]

        direct_match = bool(
            (t_id and (m_tid == t_id or t_id in m_targets or (t_name and m_tid.endswith(f"/{t_name}"))))
            or (b_id and m_ttype == "book" and m_bid == b_id)
        )
        # Also match open `- [ ] ...` checklist items inside a book/series review mentioning this chapter/entity
        open_lines: List[str] = []
        if t_stem:
            for line in body.splitlines():
                if re.match(r"^\s*[-*]\s+\[\s\]\s+", line) and (t_stem in line or (t_id and t_id in line)):
                    open_lines.append(line.strip())

        if not direct_match and not open_lines:
            continue

        summary = "\n".join(open_lines[:8]) if open_lines else body.strip()[:1400]
        hits.append({
            "file": f.relative_to(BOOKS_DIR).as_posix(),
            "title": str(meta.get("title") or f.stem),
            "target_type": m_ttype or target_type or "general",
            "summary": summary,
        })
        if len(hits) >= max_items:
            break
    return hits


@app.get("/api/reviews/for-target")
def get_reviews_for_target(
    series_id: str = "suburban-secrets",
    target_id: str = "",
    target_type: str = "",
    book_id: str = "",
):
    return {"reviews": _collect_linked_reviews(series_id, target_id=target_id, target_type=target_type, book_id=book_id)}


class ResolveReviewReq(BaseModel):
    review_path: str
    item_match: Optional[str] = None  # If provided, flips matching `- [ ] ...` line to `- [x] ...`; otherwise marks file status: resolved


@app.post("/api/reviews/resolve")
def resolve_review_item(req: ResolveReviewReq):
    target = safe_subpath(BOOKS_DIR, req.review_path)
    if not target.exists():
        raise HTTPException(404, "Review file not found")
    raw = target.read_text(encoding="utf-8", errors="ignore")
    meta, body = parse_frontmatter(raw)
    if req.item_match:
        new_lines = []
        changed = False
        for line in body.splitlines():
            if not changed and re.match(r"^\s*[-*]\s+\[\s\]\s+", line) and req.item_match.lower() in line.lower():
                line = re.sub(r"\[\s\]", "[x]", line, count=1)
                changed = True
            new_lines.append(line)
        body = "\n".join(new_lines) + ("\n" if raw.endswith("\n") else "")
    else:
        meta["status"] = "resolved"
    open_actions = len(re.findall(r"^\s*[-*]\s+\[\s\]\s+", body, flags=re.MULTILINE))
    completed_actions = len(re.findall(r"^\s*[-*]\s+\[[xX]\]\s+", body, flags=re.MULTILINE))
    meta["open_actions"] = open_actions
    meta["completed_actions"] = completed_actions
    if open_actions == 0 and meta.get("type") == "editorial_report":
        meta["status"] = "resolved"
    target.write_text(dump_frontmatter(meta, body), encoding="utf-8")
    series_id = Path(req.review_path).parts[0]
    if meta.get("book_id"):
        _rebuild_book_reviews_readme(series_id, str(meta["book_id"]))
    _auto_commit_series_git(series_id, f"Resolve review item in {target.name}")
    return {"ok": True, "path": req.review_path, "status": meta.get("status", "open"), "open_actions": open_actions, "completed_actions": completed_actions}


@app.get("/api/reviews/list")
def list_all_reviews(series_id: str = "suburban-secrets", book_id: str = ""):
    s_dir = safe_subpath(BOOKS_DIR, series_id)
    if not s_dir.exists():
        return {"reviews": []}

    # Ensure every book in this series has its standardized 10 blank/populated review artefacts
    book_dirs = [d for _, d, _ in _sorted_book_dirs(s_dir)]
    for bd in book_dirs:
        _scaffold_book_reviews(series_id, bd.name)

    scan_files: List[Path] = []
    for bd in book_dirs:
        if book_id and bd.name != book_id:
            continue
        rdir = bd / "reviews"
        if rdir.exists():
            for f in sorted(rdir.glob("*.md")):
                if f.name.upper() == "README.MD":
                    continue
                scan_files.append(f)

    # Also include any legacy kb/reviews/*.md not yet migrated
    legacy_dir = s_dir / "kb/reviews"
    if legacy_dir.exists() and not book_id:
        for f in sorted(legacy_dir.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True):
            if f.name.upper() == "README.MD":
                continue
            scan_files.append(f)

    items: List[Dict[str, Any]] = []
    for f in scan_files:
        raw = f.read_text(encoding="utf-8", errors="ignore")
        meta, body = parse_frontmatter(raw)
        diff_file = f.with_suffix(".diff.json")
        # Also check per-chapter latest diff if book-level report
        has_markup = bool(meta.get("has_markup") or diff_file.exists())
        applied = bool(meta.get("applied", False))
        latest_diff_path = str(meta.get("latest_diff_path") or "")
        if not diff_file.exists() and latest_diff_path:
            cand = safe_subpath(BOOKS_DIR, latest_diff_path)
            if cand.exists():
                has_markup = True
                try:
                    d_info = json.loads(cand.read_text(encoding="utf-8"))
                    applied = bool(d_info.get("applied", applied))
                except Exception:
                    pass
        elif diff_file.exists():
            try:
                d_info = json.loads(diff_file.read_text(encoding="utf-8"))
                applied = bool(d_info.get("applied", applied))
            except Exception:
                pass

        rtype = str(meta.get("type") or ("editorial_report" if (f.stem.startswith(("editor-", "ed-")) or "editorial" in f.stem) else "reader_review"))
        style_val = str(meta.get("style_label") or meta.get("style") or meta.get("persona") or ("Editorial Polish" if rtype == "editorial_report" else "Reader Review"))
        open_actions = int(meta.get("open_actions") if meta.get("open_actions") is not None else len(re.findall(r"^\s*[-*]\s+\[\s\]\s+", body, flags=re.MULTILINE)))
        completed_actions = int(meta.get("completed_actions") if meta.get("completed_actions") is not None else len(re.findall(r"^\s*[-*]\s+\[[xX]\]\s+", body, flags=re.MULTILINE)))
        items.append({
            "path": f.relative_to(BOOKS_DIR).as_posix(),
            "filename": f.name,
            "title": str(meta.get("title") or f.stem),
            "type": rtype,
            "style": str(meta.get("style") or style_val),
            "style_label": style_val,
            "persona": str(meta.get("persona") or style_val),
            "chapter_path": str(meta.get("chapter_path") or meta.get("target_id") or ""),
            "book_id": str(meta.get("book_id") or ""),
            "status": str(meta.get("status") or "open"),
            "score": meta.get("score"),
            "open_actions": open_actions,
            "completed_actions": completed_actions,
            "chapters_reviewed": meta.get("chapters_reviewed") or [],
            "has_markup": has_markup,
            "applied": applied,
            "added_words": int(meta.get("added_words") or 0),
            "removed_words": int(meta.get("removed_words") or 0),
            "quality_score": meta.get("quality_score"),
            "created_at": str(meta.get("updated_at") or meta.get("created_at") or datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc).isoformat()),
            "preview": body.strip()[:220].replace("\n", " "),
            "content": body.strip(),
        })
    return {"reviews": items}


EDITOR_STYLES: List[Dict[str, str]] = [
    {
        "id": "de_ai_line_edit",
        "label": "De-AI & Line-Edit (Sepia / Humanizer)",
        "report_prompt": (
            "You are a senior British literary line editor. Write a NARRATIVE editorial report (NOT the rewritten chapter!) "
            "explaining your editorial thoughts: (1) AI tells, repetitive rhythms, or filter words spotted, "
            "(2) Duplicate/repeated paragraphs, looped scene beats, or leaked prompt/word-count scaffolding (`Word Count:`, `Revised Scene`), "
            "(3) Weather-crutch openers (e.g. rain tapping on skylight) and Hallmark/motivational summary endings, "
            "(4) Clunky phrasing or passive voice, (5) An actionable `- [ ]` checklist."
        ),
        "edit_prompt": (
            "Line-edit this segment for sharper, natural human prose (sepia / humanizer / sloptrim). "
            "DELETE any duplicate or repeated paragraphs, DELETE any leaked `Word Count:`, `Revised Scene`, or prompt-label lines, "
            "strip repetitive AI phrasing and Hallmark summary endings (end on concrete physical detail or dialogue), "
            "vary sentence cadence, keep unique plot events and dialogue intact, and return ONLY the polished prose."
        ),
    },
    {
        "id": "uk_voice_polish",
        "label": "UK West Midlands Voice & Dialogue",
        "report_prompt": (
            "You are a UK West Midlands dialect & authenticity editor. Write a NARRATIVE editorial report (NOT the rewritten chapter!) "
            "analysing: (1) Any Americanisms, US legal/medical/policing errors, or stiff phrasing, "
            "(2) Whether each character's dialogue sounds authentically British/Midlands, "
            "(3) Specific voice & idiom fixes, (4) An actionable `- [ ]` checklist."
        ),
        "edit_prompt": (
            "Polish this segment for authentic British English and West Midlands dialogue/idiom while strictly obeying Ground Rules. "
            "Fix any US terms or uncharacteristic stiffness, preserve ALL plot beats and length, and return ONLY the polished prose."
        ),
    },
    {
        "id": "pacing_hooks",
        "label": "Pacing, Tension & Scene Hooks",
        "report_prompt": (
            "You are a commercial thriller developmental editor. Write a NARRATIVE editorial report (NOT the rewritten chapter!) "
            "evaluating: (1) Scene entry/exit hooks, (2) Where tension sags or exposition drags, "
            "(3) Subtext and escalation opportunities, (4) An actionable `- [ ]` checklist."
        ),
        "edit_prompt": (
            "Tighten pacing, sharpen sensory tension, and strengthen paragraph transitions and scene hooks without cutting plot beats or rushing dialogue. "
            "Preserve length and return ONLY the polished prose."
        ),
    },
    {
        "id": "continuity_audit",
        "label": "Continuity, Ground Rules & Secrets Audit",
        "report_prompt": (
            "You are a series continuity & Ground Rules auditor. Write a NARRATIVE editorial report (NOT the rewritten chapter!) "
            "checking: (1) Strict compliance with Mandatory Ground Rules and Genre Lock (flag thriller/crime bleed into romance/erotica), "
            "(2) POV & tense lock (flag 1st-person 'I' vs 3rd-person name drift and mid-scene tense flips), "
            "(3) Character name consistency (flag love-interest/entity name swaps across chapters), "
            "(4) Series-arc discipline (do NOT prematurely resolve overarching series hooks in early books), "
            "(5) Knowledge asymmetry & continuity with the Live Series Structure and neighbouring chapters, "
            "(6) An actionable `- [ ]` checklist."
        ),
        "edit_prompt": (
            "Fix continuity contradictions, character name drift, POV/tense drift, Ground Rules violations, genre bleed, "
            "and delete any duplicate/repeated paragraphs or leaked metadata lines while preserving unaffected prose verbatim. "
            "Return ONLY the corrected segment prose."
        ),
    },
    {
        "id": "reconcile_series",
        "label": "Ghost Editor: Dynamic Structure Reconciliation",
        "report_prompt": (
            "You are the Ghost Editor reconciling a chapter after dynamic Book/Chapter additions, deletions, moves, or rewrites. "
            "Write a NARRATIVE editorial report (NOT the rewritten chapter!) detailing: "
            "(1) How well this chapter bridges from the previous chapter and sets up the next chapter on disk, "
            "(2) Any dangling references to moved/deleted chapters or books, (3) An actionable `- [ ]` checklist."
        ),
        "edit_prompt": (
            "Reconcile dynamic continuity in this segment so it bridges seamlessly with neighbouring chapters on disk and removes any dangling references. "
            "Preserve all plot events and return ONLY the polished prose."
        ),
    },
]

READER_STYLES: List[str] = [
    "Crime Thriller & Suburban Noir Fan",
    "Dark Comedy & Character-Driven Fiction Reader",
    "Adult / Dark Romance & Erotica Critic",
    "UK West Midlands Authenticity Beta Reader",
    "Commercial Fiction Commissioning Editor",
]


@app.get("/api/reviews/styles")
def get_review_styles():
    return {
        "editor_styles": [{"id": s["id"], "label": s["label"]} for s in EDITOR_STYLES],
        "reader_styles": READER_STYLES,
    }


def _compute_word_markup_diff(before_text: str, after_text: str) -> Dict[str, Any]:
    """Computes an inline word-level redline HTML diff (<del>/<ins>) and change stats."""
    b_paras = [p.strip() for p in re.split(r"\n\s*\n", before_text.strip()) if p.strip()]
    a_paras = [p.strip() for p in re.split(r"\n\s*\n", after_text.strip()) if p.strip()]
    sm_p = difflib.SequenceMatcher(None, b_paras, a_paras)
    html_parts: List[str] = []
    added_words = 0
    removed_words = 0
    changed_paras = 0

    def _word_diff_html(old_s: str, new_s: str) -> Tuple[str, int, int]:
        old_toks = re.findall(r"\S+\s*", old_s)
        new_toks = re.findall(r"\S+\s*", new_s)
        sm = difflib.SequenceMatcher(None, old_toks, new_toks)
        buf: List[str] = []
        add_w = 0
        rem_w = 0
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == "equal":
                buf.append(html_lib.escape("".join(old_toks[i1:i2])))
            elif tag == "delete":
                seg = "".join(old_toks[i1:i2])
                rem_w += len(seg.split())
                buf.append(f'<del class="diff-del">{html_lib.escape(seg)}</del>')
            elif tag == "insert":
                seg = "".join(new_toks[j1:j2])
                add_w += len(seg.split())
                buf.append(f'<ins class="diff-ins">{html_lib.escape(seg)}</ins>')
            elif tag == "replace":
                seg_o = "".join(old_toks[i1:i2])
                seg_n = "".join(new_toks[j1:j2])
                rem_w += len(seg_o.split())
                add_w += len(seg_n.split())
                buf.append(f'<del class="diff-del">{html_lib.escape(seg_o)}</del>')
                buf.append(f'<ins class="diff-ins">{html_lib.escape(seg_n)}</ins>')
        return "".join(buf), add_w, rem_w

    for tag, i1, i2, j1, j2 in sm_p.get_opcodes():
        if tag == "equal":
            for p in b_paras[i1:i2]:
                html_parts.append(f'<p class="diff-p diff-eq">{html_lib.escape(p)}</p>')
        elif tag == "delete":
            for p in b_paras[i1:i2]:
                changed_paras += 1
                removed_words += len(p.split())
                html_parts.append(f'<p class="diff-p diff-chg"><del class="diff-del">{html_lib.escape(p)}</del></p>')
        elif tag == "insert":
            for p in a_paras[j1:j2]:
                changed_paras += 1
                added_words += len(p.split())
                html_parts.append(f'<p class="diff-p diff-chg"><ins class="diff-ins">{html_lib.escape(p)}</ins></p>')
        elif tag == "replace":
            n_old = i2 - i1
            n_new = j2 - j1
            pairs = min(n_old, n_new)
            for k in range(pairs):
                changed_paras += 1
                w_html, aw, rw = _word_diff_html(b_paras[i1 + k], a_paras[j1 + k])
                added_words += aw
                removed_words += rw
                html_parts.append(f'<p class="diff-p diff-chg">{w_html}</p>')
            for k in range(pairs, n_old):
                changed_paras += 1
                p = b_paras[i1 + k]
                removed_words += len(p.split())
                html_parts.append(f'<p class="diff-p diff-chg"><del class="diff-del">{html_lib.escape(p)}</del></p>')
            for k in range(pairs, n_new):
                changed_paras += 1
                p = a_paras[j1 + k]
                added_words += len(p.split())
                html_parts.append(f'<p class="diff-p diff-chg"><ins class="diff-ins">{html_lib.escape(p)}</ins></p>')

    return {
        "markup_html": "\n".join(html_parts),
        "added_words": added_words,
        "removed_words": removed_words,
        "changed_paragraphs": changed_paras,
        "total_paragraphs": max(len(b_paras), len(a_paras)),
        "identical": (changed_paras == 0),
    }


async def _generate_narrative_markup_effect(
    series_id: str,
    style_label: str,
    before_text: str,
    after_text: str,
    model: str = "chat-large",
) -> str:
    """Produces a human-readable narrative explanation of the edits and their narrative effect on the chapter."""
    b_paras = [p.strip() for p in re.split(r"\n\s*\n", before_text.strip()) if p.strip()]
    a_paras = [p.strip() for p in re.split(r"\n\s*\n", after_text.strip()) if p.strip()]
    sm = difflib.SequenceMatcher(None, b_paras, a_paras)
    pairs: List[str] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        b_seg = "\n".join(b_paras[i1:i2])[:450]
        a_seg = "\n".join(a_paras[j1:j2])[:450]
        pairs.append(f"[Change {len(pairs)+1} ({tag})]\nBEFORE: {b_seg or '(none)'}\nAFTER: {a_seg or '(removed)'}")
        if len(pairs) >= 10:
            break
    if not pairs:
        return "No prose passages were altered in this pass; see the **Narrative Report** for the editor's commentary and checklist."

    prompt = (
        f"You are explaining the **Narrative Effect of the Markup** from a **{style_label}** editorial pass.\n"
        "For each changed passage below, write a clear, readable narrative note (NOT a raw diff and NOT the full chapter) with:\n"
        "- **Where / Beat:** brief scene anchor\n"
        "- **What Changed:** concise summary of the editorial markup\n"
        "- **Narrative Effect:** how the edit shifts pacing, voice, tension, subtext, or continuity for the reader\n"
        "Finish with a short **Overall Narrative Shift** paragraph."
    )
    try:
        async with httpx.AsyncClient(timeout=180.0) as client:
            resp = await client.post(
                f"{LITELLM_BASE_URL}/chat/completions",
                headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": prompt},
                        {"role": "user", "content": "\n\n---\n\n".join(pairs)},
                    ],
                    "temperature": 0.4,
                },
            )
            resp.raise_for_status()
            return resp.json()["choices"][0]["message"]["content"].strip()
    except Exception as e:
        return f"Narrative markup summary unavailable ({e}). {len(pairs)} passage(s) were modified."


def _book_reviews_dir(series_id: str, book_id: str) -> Path:
    return safe_subpath(BOOKS_DIR, f"{series_id}/{book_id}/reviews")


def _extract_reader_score(text: str) -> Optional[float]:
    """Extracts a numeric /10 score from a reader review."""
    patterns = [
        r"(?:overall\s*)?score\s*[:\-–]\s*\*{0,2}(\d+(?:\.\d+)?)\s*/\s*10\*{0,2}",
        r"\*{0,2}(\d+(?:\.\d+)?)\s*/\s*10\*{0,2}",
    ]
    for pat in patterns:
        matches = re.findall(pat, text, flags=re.IGNORECASE)
        if matches:
            try:
                val = float(matches[-1])
                if 0.0 <= val <= 10.0:
                    return round(val, 1)
            except Exception:
                pass
    return None


def _upsert_chapter_block(body: str, chapter_key: str, block_md: str) -> str:
    """Replaces or appends a <!-- CHAPTER:<key> --> ... <!-- /CHAPTER:<key> --> block in a book report."""
    start_tag = f"<!-- CHAPTER:{chapter_key} -->"
    end_tag = f"<!-- /CHAPTER:{chapter_key} -->"
    wrapped = f"{start_tag}\n{block_md.strip()}\n{end_tag}"
    pat = re.compile(re.escape(start_tag) + r".*?" + re.escape(end_tag), flags=re.DOTALL)
    if pat.search(body):
        return pat.sub(wrapped, body, count=1)
    placeholder = "_Run this "
    lines = [ln for ln in body.splitlines() if not ln.strip().startswith(placeholder)]
    cleaned = "\n".join(lines).rstrip()
    return f"{cleaned}\n\n{wrapped}\n"


def _rebuild_book_reviews_readme(series_id: str, book_id: str) -> None:
    """Generates <book_id>/reviews/README.md summarizing Reader Scores & Open Editor Actions for GitHub."""
    b_dir = safe_subpath(BOOKS_DIR, f"{series_id}/{book_id}")
    if not b_dir.exists():
        return
    out_f = b_dir / "outline.md"
    btitle = book_id
    if out_f.exists():
        bm, _ = parse_frontmatter(out_f.read_text(encoding="utf-8", errors="ignore"))
        btitle = str(bm.get("title") or book_id)

    rdir = _book_reviews_dir(series_id, book_id)
    rdir.mkdir(parents=True, exist_ok=True)

    ed_rows: List[str] = []
    rv_rows: List[str] = []
    scores: List[float] = []
    total_open_actions = 0

    for st in EDITOR_STYLES:
        f = rdir / f"editor-{_slugify(st['id'], 40)}.md"
        if not f.exists():
            continue
        m, body = parse_frontmatter(f.read_text(encoding="utf-8", errors="ignore"))
        op = len(re.findall(r"^\s*[-*]\s+\[\s\]\s+", body, flags=re.MULTILINE))
        dn = len(re.findall(r"^\s*[-*]\s+\[[xX]\]\s+", body, flags=re.MULTILINE))
        total_open_actions += op
        chs = len(m.get("chapters_reviewed") or [])
        status = str(m.get("status") or "pending")
        ed_rows.append(f"| [{st['label']}](./{f.name}) | {status} | {chs} | **{op}** open / {dn} done |")

    for p in READER_STYLES:
        f = rdir / f"reader-{_slugify(p, 50)}.md"
        if not f.exists():
            continue
        m, _ = parse_frontmatter(f.read_text(encoding="utf-8", errors="ignore"))
        sc = m.get("score")
        if sc is not None:
            try:
                scores.append(float(sc))
            except Exception:
                pass
        sc_str = f"**{sc}/10**" if sc is not None else "_Pending_"
        chs = len(m.get("chapters_reviewed") or [])
        status = str(m.get("status") or "pending")
        rv_rows.append(f"| [{p}](./{f.name}) | {status} | {chs} | {sc_str} |")

    avg_score = f"**{round(sum(scores) / len(scores), 1)} / 10**" if scores else "_Pending_"
    md = (
        f"# Reviews & Editorial Scorecard — {btitle}\n\n"
        f"- **Average Reader Score:** {avg_score}\n"
        f"- **Total Open Editor Actions:** **{total_open_actions}**\n\n"
        f"## Reader Reviews & Scores\n"
        f"| Reader Style | Status | Chapters Reviewed | Score |\n"
        f"| :--- | :--- | :---: | :---: |\n"
        + "\n".join(rv_rows)
        + "\n\n## Editor Reports & Action Items\n"
        f"| Editor Style | Status | Chapters Reviewed | Actions |\n"
        f"| :--- | :--- | :---: | :--- |\n"
        + "\n".join(ed_rows)
        + "\n"
    )
    (rdir / "README.md").write_text(md, encoding="utf-8")


def _scaffold_book_reviews(series_id: str, book_id: str) -> None:
    """Ensures every book has the exact same standardized blank Editor & Reader report artefacts."""
    b_dir = safe_subpath(BOOKS_DIR, f"{series_id}/{book_id}")
    if not b_dir.exists() or not (b_dir / "outline.md").exists():
        return
    bm, _ = parse_frontmatter((b_dir / "outline.md").read_text(encoding="utf-8", errors="ignore"))
    btitle = str(bm.get("title") or book_id)

    rdir = _book_reviews_dir(series_id, book_id)
    rdir.mkdir(parents=True, exist_ok=True)
    created_any = False

    for st in EDITOR_STYLES:
        f = rdir / f"editor-{_slugify(st['id'], 40)}.md"
        if not f.exists():
            meta = {
                "id": f"editor-{_slugify(st['id'], 40)}",
                "type": "editorial_report",
                "style": st["id"],
                "style_label": st["label"],
                "title": f"{st['label']} — {btitle}",
                "book_id": book_id,
                "status": "pending",
                "open_actions": 0,
                "completed_actions": 0,
                "chapters_reviewed": [],
                "has_markup": False,
                "updated_at": None,
            }
            body = (
                f"# Editor Report: {st['label']}\n"
                f"**Book:** {btitle} (`{book_id}`)\n"
                f"**Status:** Pending · **Open Actions:** 0\n\n"
                f"## Chapter Critiques, Editor Actions & Markup Effects\n"
                f"_Run this Editor Style on any chapter to populate actions and narrative markup effects._\n"
            )
            f.write_text(dump_frontmatter(meta, body), encoding="utf-8")
            created_any = True

    for p in READER_STYLES:
        f = rdir / f"reader-{_slugify(p, 50)}.md"
        if not f.exists():
            meta = {
                "id": f"reader-{_slugify(p, 50)}",
                "type": "reader_review",
                "style": p,
                "style_label": p,
                "persona": p,
                "title": f"{p} — {btitle}",
                "book_id": book_id,
                "status": "pending",
                "score": None,
                "chapter_scores": {},
                "chapters_reviewed": [],
                "updated_at": None,
            }
            body = (
                f"# Reader Review: {p}\n"
                f"**Book:** {btitle} (`{book_id}`)\n"
                f"**Overall Book Score:** _Pending_ / 10\n\n"
                f"## Chapter Scores & Narrative Critiques\n"
                f"_Run this Reader Style on any chapter to populate scores and feedback._\n"
            )
            f.write_text(dump_frontmatter(meta, body), encoding="utf-8")
            created_any = True

    if created_any or not (rdir / "README.md").exists():
        _rebuild_book_reviews_readme(series_id, book_id)


def _upsert_reader_book_report(
    series_id: str,
    book_id: str,
    chapter_path: str,
    chapter_title: str,
    chapter_stem: str,
    persona: str,
    review_text: str,
    score: Optional[float],
) -> str:
    if not book_id:
        all_b = _sorted_book_dirs(safe_subpath(BOOKS_DIR, series_id))
        book_id = all_b[0][1].name if all_b else "book-1"
    _scaffold_book_reviews(series_id, book_id)
    rdir = _book_reviews_dir(series_id, book_id)
    md_file = rdir / f"reader-{_slugify(persona, 50)}.md"
    raw = md_file.read_text(encoding="utf-8", errors="ignore")
    meta, body = parse_frontmatter(raw)

    now_iso = datetime.now(timezone.utc).isoformat()
    ch_scores = dict(meta.get("chapter_scores") or {})
    if score is not None:
        ch_scores[chapter_stem] = score
    numeric_scores = [float(v) for v in ch_scores.values() if v is not None]
    avg_score = round(sum(numeric_scores) / len(numeric_scores), 1) if numeric_scores else None

    chs = list(meta.get("chapters_reviewed") or [])
    if chapter_stem not in chs:
        chs.append(chapter_stem)

    meta["status"] = "open"
    meta["score"] = avg_score
    meta["chapter_scores"] = ch_scores
    meta["chapters_reviewed"] = chs
    meta["chapter_path"] = chapter_path
    meta["updated_at"] = now_iso

    score_badge = f"**{score}/10**" if score is not None else "_Unscored_"
    ch_block = (
        f"### {chapter_title} (`{chapter_stem}`)\n"
        f"*Score:* {score_badge} · *Updated:* {now_iso[:16].replace('T', ' ')} UTC\n\n"
        f"{review_text.strip()}"
    )
    body = _upsert_chapter_block(body, chapter_stem, ch_block)
    avg_str = f"**{avg_score} / 10**" if avg_score is not None else "_Pending_"
    body = re.sub(
        r"\*\*Overall Book Score:\*\*.*?\n",
        f"**Overall Book Score:** {avg_str} ({len(chs)} chapter(s) reviewed)\n",
        body,
        count=1,
    )
    md_file.write_text(dump_frontmatter(meta, body), encoding="utf-8")
    _rebuild_book_reviews_readme(series_id, book_id)
    return md_file.relative_to(BOOKS_DIR).as_posix()


def _save_editorial_bundle(
    series_id: str,
    book_id: str,
    chapter_path: str,
    chapter_title: str,
    chapter_stem: str,
    style_id: str,
    style_label: str,
    narrative_md: str,
    narrative_markup_md: str,
    before_text: str,
    after_text: str,
    applied: bool,
) -> Dict[str, Any]:
    """Updates the Book's standardized Editor Report (.md) in place AND saves the chapter's Markup Diff (.diff.json)."""
    if not book_id:
        all_b = _sorted_book_dirs(safe_subpath(BOOKS_DIR, series_id))
        book_id = all_b[0][1].name if all_b else "book-1"
    _scaffold_book_reviews(series_id, book_id)
    rdir = _book_reviews_dir(series_id, book_id)
    md_file = rdir / f"editor-{_slugify(style_id, 40)}.md"
    diffs_dir = rdir / ".diffs"
    diffs_dir.mkdir(parents=True, exist_ok=True)
    diff_file = diffs_dir / f"{_slugify(chapter_stem, 32)}-{_slugify(style_id, 28)}.diff.json"

    diff_info = _compute_word_markup_diff(before_text, after_text)
    lint_before = lint_prose(before_text)
    lint_after = lint_prose(after_text)
    now_iso = datetime.now(timezone.utc).isoformat()
    diff_rel = diff_file.relative_to(BOOKS_DIR).as_posix()

    raw = md_file.read_text(encoding="utf-8", errors="ignore")
    ed_meta, body = parse_frontmatter(raw)

    status_label = "Applied" if applied else "Preview (Not Yet Applied)"
    ch_block = (
        f"### {chapter_title} (`{chapter_stem}`)\n"
        f"*Score:* {lint_before['quality_score']} -> {lint_after['quality_score']}/100 · "
        f"*Markup:* +{diff_info['added_words']} / -{diff_info['removed_words']} words ({diff_info['changed_paragraphs']} passages) · "
        f"*Status:* {status_label} · *Updated:* {now_iso[:16].replace('T', ' ')} UTC\n\n"
        f"{narrative_md.strip()}\n\n"
        f"#### Narrative Effect of Markup\n"
        f"{narrative_markup_md.strip()}"
    )
    body = _upsert_chapter_block(body, chapter_stem, ch_block)

    open_actions = len(re.findall(r"^\s*[-*]\s+\[\s\]\s+", body, flags=re.MULTILINE))
    completed_actions = len(re.findall(r"^\s*[-*]\s+\[[xX]\]\s+", body, flags=re.MULTILINE))
    chs = list(ed_meta.get("chapters_reviewed") or [])
    if chapter_stem not in chs:
        chs.append(chapter_stem)

    body = re.sub(
        r"\*\*Status:\*\*.*?\n",
        f"**Status:** {'Open Actions' if open_actions > 0 else 'Reviewed'} · **Open Actions:** {open_actions} ({completed_actions} done) · **Chapters Reviewed:** {len(chs)}\n",
        body,
        count=1,
    )

    ed_meta.update({
        "status": "open" if open_actions > 0 or not applied else "resolved",
        "open_actions": open_actions,
        "completed_actions": completed_actions,
        "chapters_reviewed": chs,
        "chapter_path": chapter_path,
        "has_markup": True,
        "latest_diff_path": diff_rel,
        "applied": applied,
        "quality_score": lint_after["quality_score"],
        "quality_score_before": lint_before["quality_score"],
        "added_words": diff_info["added_words"],
        "removed_words": diff_info["removed_words"],
        "updated_at": now_iso,
    })
    md_file.write_text(dump_frontmatter(ed_meta, body), encoding="utf-8")

    diff_payload = {
        "report_path": md_file.relative_to(BOOKS_DIR).as_posix(),
        "chapter_path": chapter_path,
        "chapter_title": chapter_title,
        "chapter_stem": chapter_stem,
        "style": style_id,
        "style_label": style_label,
        "applied": applied,
        "created_at": now_iso,
        "narrative_markup": narrative_markup_md,
        "before_text": before_text,
        "after_text": after_text,
        "markup_html": diff_info["markup_html"],
        "stats": {
            "added_words": diff_info["added_words"],
            "removed_words": diff_info["removed_words"],
            "changed_paragraphs": diff_info["changed_paragraphs"],
            "total_paragraphs": diff_info["total_paragraphs"],
            "identical": diff_info["identical"],
            "lint_before": lint_before["quality_score"],
            "lint_after": lint_after["quality_score"],
        },
    }
    diff_file.write_text(json.dumps(diff_payload, indent=2), encoding="utf-8")
    _rebuild_book_reviews_readme(series_id, book_id)
    _auto_commit_series_git(series_id, f"Update {book_id} {style_label} for {chapter_stem}")
    return {
        "report_path": md_file.relative_to(BOOKS_DIR).as_posix(),
        "diff_path": diff_rel,
        "diff_stats": diff_payload["stats"],
    }


@app.get("/api/reviews/detail")
def get_review_detail(path: str):
    target = safe_subpath(BOOKS_DIR, path)
    if not target.exists():
        raise HTTPException(404, "Review not found")
    raw = target.read_text(encoding="utf-8", errors="ignore")
    meta, body = parse_frontmatter(raw)
    diff_data = None
    diff_file = target.with_suffix(".diff.json")
    if not diff_file.exists() and meta.get("latest_diff_path"):
        cand = safe_subpath(BOOKS_DIR, str(meta["latest_diff_path"]))
        if cand.exists():
            diff_file = cand
    if diff_file.exists():
        try:
            diff_data = json.loads(diff_file.read_text(encoding="utf-8"))
        except Exception:
            diff_data = None
    return {
        "path": target.relative_to(BOOKS_DIR).as_posix(),
        "meta": meta,
        "content": body.strip(),
        "diff": diff_data,
    }


class ApplyReviewDiffReq(BaseModel):
    review_path: str
    diff_path: Optional[str] = None


@app.post("/api/reviews/apply-diff")
def apply_review_diff(req: ApplyReviewDiffReq):
    rev_file = safe_subpath(BOOKS_DIR, req.review_path)
    diff_file = rev_file.with_suffix(".diff.json")
    if req.diff_path:
        diff_file = safe_subpath(BOOKS_DIR, req.diff_path)
    elif not diff_file.exists() and rev_file.exists():
        rmeta, _ = parse_frontmatter(rev_file.read_text(encoding="utf-8", errors="ignore"))
        if rmeta.get("latest_diff_path"):
            diff_file = safe_subpath(BOOKS_DIR, str(rmeta["latest_diff_path"]))
    if not diff_file.exists():
        raise HTTPException(404, "No markup diff saved for this report")
    diff_data = json.loads(diff_file.read_text(encoding="utf-8"))
    ch_path = diff_data.get("chapter_path")
    after_text = diff_data.get("after_text")
    if not ch_path or not after_text:
        raise HTTPException(400, "Diff payload missing target chapter or revised text")
    ch_file = safe_subpath(BOOKS_DIR, ch_path)
    if not ch_file.exists():
        raise HTTPException(404, "Target chapter no longer exists")
    cmeta, _ = parse_frontmatter(ch_file.read_text(encoding="utf-8", errors="ignore"))
    ch_file.write_text(dump_frontmatter(cmeta, after_text), encoding="utf-8")

    diff_data["applied"] = True
    diff_file.write_text(json.dumps(diff_data, indent=2), encoding="utf-8")
    if rev_file.exists():
        rmeta, rbody = parse_frontmatter(rev_file.read_text(encoding="utf-8", errors="ignore"))
        rmeta["applied"] = True
        if int(rmeta.get("open_actions") or 0) == 0:
            rmeta["status"] = "resolved"
        rev_file.write_text(dump_frontmatter(rmeta, rbody), encoding="utf-8")
        if rmeta.get("book_id"):
            _rebuild_book_reviews_readme(Path(req.review_path).parts[0], str(rmeta["book_id"]))
    series_id = Path(req.review_path).parts[0]
    _auto_commit_series_git(series_id, f"Apply editorial markup from {rev_file.name}")
    return {"applied": True, "chapter_path": ch_path, "lint": lint_prose(after_text)}


class EditorialReviewJobReq(BaseModel):
    series_id: str = "suburban-secrets"
    chapter_path: str
    editor_style: str = "de_ai_line_edit"  # "all" or one of EDITOR_STYLES ids
    apply_edits: bool = False
    skill_ids: List[str] = []
    model: Optional[str] = "chat-large"


async def _run_editorial_review_job(job_id: str, req: EditorialReviewJobReq):
    job = AUGMENT_JOBS[job_id]
    try:
        target = safe_subpath(BOOKS_DIR, req.chapter_path)
        if not target.exists():
            raise RuntimeError("Chapter not found")
        cmeta, cbody = parse_frontmatter(target.read_text(encoding="utf-8", errors="ignore"))
        wc = word_count(cbody)
        book_id = next((p for p in Path(req.chapter_path).parts if p.startswith("book-")), "")
        ch_title = str(cmeta.get("title") or target.stem)
        selected_model = req.model if (req.model and req.model != "smart") else "chat-large"
        cont_win = _build_chapter_continuity_window(target)

        styles = EDITOR_STYLES if req.editor_style == "all" else [s for s in EDITOR_STYLES if s["id"] == req.editor_style]
        if not styles:
            styles = [EDITOR_STYLES[0]]

        saved_reports: List[str] = []
        current_working_body = cbody

        for s_idx, st in enumerate(styles, start=1):
            if job_id in CANCELLED_JOBS:
                break
            sid = st["id"]
            slabel = st["label"]
            job["progress"] = f"[{s_idx}/{len(styles)}] {slabel}: Analysing {ch_title}..."
            job["thoughts"].append(f"🔎 Starting **{slabel}** on *{ch_title}* ({wc:,} words)...")

            # 1. Generate NARRATIVE Editorial Report (editor's thoughts, critique, NOT the edited prose)
            report_instr = (
                f"{st['report_prompt']}\n\n"
                "IMPORTANT: Write a clear, readable narrative critique of your thoughts, findings, and recommendations. "
                "Do NOT output the rewritten chapter prose here.\n\n"
                + (f"=== LIVE BOOK & NEIGHBOURING CHAPTERS ===\n{cont_win}" if cont_win else "")
            )
            rep_res = await run_ai(
                AIGenerateReq(
                    series_id=req.series_id,
                    mode="continuity",
                    model=selected_model,
                    heat_level=int(cmeta.get("heat_level") or 1),
                    instruction=report_instr,
                    current_text=current_working_body,
                    skill_ids=req.skill_ids,
                    include_kb=True,
                    include_research=False,
                )
            )
            narrative_md = (rep_res.get("output") or "").strip()
            first_para = next((p.strip() for p in narrative_md.splitlines() if p.strip() and not p.strip().startswith("#")), narrative_md[:220])
            job["thoughts"].append(f"💭 **{slabel} Thoughts:** {first_para[:260]}")

            # 2. Generate chunk-safe resultant edits so we can build a persistent Redline Markup View
            job["progress"] = f"[{s_idx}/{len(styles)}] {slabel}: Preparing redline markup edits..."
            paras = [p for p in current_working_body.split("\n\n") if p.strip()]
            chunks: List[str] = []
            cur_chunk: List[str] = []
            cur_words = 0
            for p in paras:
                pw = len(p.split())
                if cur_chunk and cur_words + pw > 1500:
                    chunks.append("\n\n".join(cur_chunk))
                    cur_chunk = [p]
                    cur_words = pw
                else:
                    cur_chunk.append(p)
                    cur_words += pw
            if cur_chunk:
                chunks.append("\n\n".join(cur_chunk))

            polished_chunks: List[str] = []
            for ch_i, chunk in enumerate(chunks, 1):
                if len(chunk.split()) < 60:
                    polished_chunks.append(chunk)
                    continue
                job["progress"] = f"[{s_idx}/{len(styles)}] {slabel}: Editing segment {ch_i}/{len(chunks)} for markup..."
                try:
                    p_res = await run_ai(
                        AIGenerateReq(
                            series_id=req.series_id,
                            mode="polish",
                            model=selected_model,
                            heat_level=int(cmeta.get("heat_level") or 1),
                            instruction=st["edit_prompt"],
                            current_text=chunk,
                            skill_ids=req.skill_ids,
                            include_kb=(sid in {"continuity_audit", "reconcile_series", "uk_voice_polish"}),
                            include_research=False,
                        )
                    )
                    out = (p_res.get("output") or "").strip()
                    low = out.lower()
                    bad_prefix = low.startswith(("here is", "here's", "i have", "sure,", "certainly", "note:", "```"))
                    if out and not bad_prefix and len(out.split()) >= int(len(chunk.split()) * 0.70):
                        polished_chunks.append(out)
                    else:
                        polished_chunks.append(chunk)
                except Exception:
                    polished_chunks.append(chunk)

            after_body = "\n\n".join(polished_chunks)
            if len(after_body.split()) < int(max(wc, 1) * 0.75):
                after_body = current_working_body

            job["progress"] = f"[{s_idx}/{len(styles)}] {slabel}: Summarising narrative effect of markup..."
            narrative_markup_md = await _generate_narrative_markup_effect(
                req.series_id, slabel, current_working_body, after_body, model=selected_model
            )

            bundle = _save_editorial_bundle(
                series_id=req.series_id,
                book_id=book_id,
                chapter_path=req.chapter_path,
                chapter_title=ch_title,
                chapter_stem=target.stem,
                style_id=sid,
                style_label=slabel,
                narrative_md=narrative_md,
                narrative_markup_md=narrative_markup_md,
                before_text=current_working_body,
                after_text=after_body,
                applied=req.apply_edits,
            )
            st_stats = bundle["diff_stats"]
            job["thoughts"].append(
                f"🖍️ **{slabel} Markup Saved:** +{st_stats['added_words']} / -{st_stats['removed_words']} words "
                f"({st_stats['changed_paragraphs']} paragraphs changed, score {st_stats['lint_before']} → {st_stats['lint_after']}/100)"
            )
            saved_reports.append(bundle["report_path"])
            if req.apply_edits and not st_stats["identical"]:
                target.write_text(dump_frontmatter(cmeta, after_body), encoding="utf-8")
                current_working_body = after_body

        job.update(
            status="done",
            progress="Editorial Review & Markup Saved!",
            last_report_path=saved_reports[0] if saved_reports else "",
            saved_reports=saved_reports,
            summary=f"Saved {len(saved_reports)} persistent editorial report(s) + markup diff(s) to kb/reviews/:\n- " + "\n- ".join(saved_reports),
        )
    except Exception as e:
        job.update(status="error", progress="Failed", error=str(e), summary=f"Editorial error: {e}")


@app.post("/api/ai/editorial-review")
async def start_editorial_review(req: EditorialReviewJobReq):
    _assert_research_complete("Editorial Review")
    job_id = uuid.uuid4().hex[:12]
    AUGMENT_JOBS[job_id] = {
        "job_id": job_id,
        "title": f"Editor Review ({req.editor_style})",
        "target": "editorial_review",
        "status": "running",
        "progress": "Starting editorial review...",
        "thoughts": [],
        "summary": "",
        "error": None,
    }
    asyncio.create_task(_run_editorial_review_job(job_id, req))
    return {"job_id": job_id, "status": "running"}


class ReaderReviewJobReq(BaseModel):
    series_id: str = "suburban-secrets"
    chapter_path: str
    persona: str = "all"  # "all" or one of READER_STYLES
    focus: str = "Evaluate pacing, hooks, dialogue authenticity, tension, and any AI-sounding prose."
    skill_ids: List[str] = []
    model: Optional[str] = "chat-large"


async def _run_reader_review_job(job_id: str, req: ReaderReviewJobReq):
    job = AUGMENT_JOBS[job_id]
    try:
        personas = READER_STYLES if req.persona == "all" else [req.persona]
        saved_paths: List[str] = []
        for idx, p in enumerate(personas, start=1):
            if job_id in CANCELLED_JOBS:
                break
            job["progress"] = f"[{idx}/{len(personas)}] Simulating '{p}'..."
            job["thoughts"].append(f"👁️ Reading chapter as **{p}**...")
            res = await run_reader_review(
                ReaderReviewReq(
                    series_id=req.series_id,
                    chapter_path=req.chapter_path,
                    persona=p,
                    focus=req.focus,
                    skill_ids=req.skill_ids,
                    model=req.model,
                )
            )
            saved_paths.append(res["saved_path"])
            first_lines = " ".join(l.strip() for l in (res.get("review") or "").splitlines()[:4] if l.strip())[:240]
            job["thoughts"].append(f"💬 **{p}:** {first_lines}")

        job.update(
            status="done",
            progress="Reader Reviews Saved!",
            last_report_path=saved_paths[0] if saved_paths else "",
            saved_reports=saved_paths,
            summary=f"Saved {len(saved_paths)} narrative reader review(s):\n- " + "\n- ".join(saved_paths),
        )
    except Exception as e:
        job.update(status="error", progress="Failed", error=str(e), summary=f"Reader review error: {e}")


@app.post("/api/ai/reader-review-job")
async def start_reader_review_job(req: ReaderReviewJobReq):
    _assert_research_complete("Reader Review")
    job_id = uuid.uuid4().hex[:12]
    AUGMENT_JOBS[job_id] = {
        "job_id": job_id,
        "title": f"Reader Review ({req.persona})",
        "target": "reader_review",
        "status": "running",
        "progress": "Starting reader review...",
        "thoughts": [],
        "summary": "",
        "error": None,
    }
    asyncio.create_task(_run_reader_review_job(job_id, req))
    return {"job_id": job_id, "status": "running"}


class ApplyEditorActionsReq(BaseModel):
    series_id: str = "suburban-secrets"
    review_path: str
    action_items: List[str] = []  # Empty or ["ALL"] -> process every open `- [ ]` item one at a time
    model: Optional[str] = "smart"
    skill_ids: List[str] = []


def _resolve_action_target_chapters(series_id: str, book_id: str, action_line: str, fallback_ch_path: str = "") -> List[Path]:
    """Finds which chapter file(s) a `- [ ]` editor action refers to."""
    s_dir = safe_subpath(BOOKS_DIR, series_id)
    b_dir = (s_dir / book_id) if book_id else None
    if not b_dir or not b_dir.exists():
        all_b = _sorted_book_dirs(s_dir)
        b_dir = all_b[0][1] if all_b else None
    if not b_dir:
        return []

    chs = _sorted_chapter_files(b_dir)
    matched: List[Path] = []
    seen: set[str] = set()

    # 1. Exact stem match (e.g. 01-the-running-balance, 23-the-laptop-breakthrough)
    for _, fp, _ in chs:
        if fp.stem in action_line:
            if str(fp) not in seen:
                matched.append(fp)
                seen.add(str(fp))

    # 2. Explicit chapter numbers (e.g. "Chapters 2, 3, 4..." or "Chapter 19")
    if not matched:
        nums_found = set(int(n) for n in re.findall(r"\b(?:Chapters?|Ch\.?)\s*#?(\d+)\b", action_line, flags=re.IGNORECASE))
        # Also catch comma-separated lists after "Chapters "
        m_list = re.search(r"\bChapters?\s+([\d,\s]+(?:and\s+\d+)?)", action_line, flags=re.IGNORECASE)
        if m_list:
            for n in re.findall(r"\d+", m_list.group(1)):
                nums_found.add(int(n))
        for cnum, fp, _ in chs:
            if cnum in nums_found and str(fp) not in seen:
                matched.append(fp)
                seen.add(str(fp))

    # 3. Fallback to report's chapter_path
    if not matched and fallback_ch_path:
        cand = safe_subpath(BOOKS_DIR, fallback_ch_path)
        if cand.exists() and cand.is_file():
            matched.append(cand)
    return matched


async def _run_apply_editor_actions_job(job_id: str, req: ApplyEditorActionsReq):
    job = AUGMENT_JOBS[job_id]
    try:
        rev_file = safe_subpath(BOOKS_DIR, req.review_path)
        if not rev_file.exists():
            raise RuntimeError("Editor report not found")
        raw_rev = rev_file.read_text(encoding="utf-8", errors="ignore")
        rmeta, rbody = parse_frontmatter(raw_rev)
        book_id = str(rmeta.get("book_id") or "")
        fallback_ch = str(rmeta.get("chapter_path") or "")
        selected_model = req.model if (req.model and req.model != "smart") else "chat-large"

        all_open = [
            re.sub(r"^\s*[-*]\s+\[\s\]\s+", "", ln).strip()
            for ln in rbody.splitlines()
            if re.match(r"^\s*[-*]\s+\[\s\]\s+", ln)
        ]
        if not req.action_items or req.action_items == ["ALL"]:
            targets = all_open
        else:
            targets = []
            for req_item in req.action_items:
                hit = next((a for a in all_open if req_item.lower() in a.lower() or a.lower() in req_item.lower()), None)
                targets.append(hit or req_item)

        if not targets:
            job.update(status="done", progress="No open editor actions to process.", summary="All actions are already complete!")
            return

        done_count = 0
        for idx, action_text in enumerate(targets, start=1):
            if job_id in CANCELLED_JOBS:
                break
            job["progress"] = f"Action {idx}/{len(targets)}: Locating target chapter(s)..."
            job["thoughts"].append(f"✍️ **Action {idx}/{len(targets)}:** {action_text[:220]}")

            ch_files = _resolve_action_target_chapters(req.series_id, book_id, action_text, fallback_ch)
            if not ch_files:
                job["thoughts"].append(f"⚠️ Skipped action {idx} (no matching chapter file found).")
                continue

            for cf in ch_files:
                if job_id in CANCELLED_JOBS:
                    break
                cmeta, cbody = parse_frontmatter(cf.read_text(encoding="utf-8", errors="ignore"))
                wc = word_count(cbody)
                ch_title = str(cmeta.get("title") or cf.stem)
                job["progress"] = f"Action {idx}/{len(targets)}: Ghostwriter editing {cf.name}..."
                cont_win = _build_chapter_continuity_window(cf)

                # Chunk large chapters safely so nothing is ever truncated
                paras = [p for p in cbody.split("\n\n") if p.strip()]
                chunks: List[str] = []
                cur_c: List[str] = []
                cur_w = 0
                for p in paras:
                    pw = len(p.split())
                    if cur_c and cur_w + pw > 1600:
                        chunks.append("\n\n".join(cur_c))
                        cur_c = [p]
                        cur_w = pw
                    else:
                        cur_c.append(p)
                        cur_w += pw
                if cur_c:
                    chunks.append("\n\n".join(cur_c))

                updated_chunks: List[str] = []
                for ch_i, chunk in enumerate(chunks, 1):
                    if len(chunk.split()) < 25:
                        updated_chunks.append(chunk)
                        continue
                    try:
                        res = await run_ai(
                            AIGenerateReq(
                                series_id=req.series_id,
                                mode="polish",
                                model=selected_model,
                                heat_level=int(cmeta.get("heat_level") or 1),
                                instruction=(
                                    f"You are InkForge's Ghostwriter executing ONE specific Editor Action on segment {ch_i}/{len(chunks)} of '{ch_title}'.\n"
                                    f"EDITOR ACTION TO APPLY:\n{action_text}\n\n"
                                    "Rules:\n"
                                    "- Apply this fix surgically wherever relevant in this segment.\n"
                                    "- Keep all unaffected scenes, dialogue, British English voice, and length intact.\n"
                                    "- Return ONLY the complete revised segment prose (no preamble or commentary).\n\n"
                                    + (f"=== LIVE CONTINUITY WINDOW ===\n{cont_win}" if cont_win else "")
                                ),
                                current_text=chunk,
                                skill_ids=req.skill_ids,
                                include_kb=True,
                                include_research=False,
                            )
                        )
                        out = (res.get("output") or "").strip()
                        low = out.lower()
                        bad_prefix = low.startswith(("here is", "here's", "i have", "sure,", "certainly", "note:", "```"))
                        min_ratio = 0.50 if any(k in action_text.lower() for k in ("cut ", "strip ", "remove ", "duplicate")) else 0.72
                        if out and not bad_prefix and len(out.split()) >= int(len(chunk.split()) * min_ratio):
                            updated_chunks.append(out)
                        else:
                            updated_chunks.append(chunk)
                    except Exception:
                        updated_chunks.append(chunk)

                new_body = "\n\n".join(updated_chunks)
                if new_body.strip() and new_body != cbody:
                    cf.write_text(dump_frontmatter(cmeta, new_body), encoding="utf-8")
                    # Save Narrative Markup Effect for this edit
                    nm = await _generate_narrative_markup_effect(
                        req.series_id, f"Ghostwriter Action: {action_text[:60]}", cbody, new_body, model=selected_model
                    )
                    rel_ch = cf.relative_to(BOOKS_DIR).as_posix()
                    _save_editorial_bundle(
                        series_id=req.series_id,
                        book_id=book_id,
                        chapter_path=rel_ch,
                        chapter_title=ch_title,
                        chapter_stem=cf.stem,
                        style_id=str(rmeta.get("style") or "continuity_audit"),
                        style_label=str(rmeta.get("style_label") or "Editor Action Fix"),
                        narrative_md=f"Processed Editor Action:\n- [x] {action_text}",
                        narrative_markup_md=nm,
                        before_text=cbody,
                        after_text=new_body,
                        applied=True,
                    )
                    job["thoughts"].append(f"✅ Updated **{cf.name}** ({word_count(new_body):,} words).")

            # Mark this action item resolved (`- [x]`) in the Editor Report
            resolve_review_item(ResolveReviewReq(review_path=req.review_path, item_match=action_text[:55]))
            done_count += 1

        was_cancelled = job_id in CANCELLED_JOBS
        CANCELLED_JOBS.discard(job_id)
        job.update(
            status="done",
            progress="Stopped by user" if was_cancelled else f"Completed {done_count}/{len(targets)} Editor Actions!",
            last_report_path=req.review_path,
            summary=f"{'Stopped early' if was_cancelled else 'Completed'} {done_count} of {len(targets)} editor action(s) one by one and synced to GitHub.",
        )
    except Exception as e:
        job.update(status="error", progress="Failed", error=str(e), summary=f"Ghostwriter action error: {e}")


@app.post("/api/ai/apply-editor-actions")
async def start_apply_editor_actions(req: ApplyEditorActionsReq):
    _assert_research_complete("Apply Editor Actions")
    job_id = uuid.uuid4().hex[:12]
    count_label = "ALL open actions" if (not req.action_items or req.action_items == ["ALL"]) else f"{len(req.action_items)} action"
    AUGMENT_JOBS[job_id] = {
        "job_id": job_id,
        "title": f"Ghostwriter Fix ({count_label})",
        "target": "apply_editor_actions",
        "status": "running",
        "progress": f"Starting Ghostwriter ({count_label} one at a time)...",
        "thoughts": [],
        "summary": "",
        "error": None,
    }
    asyncio.create_task(_run_apply_editor_actions_job(job_id, req))
    return {"job_id": job_id, "status": "running"}


# ---------------------------------------------------------------------------
# AI Authoring, Polish & Continuity Audit (via LiteLLM)
# ---------------------------------------------------------------------------
class AIGenerateReq(BaseModel):
    series_id: str = "suburban-secrets"
    mode: str = "draft"  # draft | polish | continuity | brainstorm
    instruction: str
    current_text: str = ""
    heat_level: int = 1
    model: Optional[str] = None
    skill_ids: List[str] = []
    include_kb: bool = True
    include_research: bool = True
    research_query: Optional[str] = None


def _load_series_context(series_id: str, compact: bool = False) -> str:
    s_dir = safe_subpath(BOOKS_DIR, series_id)
    chunks = []
    gr_txt = _load_ground_rules(s_dir, limit=(1400 if compact else 3000))
    if gr_txt:
        chunks.append("### MANDATORY GROUND RULES (NEVER VIOLATE)\n" + gr_txt)
    bible_specs = [
        ("README.md", 1200),
        ("series-bible.md", 1800),
        ("kb/secrets/forensic-and-financial-anchors.md", 1000),
    ] if compact else [
        ("README.md", 1800),
        ("series-bible.md", 3200),
        ("kb/style/voice-guide.md", 1500),
        ("kb/style/sensory-visual-continuity-directives.md", 2200),
        ("kb/secrets/forensic-and-financial-anchors.md", 2600),
        ("kb/timeline/master-continuity-ledger.md", 2600),
    ]
    for _, b_dir, _ in _sorted_book_dirs(s_dir):
        b_readme = b_dir / "README.md"
        if b_readme.exists():
            chunks.append(f"### {b_dir.name}/README.md\n" + b_readme.read_text(encoding="utf-8", errors="ignore")[: (700 if compact else 1400)])
    for rel, limit in bible_specs:
        p = s_dir / rel
        if p.exists():
            txt = p.read_text(encoding="utf-8", errors="ignore")[:limit]
            chunks.append(f"### {rel}\n{txt}")

    if compact:
        # Compact cast roster only (no 63-location visual dump) so Reader Review stays fast (<20s)
        c_dir = s_dir / "kb/characters"
        if c_dir.exists():
            clines = []
            for f in sorted(c_dir.rglob("*.md")):
                meta, _ = parse_frontmatter(f.read_text(encoding="utf-8", errors="ignore"))
                if not meta.get("id"):
                    continue
                label = meta.get("name") or meta.get("title") or f.stem
                role = " ".join(str(meta.get("role") or "").split())[:100]
                voice = " ".join(str(meta.get("voice") or "").split())[:100]
                clines.append(f"- **{label}** ({meta.get('age', '')}): {role}" + (f" | Voice: {voice}" if voice else ""))
            if clines:
                chunks.append("### CAST ROSTER\n" + "\n".join(clines))
    else:
        for kind, heading in [
            ("characters", "CHARACTERS"),
            ("locations", "LOCATIONS (HIERARCHICAL)"),
            ("relationships", "RELATIONSHIPS & HISTORY"),
            ("plotlines", "PLOTLINES & THREADS"),
        ]:
            k_dir = s_dir / "kb" / kind
            if not k_dir.exists():
                continue
            lines = []
            field_lim = 240 if kind == "characters" else 120
            snip_len = 320 if kind == "characters" else 140
            for f in sorted(k_dir.rglob("*.md")):
                meta, body = parse_frontmatter(f.read_text(encoding="utf-8", errors="ignore"))
                if not meta.get("id"):
                    continue
                label = meta.get("name") or meta.get("title") or (
                    f"{meta.get('character_a', '')} <-> {meta.get('character_b', '')}"
                )
                parent = f" [inside: {meta['parent_id']}]" if meta.get("parent_id") else ""
                summary_fields = " | ".join(
                    f"{k}: {' '.join(str(v).split())[:field_lim]}" for k, v in meta.items()
                    if k not in {"id", "name", "title", "parent_id"} and v
                )
                snippet = " ".join(body.split())[:snip_len]
                lines.append(f"- **{label}**{parent} ({summary_fields}) — {snippet}")
            if lines:
                chunks.append(f"### {heading}\n" + "\n".join(lines))

    # Always inject live dynamic Books & Chapters manifest + recent structural changes so AI never assumes fixed structure
    if not compact:
        live_struct = _build_live_structure_manifest(series_id, max_chars=2600)
        if live_struct:
            chunks.append("### LIVE SERIES STRUCTURE (DYNAMIC BOOKS & CHAPTERS — ALWAYS OBEY THIS CURRENT STATE)\n" + live_struct)
        cl_path = s_dir / "CHANGELOG.md"
        if cl_path.exists():
            cl_txt = cl_path.read_text(encoding="utf-8", errors="ignore").strip()
            if cl_txt:
                chunks.append("### RECENT DYNAMIC STRUCTURE CHANGES (ADDS / DELETES / MOVES / EDITS)\n" + cl_txt[-1200:])

    return "\n\n".join(chunks)


def _build_chapter_continuity_window(chapter_file: Path) -> str:
    """Dynamically loads the live Book outline + immediately preceding and following chapters on disk."""
    b_dir = chapter_file.parent.parent
    parts = []
    out_f = b_dir / "outline.md"
    if out_f.exists():
        om, ob = parse_frontmatter(out_f.read_text(encoding="utf-8", errors="ignore"))
        parts.append(
            f"### CURRENT BOOK OUTLINE: Book {om.get('book_number', '?')} — {om.get('title', b_dir.name)}\n"
            + ob[:1800]
        )
    chs = _sorted_chapter_files(b_dir)
    idx = next((i for i, (_, fp, _) in enumerate(chs) if fp.resolve() == chapter_file.resolve()), -1)
    if idx > 0:
        pnum, pfp, pm = chs[idx - 1]
        _, pbody = parse_frontmatter(pfp.read_text(encoding="utf-8", errors="ignore"))
        parts.append(
            f"### IMMEDIATELY PRECEDING CHAPTER ON DISK (Ch {pnum}: {pm.get('title', pfp.stem)})\n"
            f"(Tail excerpt — bridge cleanly from this exact ending):\n{pbody[-1000:]}"
        )
    if idx != -1 and idx + 1 < len(chs):
        nnum, nfp, nm = chs[idx + 1]
        _, nbody = parse_frontmatter(nfp.read_text(encoding="utf-8", errors="ignore"))
        parts.append(
            f"### IMMEDIATELY FOLLOWING CHAPTER ON DISK (Ch {nnum}: {nm.get('title', nfp.stem)})\n"
            f"(Opening / beat sheet — set up smoothly into this):\n{nbody[:750]}"
        )
    # Dynamically inject FULL deep character dossiers for characters featured in this chapter's POV or beat sheet
    s_dir = b_dir.parent
    c_dir = s_dir / "kb/characters"
    if c_dir.exists() and chapter_file.exists():
        ch_raw = chapter_file.read_text(encoding="utf-8", errors="ignore").lower()
        deep_bios = []
        for cf in sorted(c_dir.glob("*.md")):
            cm, cbody = parse_frontmatter(cf.read_text(encoding="utf-8", errors="ignore"))
            cname = str(cm.get("name") or cf.stem).strip()
            if not cname or len(cbody.strip()) < 200:
                continue
            tokens = [t.strip('"').strip("'").lower() for t in cname.split() if len(t.strip('"').strip("'")) >= 4]
            if cname.lower() in ch_raw or any(tok in ch_raw for tok in tokens if tok not in {"doctor", "nurse", "detective", "inspector"}):
                deep_bios.append(f"#### DEEP DOSSIER: {cname}\n{cbody[:4500]}")
        if deep_bios:
            parts.append("### ACTIVE CHARACTER DEEP DOSSIERS (WEAVE THESE CONCRETE SENSORY, VOICE & BACKSTORY DETAILS INTO PROSE)\n" + "\n\n".join(deep_bios[:4]))
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Structured Entities: Characters, Nested Locations, Relationships, Plotlines
# ---------------------------------------------------------------------------
ENTITY_KINDS = {"characters", "locations", "relationships", "plotlines"}


def _find_entity_file(k_dir: Path, slug: str) -> Optional[Path]:
    direct = k_dir / f"{slug}.md"
    if direct.exists():
        return direct
    for f in k_dir.rglob(f"{slug}.md"):
        return f
    return None


def _resolve_location_path(locs_dir: Path, lid: str, parent_id: str = "") -> Path:
    existing = _find_entity_file(locs_dir, lid)
    if existing is not None:
        return existing
    if parent_id:
        p_file = _find_entity_file(locs_dir, parent_id)
        if p_file is not None:
            p_folder = p_file.parent if p_file.stem == p_file.parent.name else (p_file.parent / parent_id)
            return p_folder / f"{lid}.md"
        return locs_dir / parent_id / f"{lid}.md"
    return locs_dir / f"{lid}.md"


@app.get("/api/ontology/graph")
def get_ontology_graph(series_id: str = "suburban-secrets"):
    """Return the complete typed Ontology Graph (all nodes across Characters, Locations, Plotlines,
    Secrets & Books, plus all typed Relationship edges from kb/relationships/*.md)."""
    s_dir = safe_subpath(BOOKS_DIR, series_id)
    nodes: List[Dict[str, Any]] = []
    counts = {"character": 0, "location": 0, "plotline": 0, "secret": 0, "book": 0, "relationship": 0}

    for kind, ntype in [("characters", "character"), ("locations", "location"), ("plotlines", "plotline")]:
        k_dir = s_dir / "kb" / kind
        if not k_dir.exists():
            continue
        for f in sorted(k_dir.rglob("*.md")):
            meta, _ = parse_frontmatter(f.read_text(encoding="utf-8", errors="ignore"))
            nid = str(meta.get("id") or "").strip()
            if not nid:
                continue
            label = str(meta.get("name") or meta.get("title") or nid)
            nodes.append({
                "type": ntype,
                "id": nid,
                "label": label,
                "parent_id": str(meta.get("parent_id") or ""),
                "file": f.relative_to(s_dir).as_posix(),
            })
            counts[ntype] += 1

    # Books as first-class ontology nodes
    for bnum, b_dir, bmeta in _sorted_book_dirs(s_dir):
        nodes.append({
            "type": "book",
            "id": b_dir.name,
            "label": f"Book {bnum}: {bmeta.get('title', b_dir.name)}",
            "parent_id": "",
            "file": (b_dir / "outline.md").relative_to(s_dir).as_posix(),
        })
        counts["book"] += 1

    # Edges & de-normalised Secrets from kb/relationships/*.md (every relationship is a single page in Git)
    edges: List[Dict[str, Any]] = []
    r_dir = s_dir / "kb/relationships"
    if r_dir.exists():
        for f in sorted(r_dir.rglob("*.md")):
            if f.name.upper() == "README.MD":
                continue
            meta, _ = parse_frontmatter(f.read_text(encoding="utf-8", errors="ignore"))
            rid = str(meta.get("id") or f.stem).strip()
            from_type = str(meta.get("from_type") or "character").strip().lower()
            to_type = str(meta.get("to_type") or "character").strip().lower()
            from_id = str(meta.get("from_id") or meta.get("character_a") or "").strip()
            to_id = str(meta.get("to_id") or meta.get("character_b") or "").strip()
            relation = str(meta.get("relation") or "linked_to").strip()
            status = str(meta.get("status") or "active").strip()
            if meta.get("secret_id"):
                sec_id = str(meta["secret_id"]).strip()
                nodes.append({
                    "type": "secret",
                    "id": sec_id.lower(),
                    "label": f"{sec_id}: {str(meta.get('secret_dynamic') or relation)[:65]}",
                    "parent_id": "",
                    "file": f.relative_to(s_dir).as_posix(),
                })
                counts["secret"] += 1
            edges.append({
                "id": rid,
                "from_type": from_type,
                "from_id": from_id,
                "relation": relation,
                "to_type": to_type,
                "to_id": to_id,
                "status": status,
                "public_bond": str(meta.get("public_bond") or ""),
                "secret_dynamic": str(meta.get("secret_dynamic") or ""),
                "file": f.relative_to(s_dir).as_posix(),
            })
            counts["relationship"] += 1

    # Shadow Layer stats (External Research Books, Audiobooks, Video/Audio in pgvector)
    shadow = {"media_ready": 0, "media_queued": 0, "vectors": 0}
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT status, COUNT(*) FROM media_items GROUP BY status")
            for st_name, cnt in cur.fetchall():
                if st_name == "ready":
                    shadow["media_ready"] = int(cnt)
                elif st_name == "queued":
                    shadow["media_queued"] = int(cnt)
            _, embedded_c = _get_cached_chunk_counts(conn)
            shadow["vectors"] = embedded_c
    except Exception:
        pass

    return {"series_id": series_id, "counts": counts, "shadow": shadow, "nodes": nodes, "edges": edges}


@app.get("/api/entities/{kind}")
def list_entities(kind: str, series_id: str = "suburban-secrets"):
    if kind not in ENTITY_KINDS:
        raise HTTPException(400, "Unsupported entity kind")
    k_dir = safe_subpath(BOOKS_DIR, f"{series_id}/kb/{kind}")
    items = []
    if k_dir.exists():
        for f in sorted(k_dir.rglob("*.md")):
            meta, body = parse_frontmatter(f.read_text(encoding="utf-8", errors="ignore"))
            if not meta.get("id"):
                continue
            items.append({"id": meta["id"], "file": f.relative_to(k_dir).as_posix(), "meta": meta, "body": body})
    return {"kind": kind, "items": items}


class SaveEntityReq(BaseModel):
    series_id: str = "suburban-secrets"
    id: Optional[str] = None
    meta: Dict[str, Any]
    body: str = ""


_CHAR_TITLES = {
    "dr", "doctor", "di", "ds", "dc", "dci", "pc", "ps", "detective", "inspector", "sergeant",
    "constable", "nurse", "mr", "mrs", "ms", "miss", "sir", "lady", "lord", "prof", "professor",
    "rev", "reverend", "mistress", "master",
}


def _canonical_character_slug(raw_name: str) -> str:
    """Convert any character name into strict `surname-first` slug with titles, middle names, and nicknames stripped."""
    s = str(raw_name or "").strip()
    # Remove quoted nicknames ("Artie", 'Buster') and parentheticals ((DI), (Nurse))
    s = re.sub(r'["\'][^"\']+["\']', " ", s)
    s = re.sub(r"\([^)]*\)", " ", s)
    if "," in s:
        parts = [p.strip() for p in s.split(",", 1)]
        surname_toks = [t for t in re.findall(r"[a-zA-Z0-9]+", parts[0]) if t.lower() not in _CHAR_TITLES]
        first_toks = [t for t in re.findall(r"[a-zA-Z0-9]+", parts[1]) if t.lower() not in _CHAR_TITLES]
        if surname_toks and first_toks:
            return f"{surname_toks[-1].lower()}-{first_toks[0].lower()}"
    toks = [t for t in re.findall(r"[a-zA-Z0-9]+", s) if t.lower() not in _CHAR_TITLES]
    if not toks:
        return "character"
    if len(toks) == 1:
        return toks[0].lower()
    return f"{toks[-1].lower()}-{toks[0].lower()}"


def _auto_commit_series_git(series_id: str, message: str) -> None:
    """Thread-safe, non-blocking auto-commit + pull-rebase + push on every change."""
    def _worker():
        try:
            s_dir = safe_subpath(BOOKS_DIR, series_id)
            if not (s_dir / ".git").exists():
                return
            with _git_lock(series_id):
                _run_git_in(s_dir, ["add", "-A"])
                st = _run_git_in(s_dir, ["status", "--porcelain"])
                if st.strip():
                    _run_git_in(s_dir, ["commit", "-m", message[:120]])
                if GITHUB_TOKEN:
                    repo_full = _series_repo_name(series_id)
                    auth_url = f"https://x-access-token:{GITHUB_TOKEN}@github.com/{repo_full}.git"
                    try:
                        _run_git_in(s_dir, ["pull", "--rebase", "--autostash", auth_url, "main"])
                    except Exception:
                        pass
                    try:
                        _run_git_in(s_dir, ["push", auth_url, "HEAD:main"])
                    except Exception as e:
                        print(f"[inkforge-git] Auto-push warning ({series_id}): {e}")
        except Exception as e:
            print(f"[inkforge-git] Auto-commit warning ({series_id}): {e}")

    threading.Thread(target=_worker, daemon=True).start()


def _authors_repo_name() -> str:
    owner = GITHUB_REPO.split("/")[0] if "/" in GITHUB_REPO else "gdwallage"
    return os.getenv("AUTHORS_GITHUB_REPO", f"{owner}/inkforge-authors")


def _pull_authors_repo_sync() -> str:
    if not (AUTHORS_DIR / ".git").exists():
        return ""
    with _git_lock("_authors_"):
        repo_full = _authors_repo_name()
        url = f"https://x-access-token:{GITHUB_TOKEN}@github.com/{repo_full}.git" if GITHUB_TOKEN else "origin"
        return _run_git_in(AUTHORS_DIR, ["pull", "--rebase", "--autostash", url, "main"])


def _auto_commit_authors_git(message: str) -> None:
    def _worker():
        try:
            if not (AUTHORS_DIR / ".git").exists():
                return
            with _git_lock("_authors_"):
                _run_git_in(AUTHORS_DIR, ["add", "-A"])
                st = _run_git_in(AUTHORS_DIR, ["status", "--porcelain"])
                if st.strip():
                    _run_git_in(AUTHORS_DIR, ["commit", "-m", message[:120]])
                if GITHUB_TOKEN:
                    auth_url = f"https://x-access-token:{GITHUB_TOKEN}@github.com/{_authors_repo_name()}.git"
                    try:
                        _run_git_in(AUTHORS_DIR, ["pull", "--rebase", "--autostash", auth_url, "main"])
                    except Exception:
                        pass
                    try:
                        _run_git_in(AUTHORS_DIR, ["push", auth_url, "HEAD:main"])
                    except Exception as e:
                        print(f"[inkforge-git] Auto-push warning (authors): {e}")
        except Exception as e:
            print(f"[inkforge-git] Auto-commit warning (authors): {e}")

    threading.Thread(target=_worker, daemon=True).start()


@app.post("/api/entities/{kind}")
def save_entity(kind: str, req: SaveEntityReq):
    if kind not in ENTITY_KINDS:
        raise HTTPException(400, "Unsupported entity kind")
    if kind == "characters":
        if req.id and "-" in req.id:
            slug = "".join(c if c.isalnum() or c == "-" else "-" for c in str(req.id).lower()).strip("-")
        else:
            slug = _canonical_character_slug(str(req.meta.get("name") or req.id or "character"))
    elif kind == "relationships" and not req.id and req.meta.get("from_id") and req.meta.get("to_id"):
        ft = str(req.meta.get("from_type") or "character").strip().lower()
        tt = str(req.meta.get("to_type") or "character").strip().lower()
        fi = "".join(c if c.isalnum() or c == "-" else "-" for c in str(req.meta["from_id"]).lower()).strip("-")
        ti = "".join(c if c.isalnum() or c == "-" else "-" for c in str(req.meta["to_id"]).lower()).strip("-")
        slug = f"{ft}-{fi}--{tt}-{ti}"
    else:
        raw_id = req.id or req.meta.get("id") or req.meta.get("name") or req.meta.get("title") or (
            f"{req.meta.get('character_a', 'rel')}-{req.meta.get('character_b', 'pair')}"
        )
        slug = "".join(c if c.isalnum() or c == "-" else "-" for c in str(raw_id).lower()).strip("-")
    while "--" in slug:
        slug = slug.replace("--", "-")
    if not slug:
        raise HTTPException(400, "Invalid entity id")
    meta = dict(req.meta)
    meta["id"] = slug
    k_dir = safe_subpath(BOOKS_DIR, f"{req.series_id}/kb/{kind}")
    if kind == "locations":
        target = _resolve_location_path(k_dir, slug, str(meta.get("parent_id") or "").strip())
    else:
        target = _find_entity_file(k_dir, slug) or (k_dir / f"{slug}.md")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(dump_frontmatter(meta, req.body), encoding="utf-8")
    _auto_commit_series_git(req.series_id, f"Update {kind}/{slug}")
    return {"saved": True, "id": slug}


@app.delete("/api/entities/{kind}/{entity_id}")
def delete_entity(kind: str, entity_id: str, series_id: str = "suburban-secrets"):
    if kind not in ENTITY_KINDS:
        raise HTTPException(400, "Unsupported entity kind")
    k_dir = safe_subpath(BOOKS_DIR, f"{series_id}/kb/{kind}")
    target = _find_entity_file(k_dir, entity_id)
    if target and target.exists():
        target.unlink()
        _auto_commit_series_git(series_id, f"Delete {kind}/{entity_id}")
    return {"deleted": True, "id": entity_id}


class ElaborateEntityReq(BaseModel):
    series_id: str = "suburban-secrets"
    kind: str
    meta: Dict[str, Any]
    body: str = ""
    section_label: Optional[str] = None
    section_text: Optional[str] = None
    instruction: str = "Elaborate this with vivid, grounded British detail, hidden tensions, sensory specifics, and concrete hooks for the series."
    model: Optional[str] = None
    skill_ids: List[str] = []


class AugmentAllLocationsReq(BaseModel):
    series_id: str = "suburban-secrets"
    model: str = "chat-large"
    max_existing_words: int = 80
    force: bool = False


def _gather_location_canon_hints(s_dir: Path, loc_name: str, loc_id: str) -> str:
    """Extract only short factual lines from series-bible.md and book outlines mentioning this location."""
    needles = [n.lower() for n in [loc_name, loc_id.replace("-", " ")] if n and len(n) >= 4]
    if not needles:
        return ""
    hits: List[str] = []
    candidates = [s_dir / "series-bible.md"] + sorted(s_dir.glob("book-*/outline.md"))
    for fp in candidates:
        if not fp.exists():
            continue
        for line in fp.read_text(encoding="utf-8", errors="ignore").splitlines():
            ll = line.lower()
            if any(n in ll for n in needles):
                clean = line.strip().lstrip("-* ").strip()
                if clean and clean not in hits:
                    hits.append(clean[:220])
                if len(hits) >= 6:
                    return "\n".join(f"- {h}" for h in hits)
    return "\n".join(f"- {h}" for h in hits)


async def _run_augment_all_locations_job(job_id: str, series_id: str, effective_model: str, max_existing_words: int, force: bool):
    job = AUGMENT_JOBS[job_id]
    s_dir = safe_subpath(BOOKS_DIR, series_id)
    locs_dir = s_dir / "kb/locations"
    if not locs_dir.exists():
        job.update(status="done", progress="No locations folder found", summary="0 locations processed.")
        return

    sys_prompt = (
        "You are a British architectural draughtsman and location scout writing Layer 1 Pure World Knowledge "
        "for a grounded contemporary crime series set in Birmingham and the West Midlands, UK.\n\n"
        "YOUR JOB: Describe ONLY the physical place itself so vividly and concretely that an AI image generator "
        "or production designer can render it accurately without guessing.\n\n"
        "STRICT RULES:\n"
        "1. LAYER 1 PURITY: Describe ONLY the physical place (where it sits, neighbouring streets/landmarks, "
        "architectural era, exterior & interior geometry, building materials, colour palette, lighting Kelvin "
        "temperature, focal furniture/fixtures, acoustics, everyday smells). NEVER invent character plots, "
        "blackmail, crimes, or story hooks—those live in Layer 2.\n"
        "2. REAL UK / WEST MIDLANDS ACCURACY: Use authentic, accurate real-world Birmingham, Sutton Coldfield, "
        "Lichfield, Coventry, Warwickshire, and Staffordshire geography, street names, and architectural history "
        "whenever a real place is named.\n"
        "3. CLEAN BRITISH ENGLISH: Crisp, restrained, concrete British vocabulary (tarmac, pavement, kerb, "
        "brickwork, roller shutter, skylight, sash window, terrace). Zero purple prose, zero AI clichés "
        "('a testament to', 'tapestry', 'nestled', 'whispered secrets').\n"
        "4. RETURN ONLY VALID JSON (no markdown fences):\n"
        "{\n"
        '  "lighting_kelvin": "e.g. 4000K (Cool Retail) / 2200K (Street Sodium)",\n'
        '  "where_it_is": "2-3 crisp sentences: exact West Midlands/UK location, bordering streets/buildings, approach.",\n'
        '  "appearance": "4-6 crisp sentences: architectural era, exterior facade & materials, interior layout, floors, walls, ceilings, focal fixtures.",\n'
        '  "atmosphere": "3-4 crisp sentences: lighting quality, temperature, acoustics, everyday smells, weather/street mood.",\n'
        '  "notes": ["4-5 concrete visual/architectural zone bullets for a concept artist or AI image generator"]\n'
        "}"
    )

    targets: List[Path] = []
    for p in sorted(locs_dir.rglob("*.md")):
        if p.name == "locations.md":
            continue
        meta, body = parse_frontmatter(p.read_text(encoding="utf-8", errors="ignore"))
        vis_words = word_count(" ".join([
            str(meta.get("where_it_is") or ""),
            str(meta.get("appearance") or ""),
            str(meta.get("atmosphere") or ""),
            body,
        ]))
        if force or vis_words < max_existing_words or not str(meta.get("appearance") or "").strip():
            targets.append(p)

    if not targets:
        job.update(status="done", progress="All locations already image-ready!", summary="0 thin locations needed augmentation.")
        return

    updated, failed = 0, 0
    done_names: List[str] = []
    try:
        async with httpx.AsyncClient(timeout=150.0) as client:
            for idx, p in enumerate(targets, start=1):
                if job.get("cancel_requested"):
                    job.update(status="cancelled", progress=f"Stopped at {idx-1}/{len(targets)}", summary=f"Augmented {updated} locations before stop.")
                    _auto_commit_series_git(series_id, f"Batch-augment {updated} locations (stopped)")
                    return
                meta, body = parse_frontmatter(p.read_text(encoding="utf-8", errors="ignore"))
                lid = str(meta.get("id") or p.stem).strip()
                lname = str(meta.get("name") or lid).strip()
                job["progress"] = f"Augmenting location {idx}/{len(targets)}: {lname} ({effective_model})..."
                hints = _gather_location_canon_hints(s_dir, lname, lid)
                user_msg = (
                    f"Location Name: {lname}\n"
                    f"Parent Location: {meta.get('parent_id', '')}\n"
                    f"Type: {meta.get('location_type', 'Place')}\n"
                    f"Existing Notes:\n{body[:1000]}\n"
                    + (f"\nCanon Physical Hints (extract ONLY physical/architectural facts, ignore plot):\n{hints}\n" if hints else "")
                )
                try:
                    data = await _llm_json_object(client, effective_model, sys_prompt, user_msg)
                    if not data or not data.get("appearance"):
                        failed += 1
                        continue
                    meta["id"] = lid
                    meta["name"] = lname
                    for k in ["lighting_kelvin", "where_it_is", "appearance", "atmosphere"]:
                        val = str(data.get(k) or "").strip()
                        if val and not _is_placeholder_val(val):
                            meta[k] = val
                    raw_notes = data.get("notes")
                    if isinstance(raw_notes, list):
                        notes_md = "\n".join(f"- {str(x).strip().lstrip('-* ')}" for x in raw_notes if str(x).strip())
                    else:
                        notes_md = str(raw_notes or "").strip()
                    comment = (
                        "<!-- Paste or edit architectural specs, floor plans, dimensions, lighting & props directly in GitHub below.\n"
                        "     InkForge auto-pulls every 60s and uses parent_id to nest rooms/buildings inside streets/districts. -->"
                    )
                    new_body = f"# {lname}\n\n## Spatial & Architectural Details\n{comment}\n\n{notes_md}\n"
                    # Preserve any rich existing ASCII floor plans if present
                    if "```" in body:
                        new_body = body
                    p.write_text(dump_frontmatter(meta, new_body), encoding="utf-8")
                    updated += 1
                    done_names.append(p.relative_to(locs_dir).as_posix())
                except Exception:
                    failed += 1

        _auto_commit_series_git(series_id, f"Batch-augment {updated} locations to Layer 1 image-ready standard")
        job.update(
            status="done",
            progress=f"Complete! {updated}/{len(targets)} locations upgraded.",
            summary=f"Augmented {updated} locations ({failed} skipped/failed) with {effective_model} and synced to Git.\nSample: " + ", ".join(done_names[:12]),
        )
    except Exception as e:
        job.update(status="error", progress="Failed", error=str(e), summary=f"Error: {e}")


@app.post("/api/locations/augment-all")
async def augment_all_locations(req: AugmentAllLocationsReq):
    effective_model = _normalize_model(req.model or "chat-large")
    job_id = uuid.uuid4().hex[:10]
    AUGMENT_JOBS[job_id] = {
        "job_id": job_id,
        "series_id": req.series_id,
        "title": "Batch Augment All Thin Locations (Layer 1 Image-Ready)",
        "target": "locations_batch",
        "status": "running",
        "progress": f"Scanning thin locations ({effective_model})...",
        "summary": "",
        "error": "",
    }
    asyncio.create_task(_run_augment_all_locations_job(job_id, req.series_id, effective_model, req.max_existing_words, req.force))
    return {"job_id": job_id, "status": "running"}


@app.post("/api/ai/elaborate")
async def elaborate_entity(req: ElaborateEntityReq):
    if req.kind not in ENTITY_KINDS:
        raise HTTPException(400, "Unsupported entity kind")
    selected_model = req.model if (req.model and req.model != "smart") else "creative"
    all_skills = {s["id"]: s for s in discover_skills()}
    skill_blocks = [
        f"## SKILL: {all_skills[sid]['name']}\n{all_skills[sid]['body'][:2500]}"
        for sid in req.skill_ids if sid in all_skills
    ]
    is_pure_location_tab = req.kind == "locations" and (req.section_label or "").lower() in {
        "appearance & inside", "atmosphere & sensory", "floor plans & notes", "overview & where"
    }
    sys_parts = [
        "You are InkForge, a master British architectural and fiction reference writer.",
        f"Entity Type: {req.kind}." + (f" Write ONLY for the single section: '{req.section_label}'." if req.section_label else ""),
        "STRICT OUTPUT RULES:\n"
        "- Write in crisp, natural, restrained British English—clear, concrete, grounded, zero purple prose or AI clichés.\n"
        "- Return ONLY clean prose/notes belonging strictly to this single section (150–300 words).\n"
        "- NEVER output YAML frontmatter (`---`), HTML comments (`<!-- ... -->`), `### NESTING LOGIC`, `### CHARACTER SYNTHESIS`, or copy the bullet format of the Series Context.\n"
        + (
            "- LOCATION PURITY & IMAGE-READY RULE: Focus 100% on the physical place itself—never force story plots, character drama, or secrets into this tab (those live in the separate Links tab). "
            "Your description MUST be visually concrete enough for an AI image generator or concept artist to render accurately: include exact architectural era, exterior & interior geometry, building materials, colour palette, lighting temperature/quality, focal fixtures/props, and surrounding streetscape/backdrop.\n"
            if is_pure_location_tab
            else "- Stay 100% faithful to the actual England & Wales geography and canon in the Series Context below.\n"
        ),
    ]
    if skill_blocks:
        sys_parts.append("=== ACTIVE SKILLS ===\n" + "\n\n".join(skill_blocks))
    ent_id = str(req.meta.get("id") or "").strip()
    if ent_id:
        ent_reviews = _collect_linked_reviews(req.series_id, target_id=ent_id, target_type=req.kind)
        if ent_reviews:
            sys_parts.append(
                "=== OPEN EDITORIAL CRITIQUE COMMENTS FOR THIS ENTRY (ADDRESS THESE) ===\n"
                + "\n\n".join(f"[{r['title']}]\n{r['summary']}" for r in ent_reviews)
            )
    sys_parts.append("=== SERIES CONTEXT ===\n" + _load_series_context(req.series_id))

    user_msg = (
        f"Entry Metadata:\n{json.dumps(req.meta, indent=2)}\n\n"
        + (f"Current '{req.section_label}' Content:\n{req.section_text or ''}\n\n" if req.section_label else f"Current Notes:\n{req.body}\n\n")
        + f"Elaboration Goal:\n{req.instruction}"
    )
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(420.0, connect=15.0)) as client:
            resp = await client.post(
                f"{LITELLM_BASE_URL}/chat/completions",
                headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
                json={
                    "model": selected_model,
                    "messages": [
                        {"role": "system", "content": "\n\n".join(sys_parts)},
                        {"role": "user", "content": user_msg},
                    ],
                    "temperature": 0.8,
                },
            )
            resp.raise_for_status()
            data = resp.json()
            return {"model_used": data.get("model", selected_model), "output": data["choices"][0]["message"]["content"]}
    except Exception as e:
        raise HTTPException(502, f"LiteLLM elaborate failed ({selected_model}): {e}")


async def _embed_query(text: str) -> Optional[List[float]]:
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.post(
                f"{LITELLM_BASE_URL}/embeddings",
                headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
                json={"model": "embed", "input": text[:1500]},
            )
            r.raise_for_status()
            return r.json()["data"][0]["embedding"]
    except Exception:
        return None


def _search_research_chunks_sync(q_clean: str, emb: Optional[List[float]], limit: int = 8) -> List[Dict[str, Any]]:
    """Blocking Postgres hybrid search helper executed in a worker thread via asyncio.to_thread."""
    merged: Dict[tuple, Dict[str, Any]] = {}
    q_low = q_clean.lower()
    terms = [t for t in re.findall(r"[a-z0-9']+", q_low) if len(t) >= 3]

    try:
        with get_conn() as conn:
            conn.execute("SET statement_timeout = '10s'")
            # 1. Fast GIN Full-Text + Exact Keyword Match (independent of series_id)
            fts_rows = conn.execute(
                """
                SELECT rc.media_item_id, rc.chunk_index, rc.content, mi.title, mi.media_type, mi.source_path,
                       ts_rank_cd(to_tsvector('english', rc.content), websearch_to_tsquery('english', %s)) AS fts_rank,
                       CASE WHEN rc.embedding IS NOT NULL AND %s::vector IS NOT NULL
                            THEN 1 - ((rc.embedding::halfvec(768)) <=> (%s::vector::halfvec(768))) ELSE 0.5 END AS vec_sim
                FROM research_chunks rc
                JOIN media_items mi ON mi.id = rc.media_item_id
                WHERE to_tsvector('english', rc.content) @@ websearch_to_tsquery('english', %s)
                ORDER BY fts_rank DESC, vec_sim DESC
                LIMIT %s
                """,
                (q_clean, emb, emb, q_clean, max(limit * 3, 24)),
            ).fetchall()
            for r in fts_rows:
                key = (r[0], r[1])
                content = r[2] or ""
                c_low = content.lower()
                exact_hits = c_low.count(q_low)
                term_hits = sum(1 for t in terms if t in c_low) / max(len(terms), 1)
                vec_sim = max(0.0, min(1.0, float(r[7] or 0.5)))
                if exact_hits > 0:
                    score = min(0.99, 0.91 + min(0.05, exact_hits * 0.015) + vec_sim * 0.03)
                else:
                    score = min(0.92, 0.74 + term_hits * 0.12 + vec_sim * 0.06)
                merged[key] = {
                    "content": content,
                    "title": r[3],
                    "media_type": r[4],
                    "source_path": r[5],
                    "score": round(score, 4),
                }

            # 2. Semantic Vector Search (independent of series_id)
            if emb is not None:
                conn.execute("SET LOCAL ivfflat.probes = 40")
                vec_rows = conn.execute(
                    """
                    SELECT rc.media_item_id, rc.chunk_index, rc.content, mi.title, mi.media_type, mi.source_path,
                           1 - ((rc.embedding::halfvec(768)) <=> (%s::vector::halfvec(768))) AS score
                    FROM research_chunks rc
                    JOIN media_items mi ON mi.id = rc.media_item_id
                    WHERE rc.embedding IS NOT NULL
                    ORDER BY (rc.embedding::halfvec(768)) <=> (%s::vector::halfvec(768))
                    LIMIT %s
                    """,
                    (emb, emb, max(limit * 2, 16)),
                ).fetchall()
                for r in vec_rows:
                    key = (r[0], r[1])
                    sc = float(r[6] or 0.0)
                    if key not in merged or sc > merged[key]["score"]:
                        merged[key] = {
                            "content": r[2],
                            "title": r[3],
                            "media_type": r[4],
                            "source_path": r[5],
                            "score": round(sc, 4),
                        }
    except Exception as e:
        print(f"[inkforge] RAG search warning: {e}")

    ranked = sorted(merged.values(), key=lambda x: x["score"], reverse=True)
    return ranked[:limit]


async def _search_research_chunks(series_id: str, query: str, limit: int = 8) -> List[Dict[str, Any]]:
    """
    100% global (independent of author, series, or book) Hybrid Search:
    Combines GIN full-text / exact keyword matching (scored 0.90–0.99) with pgvector semantic search.
    Offloads blocking Postgres calls to a worker thread so FastAPI's event loop never stalls.
    """
    q_clean = query.strip()
    if not q_clean:
        return []
    emb = await _embed_query(q_clean)
    return await asyncio.to_thread(_search_research_chunks_sync, q_clean, emb, limit)


def _extract_character_rag_queries(body: str) -> List[str]:
    """Extract live `- RAG_QUERY: ...` cues from a character dossier."""
    queries: List[str] = []
    for m in re.finditer(r"^\s*[-*]?\s*RAG_QUERY:\s*(.+)$", body or "", flags=re.IGNORECASE | re.MULTILINE):
        q = m.group(1).strip()
        if q and q not in queries:
            queries.append(q)
    return queries


async def _collect_character_rag_hits(
    series_id: str,
    text_haystack: str,
    pov_name: str = "",
    limit_per_query: int = 2,
    max_total: int = 6,
    min_score: float = 0.28,
) -> tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
    """Find characters referenced in the scene/chapter, extract their RAG_QUERY cues,
    and pull grounded research book passages from pgvector.
    Also returns `pending_queries` for any cues that have no matching vectors yet."""
    c_dir = BOOKS_DIR / series_id / "kb" / "characters"
    if not c_dir.exists() or not text_haystack.strip():
        return [], []
    matched: List[tuple[int, str, List[str]]] = []
    pov_low = (pov_name or "").lower()
    for p in sorted(c_dir.glob("*.md")):
        try:
            raw = p.read_text(encoding="utf-8", errors="ignore")
            meta, cbody = parse_frontmatter(raw)
        except Exception:
            continue
        queries = _extract_character_rag_queries(cbody)
        if not queries:
            continue
        display = str(meta.get("name") or p.stem)
        tokens = [
            str(meta.get("first_name") or "").strip(),
            str(meta.get("surname") or "").strip(),
            str(meta.get("nickname") or "").strip(),
        ]
        tokens = [t for t in tokens if len(t) >= 4]
        if not any(re.search(rf"\b{re.escape(t)}\b", text_haystack, flags=re.IGNORECASE) for t in tokens):
            continue
        is_pov = 0 if (pov_low and any(t.lower() in pov_low for t in tokens)) else 1
        matched.append((is_pov, display, queries[:2]))
    matched.sort(key=lambda x: (x[0], x[1]))

    seen: set[tuple[str, str]] = set()
    hits: List[Dict[str, Any]] = []
    pending_queries: List[Dict[str, str]] = []
    for _, char_name, queries in matched[:4]:
        for q in queries:
            chunk_hits = await _search_research_chunks(series_id, q, limit=limit_per_query)
            strong_hits = [h for h in chunk_hits if float(h.get("score") or 0.0) >= min_score]
            if not strong_hits:
                pending_queries.append({"character": char_name, "query": q, "status": "pending_vectors"})
                continue
            for h in strong_hits:
                sig = (str(h.get("title") or ""), str(h.get("content") or "")[:120])
                if sig in seen:
                    continue
                seen.add(sig)
                h_copy = dict(h)
                h_copy["character"] = char_name
                hits.append(h_copy)
    hits.sort(key=lambda x: float(x.get("score") or 0.0), reverse=True)
    return hits[:max_total], pending_queries



@app.post("/api/ai/run")
async def run_ai(req: AIGenerateReq):
    # Smart model selection based on heat_level and mode
    selected_model = req.model
    if not selected_model or selected_model == "smart":
        if req.heat_level >= 3 or req.mode == "draft":
            selected_model = "creative"
        else:
            selected_model = "chat-large"

    # Load selected skills (capped to keep context well within model limits)
    all_skills = {s["id"]: s for s in discover_skills()}
    skill_blocks = []
    for sid in req.skill_ids[:3]:
        if sid in all_skills:
            skill_blocks.append(f"## SKILL: {all_skills[sid]['name']}\n{all_skills[sid]['body'][:2200]}")

    system_parts = [
        "You are InkForge, a master British fiction co-author and developmental editor.",
        f"Current Mode: {req.mode.upper()}. Scene Heat Level: {req.heat_level}/5.",
        "Follow British English conventions and avoid repetitive AI clichés.",
    ]
    if skill_blocks:
        system_parts.append("=== ACTIVE SKILLS ===\n" + "\n\n".join(skill_blocks))
    if req.include_kb:
        system_parts.append("=== SERIES BIBLE & KNOWLEDGE BASE ===\n" + _load_series_context(req.series_id, compact=True))

    research_hits = []
    if req.include_research:
        q = req.research_query or req.instruction
        research_hits = await _search_research_chunks(req.series_id, q, limit=4)
        if research_hits:
            r_text = "\n\n".join(f"[{h['title']} ({h['media_type']})]\n{h['content']}" for h in research_hits)
            system_parts.append("=== RELEVANT RESEARCH EXCERPTS (/srv/media) ===\n" + r_text)

    user_msg = f"Instruction:\n{req.instruction}\n"
    if req.current_text.strip():
        txt = req.current_text.strip()
        if len(txt) > 28000:
            txt = txt[:20000] + "\n\n[...middle trimmed for context...]\n\n" + txt[-8000:]
        user_msg += f"\nCurrent Chapter / Draft Text:\n{txt}"

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(420.0, connect=15.0)) as client:
            resp = await client.post(
                f"{LITELLM_BASE_URL}/chat/completions",
                headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
                json={
                    "model": selected_model,
                    "messages": [
                        {"role": "system", "content": "\n\n".join(system_parts)},
                        {"role": "user", "content": user_msg},
                    ],
                    "temperature": 0.85 if req.mode == "draft" else 0.4,
                },
            )
            resp.raise_for_status()
            data = resp.json()
            output = data["choices"][0]["message"]["content"]
            return {
                "model_used": data.get("model", selected_model),
                "output": output,
                "lint": lint_prose(output),
                "research_used": [{"title": h["title"], "media_type": h["media_type"]} for h in research_hits],
            }
    except Exception as e:
        raise HTTPException(502, f"LiteLLM request failed ({selected_model}): {e}")


class SeedSeriesReq(BaseModel):
    series_id: str
    premise: str
    num_books: int = 3
    model: Optional[str] = None
    skill_ids: List[str] = []


@app.post("/api/ai/seed-series")
async def ai_seed_series(req: SeedSeriesReq):
    """High-level Series Seeder: uses LiteLLM to generate & seed Series Bible, Books (Act I-III), Characters, Nested Locations, Relationships & Plotlines."""
    s_dir = safe_subpath(BOOKS_DIR, req.series_id)
    if not s_dir.exists():
        raise HTTPException(404, "Series not found")
    selected_model = req.model if (req.model and req.model != "smart") else "chat-large"

    sys_prompt = (
        "You are InkForge's master series architect. From the author's high-level premise, design a complete, cohesive multi-book series structure. "
        "Return ONLY a single valid JSON object (no markdown fences, no commentary) with this exact schema:\n"
        "{\n"
        '  "series_bible": "Rich markdown overview: logline, series arc, themes, tone",\n'
        '  "books": [{"book_number": 1, "title": "...", "blurb": "...", "outline": "# Book 1... Act I / Act II / Act III markdown"}],\n'
        '  "characters": [{"name": "...", "age": "...", "role": "...", "public_face": "...", "secret_life": "...", "voice": "...", "arc": "...", "backstory": "..."}],\n'
        '  "locations": [{"id": "slug", "name": "...", "parent_id": "" or "parent-slug", "location_type": "Suburb/Building/Room", "atmosphere": "...", "secrets_here": "...", "notes": "..."}],\n'
        '  "relationships": [{"character_a": "...", "character_b": "...", "public_bond": "...", "secret_dynamic": "...", "power_balance": "...", "history": "..."}],\n'
        '  "plotlines": [{"title": "...", "scope": "Series / Book 1", "status": "active", "book_numbers": [1,2], "characters": "...", "locations": "...", "first_appears": "...", "payoff": "...", "notes": "..."}]\n'
        "}\n"
        f"Generate exactly {req.num_books} books, 5-6 core characters, 5-6 nested locations (using parent_id), 3-4 key relationships, and 3-4 cross-cutting plotlines."
    )

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(420.0, connect=15.0)) as client:
            resp = await client.post(
                f"{LITELLM_BASE_URL}/chat/completions",
                headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
                json={
                    "model": selected_model,
                    "messages": [
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": f"Series Premise & Author Notes:\n{req.premise}"},
                    ],
                    "temperature": 0.7,
                },
            )
            resp.raise_for_status()
            raw_out = resp.json()["choices"][0]["message"]["content"].strip()
    except Exception as e:
        raise HTTPException(502, f"LiteLLM series seeding failed: {e}")

    start, end = raw_out.find("{"), raw_out.rfind("}")
    if start == -1 or end == -1:
        raise HTTPException(502, f"Model did not return JSON: {raw_out[:300]}")
    try:
        plan = json.loads(raw_out[start : end + 1])
    except Exception as e:
        raise HTTPException(502, f"Could not parse seeded series JSON: {e}")

    counts = {"books": 0, "characters": 0, "locations": 0, "relationships": 0, "plotlines": 0}

    # Update series-bible.md (preserving frontmatter)
    bible_path = s_dir / "series-bible.md"
    b_meta, _ = parse_frontmatter(bible_path.read_text(encoding="utf-8", errors="ignore")) if bible_path.exists() else ({"series_id": req.series_id, "title": req.series_id}, "")
    if plan.get("series_bible"):
        bible_path.write_text(dump_frontmatter(b_meta, str(plan["series_bible"])), encoding="utf-8")

    # Seed books
    book_id_by_num: Dict[int, str] = {}
    for idx, b in enumerate(plan.get("books") or [], start=1):
        bnum = int(b.get("book_number") or idx)
        title = str(b.get("title") or f"Book {bnum}").strip()
        bid = f"book-{bnum}-{slugify(title)[:45]}"
        book_id_by_num[bnum] = bid
        b_dir = s_dir / bid
        (b_dir / "chapters").mkdir(parents=True, exist_ok=True)
        out_f = b_dir / "outline.md"
        if not out_f.exists():
            meta = {
                "book_id": bid,
                "series_id": req.series_id,
                "book_number": bnum,
                "title": title,
                "target_words": 85000,
                "status": "draft" if bnum == 1 else "planned",
                "published": False,
                "adult_content": True,
                "blurb": str(b.get("blurb") or ""),
            }
            out_f.write_text(dump_frontmatter(meta, str(b.get("outline") or f"# Book {bnum}: {title}\n")), encoding="utf-8")
            counts["books"] += 1

    # Seed characters
    for c in plan.get("characters") or []:
        cid = slugify(c.get("name") or "character")
        f = s_dir / "kb/characters" / f"{cid}.md"
        f.parent.mkdir(parents=True, exist_ok=True)
        if not f.exists():
            meta = {k: str(c.get(k) or "") for k in ["name", "age", "role", "public_face", "secret_life", "voice", "arc"]}
            meta["id"] = cid
            f.write_text(dump_frontmatter(meta, str(c.get("backstory") or "")), encoding="utf-8")
            counts["characters"] += 1

    # Seed nested locations
    for l in plan.get("locations") or []:
        lid = slugify(l.get("id") or l.get("name") or "location")
        f = s_dir / "kb/locations" / f"{lid}.md"
        f.parent.mkdir(parents=True, exist_ok=True)
        if not f.exists():
            meta = {
                "id": lid,
                "name": str(l.get("name") or lid),
                "parent_id": slugify(l["parent_id"]) if l.get("parent_id") else "",
                "location_type": str(l.get("location_type") or "Place"),
                "atmosphere": str(l.get("atmosphere") or ""),
                "secrets_here": str(l.get("secrets_here") or ""),
            }
            f.write_text(dump_frontmatter(meta, str(l.get("notes") or "")), encoding="utf-8")
            counts["locations"] += 1

    # Seed relationships
    for r in plan.get("relationships") or []:
        rid = slugify(f"{r.get('character_a','a')}-{r.get('character_b','b')}")
        f = s_dir / "kb/relationships" / f"{rid}.md"
        f.parent.mkdir(parents=True, exist_ok=True)
        if not f.exists():
            meta = {k: str(r.get(k) or "") for k in ["character_a", "character_b", "public_bond", "secret_dynamic", "power_balance"]}
            meta["id"] = rid
            f.write_text(dump_frontmatter(meta, str(r.get("history") or "")), encoding="utf-8")
            counts["relationships"] += 1

    # Seed cross-cutting plotlines
    for p in plan.get("plotlines") or []:
        pid = slugify(p.get("title") or "thread")
        f = s_dir / "kb/plotlines" / f"{pid}.md"
        f.parent.mkdir(parents=True, exist_ok=True)
        if not f.exists():
            bnums = p.get("book_numbers") or []
            b_ids = [book_id_by_num[int(n)] for n in bnums if int(n) in book_id_by_num]
            meta = {
                "id": pid,
                "title": str(p.get("title") or pid),
                "scope": str(p.get("scope") or "Series"),
                "status": str(p.get("status") or "active"),
                "books": ", ".join(b_ids),
                "characters": str(p.get("characters") or ""),
                "locations": str(p.get("locations") or ""),
                "first_appears": str(p.get("first_appears") or ""),
                "payoff": str(p.get("payoff") or ""),
            }
            f.write_text(dump_frontmatter(meta, str(p.get("notes") or "")), encoding="utf-8")
            counts["plotlines"] += 1

    return {"seeded": True, "counts": counts}


class SeedBookOutlineReq(BaseModel):
    series_id: str
    book_id: str
    direction: str = "Expand into a full high-level Act I, Act II, and Act III structural outline with major turning points, subplots, and climax."
    model: Optional[str] = None
    skill_ids: List[str] = []


@app.post("/api/ai/seed-book-outline")
async def ai_seed_book_outline(req: SeedBookOutlineReq):
    outline_path = safe_subpath(BOOKS_DIR, f"{req.series_id}/{req.book_id}/outline.md")
    if not outline_path.exists():
        raise HTTPException(404, "Book outline not found")
    o_meta, o_body = parse_frontmatter(outline_path.read_text(encoding="utf-8", errors="ignore"))
    selected_model = req.model if (req.model and req.model != "smart") else "chat-large"

    sys_prompt = (
        "You are InkForge's master novel structural planner. Write a detailed, high-level Act I / Act II / Act III book outline "
        "in crisp Markdown, weaving in the series characters, nested locations, relationships, and plotlines.\n\n"
        + _load_series_context(req.series_id)
    )
    user_prompt = (
        f"Book {o_meta.get('book_number', 1)}: {o_meta.get('title', req.book_id)}\n"
        f"Blurb: {o_meta.get('blurb', '')}\n\n"
        f"Current Outline:\n{o_body}\n\n"
        f"Goal: {req.direction}"
    )
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(420.0, connect=15.0)) as client:
            resp = await client.post(
                f"{LITELLM_BASE_URL}/chat/completions",
                headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
                json={
                    "model": selected_model,
                    "messages": [
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    "temperature": 0.7,
                },
            )
            resp.raise_for_status()
            outline_md = resp.json()["choices"][0]["message"]["content"].strip()
    except Exception as e:
        raise HTTPException(502, f"LiteLLM book outline failed: {e}")

    outline_path.write_text(dump_frontmatter(o_meta, outline_md), encoding="utf-8")
    return {"saved": True, "outline": outline_md}


class PlanChaptersReq(BaseModel):
    series_id: str
    book_id: str
    num_chapters: int = 12
    model: Optional[str] = None
    skill_ids: List[str] = []


@app.post("/api/ai/plan-chapters")
async def ai_plan_chapters(req: PlanChaptersReq):
    """Uses LiteLLM to plan chapters from the Book Outline + Story World and auto-create chapter files."""
    outline_path = safe_subpath(BOOKS_DIR, f"{req.series_id}/{req.book_id}/outline.md")
    if not outline_path.exists():
        raise HTTPException(404, "Book outline not found")
    o_meta, o_body = parse_frontmatter(outline_path.read_text(encoding="utf-8", errors="ignore"))
    selected_model = req.model if (req.model and req.model != "smart") else "chat-large"

    sys_prompt = (
        "You are InkForge's master novel architect. Return ONLY a valid JSON array of chapter objects "
        f"(exactly {req.num_chapters} items). Each object must have: "
        '{"chapter_number": int, "title": str, "pov": str, "tone": str, "heat_level": int (0-5), "beats": str (4-6 concrete scene beats)}. '
        "No markdown fences, no commentary—pure JSON array only.\n\n"
        + _load_series_context(req.series_id)
    )
    user_prompt = f"Book Title: {o_meta.get('title', req.book_id)}\n\nBook Outline:\n{o_body[:6000]}"

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(420.0, connect=15.0)) as client:
            resp = await client.post(
                f"{LITELLM_BASE_URL}/chat/completions",
                headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
                json={
                    "model": selected_model,
                    "messages": [
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    "temperature": 0.6,
                },
            )
            resp.raise_for_status()
            raw_out = resp.json()["choices"][0]["message"]["content"].strip()
    except Exception as e:
        raise HTTPException(502, f"LiteLLM chapter planning failed: {e}")

    # Extract JSON array cleanly
    start = raw_out.find("[")
    end = raw_out.rfind("]")
    if start == -1 or end == -1:
        raise HTTPException(502, f"Model did not return a JSON chapter list: {raw_out[:300]}")
    try:
        chapters_plan = json.loads(raw_out[start : end + 1])
    except Exception as e:
        raise HTTPException(502, f"Could not parse chapter plan JSON: {e}")

    created = []
    skipped = []
    ch_dir = safe_subpath(BOOKS_DIR, f"{req.series_id}/{req.book_id}/chapters")
    ch_dir.mkdir(parents=True, exist_ok=True)
    existing_nums = set()
    for f in ch_dir.glob("*.md"):
        cm, _ = parse_frontmatter(f.read_text(encoding="utf-8", errors="ignore"))
        if cm.get("chapter_number"):
            existing_nums.add(int(cm["chapter_number"]))

    for idx, ch in enumerate(chapters_plan, start=1):
        cnum = int(ch.get("chapter_number") or idx)
        if cnum in existing_nums:
            skipped.append(cnum)
            continue
        title = str(ch.get("title") or f"Chapter {cnum}").strip()
        slug = "".join(c if c.isalnum() or c == "-" else "-" for c in title.lower()).strip("-")[:50]
        fname = f"{cnum:02d}-{slug or 'chapter'}.md"
        cmeta = {
            "chapter_number": cnum,
            "title": title,
            "pov": str(ch.get("pov") or "Gemma Lewis"),
            "tone": str(ch.get("tone") or "Domestic Dark Comedy / Suburban Noir"),
            "heat_level": int(ch.get("heat_level") if ch.get("heat_level") is not None else 1),
            "status": "draft",
            "published": False,
            "active_secrets": [],
        }
        beats = str(ch.get("beats") or "").strip()
        cbody = f"# Chapter {cnum}: {title}\n\n<!-- Scene Beat Sheet:\n{beats}\n-->\n"
        (ch_dir / fname).write_text(dump_frontmatter(cmeta, cbody), encoding="utf-8")
        created.append({"chapter_number": cnum, "title": title, "file": fname})

    return {"created_count": len(created), "skipped_existing": skipped, "created": created}


class GhostwriteReq(BaseModel):
    series_id: str = "suburban-secrets"
    chapter_path: str
    action: str = "paragraphs"  # paragraphs | full_scene | beats | rewrite_ending | rewrite_chapter
    direction: str = ""
    heat_level: int = 1
    model: Optional[str] = None
    skill_ids: List[str] = []
    include_research: bool = True


class EnsembleRewriteReq(BaseModel):
    series_id: str = "suburban-secrets"
    chapter_path: str
    writer_models: List[str] = ["creative", "prose-12b", "author-deep"]
    judge_model: str = "chat-large"
    direction: str = ""
    heat_level: int = 1
    skill_ids: List[str] = []
    include_research: bool = True
    save_compare_report: bool = True


def _split_chapter_into_scenes(body: str, fallback_title: str = "", chapter_num: Any = "") -> tuple[str, str, List[str], bool]:
    """Split a chapter body into (heading_line, beat_comment, scenes_list, had_explicit_breaks)."""
    lines_b = body.splitlines()
    heading_line = ""
    rest_start = 0
    if lines_b and lines_b[0].lstrip().startswith("# "):
        heading_line = lines_b[0].strip()
        rest_start = 1
    rest_txt = "\n".join(lines_b[rest_start:]).lstrip()
    beat_comment = ""
    bm = re.match(r"^(<!--\s*Scene Beat Sheet[\s\S]*?-->)\s*", rest_txt, flags=re.IGNORECASE)
    if bm:
        beat_comment = bm.group(1).strip()
        rest_txt = rest_txt[bm.end():].lstrip()

    raw_scenes = [s.strip() for s in re.split(r"\n\s*(?:---|\*\*\*|\*\s+\*\s+\*)\s*\n", rest_txt) if s.strip()]
    had_explicit_breaks = len(raw_scenes) > 1
    if not had_explicit_breaks:
        paras = [p.strip() for p in re.split(r"\n\s*\n", rest_txt) if p.strip()]
        total_w = sum(len(p.split()) for p in paras)
        target_scenes = max(3, min(5, round(total_w / 580) or 4))
        per_scene_w = max(350, total_w // target_scenes)
        raw_scenes = []
        cur_p: List[str] = []
        cur_w = 0
        for p in paras:
            pw = len(p.split())
            if cur_p and cur_w >= per_scene_w and len(raw_scenes) < target_scenes - 1:
                raw_scenes.append("\n\n".join(cur_p))
                cur_p = [p]
                cur_w = pw
            else:
                cur_p.append(p)
                cur_w += pw
        if cur_p:
            raw_scenes.append("\n\n".join(cur_p))
    if not heading_line and fallback_title:
        prefix = f"Chapter {chapter_num}: " if chapter_num else ""
        heading_line = f"# {prefix}{fallback_title}"
    return heading_line, beat_comment, raw_scenes, had_explicit_breaks


def _load_rolling_summaries(book_dir: Path, current_stem: str, limit: int = 2) -> str:
    """Return the last `limit` chapter summaries preceding `current_stem` from summaries.json."""
    sum_file = book_dir / "summaries.json"
    if not sum_file.exists():
        return ""
    try:
        data = json.loads(sum_file.read_text(encoding="utf-8", errors="ignore"))
        items = data.get("summaries") or []
    except Exception:
        return ""
    prior = [s for s in items if s.get("chapter") and s.get("chapter") < current_stem]
    if not prior:
        return ""
    return "\n".join(f"- **{s.get('chapter')} ({s.get('title', '')})**: {s.get('summary', '')}" for s in prior[-limit:])


def _upsert_chapter_summary(book_dir: Path, ch_stem: str, title: str, prose: str) -> None:
    """Persist a compact ~150-word rolling summary for `ch_stem` in summaries.json."""
    try:
        clean = re.sub(r"<!--[\s\S]*?-->", " ", prose)
        clean = re.sub(r"^#+\s+.*$", "", clean, flags=re.MULTILINE)
        words = clean.split()
        if len(words) < 40:
            return
        head = " ".join(words[:75])
        tail = " ".join(words[-75:]) if len(words) > 150 else ""
        snippet = f"{head} ... {tail}".strip() if tail else head
        sum_file = book_dir / "summaries.json"
        data = {"summaries": []}
        if sum_file.exists():
            try:
                loaded = json.loads(sum_file.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(loaded, dict) and isinstance(loaded.get("summaries"), list):
                    data = loaded
            except Exception:
                pass
        existing = [s for s in data["summaries"] if s.get("chapter") != ch_stem]
        existing.append({"chapter": ch_stem, "title": title, "words": len(words), "summary": snippet})
        existing.sort(key=lambda x: x.get("chapter", ""))
        data["summaries"] = existing
        sum_file.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _collect_active_character_dossiers(series_id: str, haystack: str, pov_name: str = "", max_chars: int = 6) -> str:
    """Load full voice, secrets & current_state ONLY for characters mentioned in this chapter/beats."""
    c_dir = safe_subpath(BOOKS_DIR, f"{series_id}/kb/characters")
    if not c_dir.exists():
        return ""
    pov_low = (pov_name or "").lower()
    matched = []
    for f in sorted(c_dir.rglob("*.md")):
        if f.name.upper() in ("README.MD", "CAST.MD"):
            continue
        meta, _ = parse_frontmatter(f.read_text(encoding="utf-8", errors="ignore"))
        cid = str(meta.get("id") or f.stem)
        display = str(meta.get("name") or cid)
        tokens = [
            str(meta.get("first_name") or "").strip(),
            str(meta.get("surname") or "").strip(),
            str(meta.get("nickname") or "").strip(),
            display,
        ]
        tokens = [t for t in tokens if len(t) >= 4]
        if not any(re.search(rf"\b{re.escape(t)}\b", haystack, flags=re.IGNORECASE) for t in tokens):
            continue
        is_pov = 0 if (pov_low and any(t.lower() in pov_low for t in tokens)) else 1
        parts = [f"### {display} ({meta.get('role', '')})"]
        if meta.get("voice"):
            parts.append(f"- Voice: {str(meta['voice']).strip()[:300]}")
        if meta.get("public_face"):
            parts.append(f"- Public: {str(meta['public_face']).strip()[:260]}")
        if meta.get("secret_life"):
            parts.append(f"- Secrets: {str(meta['secret_life']).strip()[:280]}")
        if meta.get("current_state"):
            parts.append(f"- Current State: {json.dumps(meta['current_state'], default=str)[:260]}")
        matched.append((is_pov, display, "\n".join(parts)))
    matched.sort(key=lambda x: (x[0], x[1]))
    return "\n\n".join(txt for _, _, txt in matched[:max_chars])


def _extract_doc_keywords(meta: Dict[str, Any], body: str, limit: int = 8) -> List[str]:
    """Extracts explicit keywords, tags, themes, kinks, secrets, and RAG_QUERY cues from any Bible, Outline, Plotline, or Chapter."""
    kws: List[str] = []
    skip_words = {"none", "n/a", "tbd", "na", "null", "unknown"}

    def _add_kw(raw: str):
        s = re.sub(r"\*+", "", str(raw or "")).strip(" .:-")
        if not s or len(s) < 3 or s.lower() in skip_words:
            return
        if len(s) > 90:
            s = s[:90].rsplit(" ", 1)[0].strip()
        if s and s not in kws:
            kws.append(s)

    for field in ("keywords", "tags", "themes", "rag_queries", "kinks", "tropes", "sexual_activity", "active_secrets"):
        val = meta.get(field)
        if isinstance(val, list):
            for item in val:
                _add_kw(str(item))
        elif isinstance(val, str) and val.strip():
            for part in re.split(r"[,;|·]", val):
                _add_kw(part)

    for m in re.finditer(r"^\s*[-*]?\s*(?:RAG_QUERY|KEYWORDS?):\s*(.+)$", body or "", flags=re.IGNORECASE | re.MULTILINE):
        for part in re.split(r"[,;|·]", m.group(1)):
            _add_kw(part)

    for m in re.finditer(
        r"^\s*[-*>]?\s*\*\*(?:Genre\s*&\s*Kink/Trope|Kink/Trope|Core Theme|Themes?|A-Plot(?:\s+Mystery)?|B-Plot|Keywords?):\*\*\s*(.+)$",
        body or "",
        flags=re.IGNORECASE | re.MULTILINE,
    ):
        for part in re.split(r"[;|·]", m.group(1)):
            _add_kw(part)

    return kws[:limit]


async def _prepare_ghostwrite_context(
    series_id: str,
    chapter_path: str,
    meta: Dict[str, Any],
    body: str,
    direction: str,
    heat_level: int,
    skill_ids: List[str],
    include_research: bool,
) -> tuple[List[str], List[Dict[str, Any]], List[Dict[str, str]], List[Dict[str, str]], str, str, Dict[str, Any]]:
    """Build shared system prompt parts, Author Persona, Keyword/Plot RAG hits, and linked reviews for Ghostwriter & Ensemble."""
    auth_info = _resolve_series_author_info(series_id)
    all_skills = {s["id"]: s for s in discover_skills()}
    skill_blocks = [
        f"## SKILL: {all_skills[sid]['name']}\n{all_skills[sid]['body'][:2500]}"
        for sid in skill_ids if sid in all_skills
    ]
    default_pov = auth_info["pen_name"] if auth_info["pen_name"] != "Author" else "Protagonist"
    sys_parts = [
        f"You are InkForge, writing in the voice of {auth_info['pen_name']} ({auth_info['genre']} | Setting: {auth_info['setting']}).",
        f"POV: {meta.get('pov') or default_pov} | Tone: {meta.get('tone') or auth_info['genre']} | Heat Level: {heat_level}/5.",
        "Use strict British English spelling and idiom. Never add meta-commentary, scene headers, or editorial notes.",
    ]
    target = safe_subpath(BOOKS_DIR, chapter_path)
    book_dir = target.parent.parent
    s_dir = safe_subpath(BOOKS_DIR, series_id)
    bible_meta: Dict[str, Any] = {}
    if (s_dir / "series-bible.md").exists():
        bible_meta, _ = parse_frontmatter((s_dir / "series-bible.md").read_text(encoding="utf-8", errors="ignore"))
    out_meta: Dict[str, Any] = {}
    out_body = ""
    if (book_dir / "outline.md").exists():
        out_meta, out_body = parse_frontmatter((book_dir / "outline.md").read_text(encoding="utf-8", errors="ignore"))

    # Data-driven tuning hierarchy: chapter frontmatter -> outline.md -> series-bible.md
    def _meta_val(key: str, default: Any = None) -> Any:
        for src in (meta, out_meta, bible_meta):
            v = src.get(key)
            if v is not None and v != "" and v != []:
                return v
        return default

    gw_directive = str(_meta_val("ghostwrite_directive", "")).strip()
    content_rating = str(_meta_val("content_rating", "")).strip()
    explicitness = str(_meta_val("explicitness", "")).strip()
    lang_profile = str(_meta_val("language_profile", "")).strip()
    if gw_directive or content_rating or explicitness or lang_profile:
        hdr_bits = [b for b in [content_rating, explicitness, lang_profile] if b]
        block = f"=== DATA-DRIVEN GHOSTWRITE TUNING ({' · '.join(hdr_bits) or 'METADATA'}) ===\n"
        if gw_directive:
            block += gw_directive
        sys_parts.append(block.strip())
    if auth_info.get("persona_summary"):
        sys_parts.append("=== ACTIVE AUTHOR PERSONA ===\n" + auth_info["persona_summary"][:2000])
    if skill_blocks:
        sys_parts.append("=== ACTIVE SKILLS ===\n" + "\n\n".join(b[:1800] for b in skill_blocks))
    sys_parts.append("=== STORY WORLD & COLLATERAL (COMPACT) ===\n" + _load_series_context(series_id, compact=True)[:4500])
    story_bible_json = build_story_bible_json(series_id, book_dir, meta, auth_info, outline_meta=out_meta, outline_body=out_body)
    sys_parts.append("=== STRICT JSON STORY BIBLE (OBEY EXACTLY — NO DRIFT) ===\n" + story_bible_json[:4000])
    active_haystack = "\n".join([str(meta.get("pov") or ""), str(meta.get("title") or ""), direction or "", body[-3500:]])
    active_dossiers = _collect_active_character_dossiers(series_id, active_haystack, pov_name=str(meta.get("pov") or ""))
    if active_dossiers:
        sys_parts.append("=== ACTIVE CHARACTER DOSSIERS (IN THIS CHAPTER) ===\n" + active_dossiers[:3500])
    rolling_sums = _load_rolling_summaries(book_dir, target.stem, limit=2)
    if rolling_sums:
        sys_parts.append("=== ROLLING PRIOR CHAPTER SUMMARIES ===\n" + rolling_sums[:2000])
    cont_win = _build_chapter_continuity_window(target)
    if cont_win:
        sys_parts.append("=== LIVE BOOK OUTLINE & NEIGHBOURING CHAPTERS (DYNAMIC CONTINUITY) ===\n" + cont_win[:4500])

    book_id_guess = next((p for p in Path(chapter_path).parts if p.startswith("book-")), "")
    linked_reviews = _collect_linked_reviews(
        series_id, target_id=chapter_path, target_type="chapter", book_id=book_id_guess
    )
    if linked_reviews:
        sys_parts.append(
            "=== OPEN EDITOR / READER REVIEW COMMENTS FOR THIS CHAPTER (ADDRESS WHEN REVISING/DRAFTING) ===\n"
            + "\n\n".join(f"[{r['title']}]\n{r['summary']}" for r in linked_reviews)
        )

    rag_sources: List[Dict[str, Any]] = []
    rag_pending: List[Dict[str, str]] = []
    rag_stats = {"scene_raw": 0, "scene_kept": 0, "char_kept": 0, "kw_kept": 0, "pending": 0, "scene_query": "", "keywords_used": []}
    if include_research:
        beat_m = re.search(r"<!--\s*Scene Beat Sheet[^:]*:([\s\S]*?)-->", body, flags=re.IGNORECASE)
        beat_txt = beat_m.group(1).strip() if beat_m else ""
        clean_dir = re.sub(r"Segment\s+\d+\s+of\s+\d+\s+for\s+this\s+chapter\.?\s*", "", direction or "", flags=re.IGNORECASE).strip()

        # 1. Collect explicit keywords from Chapter, Book Outline, Series Bible & Plotlines
        kw_pool: List[str] = []
        kw_pool.extend(_extract_doc_keywords(meta, body, limit=4))
        s_dir = safe_subpath(BOOKS_DIR, series_id)
        for doc_p in [book_dir / "outline.md", s_dir / "series-bible.md"]:
            if doc_p.exists():
                dm, db = parse_frontmatter(doc_p.read_text(encoding="utf-8", errors="ignore"))
                for k in _extract_doc_keywords(dm, db, limit=4):
                    if k not in kw_pool:
                        kw_pool.append(k)
        pl_dir = s_dir / "kb/plotlines"
        if pl_dir.exists():
            for pf in sorted(pl_dir.glob("*.md")):
                if pf.name.lower() == "readme.md":
                    continue
                pm, pb = parse_frontmatter(pf.read_text(encoding="utf-8", errors="ignore"))
                p_books = str(pm.get("books") or "")
                if not p_books or (book_id_guess and book_id_guess in p_books):
                    pl_kws = _extract_doc_keywords(pm, pb, limit=3)
                    if not pl_kws and pm.get("title"):
                        pl_kws = [str(pm["title"]).strip()]
                    for k in pl_kws:
                        if k and k not in kw_pool:
                            kw_pool.append(k)

        # Short focused scene query (data-driven rag_limit / rag_min_score / rag_focus from metadata)
        sex_act = str(meta.get("sexual_activity") or "").strip()
        scene_q = " ".join(p for p in [str(meta.get("title") or ""), sex_act, clean_dir[:140]] if p).strip() or beat_txt[:160] or body[-300:]
        try:
            rag_lim = max(1, min(20, int(_meta_val("rag_limit", 8 if heat_level >= 3 else 4))))
        except (TypeError, ValueError):
            rag_lim = 4
        try:
            min_score = max(0.0, min(0.95, float(_meta_val("rag_min_score", 0.38 if heat_level >= 3 else 0.45))))
        except (TypeError, ValueError):
            min_score = 0.45
        raw_hits = await _search_research_chunks(series_id, scene_q, limit=rag_lim)
        hits = [h for h in raw_hits if float(h.get("score") or 0.0) >= min_score]
        rag_focus_raw = _meta_val("rag_focus", [])
        if isinstance(rag_focus_raw, str):
            rag_focus_list = [x.strip() for x in rag_focus_raw.split(",") if x.strip()]
        elif isinstance(rag_focus_raw, list):
            rag_focus_list = [str(x).strip() for x in rag_focus_raw if str(x).strip()]
        else:
            rag_focus_list = []
        seen_rf = {h["title"] for h in hits}
        for rf_q in rag_focus_list[:4]:
            rf_hits = await _search_research_chunks(series_id, f"{rf_q} {sex_act}".strip(), limit=3)
            for rh in rf_hits:
                if float(rh.get("score") or 0.0) >= min_score and rh["title"] not in seen_rf:
                    rh["matched_keyword"] = rf_q
                    hits.append(rh)
                    seen_rf.add(rh["title"])

        # Per-keyword hybrid vector searches (Idea -> Keywords -> Research -> Blend)
        kw_hits: List[Dict[str, Any]] = []
        seen_titles = {h["title"] for h in hits}
        for kw in kw_pool[:6]:
            rag_stats["keywords_used"].append(kw)
            k_res = await _search_research_chunks(series_id, kw, limit=2)
            for kh in k_res:
                if float(kh.get("score") or 0.0) >= min_score and kh["title"] not in seen_titles:
                    kh["matched_keyword"] = kw
                    kw_hits.append(kh)
                    seen_titles.add(kh["title"])

        rag_stats["scene_raw"] = len(raw_hits)
        rag_stats["scene_kept"] = len(hits)
        rag_stats["kw_kept"] = len(kw_hits)
        rag_stats["scene_query"] = scene_q[:180]

        max_scene_hits = 5 if heat_level >= 3 else 3
        all_scene_hits = (hits + kw_hits[:2])[:max_scene_hits]
        if all_scene_hits:
            rag_sources = [
                {"title": h["title"], "media_type": h.get("media_type", ""), "score": round(float(h.get("score", 0.0)), 3), "keyword": h.get("matched_keyword", "")}
                for h in all_scene_hits
            ]
            sys_parts.append(
                "=== KEYWORD & PLOT-GROUNDED RESEARCH EXCERPTS (CLONE & BLEND INTO STORY TEXT) ===\n"
                "Adapt and blend the sensory details, dialogue cadence, procedural accuracy, and emotional beats from these research excerpts seamlessly into the author's voice (do NOT copy verbatim):\n\n"
                + "\n\n".join(f"[{h['title']}{(' · kw: ' + h['matched_keyword']) if h.get('matched_keyword') else ''}]\n{str(h['content'])[:500]}" for h in all_scene_hits)
            )

        haystack = "\n".join([str(meta.get("pov") or ""), str(meta.get("title") or ""), beat_txt, clean_dir, body[-2500:]])
        char_hits, rag_pending = await _collect_character_rag_hits(series_id, haystack, pov_name=str(meta.get("pov") or ""), limit_per_query=1, max_total=2)
        rag_stats["char_kept"] = len(char_hits)
        rag_stats["pending"] = len(rag_pending)
        if char_hits:
            existing_titles = {s["title"] for s in rag_sources}
            for h in char_hits:
                if h["title"] not in existing_titles:
                    rag_sources.append({
                        "title": h["title"],
                        "media_type": h.get("media_type", ""),
                        "score": round(float(h.get("score", 0.0)), 3),
                        "character": h.get("character", ""),
                    })
                    existing_titles.add(h["title"])
            sys_parts.append(
                "=== CHARACTER-GROUNDED RESEARCH EXCERPTS (pgvector RAG) ===\n"
                + "\n\n".join(f"[{h.get('character', 'Cast')} ← {h['title']}]\n{str(h['content'])[:500]}" for h in char_hits)
            )
        if rag_pending:
            sys_parts.append(
                "=== PENDING VECTOR QUERIES (FALLBACK TO CHARACTER DOSSIER GROUNDING) ===\n"
                + "\n".join(f"- [{p['character']}] {p['query']} (vectors not yet embedded; rely on local dossier directives)" for p in rag_pending)
            )

    # Hard context-budget cap for 12GB-VRAM local LLMs (default 24,000 chars ~ 6,000 tokens)
    _max_sys_chars = int(os.environ.get("GHOSTWRITE_SYS_MAX_CHARS", "24000"))
    _kept_parts: List[str] = []
    _used = 0
    for _p in sys_parts:
        _rem = _max_sys_chars - _used
        if _rem <= 200:
            break
        if len(_p) <= _rem:
            _kept_parts.append(_p)
            _used += len(_p) + 2
        else:
            _kept_parts.append(_p[:_rem].rstrip() + "\n...[trimmed for context budget]")
            _used = _max_sys_chars
            break
    sys_parts = _kept_parts

    body_exp, _ = await _expand_rag_placeholders(series_id, body)
    dir_exp, _ = await _expand_rag_placeholders(series_id, direction)
    return sys_parts, rag_sources, rag_pending, linked_reviews, body_exp, dir_exp, rag_stats


_GHOSTWRITE_AUDIT_FILE = Path(os.getenv("WORKSPACE_DIR", "/workspace")) / ".inkforge_ghostwrite_audit.jsonl"


def _record_ghostwrite_audit(entry: Dict[str, Any]) -> None:
    try:
        entry.setdefault("ts", datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
        with _GHOSTWRITE_AUDIT_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, default=str) + "\n")
    except Exception:
        pass


@app.get("/api/audit/ghostwriter")
def get_ghostwriter_audit(limit: int = 100):
    entries: List[Dict[str, Any]] = []
    if _GHOSTWRITE_AUDIT_FILE.exists():
        for line in _GHOSTWRITE_AUDIT_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not line.strip():
                continue
            try:
                entries.append(json.loads(line))
            except Exception:
                pass
    entries.reverse()
    sliced = entries[: max(1, min(limit, 500))]
    n = len(entries)
    avg_words = round(sum(int(e.get("output_words") or 0) for e in entries) / n) if n else 0
    avg_comp_toks = round(sum(int(e.get("completion_tokens") or 0) for e in entries) / n) if n else 0
    avg_rag = round(sum(len(e.get("rag_sources") or []) for e in entries) / n, 1) if n else 0.0
    zero_rag = sum(1 for e in entries if not (e.get("rag_sources") or []))
    return {
        "entries": sliced,
        "summary": {
            "total_runs": n,
            "avg_output_words": avg_words,
            "avg_completion_tokens": avg_comp_toks,
            "avg_rag_chunks": avg_rag,
            "zero_rag_runs": zero_rag,
        },
    }


@app.delete("/api/audit/ghostwriter")
def clear_ghostwriter_audit():
    if _GHOSTWRITE_AUDIT_FILE.exists():
        _GHOSTWRITE_AUDIT_FILE.unlink()
    return {"cleared": True}


_HARD_PROMPT_TAG_RE = re.compile(
    r"\[/?(?:SYSTEM_PROMPT|SYSTEM|SYS|USER_PROMPT|USER|ASSISTANT|INST|PROMPT|BEGIN|CONTINUE|END(?:\s+OF\s+(?:SEGMENT|PART|CHAPTER|SCENE|SECTION|OUTPUT|TEXT))?(?:\s*\d+)?)\s*\]"
    r"|<\|[^>]{1,40}\|>"
    r"|(?:={2,}|-{3,})\s*(?:END|START|BEGIN)(?:\s+OF\s+(?:SEGMENT|PART|CHAPTER|SCENE|SECTION))?[^=\n-]{0,30}(?:={2,}|-{3,})",
    re.IGNORECASE,
)
_INLINE_WORDCOUNT_RE = re.compile(r"\s*\(\s*~?\s*\d[\d,]*\s*(?:words?|w)\s*\)", re.IGNORECASE)
_END_OF_CH_LINE_RE = re.compile(r"^\s*(?:the\s+)?end\s+of\s+(?:chapter|segment|part|scene)\b.*$", re.IGNORECASE)
_HEADING_LINE_RE = re.compile(r"^\s*#{1,6}\s+.*$")


def _hard_clean_prose_segment(text: str, strip_all_headings: bool = True) -> str:
    """Aggressively strip leaked prompt tags, segment markers, word counts, and artificial headings."""
    if not text:
        return ""
    s = sanitize_prose(text, strip_duplicate_paras=True, strip_chapter_heading=True)
    # Remove planning/focus blocks anywhere in the segment
    s = re.sub(
        r"(?:^|\n)#{1,6}\s*(?:Scene\s+Focus|Scene\s+Beats?|Chapter\s+Outline|Beat\s+Sheet|Beat\s+Plan|Novella\s+Premise|Author\s+Note|Editorial\s+Note)\b[\s\S]*?(?=\n#{1,6}\s|\Z)",
        "\n",
        s,
        flags=re.IGNORECASE,
    )
    cleaned_lines: List[str] = []
    for line in s.replace("\r\n", "\n").splitlines():
        ls = line.strip()
        if not ls:
            cleaned_lines.append("")
            continue
        if strip_all_headings and _HEADING_LINE_RE.match(ls):
            continue
        if _END_OF_CH_LINE_RE.match(ls):
            continue
        line = _HARD_PROMPT_TAG_RE.sub("", line)
        line = _INLINE_WORDCOUNT_RE.sub("", line)
        line = line.rstrip()
        if not line.strip():
            continue
        if _END_OF_CH_LINE_RE.match(line.strip()):
            continue
        cleaned_lines.append(line)
    out = re.sub(r"\n{3,}", "\n\n", "\n".join(cleaned_lines)).strip()
    return out


@app.post("/api/ai/ghostwrite")
async def ai_ghostwrite(req: GhostwriteReq):
    """Dedicated LiteLLM Ghostwriter for writing paragraphs, full scenes, or chapter beats."""
    _assert_research_complete("Ghostwriting")
    target = safe_subpath(BOOKS_DIR, req.chapter_path)
    if not target.exists():
        raise HTTPException(404, "File not found")
    raw = target.read_text(encoding="utf-8", errors="ignore")
    meta, body = parse_frontmatter(raw)

    selected_model = req.model
    if not selected_model or selected_model == "smart":
        if req.heat_level >= 3:
            # 12GB-VRAM uncensored specialist on predator (qwen3.5-abliterated:9b)
            selected_model = "creative"
        elif req.action in {"paragraphs", "full_scene", "rewrite_ending", "rewrite_chapter"}:
            # 12GB-VRAM 100%-GPU standard prose model on predator (gemma4:latest)
            selected_model = "chat-large"
        else:
            # 12GB-VRAM 100%-GPU structured planner/reasoning on predator (qwen2.5:14b-instruct-q4_K_M)
            selected_model = "planner-deep"

    all_skills = {s["id"]: s for s in discover_skills()}
    skill_blocks = [
        f"## SKILL: {all_skills[sid]['name']}\n{all_skills[sid]['body'][:2500]}"
        for sid in req.skill_ids if sid in all_skills
    ]

    action_prompts = {
        "paragraphs": (
            "Ghostwrite the NEXT 4–6 rich, immersive paragraphs (approx. 450–700 words) continuing seamlessly from the exact last sentence of the draft. "
            "If the draft only has a heading/beat sheet so far, write the opening 4–6 paragraphs of Scene 1. "
            "Output ONLY the story prose paragraphs—no preamble, no meta-commentary."
        ),
        "full_scene": (
            "Ghostwrite a complete, vivid scene (approx. 1,000–1,400 words) following the next uncovered beat in the chapter's beat sheet. "
            "Show don't tell, sharp dialogue, authentic British West Midlands texture. Output ONLY the story prose."
        ),
        "beats": (
            "Write a crisp 5-beat Scene Beat Sheet for this chapter wrapped in an HTML comment (`<!-- Scene Beat Sheet: ... -->`) "
            "specifying setting, POV, tension turn, secrets/clues, and ending hook."
        ),
        "rewrite_ending": (
            "Rewrite and elevate the final 2–3 paragraphs of the draft with sharper sensory detail, tighter dialogue, and stronger emotional/suspense punch. "
            "Output ONLY the improved paragraphs."
        ),
        "rewrite_chapter": (
            "Re-write and expand the FULL chapter below in place. Preserve its `# Chapter` heading, any `<!-- Scene Beat Sheet: ... -->` HTML comment, "
            "POV, core plot events, and existing prose strengths, while expanding scene transitions, sensory grounding, and pacing toward "
            "novel-length depth (at least 3,200+ words with no upper cap—never shorten or summarise existing depth) and seamlessly weaving in ALL open Editor/Reader Review comments, "
            "character-grounded research nuances, reconciled plotlines, and strict British English / England & Wales procedural realism. "
            "Output ONLY the complete revised chapter Markdown—no preamble, no meta-commentary."
        ),
    }

    t_start = time.time()
    sys_parts, rag_sources, rag_pending, linked_reviews, body, direction_exp, rag_stats = await _prepare_ghostwrite_context(
        req.series_id, req.chapter_path, meta, body, req.direction, req.heat_level, req.skill_ids, req.include_research
    )
    sys_blob = "\n\n".join(sys_parts)

    # Scene-by-scene rewrite prevents output truncation and naturally expands chapters to ~3,300-3,800 words
    if req.action == "rewrite_chapter":
        heading_line, beat_comment, raw_scenes, had_explicit_breaks = _split_chapter_into_scenes(
            body, fallback_title=str(meta.get("title") or target.stem), chapter_num=meta.get("chapter_number", "")
        )

        rewritten_scenes: List[str] = []
        model_used_name = selected_model
        prev_tail = ""
        tot_prompt_toks = 0
        tot_comp_toks = 0
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(420.0, connect=15.0)) as client:
                for s_idx, scene_txt in enumerate(raw_scenes, start=1):
                    scene_prompt = (
                        f"Task: Re-write and expand Scene {s_idx} of {len(raw_scenes)} for '{meta.get('title', target.stem)}'.\n"
                        "Expand sensory grounding, dialogue subtext, and West Midlands procedural texture to at least 950–1,400+ words for this scene (never shorten or compress an already-detailed scene), "
                        "weaving in any relevant open Editor/Reader Review comments and character-grounded research nuances. "
                        "Use STRICT British English spelling and idiom. Never invent characters appearing in scenes before their canon entrance.\n"
                        "Output ONLY the rewritten scene prose—no `# Chapter` heading, no scene label, no preamble.\n"
                        + (f"Author Direction: {direction_exp}\n" if direction_exp.strip() else "")
                        + (f"\nBridge smoothly from the end of Scene {s_idx - 1}:\n{prev_tail}\n" if prev_tail else "")
                        + f"\nOriginal Scene {s_idx}:\n{scene_txt}"
                    )
                    resp = await client.post(
                        f"{LITELLM_BASE_URL}/chat/completions",
                        headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
                        json={
                            "model": selected_model,
                            "messages": [
                                {"role": "system", "content": sys_blob},
                                {"role": "user", "content": scene_prompt},
                            ],
                            "temperature": 0.75,
                        },
                    )
                    resp.raise_for_status()
                    data = resp.json()
                    usage = data.get("usage") or {}
                    tot_prompt_toks += int(usage.get("prompt_tokens") or 0)
                    tot_comp_toks += int(usage.get("completion_tokens") or 0)
                    model_used_name = data.get("model", selected_model)
                    s_out = data["choices"][0]["message"]["content"].strip()
                    s_out = sanitize_prose(s_out, strip_duplicate_paras=True, strip_chapter_heading=True)
                    bad_markers = ("the rewritten scene", "here are some key changes", "### rewritten scene", "improvements:")
                    if any(bm in s_out.lower() for bm in bad_markers) or len(s_out.split()) < 300:
                        s_out = sanitize_prose(scene_txt, strip_duplicate_paras=True, strip_chapter_heading=True)
                    rewritten_scenes.append(s_out)
                    prev_tail = s_out[-600:]
            joiner = "\n\n---\n\n" if had_explicit_breaks else "\n\n"
            header_parts = [p for p in [heading_line or f"# Chapter {meta.get('chapter_number', '')}: {meta.get('title', target.stem)}".strip(), beat_comment] if p]
            prose = ("\n\n".join(header_parts) + "\n\n" if header_parts else "") + joiner.join(rewritten_scenes)
            prose = sanitize_prose(prose, strip_duplicate_paras=True)

            # Cyclic Continuity Gate (Block 4): fast PASS / 1 targeted fix check before returning
            continuity_gate = "SKIPPED"
            try:
                async with httpx.AsyncClient(timeout=120.0) as gclient:
                    gresp = await gclient.post(
                        f"{LITELLM_BASE_URL}/chat/completions",
                        headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
                        json={
                            "model": "planner-deep",
                            "messages": [
                                {"role": "system", "content": "You are a strict Continuity Editor. Check the chapter against the active character dossiers, POV, secrets, and Ground Rules. Reply ONLY with 'PASS' if clean, or a numbered list of concrete continuity errors."},
                                {"role": "user", "content": f"CONTEXT:\n{sys_blob[:6000]}\n\nCHAPTER:\n{prose[:12000]}"},
                            ],
                            "temperature": 0.1,
                        },
                    )
                    gresp.raise_for_status()
                    gate_out = gresp.json()["choices"][0]["message"]["content"].strip()
                    if gate_out.upper().startswith("PASS"):
                        continuity_gate = "PASS"
                    else:
                        continuity_gate = "FIXED"
                        fresp = await gclient.post(
                            f"{LITELLM_BASE_URL}/chat/completions",
                            headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
                            json={
                                "model": selected_model,
                                "messages": [
                                    {"role": "system", "content": sys_blob},
                                    {"role": "user", "content": f"Fix ONLY these continuity issues without shortening prose:\n{gate_out}\n\nCHAPTER:\n{prose}"},
                                ],
                                "temperature": 0.55,
                            },
                        )
                        fresp.raise_for_status()
                        fixed = fresp.json()["choices"][0]["message"]["content"].strip()
                        if len(fixed.split()) >= max(300, int(len(prose.split()) * 0.7)):
                            prose = fixed
            except Exception:
                pass

            _upsert_chapter_summary(target.parent.parent, target.stem, str(meta.get("title") or target.stem), prose)
            _record_ghostwrite_audit({
                "series_id": req.series_id,
                "chapter_path": req.chapter_path,
                "action": req.action,
                "model_requested": selected_model,
                "model_used": model_used_name,
                "continuity_gate": continuity_gate,
                "duration_s": round(time.time() - t_start, 2),
                "sys_chars": len(sys_blob),
                "prompt_tokens": tot_prompt_toks,
                "completion_tokens": tot_comp_toks,
                "total_tokens": tot_prompt_toks + tot_comp_toks,
                "output_words": word_count(prose),
                "scenes_rewritten": len(rewritten_scenes),
                "rag_stats": rag_stats,
                "rag_sources": rag_sources,
                "rag_pending": rag_pending,
            })
            return {
                "model_used": model_used_name,
                "prose": prose,
                "lint": lint_prose(prose),
                "rag_sources": rag_sources,
                "rag_pending": rag_pending,
                "open_reviews": [r["file"] for r in linked_reviews],
                "scenes_rewritten": len(rewritten_scenes),
            }
        except Exception as e:
            raise HTTPException(502, f"LiteLLM scene-by-scene rewrite failed ({selected_model}): {e}")

    user_msg = (
        f"Task: {action_prompts.get(req.action, action_prompts['paragraphs'])}\n"
        + (f"Author Direction: {direction_exp}\n" if direction_exp.strip() else "")
        + f"\nCurrent Chapter ({meta.get('title', target.stem)}):\n{body[-9000:]}"
    )

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(420.0, connect=15.0)) as client:
            resp = await client.post(
                f"{LITELLM_BASE_URL}/chat/completions",
                headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
                json={
                    "model": selected_model,
                    "messages": [
                        {"role": "system", "content": "\n\n".join(sys_parts)},
                        {"role": "user", "content": user_msg},
                    ],
                    "temperature": 0.82 if req.action in {"paragraphs", "full_scene"} else 0.6,
                    "frequency_penalty": 0.35,
                    "presence_penalty": 0.25,
                },
            )
            resp.raise_for_status()
            data = resp.json()
            prose = _hard_clean_prose_segment(data["choices"][0]["message"]["content"].strip(), strip_all_headings=(req.action in {"paragraphs", "full_scene", "rewrite_ending"}))
            usage = data.get("usage") or {}
            model_used_name = data.get("model", selected_model)
            _record_ghostwrite_audit({
                "series_id": req.series_id,
                "chapter_path": req.chapter_path,
                "action": req.action,
                "model_requested": selected_model,
                "model_used": model_used_name,
                "duration_s": round(time.time() - t_start, 2),
                "sys_chars": len(sys_blob),
                "prompt_chars": len(user_msg),
                "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                "completion_tokens": int(usage.get("completion_tokens") or 0),
                "total_tokens": int(usage.get("total_tokens") or 0),
                "output_words": word_count(prose),
                "rag_stats": rag_stats,
                "rag_sources": rag_sources,
                "rag_pending": rag_pending,
            })
            return {
                "model_used": model_used_name,
                "prose": prose,
                "lint": lint_prose(prose),
                "rag_sources": rag_sources,
                "rag_pending": rag_pending,
                "open_reviews": [r["file"] for r in linked_reviews],
            }
    except Exception as e:
        raise HTTPException(502, f"LiteLLM ghostwrite failed ({selected_model}): {e}")


async def _execute_ensemble_rewrite(req: EnsembleRewriteReq, progress_cb: Optional[Any] = None) -> Dict[str, Any]:
    """Batch by writer model (1 VRAM load per model for all scenes) then judge/merge all scenes,
    preventing Ollama model-swap thrashing and HTTP timeouts."""
    target = safe_subpath(BOOKS_DIR, req.chapter_path)
    if not target.exists():
        raise HTTPException(404, "Chapter not found")
    raw = target.read_text(encoding="utf-8", errors="ignore")
    meta, body = parse_frontmatter(raw)

    t_ens = time.time()
    sys_parts, rag_sources, rag_pending, linked_reviews, body, direction_exp, rag_stats = await _prepare_ghostwrite_context(
        req.series_id, req.chapter_path, meta, body, req.direction, req.heat_level, req.skill_ids, req.include_research
    )
    heading_line, beat_comment, raw_scenes, had_explicit_breaks = _split_chapter_into_scenes(
        body, fallback_title=str(meta.get("title") or target.stem), chapter_num=meta.get("chapter_number", "")
    )
    writers = [m.strip() for m in req.writer_models if m and m.strip()] or ["chat-large", "prose-12b", "author-deep"]
    judge = (req.judge_model or "chat-large").strip()
    sys_blob = "\n\n".join(sys_parts)
    num_scenes = len(raw_scenes)

    # drafts_by_scene[s_idx][writer_model] = prose
    drafts_by_scene: List[Dict[str, str]] = [{} for _ in range(num_scenes)]
    errors_by_scene: List[List[str]] = [[] for _ in range(num_scenes)]

    async with httpx.AsyncClient(timeout=240.0) as client:
        # Pass 1..K: Keep ONE writer model hot in VRAM across all scenes (eliminates 3x-4x cold swaps!)
        for w_idx, w_model in enumerate(writers, start=1):
            prev_tail = ""
            for s_idx, scene_txt in enumerate(raw_scenes, start=1):
                if progress_cb:
                    progress_cb(f"Writer {w_idx}/{len(writers)} ({w_model}) · Scene {s_idx}/{num_scenes}...")
                scene_prompt = (
                    f"Task: Re-write and expand Scene {s_idx} of {num_scenes} for '{meta.get('title', target.stem)}'.\n"
                    "Expand sensory grounding, dialogue subtext, and West Midlands procedural texture to ~950-1,200 words, "
                    "weaving in all open Editor/Reader Review comments and character-grounded research nuances. "
                    "Use STRICT British English spelling and idiom. Never invent characters appearing in scenes before their canon entrance.\n"
                    "Output ONLY the rewritten scene prose—no `# Chapter` heading, no scene label, no preamble.\n"
                    + (f"Author Direction: {direction_exp}\n" if direction_exp.strip() else "")
                    + (f"\nBridge smoothly from Scene {s_idx - 1}:\n{prev_tail}\n" if prev_tail else "")
                    + f"\nOriginal Scene {s_idx}:\n{scene_txt}"
                )
                try:
                    resp = await client.post(
                        f"{LITELLM_BASE_URL}/chat/completions",
                        headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
                        json={
                            "model": w_model,
                            "messages": [
                                {"role": "system", "content": sys_blob},
                                {"role": "user", "content": scene_prompt},
                            ],
                            "temperature": 0.78,
                        },
                    )
                    resp.raise_for_status()
                    txt = resp.json()["choices"][0]["message"]["content"].strip()
                    txt = re.sub(r"^#\s+Chapter\s+\d+[^\n]*\n+", "", txt, flags=re.IGNORECASE).strip()
                    if txt:
                        drafts_by_scene[s_idx - 1][w_model] = txt
                        prev_tail = txt[-600:]
                except Exception as e:
                    errors_by_scene[s_idx - 1].append(f"{w_model}: {e}")

        # Final Pass: Keep Judge model hot in VRAM across all scenes to Compare/Contrast/Merge
        merged_scenes: List[str] = []
        compare_notes: List[Dict[str, Any]] = []
        merged_tail = ""
        for s_idx in range(1, num_scenes + 1):
            drafts_map = drafts_by_scene[s_idx - 1]
            errors = errors_by_scene[s_idx - 1]
            if not drafts_map:
                raise HTTPException(502, f"All writer models failed on Scene {s_idx}: {'; '.join(errors)}")

            drafts = list(drafts_map.items())
            variant_stats = [
                {"model": m_name, "words": lint_prose(txt)["word_count"], "score": lint_prose(txt)["quality_score"]}
                for m_name, txt in drafts
            ]
            if len(drafts) == 1:
                chosen_prose = drafts[0][1]
                rationale = f"Single surviving draft ({drafts[0][0]}); others errored: {'; '.join(errors)}"
            else:
                if progress_cb:
                    progress_cb(f"Judge ({judge}) · Comparing & Merging Scene {s_idx}/{num_scenes}...")
                drafts_block = "\n\n".join(
                    f"=== DRAFT FROM {m_name} ({lint_prose(txt)['word_count']} words) ===\n{txt}"
                    for m_name, txt in drafts
                )
                judge_prompt = (
                    f"You are InkForge's Senior Editor & Merger for Scene {s_idx} of {num_scenes} ('{meta.get('title', target.stem)}').\n"
                    "1. Briefly COMPARE & CONTRAST the drafts below (1 concise bullet per model: strongest sensory/dialogue lines vs. weaknesses/US-isms).\n"
                    "2. MERGE the single definitive British-English scene (at least 1,000+ words with no upper cap) combining the sharpest beats, UK realism, "
                    "character research accuracy, and open editor review fixes from across the drafts.\n"
                    + (f"Bridge smoothly from the end of merged Scene {s_idx - 1}:\n{merged_tail}\n" if merged_tail else "")
                    + "Format your response EXACTLY as:\n"
                    "### COMPARE\n- ...\n\n### MERGED SCENE\n<merged prose only, no chapter heading>"
                )
                try:
                    jresp = await client.post(
                        f"{LITELLM_BASE_URL}/chat/completions",
                        headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
                        json={
                            "model": judge,
                            "messages": [
                                {"role": "system", "content": sys_blob},
                                {"role": "user", "content": f"{judge_prompt}\n\n{drafts_block}"},
                            ],
                            "temperature": 0.45,
                        },
                    )
                    jresp.raise_for_status()
                    jout = jresp.json()["choices"][0]["message"]["content"].strip()
                    m_split = re.search(r"###\s*MERGED SCENE\s*\n([\s\S]+)$", jout, flags=re.IGNORECASE)
                    if m_split:
                        chosen_prose = m_split.group(1).strip()
                        c_split = re.search(r"###\s*COMPARE\s*\n([\s\S]*?)###\s*MERGED SCENE", jout, flags=re.IGNORECASE)
                        rationale = c_split.group(1).strip() if c_split else "Merged by judge."
                    else:
                        chosen_prose = jout
                        rationale = "Merged by judge (unformatted)."
                    # Reject judge output if it leaked meta-commentary or dropped too short; fall back to best clean writer draft
                    bad_markers = ("the rewritten scene", "here are some key changes", "### rewritten scene", "improvements:")
                    if any(bm in chosen_prose.lower() for bm in bad_markers) or len(chosen_prose.split()) < 350:
                        best = max(drafts, key=lambda d: lint_prose(d[1])["quality_score"])
                        chosen_prose = best[1]
                        rationale = f"Judge output contained meta-commentary/truncation; selected cleanest writer draft ({best[0]})."
                except Exception as je:
                    best = max(drafts, key=lambda d: lint_prose(d[1])["quality_score"])
                    chosen_prose = best[1]
                    rationale = f"Judge ({judge}) failed ({je}); selected best draft ({best[0]})."

            chosen_prose = re.sub(r"^#\s+Chapter\s+\d+[^\n]*\n+", "", chosen_prose, flags=re.IGNORECASE).strip()
            merged_scenes.append(chosen_prose)
            compare_notes.append({"scene": s_idx, "variants": variant_stats, "errors": errors, "compare": rationale})
            merged_tail = chosen_prose[-600:]

    joiner = "\n\n---\n\n" if had_explicit_breaks else "\n\n"
    header_parts = [p for p in [heading_line or f"# Chapter {meta.get('chapter_number', '')}: {meta.get('title', target.stem)}".strip(), beat_comment] if p]
    prose = ("\n\n".join(header_parts) + "\n\n" if header_parts else "") + joiner.join(merged_scenes)
    _record_ghostwrite_audit({
        "series_id": req.series_id,
        "chapter_path": req.chapter_path,
        "action": "ensemble_rewrite",
        "model_requested": f"{','.join(writers)} -> {judge}",
        "model_used": judge,
        "duration_s": round(time.time() - t_ens, 2),
        "sys_chars": len(sys_blob),
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "output_words": word_count(prose),
        "scenes_rewritten": len(merged_scenes),
        "rag_stats": rag_stats,
        "rag_sources": rag_sources,
        "rag_pending": rag_pending,
    })

    compare_path = ""
    if req.save_compare_report:
        b_id_match = next((p for p in Path(req.chapter_path).parts if p.startswith("book-")), "")
        rev_dir = safe_subpath(BOOKS_DIR, f"{req.series_id}/{b_id_match}/reviews" if b_id_match else f"{req.series_id}/kb/reviews")
        rev_dir.mkdir(parents=True, exist_ok=True)
        cfile = rev_dir / f"{target.stem}-ensemble-compare.md"
        cmeta = {
            "id": f"{target.stem}-ensemble-compare",
            "title": f"Multi-Model Compare & Merge: {meta.get('title', target.stem)}",
            "target_type": "chapter",
            "target_id": req.chapter_path,
            "writers": writers,
            "judge": judge,
            "status": "resolved",
        }
        cbody_lines = [f"# Multi-Model Compare & Merge: {meta.get('title', target.stem)}\n"]
        for cn in compare_notes:
            v_str = ", ".join(f"{v['model']} ({v['words']}w, {v['score']}/100)" for v in cn["variants"])
            cbody_lines.append(f"## Scene {cn['scene']} — Variants: {v_str}\n{cn['compare']}\n")
        cfile.write_text(dump_frontmatter(cmeta, "\n".join(cbody_lines)), encoding="utf-8")
        compare_path = cfile.relative_to(BOOKS_DIR).as_posix()

    return {
        "prose": prose,
        "lint": lint_prose(prose),
        "judge_model": judge,
        "writer_models": writers,
        "scenes_merged": len(merged_scenes),
        "compare_notes": compare_notes,
        "compare_report_path": compare_path,
        "rag_sources": rag_sources,
        "rag_pending": rag_pending,
        "open_reviews": [r["file"] for r in linked_reviews],
    }


@app.post("/api/ai/ensemble-rewrite")
async def ai_ensemble_rewrite(req: EnsembleRewriteReq):
    _assert_research_complete("Ensemble Ghostwriting")
    return await _execute_ensemble_rewrite(req)


@app.post("/api/ai/ensemble-job")
async def start_ensemble_job(req: EnsembleRewriteReq):
    _assert_research_complete("Ensemble Ghostwriting")
    """Run Multi-Model Ensemble Compare/Merge as an async background job (zero Cloudflare/HTTP timeout)."""
    target = safe_subpath(BOOKS_DIR, req.chapter_path)
    if not target.exists():
        raise HTTPException(404, "Chapter not found")
    job_id = str(uuid.uuid4())[:10]
    AUGMENT_JOBS[job_id] = {
        "job_id": job_id,
        "series_id": req.series_id,
        "title": f"Ensemble Merge: {target.stem}",
        "status": "running",
        "progress": f"Starting {', '.join(req.writer_models)} → {req.judge_model}...",
        "summary": "",
        "error": "",
        "created_at": datetime.utcnow().isoformat() + "Z",
    }

    async def _runner():
        job = AUGMENT_JOBS[job_id]
        try:
            res = await _execute_ensemble_rewrite(req, progress_cb=lambda msg: job.update(progress=msg))
            raw = target.read_text(encoding="utf-8", errors="ignore")
            meta, _ = parse_frontmatter(raw)
            target.write_text(dump_frontmatter(meta, res["prose"]), encoding="utf-8")
            for rev_path in res.get("open_reviews", []):
                try:
                    resolve_review_item(ResolveReviewReq(review_path=rev_path, item_match=target.stem))
                except Exception:
                    pass
            _auto_commit_series_git(req.series_id, f"Multi-model ensemble merge for {target.name}")
            job.update(
                status="done",
                progress="Ensemble Merge Complete!",
                summary=(
                    f"Merged {res['scenes_merged']} scenes ({res['lint']['word_count']} words, score {res['lint']['quality_score']}/100).\n"
                    f"Writers: {', '.join(res['writer_models'])} | Judge: {res['judge_model']}\n"
                    f"Compare report: {res.get('compare_report_path', '')}"
                ),
            )
        except Exception as e:
            job.update(status="error", progress="Failed", error=str(e), summary=f"Ensemble error: {e}")

    asyncio.create_task(_runner())
    return {"job_id": job_id, "status": "running"}


class BatchedGhostwriteReq(BaseModel):
    series_id: str = "suburban-secrets"
    chapter_path: str
    segments: int = 4
    direction: str = ""
    heat_level: int = 1
    model: Optional[str] = None
    skill_ids: List[str] = []
    include_research: bool = True


@app.post("/api/ai/ghostwrite-batched")
async def ai_ghostwrite_batched(req: BatchedGhostwriteReq):
    """Runs deep segmented/batched ghostwriting (N sequential passes), saving to disk after every segment so big models maintain depth without context exhaustion."""
    _assert_research_complete("Batched Ghostwriting")
    target = safe_subpath(BOOKS_DIR, req.chapter_path)
    if not target.exists():
        raise HTTPException(404, "Chapter not found")
    num_segments = max(2, min(req.segments, 8))
    segment_results = []
    total_added_words = 0

    for seg_idx in range(1, num_segments + 1):
        seg_dir = (
            f"Segment {seg_idx} of {num_segments} for this chapter. "
            + (f"Overall direction: {req.direction}. " if req.direction.strip() else "")
            + (
                "Open the chapter cleanly and establish atmosphere/tension." if seg_idx == 1
                else "Escalate conflict, deepen character subtext, and advance the next scene beat." if seg_idx < num_segments
                else "Bring this chapter to a sharp, memorable closing hook or cliffhanger."
            )
        )
        res = await ai_ghostwrite(
            GhostwriteReq(
                series_id=req.series_id,
                chapter_path=req.chapter_path,
                action="paragraphs",
                direction=seg_dir,
                heat_level=req.heat_level,
                model=req.model or "author-deep",
                skill_ids=req.skill_ids,
                include_research=req.include_research,
            )
        )
        # Append & persist after EVERY segment so progress is never lost
        raw = target.read_text(encoding="utf-8", errors="ignore")
        meta, body = parse_frontmatter(raw)
        new_body = (body.rstrip() + "\n\n" + res["prose"]).lstrip()
        target.write_text(dump_frontmatter(meta, new_body), encoding="utf-8")
        wc = res["lint"]["word_count"]
        total_added_words += wc
        segment_results.append({"segment": seg_idx, "words": wc, "model": res["model_used"]})

    final_raw = target.read_text(encoding="utf-8", errors="ignore")
    _, final_body = parse_frontmatter(final_raw)
    _auto_commit_series_git(req.series_id, f"Ghostwrite {req.chapter_path} ({total_added_words:,}w)")
    return {
        "segments_completed": num_segments,
        "total_added_words": total_added_words,
        "segments": segment_results,
        "body": final_body,
        "lint": lint_prose(final_body),
    }


# ---------------------------------------------------------------------------
# Site-Wide Large Input & File Upload Augmentation (Design / Augment / RAG)
# ---------------------------------------------------------------------------
def _extract_uploaded_bytes(filename: str, data: bytes) -> str:
    ext = Path(filename or "").suffix.lower()
    if ext in {".txt", ".md", ".markdown", ".json", ".yaml", ".yml", ".csv", ".html", ".htm"}:
        text = data.decode("utf-8", errors="ignore")
        if ext in {".html", ".htm"}:
            return BeautifulSoup(text, "html.parser").get_text(separator="\n")
        return text
    if ext == ".pdf":
        reader = PdfReader(io.BytesIO(data))
        return "\n\n".join(page.extract_text() or "" for page in reader.pages)
    if ext == ".docx":
        doc = DocxDocument(io.BytesIO(data))
        return "\n\n".join(p.text for p in doc.paragraphs if p.text.strip())
    if ext == ".epub":
        parts = []
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for name in sorted(zf.namelist()):
                if name.lower().endswith((".xhtml", ".html", ".htm")):
                    soup = BeautifulSoup(zf.read(name), "html.parser")
                    parts.append(soup.get_text(separator="\n"))
        return "\n\n".join(parts)
    # Fallback: attempt UTF-8 text decode
    return data.decode("utf-8", errors="ignore")


def _chunk_large_text(text: str, chunk_size: int = 1200, overlap: int = 180) -> List[str]:
    clean = " ".join(text.split())
    if not clean:
        return []
    chunks, start, n = [], 0, len(clean)
    while start < n:
        end = min(start + chunk_size, n)
        chunks.append(clean[start:end])
        if end == n:
            break
        start = max(0, end - overlap)
    return chunks


import asyncio
import uuid

AUGMENT_JOBS: Dict[str, Dict[str, Any]] = {}
ACKNOWLEDGED_MEDIA_IDS: set[int] = set()
_JOBS_STATE_FILE = Path(os.getenv("WORKSPACE_DIR", "/workspace")) / ".inkforge_jobs.json"


def _save_persisted_jobs() -> None:
    try:
        items = list(AUGMENT_JOBS.items())[-80:]
        payload = {
            "studio_jobs": dict(items),
            "acknowledged_media_ids": sorted(list(ACKNOWLEDGED_MEDIA_IDS))[-500:],
        }
        _JOBS_STATE_FILE.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    except Exception:
        pass


def _load_persisted_jobs() -> None:
    try:
        if not _JOBS_STATE_FILE.exists():
            return
        data = json.loads(_JOBS_STATE_FILE.read_text(encoding="utf-8", errors="ignore"))
        for jid, j in (data.get("studio_jobs") or {}).items():
            if isinstance(j, dict):
                if j.get("status") == "running":
                    j["status"] = "interrupted"
                    j["progress"] = "Interrupted by server/Docker restart"
                    j["acknowledged"] = False
                j.setdefault("acknowledged", False)
                AUGMENT_JOBS[jid] = j
        for mid in (data.get("acknowledged_media_ids") or []):
            try:
                ACKNOWLEDGED_MEDIA_IDS.add(int(mid))
            except Exception:
                pass
    except Exception:
        pass


_load_persisted_jobs()


def _is_placeholder_val(v: Any) -> bool:
    s = str(v or "").strip().lower()
    if not s:
        return True
    bad_prefixes = (
        "not explicitly",
        "not specified",
        "not mentioned",
        "not detailed",
        "unknown",
        "n/a",
        "none",
        "no information",
        "unspecified",
    )
    return any(s.startswith(p) or s == p for p in bad_prefixes)


def _is_primary_bio_subject(char_name: str, upload_title: str, upload_body: str) -> bool:
    """Detect when an upload is a dedicated biography/autobiography of this specific character."""
    if len(upload_body.strip()) < 400:
        return False
    tl = upload_title.lower()
    cn = char_name.lower().strip()
    if not cn:
        return False
    if cn in tl:
        return True
    # Match first+last name tokens (e.g. 'Arthur "Artie" Pendelton' vs 'Arthur Pendelton')
    tokens = [t.strip('"').strip("'") for t in cn.split() if len(t.strip('"').strip("'")) >= 4]
    return len(tokens) >= 2 and all(tok in tl for tok in tokens[:2])


def _merge_or_create_entity(f: Path, new_meta: Dict[str, Any], new_body: str, title_label: str) -> str:
    f.parent.mkdir(parents=True, exist_ok=True)
    clean_new_meta = {k: v for k, v in new_meta.items() if not _is_placeholder_val(v) or k == "id"}
    if not f.exists():
        f.write_text(dump_frontmatter(clean_new_meta, new_body), encoding="utf-8")
        return "created"
    old_meta, old_body = parse_frontmatter(f.read_text(encoding="utf-8", errors="ignore"))
    merged_meta = dict(old_meta)
    for k, v in clean_new_meta.items():
        if _is_placeholder_val(v):
            continue
        if not merged_meta.get(k) or _is_placeholder_val(merged_meta.get(k)):
            merged_meta[k] = v
        elif k in {"public_face", "secret_life", "voice", "arc", "atmosphere", "secrets_here", "public_bond", "secret_dynamic", "power_balance", "characters", "locations", "first_appears", "payoff", "blurb"} and str(v).lower() not in str(merged_meta[k]).lower():
            merged_meta[k] = f"{merged_meta[k]}\n\n{v}"
    merged_body = old_body.rstrip()
    if new_body.strip() and new_body.strip()[:120].lower() not in old_body.lower():
        merged_body = f"{merged_body}\n\n## Augmented ({title_label})\n{new_body.strip()}"
    f.write_text(dump_frontmatter(merged_meta, merged_body), encoding="utf-8")
    return "enriched"


async def _llm_json_array(client: httpx.AsyncClient, model: str, system_prompt: str, user_prompt: str) -> List[Dict[str, Any]]:
    r = await client.post(
        f"{LITELLM_BASE_URL}/chat/completions",
        headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
        json={
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.5,
        },
    )
    r.raise_for_status()
    raw = r.json()["choices"][0]["message"]["content"].strip()
    start, end = raw.find("["), raw.rfind("]")
    if start == -1 or end == -1:
        return []
    try:
        arr = json.loads(raw[start : end + 1])
        return arr if isinstance(arr, list) else []
    except Exception:
        return []


async def _llm_json_object(client: httpx.AsyncClient, model: str, system_prompt: str, user_prompt: str) -> Dict[str, Any]:
    r = await client.post(
        f"{LITELLM_BASE_URL}/chat/completions",
        headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
        json={
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.4,
        },
    )
    r.raise_for_status()
    raw = r.json()["choices"][0]["message"]["content"].strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end == -1:
        return {}
    try:
        obj = json.loads(raw[start : end + 1])
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


async def _apply_dynamic_book_chapter_ops(
    client: httpx.AsyncClient,
    series_id: str,
    title: str,
    user_mat: str,
    effective_model: str,
    slug: str,
    job: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Fully dynamic Book & Chapter restructuring from any uploaded file.
    Nothing is fixed: uploads can ADD, CHANGE (rename, renumber, rewrite outline/beats/prose, POV, heat),
    MOVE chapters between books, or DELETE any Book or Chapter.
    All deletions are snapshotted into kb/.trash/ and recorded in provenance so Unpick can restore them.
    """
    s_dir = safe_subpath(BOOKS_DIR, series_id)
    live_manifest = _build_live_structure_manifest(series_id, max_chars=5500)
    ground_rules = _load_ground_rules(s_dir, limit=1800)

    sys_prompt = (
        "You are InkForge's Dynamic Series & Manuscript Architect. NOTHING in this series is fixed—every book and chapter is dynamic.\n"
        "Inspect the LIVE CURRENT BOOKS & CHAPTERS manifest below and the AUTHOR'S UPLOADED FILE.\n"
        "Determine every Book and Chapter operation warranted by the upload: ADD, CHANGE (rename, renumber, update blurb/outline/beats/POV/heat/prose), "
        "MOVE (move a chapter to another book), or DELETE.\n"
        "IMPORTANT — MASTER SERIES BIBLE / FULL LINEUP REGENERATION:\n"
        "- If the upload is a Master Series Bible, Narrative Architecture, or explicitly defines a new/authoritative multi-book lineup (e.g. Books 1–5) "
        "that supersedes the current books, you MUST align the live books to the upload:\n"
        "  * Emit `delete` ops for old books that are no longer in the lineup (all deletions are safely archived to kb/.trash/).\n"
        "  * Emit `change` (with `replace_outline: true`, updated `title`, `blurb`, `outline`) or `add` ops for every book in the new lineup.\n"
        "- NEVER dump Act headings or summaries from Book 2, 3, 4, or 5 into Book 1's `chapter_ops`! Every `chapter_ops` item MUST specify the exact `book_number` (or `book_id`) it belongs to.\n"
        "- For incremental uploads (character dossiers, scene notes) that do NOT define a new series lineup, only delete a book or chapter if explicitly requested.\n"
        "Return ONLY a valid JSON object (no markdown fences, no commentary) with this exact schema:\n"
        "{\n"
        '  "book_ops": [\n'
        '    {"action":"add|change|delete","book_id":"","book_number":1,"new_book_number":null,"title":"","blurb":"","outline":"","replace_outline":false}\n'
        "  ],\n"
        '  "chapter_ops": [\n'
        '    {"action":"add|change|delete|move","book_id":"","book_number":1,"target_book_id":"","target_book_number":null,"chapter_number":1,"new_chapter_number":null,"title":"","pov":"","tone":"","heat_level":1,"beats":"","content":"","replace_body":false}\n'
        "  ]\n"
        "}\n"
        "Rules:\n"
        "- Match existing books by book_id or book_number; match existing chapters by chapter_number or title.\n"
        "- For `replace_outline: true` or `replace_body: true`, set true when the upload provides a replacement/rewrite; false when adding/augmenting.\n"
        "- If the upload does NOT mention changing books or chapters, return empty arrays.\n\n"
        + (f"=== MANDATORY GROUND RULES ===\n{ground_rules}\n\n" if ground_rules else "")
        + f"=== LIVE CURRENT BOOKS & CHAPTERS ({series_id}) ===\n{live_manifest}"
    )

    if job is not None:
        job["progress"] = f"Analysing dynamic Book & Chapter add/change/move/delete ops ({effective_model})..."

    ops = await _llm_json_object(client, effective_model, sys_prompt, user_mat)
    book_ops = ops.get("book_ops") if isinstance(ops.get("book_ops"), list) else []
    chapter_ops = ops.get("chapter_ops") if isinstance(ops.get("chapter_ops"), list) else []

    created_files: List[str] = []
    enriched_files: List[str] = []
    deleted_backups: List[Dict[str, Any]] = []
    changelog_entries: List[str] = []
    affected_books_for_renumber: set[str] = set()

    def _book_lookup() -> Tuple[Dict[int, Path], Dict[str, Path]]:
        by_num: Dict[int, Path] = {}
        by_id: Dict[str, Path] = {}
        for bnum, b_dir, _ in _sorted_book_dirs(s_dir):
            by_num[bnum] = b_dir
            by_id[b_dir.name] = b_dir
        return by_num, by_id

    def _find_book(op: Dict[str, Any], id_key: str = "book_id", num_key: str = "book_number") -> Optional[Path]:
        by_num, by_id = _book_lookup()
        bid = str(op.get(id_key) or "").strip()
        if bid and bid in by_id:
            return by_id[bid]
        bnum = op.get(num_key)
        if bnum is not None and str(bnum).isdigit() and int(bnum) in by_num:
            return by_num[int(bnum)]
        # Fuzzy match by title
        t_wanted = str(op.get("title") or "").strip().lower()
        if t_wanted:
            for _, b_dir, bmeta in _sorted_book_dirs(s_dir):
                if str(bmeta.get("title") or "").strip().lower() == t_wanted:
                    return b_dir
        return None

    # 1. Execute BOOK operations (add / change / delete)
    b_counts = {"added": 0, "changed": 0, "deleted": 0}
    for op in book_ops:
        if not isinstance(op, dict):
            continue
        act = str(op.get("action") or "change").strip().lower()
        existing_dir = _find_book(op)

        if act == "delete":
            if existing_dir and existing_dir.exists():
                bkp = _archive_to_trash(s_dir, existing_dir, reason=f"upload-{slug}-del-book")
                rel = existing_dir.relative_to(s_dir).as_posix()
                shutil.rmtree(existing_dir)
                deleted_backups.append({"original_rel": rel, "backup_rel": bkp, "is_dir": True})
                b_counts["deleted"] += 1
                changelog_entries.append(f"Deleted book `{rel}` via upload '{title}' (backup: `{bkp}`)")
            continue

        if act == "add" or existing_dir is None:
            by_num, _ = _book_lookup()
            bnum = int(op.get("new_book_number") or op.get("book_number") or (max(by_num.keys(), default=0) + 1))
            btitle = str(op.get("title") or f"Book {bnum}").strip()
            bid = f"book-{bnum}-{_slugify(btitle, 45)}"
            b_dir = safe_subpath(s_dir, bid)
            (b_dir / "chapters").mkdir(parents=True, exist_ok=True)
            meta = {
                "book_id": bid,
                "series_id": series_id,
                "book_number": bnum,
                "title": btitle,
                "target_words": 85000,
                "status": "draft",
                "published": False,
                "adult_content": True,
                "blurb": str(op.get("blurb") or ""),
            }
            outline_body = str(op.get("outline") or f"# Book {bnum}: {btitle}\n").strip()
            out_f = b_dir / "outline.md"
            out_f.write_text(dump_frontmatter(meta, outline_body), encoding="utf-8")
            _scaffold_book_reviews(series_id, bid)
            created_files.append(out_f.relative_to(s_dir).as_posix())
            b_counts["added"] += 1
            changelog_entries.append(f"Added Book {bnum} `{bid}` (\"{btitle}\") via upload '{title}'")
        else:
            out_f = existing_dir / "outline.md"
            meta, body = parse_frontmatter(out_f.read_text(encoding="utf-8", errors="ignore"))
            old_dir_name = existing_dir.name
            if op.get("new_book_number") is not None and str(op.get("new_book_number")).isdigit():
                meta["book_number"] = int(op["new_book_number"])
            if op.get("title"):
                meta["title"] = str(op["title"]).strip()
            if op.get("blurb"):
                meta["blurb"] = str(op["blurb"]).strip()
            outline_add = str(op.get("outline") or "").strip()
            if outline_add:
                if op.get("replace_outline"):
                    body = outline_add
                else:
                    body = body.rstrip() + f"\n\n## Augmented ({title})\n{outline_add}\n"
            # Rename book folder and book_id if title or book_number changed
            target_bnum = int(meta.get("book_number") or 1)
            target_title = str(meta.get("title") or f"Book {target_bnum}").strip()
            desired_bid = f"book-{target_bnum}-{_slugify(target_title, 45)}"
            target_dir = existing_dir
            if desired_bid != existing_dir.name:
                cand_dir = safe_subpath(s_dir, desired_bid)
                if not cand_dir.exists():
                    existing_dir.rename(cand_dir)
                    target_dir = cand_dir
                    out_f = target_dir / "outline.md"
                    meta["book_id"] = desired_bid
            out_f.write_text(dump_frontmatter(meta, body), encoding="utf-8")
            enriched_files.append(out_f.relative_to(s_dir).as_posix())
            b_counts["changed"] += 1
            if target_dir.name != old_dir_name:
                changelog_entries.append(
                    f"Renamed & Updated Book `{old_dir_name}` -> `{target_dir.name}` (\"{meta.get('title')}\") via upload '{title}'"
                )
            else:
                changelog_entries.append(f"Updated Book `{target_dir.name}` (\"{meta.get('title')}\") via upload '{title}'")

    # 2. Execute CHAPTER operations (add / change / move / delete)
    c_counts = {"added": 0, "changed": 0, "moved": 0, "deleted": 0}

    def _find_chapter(b_dir: Path, op: Dict[str, Any]) -> Optional[Path]:
        cnum = op.get("chapter_number")
        t_wanted = str(op.get("title") or "").strip().lower()
        chs = _sorted_chapter_files(b_dir)
        if cnum is not None and str(cnum).isdigit():
            for num, fp, _ in chs:
                if num == int(cnum):
                    return fp
        if t_wanted:
            for _, fp, cm in chs:
                if str(cm.get("title") or "").strip().lower() == t_wanted:
                    return fp
        return None

    for op in chapter_ops:
        if not isinstance(op, dict):
            continue
        act = str(op.get("action") or "change").strip().lower()
        b_dir = _find_book(op)
        if b_dir is None:
            # Never silently dump a chapter targeting a specific missing book_number into Book 1
            req_bnum = op.get("book_number")
            req_bid = str(op.get("book_id") or "").strip()
            if req_bnum is not None or req_bid:
                continue
            all_b = _sorted_book_dirs(s_dir)
            if not all_b:
                continue
            b_dir = all_b[0][1]

        ch_dir = b_dir / "chapters"
        ch_dir.mkdir(parents=True, exist_ok=True)
        existing_ch = _find_chapter(b_dir, op)

        if act == "delete":
            if existing_ch and existing_ch.exists():
                bkp = _archive_to_trash(s_dir, existing_ch, reason=f"upload-{slug}-del-ch")
                rel = existing_ch.relative_to(s_dir).as_posix()
                existing_ch.unlink()
                deleted_backups.append({"original_rel": rel, "backup_rel": bkp, "is_dir": False})
                affected_books_for_renumber.add(b_dir.name)
                c_counts["deleted"] += 1
                changelog_entries.append(f"Deleted chapter `{rel}` via upload '{title}' (backup: `{bkp}`)")
            continue

        if act == "move" and existing_ch and existing_ch.exists():
            dest_book = _find_book(op, id_key="target_book_id", num_key="target_book_number")
            if dest_book and dest_book != b_dir:
                dest_ch_dir = dest_book / "chapters"
                dest_ch_dir.mkdir(parents=True, exist_ok=True)
                cm, cbody = parse_frontmatter(existing_ch.read_text(encoding="utf-8", errors="ignore"))
                new_num = int(op.get("new_chapter_number") or (len(_sorted_chapter_files(dest_book)) + 1))
                cm["chapter_number"] = new_num
                if op.get("title"):
                    cm["title"] = str(op["title"]).strip()
                ctitle = str(cm.get("title") or existing_ch.stem)
                cbody = _update_chapter_heading(cbody, new_num, ctitle)
                dest_fp = dest_ch_dir / f"{new_num:02d}-{_slugify(ctitle, 50)}.md"
                if dest_fp.exists():
                    dest_fp = dest_ch_dir / f"{new_num:02d}-{_slugify(ctitle, 42)}-{uuid.uuid4().hex[:4]}.md"
                dest_fp.write_text(dump_frontmatter(cm, cbody), encoding="utf-8")
                old_rel = existing_ch.relative_to(s_dir).as_posix()
                existing_ch.unlink()
                affected_books_for_renumber.add(b_dir.name)
                affected_books_for_renumber.add(dest_book.name)
                enriched_files.append(dest_fp.relative_to(s_dir).as_posix())
                c_counts["moved"] += 1
                changelog_entries.append(f"Moved chapter `{old_rel}` -> `{dest_fp.relative_to(s_dir).as_posix()}` via upload '{title}'")
            continue

        if act == "add" or existing_ch is None:
            existing_chs = _sorted_chapter_files(b_dir)
            cnum = int(op.get("new_chapter_number") or op.get("chapter_number") or (max((n for n, _, _ in existing_chs), default=0) + 1))
            ctitle = str(op.get("title") or f"Chapter {cnum}").strip()
            cm = {
                "chapter_number": cnum,
                "title": ctitle,
                "pov": str(op.get("pov") or "Gemma Lewis"),
                "tone": str(op.get("tone") or "Domestic Dark Comedy / Suburban Noir"),
                "heat_level": int(op.get("heat_level") if op.get("heat_level") is not None else 1),
                "status": "draft",
                "published": False,
                "active_secrets": [],
            }
            beats = str(op.get("beats") or "").strip()
            content = str(op.get("content") or "").strip()
            parts = [f"# Chapter {cnum}: {ctitle}"]
            if beats:
                parts.append(f"<!-- Scene Beat Sheet:\n{beats}\n-->")
            if content:
                parts.append(content)
            fname = f"{cnum:02d}-{_slugify(ctitle, 50)}.md"
            fp = ch_dir / fname
            if fp.exists():
                fp = ch_dir / f"{cnum:02d}-{_slugify(ctitle, 42)}-{uuid.uuid4().hex[:4]}.md"
            fp.write_text(dump_frontmatter(cm, "\n\n".join(parts) + "\n"), encoding="utf-8")
            created_files.append(fp.relative_to(s_dir).as_posix())
            affected_books_for_renumber.add(b_dir.name)
            c_counts["added"] += 1
            changelog_entries.append(f"Added chapter `{fp.relative_to(s_dir).as_posix()}` (\"{ctitle}\") via upload '{title}'")
        else:
            cm, cbody = parse_frontmatter(existing_ch.read_text(encoding="utf-8", errors="ignore"))
            if op.get("new_chapter_number") is not None and str(op.get("new_chapter_number")).isdigit():
                cm["chapter_number"] = int(op["new_chapter_number"])
                affected_books_for_renumber.add(b_dir.name)
            if op.get("title"):
                cm["title"] = str(op["title"]).strip()
            if op.get("pov"):
                cm["pov"] = str(op["pov"]).strip()
            if op.get("tone"):
                cm["tone"] = str(op["tone"]).strip()
            if op.get("heat_level") is not None:
                try:
                    cm["heat_level"] = int(op["heat_level"])
                except Exception:
                    pass
            beats = str(op.get("beats") or "").strip()
            content = str(op.get("content") or "").strip()
            if op.get("replace_body") and (content or beats):
                cnum = int(cm.get("chapter_number") or 1)
                ctitle = str(cm.get("title") or existing_ch.stem)
                parts = [f"# Chapter {cnum}: {ctitle}"]
                if beats:
                    parts.append(f"<!-- Scene Beat Sheet:\n{beats}\n-->")
                if content:
                    parts.append(content)
                cbody = "\n\n".join(parts) + "\n"
            else:
                if beats:
                    cbody = cbody.rstrip() + f"\n\n<!-- Scene Beat Sheet ({title}):\n{beats}\n-->\n"
                if content:
                    cbody = cbody.rstrip() + f"\n\n## Augmented ({title})\n{content}\n"
            cnum = int(cm.get("chapter_number") or 1)
            ctitle = str(cm.get("title") or existing_ch.stem)
            cbody = _update_chapter_heading(cbody, cnum, ctitle)
            existing_ch.write_text(dump_frontmatter(cm, cbody), encoding="utf-8")
            enriched_files.append(existing_ch.relative_to(s_dir).as_posix())
            c_counts["changed"] += 1
            changelog_entries.append(f"Updated chapter `{existing_ch.relative_to(s_dir).as_posix()}` (\"{ctitle}\") via upload '{title}'")

    # Cleanly renumber any books where chapters were deleted, moved, inserted, or reordered
    for bname in sorted(affected_books_for_renumber):
        bd = s_dir / bname
        if bd.exists():
            _renumber_book_chapters(bd)

    _append_structure_changelog(series_id, f"Upload: {title}", changelog_entries)
    _record_upload_provenance(
        series_id,
        slug,
        title,
        created_files,
        enriched_files,
        deleted_backups=deleted_backups,
    )
    return {
        "books": b_counts,
        "chapters": c_counts,
        "changelog": changelog_entries,
        "created_files": created_files,
        "enriched_files": enriched_files,
        "deleted_backups": deleted_backups,
    }


async def _run_books_chapters_upload_job(
    job_id: str,
    series_id: str,
    title: str,
    instruction: str,
    combined: str,
    effective_model: str,
    slug: str,
):
    job = AUGMENT_JOBS[job_id]
    try:
        user_mat = (f"Author Goal: {instruction}\n\n" if instruction else "") + f"=== UPLOADED MATERIAL ({title}) ===\n{combined[:22000]}"
        async with httpx.AsyncClient(timeout=httpx.Timeout(420.0, connect=15.0)) as client:
            res = await _apply_dynamic_book_chapter_ops(client, series_id, title, user_mat, effective_model, slug, job=job)
        bc, cc = res["books"], res["chapters"]
        lines = [
            f"Books: +{bc['added']} added, ~{bc['changed']} changed, -{bc['deleted']} deleted",
            f"Chapters: +{cc['added']} added, ~{cc['changed']} changed, ⇄{cc['moved']} moved, -{cc['deleted']} deleted",
        ] + res["changelog"][:20]
        job.update(
            status="done",
            progress="Books & Chapters Updated!",
            summary="Dynamic Book & Chapter restructuring complete:\n- " + "\n- ".join(lines),
        )
    except Exception as e:
        job.update(status="error", progress="Failed", error=str(e), summary=f"Error: {e}")


async def _run_augment_job(
    job_id: str,
    series_id: str,
    book_id: str,
    mode: str,
    title: str,
    instruction: str,
    combined: str,
    file_names: List[str],
    effective_model: str,
):
    job = AUGMENT_JOBS[job_id]
    try:
        total_words = word_count(combined)
        slug = "".join(c if c.isalnum() or c == "-" else "-" for c in (title or "upload").lower()).strip("-")[:60] or "upload"

        if mode == "save_research":
            out_f = safe_subpath(BOOKS_DIR, f"{series_id}/kb/research/{slug}.md")
            out_f.parent.mkdir(parents=True, exist_ok=True)
            out_f.write_text(f"# {title}\n\n{combined}\n", encoding="utf-8")
            job.update(status="done", progress="Saved!", summary=f"Saved {total_words:,} words to {out_f.relative_to(BOOKS_DIR).as_posix()}")
            return

        if mode == "index_rag":
            chunks = _chunk_large_text(combined)
            job["progress"] = f"Embedding {len(chunks)} chunks into pgvector..."
            src_key = f"upload:{series_id}:{slug}"
            with get_conn() as conn:
                row = conn.execute(
                    """
                    INSERT INTO media_items (series_id, source_path, media_type, title, status, transcript_preview, full_text, chunk_count)
                    VALUES (%s, %s, 'upload', %s, 'ready', %s, %s, %s)
                    ON CONFLICT (source_path) DO UPDATE
                    SET title = EXCLUDED.title, status = 'ready', transcript_preview = EXCLUDED.transcript_preview,
                        full_text = EXCLUDED.full_text, chunk_count = EXCLUDED.chunk_count, updated_at = NOW()
                    RETURNING id
                    """,
                    (series_id, src_key, title, combined[:800], combined[:250000], len(chunks)),
                ).fetchone()
                item_id = row[0]
                conn.execute("DELETE FROM research_chunks WHERE media_item_id = %s", (item_id,))
                embedded = 0
                for idx, ch in enumerate(chunks):
                    emb = await _embed_query(ch)
                    if emb is not None:
                        embedded += 1
                    conn.execute(
                        "INSERT INTO research_chunks (media_item_id, series_id, chunk_index, content, embedding) VALUES (%s, %s, %s, %s, %s)",
                        (item_id, series_id, idx, ch, emb),
                    )
                    if (idx + 1) % 10 == 0:
                        job["progress"] = f"Embedded {idx+1}/{len(chunks)} chunks..."
            _record_upload_provenance(series_id, job.get("slug") or slug, title, [], [], rag_key=src_key)
            job.update(status="done", progress="Indexed!", summary=f"Indexed {total_words:,} words into {len(chunks)} chunks ({embedded} pgvector embeddings).")
            return

        # Batch-condense huge inputs (>16,000 chars) cleanly
        working_material = combined
        if len(combined) > 16000:
            segments = _chunk_large_text(combined, chunk_size=11000, overlap=250)[:10]
            digests = []
            async with httpx.AsyncClient(timeout=httpx.Timeout(420.0, connect=15.0)) as client:
                for idx, seg in enumerate(segments, start=1):
                    job["progress"] = f"Distilling large input batch {idx}/{len(segments)} with {effective_model}..."
                    r = await client.post(
                        f"{LITELLM_BASE_URL}/chat/completions",
                        headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
                        json={
                            "model": effective_model,
                            "messages": [
                                {"role": "system", "content": "Distill this author design material into dense bullet points preserving EVERY character, location, sub-location, secret, relationship, plot twist, book arc, and stylistic detail."},
                                {"role": "user", "content": f"Part {idx}/{len(segments)}:\n{seg}"},
                            ],
                            "temperature": 0.3,
                        },
                    )
                    r.raise_for_status()
                    digests.append(r.json()["choices"][0]["message"]["content"])
            working_material = "\n\n".join(digests)

        if mode == "augment_book":
            target_book = book_id
            if not target_book:
                s_dir = safe_subpath(BOOKS_DIR, series_id)
                b_dirs = sorted([d.name for d in s_dir.iterdir() if d.is_dir() and d.name != "kb" and (d / "outline.md").exists()])
                if not b_dirs:
                    raise RuntimeError("No book found in this series. Create a book first or use 'Design / Augment Series'.")
                target_book = b_dirs[0]
            job["progress"] = f"Augmenting Book outline ({target_book})..."
            await ai_seed_book_outline(
                SeedBookOutlineReq(
                    series_id=series_id,
                    book_id=target_book,
                    direction=(instruction or "Integrate all uploaded design material into an expanded Act I / II / III book outline.") + f"\n\n=== UPLOADED MATERIAL ({title}) ===\n{working_material[:16000]}",
                    model=effective_model,
                )
            )
            job.update(status="done", progress="Done!", summary=f"Augmented Book outline ({target_book}) from {total_words:,} words.")
            return

        # 6-Pass Deep Ontology Batch Processor (each layer gets its own dedicated LiteLLM call & writes immediately to disk!)
        s_dir = safe_subpath(BOOKS_DIR, series_id)
        existing_ctx = _load_series_context(series_id)[:5000]
        user_mat = (f"Author Goal: {instruction}\n\n" if instruction else "") + f"=== UPLOADED DESIGN MATERIAL ({title}) ===\n{working_material[:16000]}"

        # Save raw uploaded material to kb/research/ immediately
        raw_ref = safe_subpath(BOOKS_DIR, f"{series_id}/kb/research/{slug}.md")
        raw_ref.parent.mkdir(parents=True, exist_ok=True)
        raw_ref.write_text(f"# {title}\n\n{combined}\n", encoding="utf-8")

        report = [f"Archived raw input -> kb/research/{slug}.md ({total_words:,} words)"]

        async with httpx.AsyncClient(timeout=httpx.Timeout(420.0, connect=15.0)) as client:
            # PASS 1/6: Series Bible & Themes
            is_master_replace = any(
                kw in f"{title} {instruction}".lower()
                for kw in ("master edition", "master bible", "regenerate", "replace", "rewrite", "reset", "series bible")
            )
            job["progress"] = f"Pass 1/6: {'Rebuilding' if is_master_replace else 'Augmenting'} Series Bible & Themes ({effective_model})..."
            try:
                p1_sys = (
                    "You are InkForge's series architect. Synthesise a clean, complete, authoritative series-bible.md body "
                    "from the uploaded Master Series Bible, preserving all themes, character dossiers, book arcs, tone rules, and world rules. "
                    "Do NOT add '## Augmented' headers."
                    if is_master_replace
                    else "You are InkForge's series architect. Extract new overarching themes, tone rules, series-level twists, and world rules from the uploaded material as crisp Markdown ready to append to series-bible.md.\n\n" + existing_ctx
                )
                r1 = await client.post(
                    f"{LITELLM_BASE_URL}/chat/completions",
                    headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
                    json={
                        "model": effective_model,
                        "messages": [
                            {"role": "system", "content": p1_sys},
                            {"role": "user", "content": user_mat},
                        ],
                        "temperature": 0.4,
                    },
                )
                r1.raise_for_status()
                bible_add = r1.json()["choices"][0]["message"]["content"].strip()
                if bible_add:
                    bp = s_dir / "series-bible.md"
                    bm, bb = parse_frontmatter(bp.read_text(encoding="utf-8", errors="ignore")) if bp.exists() else ({"series_id": series_id, "title": series_id}, "")
                    if is_master_replace:
                        if bp.exists():
                            _archive_to_trash(s_dir, bp, reason=f"upload-{slug}-replace-bible")
                        bp.write_text(dump_frontmatter(bm, bible_add), encoding="utf-8")
                        report.append("Pass 1/6 · Series Bible: rebuilt from master upload")
                    else:
                        bp.write_text(dump_frontmatter(bm, bb.rstrip() + f"\n\n## Augmented ({title})\n{bible_add}"), encoding="utf-8")
                        report.append("Pass 1/6 · Series Bible: enriched")
            except Exception as e:
                report.append(f"Pass 1/6 · Series Bible: skipped ({e})")

            # PASS 2/6: Characters
            job["progress"] = f"Pass 2/6: Deep-augmenting Characters ({effective_model})..."
            chars = await _llm_json_array(
                client,
                effective_model,
                "Extract ALL new AND enriched existing characters from the uploaded material. Use exact existing character names when enriching existing cast. "
                "NEVER join two people into one character (e.g. ALWAYS output Dev Patel and Sunita Patel as TWO separate entries). "
                "Format `name` as `Surname, First` (put titles like Dr./DI/Nurse and nicknames like Artie inside `role` or `backstory`, NOT the key). "
                "NEVER output placeholder text like 'Not specified' or 'Not explicitly detailed'—leave unknown fields empty \"\". "
                "RICHLY ELABORATE EVERY STRUCTURED FIELD (multi-sentence / multi-paragraph concrete detail, NOT 1-line blurbs): "
                "`public_face` (physicality, height, daytime uniform/wardrobe, accessories, social facade), "
                "`secret_life` (psychological drives, private/nocturnal identity, evening style/fragrance, romantic/erotic desires & past lovers), "
                "`voice` (speech cadence, accent, signature quotes, mannerisms, musical soundtrack/tastes), "
                "`arc` (book-by-book or stage-by-stage evolution & goals), "
                "`backstory` (exhaustive concrete history: dates, birthplaces, employment, family, relationships). "
                'Return ONLY a JSON array: [{"name":"","age":"","role":"","public_face":"","secret_life":"","voice":"","arc":"","backstory":""}]\n\n' + existing_ctx,
                user_mat,
            )
            c_new, c_enr = 0, 0
            for c in chars:
                if not isinstance(c, dict) or not c.get("name"):
                    continue
                if "&" in str(c["name"]) or " and " in str(c["name"]).lower():
                    continue
                cid = _canonical_character_slug(c["name"])
                meta = {k: str(c.get(k) or "") for k in ["name", "age", "role", "public_face", "secret_life", "voice", "arc"]}
                meta["id"] = cid
                # If this upload is a dedicated biography/autobiography of this character, preserve the FULL unabridged text losslessly!
                rich_body = combined.strip() if _is_primary_bio_subject(c["name"], title, combined) else str(c.get("backstory") or "")
                st = _merge_or_create_entity(s_dir / "kb/characters" / f"{cid}.md", meta, rich_body, title)
                if st == "created": c_new += 1
                else: c_enr += 1
            report.append(f"Pass 2/6 · Characters: {c_new} created, {c_enr} enriched")

            # PASS 3/6: Nested Locations
            job["progress"] = f"Pass 3/6: Deep-augmenting Nested Locations ({effective_model})..."
            locs = await _llm_json_array(
                client,
                effective_model,
                "Extract ALL new AND enriched existing locations (including nested locations inside locations using parent_id slug). "
                "Every location MUST be visually concrete enough for an AI image generator to render: include `where_it_is` (location & surroundings), `appearance` (architectural era, exterior/interior look, materials, colours, focal props), `lighting_kelvin`, and `atmosphere` (pure physical sensory texture, no forced plot hooks). Keep story links in `secrets_here`. "
                'Return ONLY a JSON array: [{"id":"slug","name":"","parent_id":"","location_type":"Suburb/Building/Room","lighting_kelvin":"","where_it_is":"","appearance":"","atmosphere":"","secrets_here":"","notes":""}]\n\n' + existing_ctx,
                user_mat,
            )
            l_new, l_enr = 0, 0
            for l in locs:
                if not isinstance(l, dict) or not (l.get("name") or l.get("id")):
                    continue
                lid = slugify(l.get("id") or l.get("name"))
                meta = {"id": lid, "name": str(l.get("name") or lid), "parent_id": slugify(l["parent_id"]) if l.get("parent_id") else "", "location_type": str(l.get("location_type") or "Place"), "atmosphere": str(l.get("atmosphere") or ""), "secrets_here": str(l.get("secrets_here") or "")}
                loc_fp = _resolve_location_path(s_dir / "kb/locations", lid, meta["parent_id"])
                st = _merge_or_create_entity(loc_fp, meta, str(l.get("notes") or ""), title)
                if st == "created": l_new += 1
                else: l_enr += 1
            report.append(f"Pass 3/6 · Nested Locations: {l_new} created, {l_enr} enriched")

            # PASS 4/6: Relationships & History
            job["progress"] = f"Pass 4/6: Deep-augmenting Relationships & History ({effective_model})..."
            rels = await _llm_json_array(
                client,
                effective_model,
                "Extract ALL new AND enriched character relationships, hidden dynamics, power shifts, and shared histories. "
                'Return ONLY a JSON array: [{"character_a":"","character_b":"","public_bond":"","secret_dynamic":"","power_balance":"","history":""}]\n\n' + existing_ctx,
                user_mat,
            )
            r_new, r_enr = 0, 0
            for r in rels:
                if not isinstance(r, dict) or not r.get("character_a"):
                    continue
                rid = slugify(f"{r.get('character_a','a')}-{r.get('character_b','b')}")
                meta = {k: str(r.get(k) or "") for k in ["character_a", "character_b", "public_bond", "secret_dynamic", "power_balance"]}
                meta["id"] = rid
                st = _merge_or_create_entity(s_dir / "kb/relationships" / f"{rid}.md", meta, str(r.get("history") or ""), title)
                if st == "created": r_new += 1
                else: r_enr += 1
            report.append(f"Pass 4/6 · Relationships: {r_new} created, {r_enr} enriched")

            # Map existing books by book_number
            book_id_by_num: Dict[int, str] = {}
            for d in sorted(s_dir.iterdir()):
                if d.is_dir() and d.name != "kb" and (d / "outline.md").exists():
                    om, _ = parse_frontmatter((d / "outline.md").read_text(encoding="utf-8", errors="ignore"))
                    if om.get("book_number"):
                        book_id_by_num[int(om["book_number"])] = d.name

            # PASS 5/6: Cross-Cutting Plotlines & Threads
            job["progress"] = f"Pass 5/6: Deep-augmenting Cross-Cutting Plotlines ({effective_model})..."
            plots = await _llm_json_array(
                client,
                effective_model,
                "Extract ALL new AND enriched plotlines, subplots, secrets, and leverage threads cutting across Books, Characters, and Locations. "
                'Return ONLY a JSON array: [{"title":"","scope":"Series/Book 1","status":"active","book_numbers":[1,2],"characters":"","locations":"","first_appears":"","payoff":"","notes":""}]\n\n' + existing_ctx,
                user_mat,
            )
            p_new, p_enr = 0, 0
            for p in plots:
                if not isinstance(p, dict) or not p.get("title"):
                    continue
                pid = slugify(p["title"])
                bnums = p.get("book_numbers") or []
                b_ids = [book_id_by_num[int(n)] for n in bnums if str(n).isdigit() and int(n) in book_id_by_num]
                meta = {"id": pid, "title": str(p["title"]), "scope": str(p.get("scope") or "Series"), "status": str(p.get("status") or "active"), "books": ", ".join(b_ids), "characters": str(p.get("characters") or ""), "locations": str(p.get("locations") or ""), "first_appears": str(p.get("first_appears") or ""), "payoff": str(p.get("payoff") or "")}
                st = _merge_or_create_entity(s_dir / "kb/plotlines" / f"{pid}.md", meta, str(p.get("notes") or ""), title)
                if st == "created": p_new += 1
                else: p_enr += 1
            report.append(f"Pass 5/6 · Plotlines: {p_new} created, {p_enr} enriched")

            # PASS 6/6: Dynamic Books & Chapters (ADD / CHANGE / MOVE / DELETE — nothing is fixed!)
            job["progress"] = f"Pass 6/6: Dynamic Books & Chapters (Add/Change/Move/Delete) ({effective_model})..."
            bc_res = await _apply_dynamic_book_chapter_ops(
                client,
                series_id,
                title,
                user_mat,
                effective_model,
                job.get("slug") or slug,
                job=job,
            )
            bc, cc = bc_res["books"], bc_res["chapters"]
            report.append(
                f"Pass 6/6 · Dynamic Books (+{bc['added']}/~{bc['changed']}/-{bc['deleted']}) & "
                f"Chapters (+{cc['added']}/~{cc['changed']}/⇄{cc['moved']}/-{cc['deleted']})"
            )

        # Track provenance for unpicking across all 6 passes
        _record_upload_provenance(series_id, job.get("slug") or slug, title, [], ["series-bible.md"])
        _auto_commit_series_git(series_id, f"6-Pass Augment: {title}")
        summary = f"Completed 6-Pass Ontology Augmentation ({total_words:,} words):\n- " + "\n- ".join(report)
        job.update(status="done", progress="All 6 Passes Complete!", summary=summary, report=report)
    except Exception as e:
        job.update(status="error", progress="Failed", error=str(e), summary=f"Error: {e}")


@app.get("/api/augment/jobs")
def list_augment_jobs():
    _save_persisted_jobs()
    return {"jobs": list(reversed(list(AUGMENT_JOBS.values())))[:30]}


@app.get("/api/jobs")
def list_all_unified_jobs(series_id: str = ""):
    """Unified background jobs feed: Studio AI/Autopilot/Audio jobs + Postgres Media/Whisper/Embedding queue."""
    _save_persisted_jobs()
    studio_list: List[Dict[str, Any]] = []
    for j in reversed(list(AUGMENT_JOBS.values())):
        if series_id and j.get("series_id") and j.get("series_id") != series_id:
            continue
        item = dict(j)
        item["kind"] = "studio"
        item.setdefault("acknowledged", False)
        item["can_resume"] = bool(
            item.get("action") in {"ghostwrite_book", "editorial_book", "reader_review_book", "ensemble_book", "audiobook_book", "plan_all_books"}
            and item.get("status") in {"interrupted", "error"}
        )
        studio_list.append(item)

    media_list: List[Dict[str, Any]] = []
    media_summary: Dict[str, Any] = {
        "queued": 0, "processing": 0, "ready": 0, "error": 0,
        "total_chunks": 0, "embedded_chunks": 0, "worker_paused": False,
    }
    try:
        r = get_redis()
        media_summary["worker_paused"] = (r.get("inkforge:worker_paused") == "1")
    except Exception:
        pass

    try:
        with get_conn() as conn:
            # Research is 100% independent of author, series, or book
            where = ""
            params = ()
            for st_name, cnt in conn.execute("SELECT status, COUNT(*) FROM media_items m GROUP BY status").fetchall():
                if st_name in media_summary:
                    media_summary[st_name] = int(cnt)
            tot_row = conn.execute(
                f"SELECT COALESCE(SUM(chunk_count), 0) FROM media_items m {where}", params
            ).fetchone()
            total_chunks = int((tot_row[0] if tot_row else 0) or 0)
            cached_total_c, cached_emb_c = _get_cached_chunk_counts(conn)
            unembedded = max(0, cached_total_c - cached_emb_c)
            media_summary["total_chunks"] = max(total_chunks, cached_total_c)
            media_summary["embedded_chunks"] = max(0, media_summary["total_chunks"] - unembedded)

            rows = conn.execute(
                f"""
                WITH top_media AS (
                    SELECT m.id, m.series_id, m.title, m.source_path, m.media_type, m.status,
                           m.chunk_count, m.duration_seconds, m.error_message, m.updated_at
                    FROM media_items m
                    {where}
                    ORDER BY
                        CASE m.status WHEN 'processing' THEN 0 WHEN 'error' THEN 1 WHEN 'queued' THEN 2 ELSE 3 END,
                        CASE WHEN m.status = 'queued' THEN (CASE m.media_type WHEN 'book' THEN 0 WHEN 'audiobook' THEN 1 ELSE 2 END) ELSE 0 END,
                        CASE WHEN m.status = 'queued' THEN m.id ELSE 0 END ASC,
                        m.updated_at DESC
                    LIMIT 80
                )
                SELECT m.id, m.series_id, m.title, m.source_path, m.media_type, m.status,
                       m.chunk_count, m.duration_seconds, m.error_message, m.updated_at,
                       COALESCE(c.total_c, 0), COALESCE(c.emb_c, 0)
                FROM top_media m
                LEFT JOIN LATERAL (
                    SELECT COUNT(*) AS total_c, COUNT(embedding) AS emb_c
                    FROM research_chunks rc
                    WHERE rc.media_item_id = m.id
                ) c ON TRUE
                """,
                params,
            ).fetchall()
            for r_row in rows:
                mid = int(r_row[0])
                m_series = r_row[1]
                m_title = r_row[2]
                m_path = r_row[3]
                m_type = r_row[4]
                m_status = r_row[5]
                m_chunks = int(r_row[6] or 0)
                m_dur = float(r_row[7] or 0.0)
                m_err = r_row[8] or ""
                m_upd = r_row[9].isoformat() if r_row[9] else ""
                total_c = int(r_row[10] or 0)
                emb_c = int(r_row[11] or 0)

                is_av = m_type in {"audio", "audiobook", "video"}
                s1_type = "transcribe" if is_av else "extract"
                s1_label = "Transcribe Audio/Video" if is_av else "Extract Book Text"
                s1_id = f"{s1_type}-{mid}"

                if m_status == "error":
                    s1_status = "error"
                    s1_prog = f"Failed: {m_err[:120]}"
                elif m_status == "ready" or total_c > 0:
                    s1_status = "done"
                    s1_prog = f"Transcript/text extracted ({total_c or m_chunks} chunks)" + (f" · {round(m_dur/60, 1)}m" if m_dur else "")
                elif m_status == "processing":
                    s1_status = "running"
                    s1_prog = f"Extracting / transcribing {m_type}..."
                else:
                    s1_status = "queued"
                    s1_prog = f"Queued for {s1_label.lower()}"

                # Stage 1: Transcribe / Extract job
                media_list.append({
                    "job_id": s1_id,
                    "id": mid,
                    "kind": "media",
                    "job_type": s1_type,
                    "series_id": m_series,
                    "title": f"{s1_label}: {m_title}",
                    "source_path": m_path,
                    "media_type": m_type,
                    "status": s1_status,
                    "progress": s1_prog,
                    "chunk_count": m_chunks,
                    "duration_seconds": m_dur,
                    "error": m_err if s1_status == "error" else "",
                    "updated_at": m_upd,
                    "total_chunks": total_c,
                    "embedded_chunks": emb_c,
                    "acknowledged": mid in ACKNOWLEDGED_MEDIA_IDS,
                })

                # Stage 2: Subsequent scheduled / dependent Embed Text -> pgvector job
                if s1_status == "error":
                    s2_status = "blocked"
                    s2_prog = f"Blocked: waiting for {s1_label} retry"
                elif s1_status in {"queued", "running"}:
                    s2_status = "scheduled"
                    s2_prog = f"Scheduled (depends on {s1_label} #{mid})"
                elif total_c > 0 and emb_c < total_c:
                    s2_status = "running" if m_status == "processing" else "queued"
                    s2_pct = round((emb_c / total_c) * 100, 1)
                    s2_prog = f"Embedding chunks: {emb_c:,} / {total_c:,} ({s2_pct}%)"
                else:
                    s2_status = "done"
                    s2_prog = f"Embedded {emb_c:,} / {total_c:,} chunks into pgvector"

                media_list.append({
                    "job_id": f"embed-{mid}",
                    "id": mid,
                    "kind": "media",
                    "job_type": "embed",
                    "depends_on": s1_id,
                    "depends_on_title": f"{s1_label} #{mid}",
                    "series_id": m_series,
                    "title": f"Embed {'Transcript' if is_av else 'Book Text'}: {m_title}",
                    "source_path": m_path,
                    "media_type": m_type,
                    "status": s2_status,
                    "progress": s2_prog,
                    "pct": round((emb_c / total_c) * 100, 1) if total_c else (100.0 if s2_status == "done" else 0.0),
                    "chunk_count": m_chunks,
                    "duration_seconds": m_dur,
                    "error": "",
                    "updated_at": m_upd,
                    "total_chunks": total_c,
                    "embedded_chunks": emb_c,
                    "acknowledged": mid in ACKNOWLEDGED_MEDIA_IDS,
                })

            queued_by_type = dict(
                conn.execute(
                    f"SELECT media_type, COUNT(*) FROM media_items m {where} {'AND' if where else 'WHERE'} status = 'queued' GROUP BY media_type",
                    params,
                ).fetchall()
            )
            media_summary["queued_by_type"] = {str(k): int(v) for k, v in queued_by_type.items()}
    except Exception as e:
        media_summary["db_error"] = str(e)

    active_media = [m for m in media_list if m["status"] == "processing"]
    active_desc = (
        f"{active_media[0]['title']} ({active_media[0]['media_type']})"
        if active_media
        else "Waiting for next item"
    )
    paused = bool(media_summary.get("worker_paused"))
    q_by_t = media_summary.get("queued_by_type") or {}
    q_breakdown = ", ".join(f"{v:,} {k}" for k, v in sorted(q_by_t.items())) or "0 queued"
    transcriber_status = "paused" if paused else ("running" if (media_summary["processing"] or media_summary["queued"]) else "done")
    total_c = media_summary["total_chunks"]
    emb_c = media_summary["embedded_chunks"]
    rem_c = max(0, total_c - emb_c)
    emb_pct = round((emb_c / total_c) * 100, 1) if total_c else 100.0
    embedder_status = "paused" if paused else ("running" if (rem_c > 0 or media_summary["processing"] > 0) else "done")

    worker_jobs = [
        {
            "job_id": "media-transcriber",
            "kind": "worker",
            "title": "Audio / Video Whisper Transcriber & Media Extractor",
            "status": transcriber_status,
            "progress": f"Active: {active_desc} · Queue: {media_summary['queued']:,} ({q_breakdown}) · Ready: {media_summary['ready']:,} · Errors: {media_summary['error']:,}",
            "summary": (
                f"Worker State: {'PAUSED' if paused else 'RUNNING (auto-recovers interrupted jobs on Docker restart)'}\n"
                f"Currently Processing: {active_desc}\n"
                f"Queued Breakdown: {q_breakdown}\n"
                f"Completed Ready: {media_summary['ready']:,} | Errors: {media_summary['error']:,}"
                + (f"\nDB Error: {media_summary['db_error']}" if media_summary.get("db_error") else "")
            ),
            "error": media_summary.get("db_error", ""),
            "acknowledged": False,
            "worker_paused": paused,
        },
        {
            "job_id": "research-embedder",
            "kind": "worker",
            "title": "Research pgvector Embedder (RAG Vectorizer)",
            "status": embedder_status,
            "progress": f"{emb_c:,} / {total_c:,} chunks embedded ({emb_pct}%) · {rem_c:,} remaining",
            "pct": emb_pct,
            "summary": (
                f"Embedder State: {'PAUSED' if paused else 'RUNNING (auto-backfills NULL embeddings when idle)'}\n"
                f"Embedded Chunks: {emb_c:,} / {total_c:,} ({emb_pct}%)\n"
                f"Remaining Chunks: {rem_c:,}\n"
                f"Active Item: {active_desc}"
            ),
            "error": media_summary.get("db_error", ""),
            "acknowledged": False,
            "worker_paused": paused,
        },
    ]

    unread_studio = sum(1 for j in studio_list if j.get("status") in {"done", "error", "interrupted"} and not j.get("acknowledged"))
    unread_media = sum(1 for m in media_list if m.get("status") in {"ready", "error"} and not m.get("acknowledged"))
    return {
        "worker_jobs": worker_jobs,
        "studio_jobs": studio_list[:50],
        "media_jobs": media_list,
        "media_summary": media_summary,
        "unread_count": unread_studio + unread_media,
    }


@app.post("/api/jobs/{kind}/{item_id}/ack")
def acknowledge_job(kind: str, item_id: str):
    if kind == "studio":
        j = AUGMENT_JOBS.get(item_id)
        if not j:
            raise HTTPException(404, "Studio job not found")
        j["acknowledged"] = True
        _save_persisted_jobs()
        return {"ok": True, "kind": kind, "id": item_id}
    elif kind == "media":
        try:
            ACKNOWLEDGED_MEDIA_IDS.add(int(item_id))
            _save_persisted_jobs()
            return {"ok": True, "kind": kind, "id": item_id}
        except ValueError:
            raise HTTPException(400, "Invalid media id")
    raise HTTPException(400, "Unknown job kind")


@app.post("/api/jobs/ack-all")
def acknowledge_all_jobs():
    for j in AUGMENT_JOBS.values():
        if j.get("status") in {"done", "error", "interrupted"}:
            j["acknowledged"] = True
    try:
        with get_conn() as conn:
            for (mid,) in conn.execute("SELECT id FROM media_items WHERE status IN ('ready', 'error')").fetchall():
                ACKNOWLEDGED_MEDIA_IDS.add(int(mid))
    except Exception:
        pass
    _save_persisted_jobs()
    return {"ok": True}


@app.post("/api/jobs/media/{item_id}/retry")
def retry_media_job(item_id: int):
    with get_conn() as conn:
        row = conn.execute(
            "UPDATE media_items SET status = 'queued', error_message = NULL, updated_at = NOW() WHERE id = %s RETURNING id",
            (item_id,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Media item not found")
    ACKNOWLEDGED_MEDIA_IDS.discard(item_id)
    _save_persisted_jobs()
    return {"ok": True, "id": item_id, "status": "queued"}


@app.post("/api/jobs/studio/{job_id}/resume")
async def resume_studio_job(job_id: str):
    old = AUGMENT_JOBS.get(job_id)
    if not old or not old.get("action"):
        raise HTTPException(404, "Resumable studio job not found")
    req = AutopilotReq(
        series_id=old.get("series_id") or "suburban-secrets",
        book_id=old.get("book_id") or "",
        action=old["action"],
        start_chapter=int(old.get("start_chapter") or 1),
    )
    old["acknowledged"] = True
    return await start_autopilot(req)


@app.post("/api/jobs/recover")
async def recover_interrupted_jobs(include_errors: bool = False):
    """Restart/recover all studio jobs interrupted by a server/Docker restart (and optionally errored jobs)."""
    target_statuses = {"interrupted", "error"} if include_errors else {"interrupted"}
    running_keys = {
        (j.get("action"), j.get("series_id"), j.get("book_id"))
        for j in AUGMENT_JOBS.values()
        if j.get("status") == "running"
    }
    recovered: List[str] = []
    for jid, j in list(AUGMENT_JOBS.items()):
        if j.get("status") not in target_statuses or not j.get("action"):
            continue
        key = (j.get("action"), j.get("series_id"), j.get("book_id"))
        if key in running_keys:
            j["acknowledged"] = True
            continue
        running_keys.add(key)
        res = await resume_studio_job(jid)
        recovered.append(res.get("job_id", ""))
        AUGMENT_JOBS.pop(jid, None)
    _save_persisted_jobs()
    return {"recovered": len(recovered), "job_ids": recovered}


_SCHEDULES_FILE = Path(os.getenv("WORKSPACE_DIR", "/workspace")) / ".inkforge_schedules.json"
STUDIO_SCHEDULES: List[Dict[str, Any]] = []


def _default_schedules() -> List[Dict[str, Any]]:
    return [
        {
            "id": "nightly-editorial",
            "name": "Windowed Editorial Polish (All Series · Least-Recently Reviewed First)",
            "action": "editorial_book",
            "series_id": "ALL",
            "book_id": "",
            "window_start_utc": "01:00",
            "window_end_utc": "06:00",
            "enabled": True,
            "last_run_date": "",
            "last_run_at": None,
            "last_job_id": "",
        },
        {
            "id": "nightly-reader-review",
            "name": "Windowed Reader Review (All Series · Least-Recently Reviewed First)",
            "action": "reader_review_book",
            "series_id": "ALL",
            "book_id": "",
            "window_start_utc": "01:00",
            "window_end_utc": "06:00",
            "enabled": True,
            "last_run_date": "",
            "last_run_at": None,
            "last_job_id": "",
        },
    ]


def _in_utc_window(now_hhmm: str, start_hhmm: str, end_hhmm: str) -> bool:
    if not start_hhmm or not end_hhmm:
        return True
    if start_hhmm <= end_hhmm:
        return start_hhmm <= now_hhmm <= end_hhmm
    return now_hhmm >= start_hhmm or now_hhmm <= end_hhmm


def _book_last_review_timestamp(b_dir: Path, kind: str) -> str:
    """Returns the most recent updated_at/created_at ISO timestamp for editorial or reader reviews on this book ('' if never reviewed)."""
    rdir = b_dir / "reviews"
    if not rdir.exists():
        return ""
    prefix = "editor-" if "editorial" in kind else "reader-"
    latest = ""
    for f in rdir.glob(f"{prefix}*.md"):
        try:
            m, _ = parse_frontmatter(f.read_text(encoding="utf-8", errors="ignore"))
            if m.get("status") == "pending":
                continue
            ts = str(m.get("updated_at") or m.get("created_at") or "")
            if ts > latest:
                latest = ts
        except Exception:
            continue
    return latest


def _pick_priority_books_for_schedule(kind: str, series_filter: str = "ALL", max_books: int = 1) -> List[Dict[str, Any]]:
    """Prioritises ANY drafted book across ALL series/authors by oldest last_reviewed_at (never reviewed first)."""
    candidates: List[Dict[str, Any]] = []
    if not BOOKS_DIR.exists():
        return candidates
    s_dirs = sorted([d for d in BOOKS_DIR.iterdir() if d.is_dir() and not d.name.startswith(".")])
    if series_filter and series_filter.upper() != "ALL":
        s_dirs = [d for d in s_dirs if d.name == series_filter]

    for s_dir in s_dirs:
        for _, b_dir, bm in _sorted_book_dirs(s_dir):
            ch_dir = b_dir / "chapters"
            if not ch_dir.exists():
                continue
            drafted_chs = sum(1 for cf in ch_dir.glob("*.md") if cf.stat().st_size >= 600)
            if drafted_chs == 0:
                continue
            last_ts = _book_last_review_timestamp(b_dir, kind)
            candidates.append({
                "series_id": s_dir.name,
                "book_id": b_dir.name,
                "title": str(bm.get("title") or b_dir.name),
                "drafted_chapters": drafted_chs,
                "last_reviewed_at": last_ts or None,
                "_sort_key": last_ts,
            })

    candidates.sort(key=lambda x: (x["_sort_key"], x["series_id"], x["book_id"]))
    return candidates[:max(1, max_books)]


def _save_schedules() -> None:
    try:
        _SCHEDULES_FILE.write_text(json.dumps(STUDIO_SCHEDULES, indent=2), encoding="utf-8")
    except Exception:
        pass


def _load_schedules() -> None:
    global STUDIO_SCHEDULES
    try:
        if _SCHEDULES_FILE.exists():
            data = json.loads(_SCHEDULES_FILE.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(data, list):
                for sc in data:
                    if not sc.get("window_start_utc"):
                        t = str(sc.get("time_utc") or "01:00")
                        sc["window_start_utc"] = t
                        h = (int(t.split(":")[0]) + 5) % 24
                        sc["window_end_utc"] = f"{h:02d}:00"
                    if sc.get("series_id") == "suburban-secrets" and not sc.get("book_id"):
                        sc["series_id"] = "ALL"
                STUDIO_SCHEDULES = data
                return
    except Exception:
        pass
    STUDIO_SCHEDULES = _default_schedules()
    _save_schedules()


_load_schedules()


async def _trigger_schedule_item(sc: Dict[str, Any]) -> Dict[str, Any]:
    st = _get_research_backlog_status()
    if not st["complete"]:
        sc["last_skipped_reason"] = st["message"]
        return {"job_id": "", "skipped": st["message"]}
    sc.pop("last_skipped_reason", None)
    action = sc.get("action") or "reader_review_book"
    s_filter = sc.get("series_id") or "ALL"
    b_filter = sc.get("book_id") or ""
    if s_filter.upper() == "ALL" or not b_filter:
        picks = _pick_priority_books_for_schedule(action, series_filter=s_filter, max_books=1)
        if not picks:
            return {"job_id": "", "skipped": "No drafted books found"}
        target_s = picks[0]["series_id"]
        target_b = picks[0]["book_id"]
    else:
        target_s = s_filter
        target_b = b_filter

    persona = "all" if "reader" in action else "auto"
    res = await start_autopilot(
        AutopilotReq(
            series_id=target_s,
            book_id=target_b,
            action=action,
            persona=persona,
            start_chapter=1,
        )
    )
    sc["last_target"] = f"{target_s}/{target_b}"
    sc["last_job_id"] = res.get("job_id", "")
    return res


async def _scheduler_loop() -> None:
    while True:
        try:
            await asyncio.sleep(30)
            now = datetime.now(timezone.utc)
            hhmm = now.strftime("%H:%M")
            today = now.strftime("%Y-%m-%d")
            changed = False
            for sc in list(STUDIO_SCHEDULES):
                if not sc.get("enabled"):
                    continue
                w_start = str(sc.get("window_start_utc") or sc.get("time_utc") or "01:00").strip()
                w_end = str(sc.get("window_end_utc") or "06:00").strip()
                if not _in_utc_window(hhmm, w_start, w_end):
                    continue
                if sc.get("last_run_date") == today:
                    continue
                last_jid = sc.get("last_job_id")
                if last_jid and AUGMENT_JOBS.get(last_jid, {}).get("status") == "running":
                    continue
                try:
                    trig_res = await _trigger_schedule_item(sc)
                    if trig_res and trig_res.get("job_id"):
                        sc["last_run_date"] = today
                        sc["last_run_at"] = now.isoformat().replace("+00:00", "Z")
                except Exception as e:
                    print(f"[inkforge-scheduler] Failed to trigger {sc.get('id')}: {e}")
                changed = True
            if changed:
                _save_schedules()
        except Exception as e:
            print(f"[inkforge-scheduler] Loop error: {e}")


class ScheduleCreateReq(BaseModel):
    name: str
    action: str = "reader_review_book"
    series_id: str = "ALL"
    book_id: str = ""
    window_start_utc: str = "01:00"
    window_end_utc: str = "06:00"
    enabled: bool = True


class SchedulePatchReq(BaseModel):
    name: Optional[str] = None
    action: Optional[str] = None
    series_id: Optional[str] = None
    book_id: Optional[str] = None
    window_start_utc: Optional[str] = None
    window_end_utc: Optional[str] = None
    enabled: Optional[bool] = None


@app.get("/api/schedules")
def list_schedules():
    return {
        "schedules": STUDIO_SCHEDULES,
        "server_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "priority_preview": {
            "editorial": _pick_priority_books_for_schedule("editorial", "ALL", max_books=6),
            "reader": _pick_priority_books_for_schedule("reader", "ALL", max_books=6),
        },
    }


@app.post("/api/schedules")
def create_schedule(req: ScheduleCreateReq):
    sid = f"sched-{uuid.uuid4().hex[:8]}"
    item = {
        "id": sid,
        "name": req.name.strip() or req.action,
        "action": req.action.strip(),
        "series_id": req.series_id.strip() or "ALL",
        "book_id": req.book_id.strip(),
        "window_start_utc": req.window_start_utc.strip() or "01:00",
        "window_end_utc": req.window_end_utc.strip() or "06:00",
        "enabled": bool(req.enabled),
        "last_run_date": "",
        "last_run_at": None,
        "last_job_id": "",
    }
    STUDIO_SCHEDULES.append(item)
    _save_schedules()
    return {"ok": True, "schedule": item}


@app.patch("/api/schedules/{sched_id}")
def update_schedule(sched_id: str, req: SchedulePatchReq):
    sc = next((s for s in STUDIO_SCHEDULES if s.get("id") == sched_id), None)
    if not sc:
        raise HTTPException(404, "Schedule not found")
    for field in ("name", "action", "series_id", "book_id", "window_start_utc", "window_end_utc"):
        val = getattr(req, field)
        if val is not None:
            sc[field] = val.strip()
    if req.enabled is not None:
        sc["enabled"] = bool(req.enabled)
    _save_schedules()
    return {"ok": True, "schedule": sc}


@app.post("/api/schedules/{sched_id}/run")
async def run_schedule_now(sched_id: str):
    sc = next((s for s in STUDIO_SCHEDULES if s.get("id") == sched_id), None)
    if not sc:
        raise HTTPException(404, "Schedule not found")
    now = datetime.now(timezone.utc)
    sc["last_run_date"] = now.strftime("%Y-%m-%d")
    sc["last_run_at"] = now.isoformat().replace("+00:00", "Z")
    res = await _trigger_schedule_item(sc)
    _save_schedules()
    return {"ok": True, "job_id": res.get("job_id"), "schedule": sc}


@app.post("/api/jobs/cleanup-errors")
def cleanup_all_job_errors():
    """Clears errored studio jobs and requeues/resets failed media_items cleanly."""
    removed_studio = 0
    for jid in list(AUGMENT_JOBS.keys()):
        if AUGMENT_JOBS[jid].get("status") == "error":
            del AUGMENT_JOBS[jid]
            removed_studio += 1
    requeued_media = 0
    try:
        with get_conn() as conn:
            rows = conn.execute(
                "UPDATE media_items SET status = 'queued', error_message = NULL, updated_at = NOW() WHERE status = 'error' RETURNING id"
            ).fetchall()
            requeued_media = len(rows)
    except Exception:
        pass
    return {"cleaned_studio_jobs": removed_studio, "requeued_media_items": requeued_media}


@app.delete("/api/schedules/{sched_id}")
def delete_schedule(sched_id: str):
    before = len(STUDIO_SCHEDULES)
    STUDIO_SCHEDULES[:] = [s for s in STUDIO_SCHEDULES if s.get("id") != sched_id]
    if len(STUDIO_SCHEDULES) == before:
        raise HTTPException(404, "Schedule not found")
    _save_schedules()
    return {"deleted": True, "id": sched_id}


@app.get("/api/augment/jobs/{job_id}")
def get_augment_job(job_id: str):
    job = AUGMENT_JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "Augment job not found")
    return job


@app.delete("/api/augment/jobs/{job_id}")
def dismiss_augment_job(job_id: str):
    job = AUGMENT_JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if job.get("status") == "running":
        raise HTTPException(400, "Stop a running job before dismissing it")
    AUGMENT_JOBS.pop(job_id, None)
    return {"dismissed": True, "job_id": job_id}


@app.post("/api/augment/jobs/clear")
def clear_completed_augment_jobs():
    removed = [jid for jid, j in list(AUGMENT_JOBS.items()) if j.get("status") != "running"]
    for jid in removed:
        AUGMENT_JOBS.pop(jid, None)
    return {"cleared": len(removed), "remaining": len(AUGMENT_JOBS)}


# ---------------------------------------------------------------------------
# Stored Uploads Library (Separate Upload from Processing!)
# ---------------------------------------------------------------------------
def _uploads_dir(series_id: str) -> Path:
    d = safe_subpath(BOOKS_DIR, f"{series_id}/kb/uploads")
    d.mkdir(parents=True, exist_ok=True)
    return d


@app.get("/api/uploads")
def list_stored_uploads(series_id: str = "suburban-secrets"):
    u_dir = _uploads_dir(series_id)
    items = []
    for f in sorted(u_dir.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True):
        raw = f.read_text(encoding="utf-8", errors="ignore")
        meta, body = parse_frontmatter(raw)
        items.append({
            "slug": f.stem,
            "title": meta.get("title") or f.stem,
            "files": meta.get("files") or [],
            "word_count": word_count(body),
            "preview": body[:240],
        })
    return {"uploads": items}


@app.post("/api/uploads")
async def store_upload(
    series_id: str = Form("suburban-secrets"),
    title: str = Form(""),
    text: str = Form(""),
    files: List[UploadFile] = File(default=[]),
):
    """Instant upload & storage (<1s): extracts text from files/paste and stores in kb/uploads/ for later processing."""
    parts: List[str] = []
    file_names: List[str] = []
    if text.strip():
        parts.append(text.strip())
    for uf in files:
        if not uf.filename:
            continue
        raw_bytes = await uf.read()
        extracted = _extract_uploaded_bytes(uf.filename, raw_bytes).strip()
        if extracted:
            file_names.append(uf.filename)
            parts.append(f"=== FILE: {uf.filename} ===\n{extracted}")
    combined = "\n\n".join(parts).strip()
    if not combined:
        raise HTTPException(400, "Paste text or select at least one file to upload.")

    label = title.strip() or (file_names[0] if file_names else "Uploaded Collateral")
    slug = "".join(c if c.isalnum() or c == "-" else "-" for c in label.lower()).strip("-")[:60] or "upload"
    u_dir = _uploads_dir(series_id)
    target = u_dir / f"{slug}.md"
    if target.exists():
        slug = f"{slug}-{uuid.uuid4().hex[:4]}"
        target = u_dir / f"{slug}.md"

    meta = {"title": label, "files": file_names, "word_count": word_count(combined)}
    target.write_text(dump_frontmatter(meta, combined), encoding="utf-8")
    return {"stored": True, "slug": slug, "title": label, "word_count": word_count(combined), "files": file_names}


@app.get("/api/uploads/{slug}")
def read_stored_upload(slug: str, series_id: str = "suburban-secrets"):
    target = safe_subpath(_uploads_dir(series_id), f"{slug}.md")
    if not target.exists():
        raise HTTPException(404, "Upload not found")
    meta, body = parse_frontmatter(target.read_text(encoding="utf-8", errors="ignore"))
    return {"slug": slug, "title": meta.get("title") or slug, "word_count": word_count(body), "body": body}


class UpdateUploadReq(BaseModel):
    series_id: str = "suburban-secrets"
    title: str = ""
    body: str


@app.put("/api/uploads/{slug}")
def update_stored_upload(slug: str, req: UpdateUploadReq):
    target = safe_subpath(_uploads_dir(req.series_id), f"{slug}.md")
    if not target.exists():
        raise HTTPException(404, "Upload not found")
    meta, _ = parse_frontmatter(target.read_text(encoding="utf-8", errors="ignore"))
    new_body = req.body.strip()
    if not new_body:
        raise HTTPException(400, "Upload text cannot be empty")
    if req.title.strip():
        meta["title"] = req.title.strip()
    meta["word_count"] = word_count(new_body)
    target.write_text(dump_frontmatter(meta, new_body), encoding="utf-8")
    return {
        "updated": True,
        "slug": slug,
        "title": meta.get("title") or slug,
        "word_count": meta["word_count"],
    }


def _manifest_path(series_id: str, slug: str) -> Path:
    return safe_subpath(_uploads_dir(series_id), f"{slug}.manifest.json")


def _record_upload_provenance(
    series_id: str,
    slug: str,
    title: str,
    created_files: List[str],
    enriched_files: List[str],
    rag_key: str = "",
    deleted_backups: Optional[List[Dict[str, Any]]] = None,
):
    if not slug:
        return
    mp = _manifest_path(series_id, slug)
    data = {"slug": slug, "title": title, "created_files": [], "enriched_files": [], "rag_keys": [], "deleted_backups": []}
    if mp.exists():
        try:
            data = json.loads(mp.read_text(encoding="utf-8"))
        except Exception:
            pass
    data["title"] = title or data.get("title") or slug
    data["created_files"] = sorted(set(data.get("created_files", []) + created_files))
    data["enriched_files"] = sorted(set(data.get("enriched_files", []) + enriched_files))
    if rag_key:
        data["rag_keys"] = sorted(set(data.get("rag_keys", []) + [rag_key]))
    if deleted_backups:
        data["deleted_backups"] = list(data.get("deleted_backups", [])) + list(deleted_backups)
    mp.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _strip_augmented_section(body: str, title_label: str) -> tuple[str, bool]:
    """Surgically removes '## Augmented (<title_label>)' sections up to the next '## ' heading or EOF."""
    marker = f"## Augmented ({title_label})"
    if marker not in body:
        return body, False
    lines = body.splitlines()
    out = []
    skipping = False
    removed = False
    for ln in lines:
        if ln.strip() == marker:
            skipping = True
            removed = True
            continue
        if skipping and ln.startswith("## "):
            skipping = False
        if not skipping:
            out.append(ln)
    cleaned = "\n".join(out).strip()
    return cleaned, removed


class HarmoniseReq(BaseModel):
    series_id: str = "suburban-secrets"
    scope: str = "all"  # all | characters | locations | relationships | plotlines | bible
    model: str = "planner-deep"


async def _run_harmonise_job(job_id: str, series_id: str, scope: str, effective_model: str):
    job = AUGMENT_JOBS[job_id]
    try:
        s_dir = safe_subpath(BOOKS_DIR, series_id)
        ground_rules = _load_ground_rules(s_dir, limit=2500)

        targets: List[tuple[str, Path]] = []
        if scope in {"all", "bible"} and (s_dir / "series-bible.md").exists():
            targets.append(("bible", s_dir / "series-bible.md"))
        kinds = ["characters", "locations", "relationships", "plotlines"] if scope == "all" else ([scope] if scope in ENTITY_KINDS else [])
        for k in kinds:
            k_dir = s_dir / "kb" / k
            if k_dir.exists():
                for f in sorted(k_dir.glob("*.md")):
                    m, _ = parse_frontmatter(f.read_text(encoding="utf-8", errors="ignore"))
                    if m.get("id"):
                        targets.append((k, f))

        if not targets:
            job.update(status="done", progress="Nothing to harmonise", summary="No matching ontology files found.")
            return

        harmonised = []
        item_errors = []
        async with httpx.AsyncClient(timeout=600.0) as client:
            for idx, (kind, fp) in enumerate(targets, start=1):
                if job_id in CANCELLED_JOBS:
                    break
                raw = fp.read_text(encoding="utf-8", errors="ignore")
                meta, body = parse_frontmatter(raw)
                label = meta.get("name") or meta.get("title") or fp.stem
                job["progress"] = f"Harmonising {idx}/{len(targets)}: {kind} · {label}..."

                try:
                    if kind == "bible":
                        sys_p = (
                            "You are InkForge's senior developmental editor performing a Pre-Ghostwrite Harmonisation pass. "
                            "Rewrite this Series Bible into one seamless, cohesive, human-readable Markdown document. "
                            "Eliminate any '## Augmented (...)' seams, deduplicate repeated ideas, resolve contradictions, and strictly obey the Ground Rules.\n\n"
                            + ground_rules
                        )
                        r = await client.post(
                            f"{LITELLM_BASE_URL}/chat/completions",
                            headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
                            json={
                                "model": effective_model,
                                "messages": [
                                    {"role": "system", "content": sys_p},
                                    {"role": "user", "content": body[:14000]},
                                ],
                                "temperature": 0.35,
                            },
                        )
                        r.raise_for_status()
                        clean_body = r.json()["choices"][0]["message"]["content"].strip()
                        fp.write_text(dump_frontmatter(meta, clean_body), encoding="utf-8")
                        harmonised.append("series-bible.md")
                        continue

                    # Structured entity: harmonise BOTH metadata fields and body into seamless human-readable prose
                    sys_p = (
                        f"You are InkForge's senior editor performing a Pre-Ghostwrite Harmonisation pass on a {kind[:-1]} dossier. "
                        "Weave all stitched '## Augmented (...)' notes and duplicated fields into ONE seamless, cohesive, vivid, human-readable entry. "
                        "Preserve every concrete fact, secret, and nuance while removing repetition, seams, and contradictions. Obey all Ground Rules.\n"
                        'Return ONLY a valid JSON object: {"meta": { ...same keys with seamless polished text... }, "body": "Seamless human-readable Markdown biography/lore without any Augmented headers"}.\n\n'
                        + ground_rules
                    )
                    r = await client.post(
                        f"{LITELLM_BASE_URL}/chat/completions",
                        headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
                        json={
                            "model": effective_model,
                            "messages": [
                                {"role": "system", "content": sys_p},
                                {"role": "user", "content": f"Current Metadata:\n{json.dumps(meta, indent=2)}\n\nCurrent Body:\n{body[:10000]}"},
                            ],
                            "temperature": 0.35,
                        },
                    )
                    r.raise_for_status()
                    out_raw = r.json()["choices"][0]["message"]["content"].strip()
                    s_i, e_i = out_raw.find("{"), out_raw.rfind("}")
                    if s_i != -1 and e_i != -1:
                        try:
                            parsed = json.loads(out_raw[s_i : e_i + 1])
                            new_meta = dict(meta)
                            if isinstance(parsed.get("meta"), dict):
                                for k_m, v_m in parsed["meta"].items():
                                    if k_m != "id" and v_m is not None:
                                        new_meta[k_m] = str(v_m).strip()
                            new_meta["id"] = meta["id"]
                            new_body = str(parsed.get("body") or body).strip()
                            fp.write_text(dump_frontmatter(new_meta, new_body), encoding="utf-8")
                            harmonised.append(f"{kind}/{fp.name}")
                        except Exception:
                            pass
                except Exception as item_err:
                    item_errors.append(f"{kind}/{fp.name}: {str(item_err) or repr(item_err)}")

        err_note = f"\n\nSkipped ({len(item_errors)}):\n- " + "\n- ".join(item_errors[:10]) if item_errors else ""
        job.update(
            status="done",
            progress="Harmonisation Complete!",
            summary=f"Seamlessly harmonised {len(harmonised)}/{len(targets)} ontology documents:\n- " + "\n- ".join(harmonised[:25]) + err_note,
        )
    except Exception as e:
        err_msg = str(e) or repr(e)
        job.update(status="error", progress="Failed", error=err_msg, summary=f"Harmonisation error: {err_msg}")


# ---------------------------------------------------------------------------
# 1-Click Autonomous Book Factory (Background Autopilot Jobs)
# ---------------------------------------------------------------------------
CANCELLED_JOBS: set[str] = set()


def _resolve_series_author_info(series_id: str) -> Dict[str, str]:
    """Dynamically resolves the linked Author Persona, genre, and setting for any series (multi-author, multi-series)."""
    s_dir = safe_subpath(BOOKS_DIR, series_id)
    bible_f = s_dir / "series-bible.md"
    smeta, sbody = parse_frontmatter(bible_f.read_text(encoding="utf-8", errors="ignore")) if bible_f.exists() else ({}, "")
    genre = str(smeta.get("genre") or "")
    setting = str(smeta.get("setting") or "England, UK")
    author_id = str(smeta.get("author_id") or "").strip()
    pen_name = str(smeta.get("author") or "").strip()
    persona_summary = ""

    if AUTHORS_DIR.exists():
        candidates = [d for d in sorted(AUTHORS_DIR.iterdir()) if d.is_dir() and (d / "persona.md").exists()]
        matched_dir = None
        if author_id:
            matched_dir = next((d for d in candidates if d.name == author_id), None)
        if not matched_dir:
            for d in candidates:
                ap = _read_author_persona(d)
                linked = ap["meta"].get("linked_series") or []
                if isinstance(linked, str):
                    linked = [linked]
                if series_id in [str(x).strip() for x in linked]:
                    matched_dir = d
                    break
        if not matched_dir:
            hay = (pen_name + " " + sbody[:1200]).lower()
            for d in candidates:
                ap = _read_author_persona(d)
                pname = str(ap["meta"].get("pen_name") or ap["meta"].get("name") or d.name).lower()
                if pname and pname in hay:
                    matched_dir = d
                    break
        if matched_dir:
            ap = _read_author_persona(matched_dir)
            author_id = matched_dir.name
            pen_name = str(ap["meta"].get("pen_name") or ap["meta"].get("name") or pen_name or author_id)
            persona_summary = f"Author: {pen_name} ({ap['meta'].get('tagline', '')})\n{ap['body'][:900]}"

    g_low = (genre + " " + sbody[:500]).lower()
    if any(k in g_low for k in ("erotica", "kink", "nsfw", "romance", "bdsm", "fetish")):
        default_reader = "Adult / Dark Romance & Erotica Critic"
    else:
        default_reader = "Crime Thriller & Suburban Noir Fan"

    return {
        "author_id": author_id,
        "pen_name": pen_name or "Author",
        "genre": genre or "Fiction",
        "setting": setting,
        "persona_summary": persona_summary,
        "default_reader_style": default_reader,
    }


class AutopilotReq(BaseModel):
    series_id: str = "suburban-secrets"
    book_id: str = ""
    action: str  # master_write_book | ghostwrite_book | ghostwrite_series | ghostwrite_all_series | plan_all_books | editorial_book | editorial_series | editorial_all_series | reconcile_series | reader_review_book | reader_review_series | reader_review_all_series | visual_pack_book | visual_pack_series | visual_pack_all_series | ensemble_book | audiobook_book
    segments_per_chapter: int = 4
    model: str = "smart"
    rewrite_existing: bool = False
    start_chapter: int = 1
    persona: str = "auto"  # "auto" | "all" | specific reader persona


async def _run_autopilot_job(job_id: str, req: AutopilotReq):
    job = AUGMENT_JOBS[job_id]
    try:
        series_ids = [req.series_id]
        if req.action in {"ghostwrite_all_series", "editorial_all_series", "reader_review_all_series", "visual_pack_all_series"}:
            series_ids = sorted([d.name for d in BOOKS_DIR.iterdir() if d.is_dir() and not d.name.startswith(".")])

        completed_items = []
        for s_id in series_ids:
            if job_id in CANCELLED_JOBS:
                break
            s_dir = safe_subpath(BOOKS_DIR, s_id)
            wf_plan = get_workflow_plan(s_id).get("stage_skills", {})
            auth_info = _resolve_series_author_info(s_id)
            book_dirs = [d for _, d, _ in _sorted_book_dirs(s_dir)]
            if req.book_id and req.action in {"master_write_book", "ghostwrite_book", "editorial_book", "reader_review_book", "visual_pack_book", "ensemble_book", "audiobook_book"}:
                book_dirs = [d for d in book_dirs if d.name == req.book_id] or book_dirs[:1]
            elif req.action in {"master_write_book", "ghostwrite_book", "editorial_book", "reader_review_book", "visual_pack_book", "ensemble_book", "audiobook_book"} and book_dirs:
                book_dirs = book_dirs[:1]

            if req.action == "master_write_book" and job_id not in CANCELLED_JOBS:
                job["progress"] = f"MASTER [1/4]: Harmonising Story World for {s_id}..."
                try:
                    harm_id = uuid.uuid4().hex[:12]
                    AUGMENT_JOBS[harm_id] = {"job_id": harm_id, "status": "running", "progress": "", "summary": "", "error": None}
                    await _run_harmonise_job(harm_id, s_id, "all", "planner-deep")
                    completed_items.append("MASTER 1/4: Harmonised Story World")
                except Exception as e:
                    completed_items.append(f"MASTER Harmonise skip: {e}")

            for b_dir in book_dirs:
                if job_id in CANCELLED_JOBS:
                    break
                b_id = b_dir.name
                ch_dir = b_dir / "chapters"
                ch_dir.mkdir(parents=True, exist_ok=True)
                if req.action == "reconcile_series":
                    _renumber_book_chapters(b_dir)
                ch_files = [fp for _, fp, _ in _sorted_chapter_files(b_dir)]

                if req.action in {"visual_pack_book", "visual_pack_series", "visual_pack_all_series"}:
                    has_draft = any(
                        word_count(parse_frontmatter(cf.read_text(encoding="utf-8", errors="ignore"))[1]) >= 150
                        for cf in ch_files
                    )
                    if not has_draft and req.action != "visual_pack_book":
                        continue
                    job["progress"] = f"Visual Pack: {s_id} / {b_id}..."
                    vp_id = uuid.uuid4().hex[:12]
                    AUGMENT_JOBS[vp_id] = {"job_id": vp_id, "status": "running", "progress": "", "summary": "", "error": None}
                    await _run_visual_pack_job(vp_id, VisualPackReq(series_id=s_id, book_id=b_id, include_chapters=True, model=req.model if req.model != "smart" else "chat-large"))
                    completed_items.append(f"Visual Pack {s_id}/{b_id}: {AUGMENT_JOBS[vp_id].get('progress', 'done')}")
                    continue

                # Auto-plan chapters if requested or if a book has <= 1 chapter
                if req.action == "plan_all_books" or (req.action in {"master_write_book"} or req.action.startswith("ghostwrite")) and len(ch_files) <= 1:
                    job["progress"] = f"Planning chapters for {s_id} / {b_id}..."
                    try:
                        pr = await ai_plan_chapters(
                            PlanChaptersReq(
                                series_id=s_id,
                                book_id=b_id,
                                num_chapters=24,
                                model="planner-deep",
                                skill_ids=wf_plan.get("stage_3_plan", []),
                            )
                        )
                        completed_items.append(f"Planned {pr['created_count']} chapters for {b_id}")
                        ch_files = [fp for _, fp, _ in _sorted_chapter_files(b_dir)]
                    except Exception as e:
                        completed_items.append(f"Plan skip {b_id}: {e}")
                    if req.action == "plan_all_books":
                        continue

                for idx, cf in enumerate(ch_files, start=1):
                    if job_id in CANCELLED_JOBS:
                        break
                    if idx < max(1, int(req.start_chapter or 1)):
                        continue
                    rel_path = f"{s_id}/{b_id}/chapters/{cf.name}"
                    cmeta, cbody = parse_frontmatter(cf.read_text(encoding="utf-8", errors="ignore"))
                    wc = word_count(cbody)

                    if req.action.startswith("ghostwrite") or req.action == "master_write_book":
                        # If chapter is already substantially drafted (>= 1500 words):
                        # Re-WRITE it in place if there are open side-linked editor/reader review comments or rewrite_existing is True!
                        if wc >= 1500:
                            open_revs = _collect_linked_reviews(s_id, target_id=rel_path, target_type="chapter", book_id=b_id)
                            if not open_revs and not req.rewrite_existing:
                                continue
                            job["progress"] = f"Re-writing {b_id} · Ch {idx}/{len(ch_files)} ({cf.stem}) (deepening prose)..."
                            res = await ai_ghostwrite(
                                GhostwriteReq(
                                    series_id=s_id,
                                    chapter_path=rel_path,
                                    action="rewrite_chapter",
                                    direction="Deepen every scene with rich setting-accurate sensory texture, pacing breathing room, concrete interpersonal friction, grounded non-cliché endings, and apply every open editor/reader review comment cleanly. NEVER include word-count notes, scene labels, or duplicate paragraphs.",
                                    heat_level=int(cmeta.get("heat_level") or 1),
                                    model=req.model or "chat-large",
                                    skill_ids=wf_plan.get("stage_4_author", []),
                                    include_research=True,
                                )
                            )
                            cf.write_text(dump_frontmatter(cmeta, res["prose"]), encoding="utf-8")
                            for rev in open_revs:
                                try:
                                    resolve_review_item(ResolveReviewReq(review_path=rev["file"], item_match=cf.stem))
                                except Exception:
                                    pass
                            _auto_commit_series_git(s_id, f"Rewrite & expand {b_id}/{cf.name} ({res['lint']['word_count']}w)")
                            completed_items.append(f"Re-wrote {b_id}/{cf.name} ({res['lint']['word_count']} words)")
                            continue
                        heat = int(cmeta.get("heat_level") or 1)
                        segs = max(2, min(req.segments_per_chapter, 6))
                        for seg in range(1, segs + 1):
                            if job_id in CANCELLED_JOBS:
                                break
                            job["progress"] = f"Ghostwriting {b_id} · Ch {idx}/{len(ch_files)} ({cf.stem}) · Segment {seg}/{segs}..."
                            res = None
                            last_err = None
                            for _attempt in range(1, 4):
                                try:
                                    res = await ai_ghostwrite(
                                        GhostwriteReq(
                                            series_id=s_id,
                                            chapter_path=rel_path,
                                            action="paragraphs",
                                            direction=(
                                                "Continue seamlessly from the last sentence already written—do NOT repeat, re-summarise, or restart earlier beats. "
                                                "Obey the Story Bible (POV, tense, locked character names, genre). "
                                                "Output ONLY clean continuous story prose: NO headings, NO chapter titles, NO scene labels, NO word counts, NO brackets or tags, NO 'End of...' markers."
                                            ),
                                            heat_level=heat,
                                            model=req.model or "smart",
                                            skill_ids=wf_plan.get("stage_4_author", []),
                                            include_research=True,
                                        )
                                    )
                                    break
                                except Exception as _ge:
                                    last_err = _ge
                                    if _attempt < 3 and job_id not in CANCELLED_JOBS:
                                        job["progress"] = f"Ghostwriting {b_id} · Ch {idx}/{len(ch_files)} · Segment {seg}/{segs} (retry {_attempt}/2 after timeout)..."
                                        await asyncio.sleep(5 * _attempt)
                            if res is None:
                                raise last_err
                            raw_now = cf.read_text(encoding="utf-8", errors="ignore")
                            m_now, b_now = parse_frontmatter(raw_now)
                            if seg == 1:
                                b_now = re.sub(r"\n*##\s*(?:Scene Focus|Scene Beats\s*&\s*Plot)\s*\n+[^\n]*(?:\n|$)", "\n", b_now, flags=re.IGNORECASE)
                                b_now = re.sub(r"\n*<!--[\s\S]*?-->\s*\n*", "\n\n", b_now).strip()
                            seg_clean = _hard_clean_prose_segment(res["prose"], strip_all_headings=True)
                            new_b, _dups_stripped = dedupe_append_prose(b_now, seg_clean)
                            cf.write_text(dump_frontmatter(m_now, new_b), encoding="utf-8")
                        completed_items.append(f"Drafted {b_id}/{cf.name}")

                    elif req.action in {"editorial_book", "editorial_series", "editorial_all_series", "reconcile_series"}:
                        if wc < 150:
                            continue
                        mode_label = "Ghost Editor Reconcile" if req.action == "reconcile_series" else "Editorial Polish"
                        job["progress"] = f"{mode_label} {s_id}/{b_id} · Ch {idx}/{len(ch_files)} ({cf.stem})..."
                        cont_win = _build_chapter_continuity_window(cf)
                        audit_instr = (
                            f"Perform a thorough Developmental & Continuity Editorial Audit on this chapter for {auth_info['pen_name']} ({auth_info['genre']}, setting: {auth_info['setting']}). "
                            "Check British English voice authenticity, genre/POV consistency, pacing, AI clichés, knowledge-asymmetry leaks, "
                            "timeline consistency with neighbouring chapters, and provide concrete `- [ ]` action items.\n\n"
                            + (f"=== AUTHOR VOICE ===\n{auth_info['persona_summary']}\n\n" if auth_info['persona_summary'] else "")
                            + (f"=== LIVE BOOK & NEIGHBOURING CHAPTERS ===\n{cont_win}" if cont_win else "")
                        )
                        audit_res = await run_ai(
                            AIGenerateReq(
                                series_id=s_id,
                                mode="continuity",
                                model="chat-large",
                                heat_level=int(cmeta.get("heat_level") or 1),
                                instruction=audit_instr,
                                current_text=cbody,
                                skill_ids=wf_plan.get("stage_5_edit", []),
                                include_kb=True,
                                include_research=False,
                            )
                        )
                        # 2. Safe chunk-by-chunk line-edit polish (never truncates or loses prose)
                        paras = [p for p in cbody.split("\n\n") if p.strip()]
                        chunks: List[str] = []
                        cur_chunk: List[str] = []
                        cur_words = 0
                        for p in paras:
                            pw = len(p.split())
                            if cur_chunk and cur_words + pw > 1600:
                                chunks.append("\n\n".join(cur_chunk))
                                cur_chunk = [p]
                                cur_words = pw
                            else:
                                cur_chunk.append(p)
                                cur_words += pw
                        if cur_chunk:
                            chunks.append("\n\n".join(cur_chunk))

                        polished_chunks: List[str] = []
                        chunks_changed = 0
                        for ch_idx, chunk in enumerate(chunks, 1):
                            if len(chunk.split()) < 80:
                                polished_chunks.append(chunk)
                                continue
                            try:
                                p_res = await run_ai(
                                    AIGenerateReq(
                                        series_id=s_id,
                                        mode="polish",
                                        model="chat-large",
                                        heat_level=int(cmeta.get("heat_level") or 1),
                                        instruction=(
                                            f"Line-edit segment {ch_idx}/{len(chunks)} for {auth_info['pen_name']} ({auth_info['genre']}, {auth_info['setting']}). "
                                            "Sharpen natural British voice, strip AI clichés, preserve ALL plot events, dialogue, heat level, and length, and return ONLY the polished prose (no commentary)."
                                        ),
                                        current_text=chunk,
                                        skill_ids=wf_plan.get("stage_5_edit", []),
                                        include_kb=False,
                                        include_research=False,
                                    )
                                )
                                out = (p_res.get("output") or "").strip()
                                low = out.lower()
                                bad_prefix = low.startswith(("here is", "here's", "i have", "sure,", "certainly", "note:", "```"))
                                if out and not bad_prefix and len(out.split()) >= int(len(chunk.split()) * 0.72):
                                    polished_chunks.append(out)
                                    chunks_changed += 1
                                else:
                                    polished_chunks.append(chunk)
                            except Exception:
                                polished_chunks.append(chunk)

                        new_body = "\n\n".join(polished_chunks)
                        did_apply = False
                        if len(new_body.split()) >= int(wc * 0.80):
                            cf.write_text(dump_frontmatter(cmeta, new_body), encoding="utf-8")
                            did_apply = True
                        else:
                            new_body = cbody

                        ed_style_id = "reconcile_series" if req.action == "reconcile_series" else "de_ai_line_edit"
                        ed_style_label = "Ghost Editor: Dynamic Structure Reconciliation" if req.action == "reconcile_series" else "De-AI & Line-Edit (Sepia / Humanizer)"
                        narrative_markup_md = await _generate_narrative_markup_effect(
                            s_id, ed_style_label, cbody, new_body, model="chat-large"
                        )
                        bundle = _save_editorial_bundle(
                            series_id=s_id,
                            book_id=b_id,
                            chapter_path=rel_path,
                            chapter_title=str(cmeta.get("title") or cf.stem),
                            chapter_stem=cf.stem,
                            style_id=ed_style_id,
                            style_label=ed_style_label,
                            narrative_md=audit_res["output"],
                            narrative_markup_md=narrative_markup_md,
                            before_text=cbody,
                            after_text=new_body,
                            applied=did_apply,
                        )
                        st_stats = bundle["diff_stats"]
                        completed_items.append(
                            f"{mode_label} {b_id}/{cf.name} ({chunks_changed}/{len(chunks)} chunks, score {st_stats['lint_after']}/100) -> {bundle['report_path']}"
                        )

                    elif req.action in {"reader_review_book", "reader_review_series", "reader_review_all_series"}:
                        if wc < 150:
                            continue
                        personas_to_run = (
                            READER_STYLES
                            if req.persona == "all"
                            else ([req.persona] if (req.persona and req.persona != "auto") else [auth_info["default_reader_style"]])
                        )
                        for p_name in personas_to_run:
                            if job_id in CANCELLED_JOBS:
                                break
                            job["progress"] = f"Reader Review ({p_name}) {s_id}/{b_id} · Ch {idx}/{len(ch_files)} ({cf.stem})..."
                            try:
                                res = await run_reader_review(
                                    ReaderReviewReq(
                                        series_id=s_id,
                                        chapter_path=rel_path,
                                        persona=p_name,
                                        skill_ids=wf_plan.get("stage_6_review", []),
                                        model="planner-deep",
                                    )
                                )
                                completed_items.append(f"Reviewed {s_id}/{b_id}/{cf.name} ({p_name}) -> {res.get('score')}/10")
                            except Exception as rev_err:
                                try:
                                    res = await run_reader_review(
                                        ReaderReviewReq(
                                            series_id=s_id,
                                            chapter_path=rel_path,
                                            persona=p_name,
                                            skill_ids=wf_plan.get("stage_6_review", []),
                                            model="chat-large",
                                        )
                                    )
                                    completed_items.append(f"Reviewed {s_id}/{b_id}/{cf.name} ({p_name}) -> {res.get('score')}/10")
                                except Exception as fb_err:
                                    completed_items.append(f"Skipped {cf.name} ({p_name}): {fb_err or rev_err}")

                    elif req.action == "ensemble_book":
                        if wc < 150:
                            continue
                        job["progress"] = f"Ensemble Merge {b_id} · Ch {idx}/{len(ch_files)} ({cf.stem})..."
                        res = await ai_ensemble_rewrite(
                            EnsembleRewriteReq(
                                series_id=s_id,
                                chapter_path=rel_path,
                                heat_level=int(cmeta.get("heat_level") or 1),
                                skill_ids=wf_plan.get("stage_4_author", []),
                                include_research=True,
                            )
                        )
                        cf.write_text(dump_frontmatter(cmeta, res["prose"]), encoding="utf-8")
                        for rev_path in res.get("open_reviews", []):
                            try:
                                resolve_review_item(ResolveReviewReq(review_path=rev_path, item_match=cf.stem))
                            except Exception:
                                pass
                        completed_items.append(f"Merged {cf.name} ({res['lint']['word_count']}w) -> {res.get('compare_report_path', '')}")

                    elif req.action == "audiobook_book":
                        if wc < 150:
                            continue
                        job["progress"] = f"Narrating Audiobook {b_id} · Ch {idx}/{len(ch_files)} ({cf.stem})..."
                        vv_ready = False
                        try:
                            _vv_url, _, _vv_kind = await _resolve_vibevoice_endpoint()
                            if _vv_kind == "litellm":
                                vv_ready = True
                            else:
                                async with httpx.AsyncClient(timeout=3.0) as _vc:
                                    _vr = await _vc.get(f"{_vv_url.rsplit('/v1', 1)[0]}/health")
                                    vv_ready = _vr.status_code == 200
                        except Exception:
                            pass
                        author_voice = _resolve_series_author_voice(s_id)
                        use_voice = author_voice if (not author_voice.startswith("vv_") or vv_ready) else "bf_emma"
                        if idx == 1:
                            try:
                                intro_res = await generate_book_intro_audio(
                                    BookIntroReq(series_id=s_id, book_id=b_id, voice=use_voice, soundtrack="auto", include_tease=True)
                                )
                                completed_items.append(f"Audible Intro -> {intro_res['audio_url']}")
                            except Exception:
                                pass
                        ares = await generate_chapter_audio(
                            ChapterAudioReq(series_id=s_id, chapter_path=rel_path, voice=use_voice, speed=1.0, soundtrack="auto", cast_mode=True)
                        )
                        completed_items.append(f"Narrated {cf.name} -> {ares['audio_url']} (~{ares['duration_est_min']} min)")

                if req.action == "master_write_book" and job_id not in CANCELLED_JOBS:
                    for m_act, m_lbl in [("editorial_book", "MASTER 3/4: Editorial Review"), ("reader_review_book", "MASTER 4/4: Reader Review & Score")]:
                        if job_id in CANCELLED_JOBS:
                            break
                        job["progress"] = f"{m_lbl} ({b_id})..."
                        sub_id = uuid.uuid4().hex[:12]
                        AUGMENT_JOBS[sub_id] = {"job_id": sub_id, "status": "running", "progress": "", "summary": "", "error": None}
                        await _run_autopilot_job(sub_id, AutopilotReq(series_id=s_id, book_id=b_id, action=m_act, model=req.model))
                        completed_items.append(f"{m_lbl} complete for {b_id}")

        was_cancelled = job_id in CANCELLED_JOBS
        CANCELLED_JOBS.discard(job_id)
        job.update(
            status="done",
            progress="Stopped by user" if was_cancelled else "Autopilot Complete!",
            summary=(
                f"{'Stopped early' if was_cancelled else 'Completed'} ({len(completed_items)} items):\n- "
                + ("\n- ".join(completed_items[:30]) if completed_items else "Nothing pending (all items already up to date).")
            ),
        )
    except Exception as e:
        job.update(status="error", progress="Failed", error=str(e), summary=f"Autopilot error: {e}")


@app.post("/api/autopilot/run")
async def start_autopilot(req: AutopilotReq):
    _assert_research_complete(f"Autopilot ({req.action})")
    for existing in AUGMENT_JOBS.values():
        if (
            existing.get("status") == "running"
            and existing.get("series_id") == req.series_id
            and existing.get("book_id") == req.book_id
            and existing.get("action") == req.action
            and existing.get("job_id") not in CANCELLED_JOBS
        ):
            return {"job_id": existing["job_id"], "status": "running", "deduplicated": True}
    job_id = uuid.uuid4().hex[:12]
    AUGMENT_JOBS[job_id] = {
        "job_id": job_id,
        "series_id": req.series_id,
        "book_id": req.book_id,
        "action": req.action,
        "start_chapter": req.start_chapter,
        "title": f"Autopilot: {req.action.replace('_', ' ').title()}",
        "target": req.action,
        "status": "running",
        "progress": f"Starting {req.action}...",
        "summary": "",
        "error": None,
        "acknowledged": False,
        "created_at": datetime.utcnow().isoformat() + "Z",
    }
    _save_persisted_jobs()
    asyncio.create_task(_run_autopilot_job(job_id, req))
    return {"job_id": job_id, "status": "running"}


@app.post("/api/autopilot/cancel/{job_id}")
def cancel_autopilot(job_id: str):
    CANCELLED_JOBS.add(job_id)
    if job_id in AUGMENT_JOBS:
        AUGMENT_JOBS[job_id]["progress"] = "Stopping after current step..."
    return {"cancelling": True, "job_id": job_id}


@app.post("/api/ai/harmonise")
async def start_harmonise(req: HarmoniseReq):
    effective_model = "planner-deep" if (not req.model or req.model == "smart") else req.model
    job_id = uuid.uuid4().hex[:12]
    AUGMENT_JOBS[job_id] = {
        "job_id": job_id,
        "title": f"Pre-Ghostwrite Harmonisation ({req.scope})",
        "target": "harmonise",
        "status": "running",
        "progress": f"Starting pre-ghostwrite harmonisation ({req.scope}) with {effective_model}...",
        "summary": "",
        "error": None,
    }
    asyncio.create_task(_run_harmonise_job(job_id, req.series_id, req.scope, effective_model))
    return {"job_id": job_id, "status": "running"}


@app.post("/api/uploads/{slug}/unpick")
def unpick_and_delete_upload(slug: str, series_id: str = "suburban-secrets"):
    """Unpicking exercise: removes files created by this upload, surgically strips its '## Augmented (...)' blocks from enriched files, purges its pgvector RAG chunks, and deletes the upload."""
    s_dir = safe_subpath(BOOKS_DIR, series_id)
    u_file = safe_subpath(_uploads_dir(series_id), f"{slug}.md")
    mp = _manifest_path(series_id, slug)

    title = slug
    manifest = {"created_files": [], "enriched_files": [], "rag_keys": [f"upload:{series_id}:{slug}"]}
    if u_file.exists():
        meta, _ = parse_frontmatter(u_file.read_text(encoding="utf-8", errors="ignore"))
        title = meta.get("title") or slug
    if mp.exists():
        try:
            manifest = json.loads(mp.read_text(encoding="utf-8"))
            title = manifest.get("title") or title
        except Exception:
            pass

    deleted_files = []
    cleaned_files = []

    # 1. Remove files created exclusively by this upload (and empty book dirs if outline.md was created by it)
    restored_items = []
    for rel in manifest.get("created_files", []):
        try:
            fp = safe_subpath(s_dir, rel)
            if fp.exists() and fp.is_file():
                fp.unlink()
                deleted_files.append(rel)
                if fp.name == "outline.md":
                    b_dir = fp.parent
                    ch_dir = b_dir / "chapters"
                    if ch_dir.exists() and not any(ch_dir.iterdir()):
                        ch_dir.rmdir()
                    if b_dir.exists() and not any(b_dir.iterdir()):
                        b_dir.rmdir()
        except Exception:
            pass

    # 1b. Restore any books/chapters that were deleted by this upload from kb/.trash/
    for bk in manifest.get("deleted_backups", []):
        try:
            orig_rel = bk.get("original_rel")
            bkp_rel = bk.get("backup_rel")
            if not orig_rel or not bkp_rel:
                continue
            orig_p = safe_subpath(s_dir, orig_rel)
            bkp_p = safe_subpath(s_dir, bkp_rel)
            if bkp_p.exists() and not orig_p.exists():
                if bk.get("is_dir"):
                    shutil.copytree(bkp_p, orig_p, dirs_exist_ok=True)
                else:
                    orig_p.parent.mkdir(parents=True, exist_ok=True)
                    files_in_bkp = list(bkp_p.glob("*"))
                    if files_in_bkp:
                        shutil.copy2(files_in_bkp[0], orig_p)
                restored_items.append(orig_rel)
        except Exception:
            pass

    # 2. Surgically strip '## Augmented (<title>)' across manifest enriched files AND scan all series .md files
    candidate_files = set()
    for rel in manifest.get("enriched_files", []):
        try:
            candidate_files.add(safe_subpath(s_dir, rel))
        except Exception:
            pass
    for fp in s_dir.rglob("*.md"):
        if ".git" not in fp.parts and "uploads" not in fp.parts:
            candidate_files.add(fp)

    for fp in sorted(candidate_files):
        if not fp.exists() or not fp.is_file():
            continue
        raw = fp.read_text(encoding="utf-8", errors="ignore")
        meta, body = parse_frontmatter(raw)
        new_body, changed = _strip_augmented_section(body, title)
        if changed:
            fp.write_text(dump_frontmatter(meta, new_body), encoding="utf-8")
            cleaned_files.append(fp.relative_to(s_dir).as_posix())

    # 3. Purge pgvector RAG embeddings for this upload
    purged_rag = 0
    rag_keys = set(manifest.get("rag_keys", [])) | {f"upload:{series_id}:{slug}"}
    try:
        with get_conn() as conn:
            for rk in rag_keys:
                cur = conn.execute("DELETE FROM media_items WHERE source_path = %s RETURNING id", (rk,))
                purged_rag += len(cur.fetchall())
    except Exception:
        pass

    # 4. Remove archived research copy, upload file, and manifest
    archived = s_dir / "kb/research" / f"{slug}.md"
    if archived.exists():
        archived.unlink()
        deleted_files.append(archived.relative_to(s_dir).as_posix())
    if u_file.exists():
        u_file.unlink()
    if mp.exists():
        mp.unlink()

    return {
        "unpicked": True,
        "slug": slug,
        "title": title,
        "deleted_files": deleted_files,
        "cleaned_files": cleaned_files,
        "restored_items": restored_items,
        "purged_rag_items": purged_rag,
        "summary": (
            f"Unpicked '{title}': removed {len(deleted_files)} created files, "
            f"stripped augmented sections from {len(cleaned_files)} files, "
            f"restored {len(restored_items)} deleted books/chapters, and purged {purged_rag} RAG items."
        ),
    }


@app.delete("/api/uploads/{slug}")
def delete_stored_upload(slug: str, series_id: str = "suburban-secrets"):
    target = safe_subpath(_uploads_dir(series_id), f"{slug}.md")
    if target.exists():
        target.unlink()
    return {"deleted": True, "slug": slug}


class ProcessUploadReq(BaseModel):
    series_id: str = "suburban-secrets"
    book_id: str = ""
    target: str = "augment_series"  # augment_series | characters | locations | relationships | plotlines | augment_book | index_rag
    instruction: str = ""
    model: str = "planner-deep"


async def _run_single_ontology_pass(job_id: str, series_id: str, target_kind: str, title: str, instruction: str, combined: str, effective_model: str):
    job = AUGMENT_JOBS[job_id]
    try:
        s_dir = safe_subpath(BOOKS_DIR, series_id)
        existing_ctx = _load_series_context(series_id)[:5000]
        user_mat = (f"Author Goal: {instruction}\n\n" if instruction else "") + f"=== UPLOADED MATERIAL ({title}) ===\n{combined[:18000]}"

        prompts = {
            "characters": 'Extract ALL new AND enriched existing characters from the uploaded biographies/notes. NEVER write "Not specified" or "Not explicitly detailed"—leave unknown fields "". RICHLY ELABORATE EVERY FIELD with concrete multi-paragraph detail (NOT 1-line blurbs): public_face (physicality, daytime wardrobe, social facade), secret_life (psychology, nocturnal/private identity, scents, romantic/erotic desires & past lovers), voice (speech cadence, accent, quotes, mannerisms, music), arc (book-by-book evolution & goals), backstory (exhaustive dates, places, career, family). Return ONLY a JSON array: [{"name":"","age":"","role":"","public_face":"","secret_life":"","voice":"","arc":"","backstory":""}]',
            "locations": 'Extract ALL new AND enriched nested locations (use parent_id slug for locations inside locations). Return ONLY a JSON array: [{"id":"slug","name":"","parent_id":"","location_type":"Suburb/Building/Room","atmosphere":"","secrets_here":"","notes":""}]',
            "relationships": 'Extract ALL new AND enriched character relationships & shared histories. Return ONLY a JSON array: [{"character_a":"","character_b":"","public_bond":"","secret_dynamic":"","power_balance":"","history":""}]',
            "plotlines": 'Extract ALL new AND enriched plotlines & threads. Return ONLY a JSON array: [{"title":"","scope":"Series/Book 1","status":"active","book_numbers":[1,2],"characters":"","locations":"","first_appears":"","payoff":"","notes":""}]',
        }
        job["progress"] = f"Processing {target_kind} from '{title}' with {effective_model}..."
        async with httpx.AsyncClient(timeout=httpx.Timeout(420.0, connect=15.0)) as client:
            items = await _llm_json_array(client, effective_model, prompts[target_kind] + "\n\n" + existing_ctx, user_mat)

        created, enriched = 0, 0
        created_paths, enriched_paths = [], []
        for it in items:
            if not isinstance(it, dict):
                continue
            target_fp = None
            if target_kind == "characters" and it.get("name"):
                if "&" in str(it["name"]) or " and " in str(it["name"]).lower():
                    continue
                cid = _canonical_character_slug(it["name"])
                meta = {k: str(it.get(k) or "") for k in ["name", "age", "role", "public_face", "secret_life", "voice", "arc"]}
                meta["id"] = cid
                target_fp = s_dir / "kb/characters" / f"{cid}.md"
                rich_body = combined.strip() if _is_primary_bio_subject(it["name"], title, combined) else str(it.get("backstory") or "")
                st = _merge_or_create_entity(target_fp, meta, rich_body, title)
            elif target_kind == "locations" and (it.get("name") or it.get("id")):
                lid = slugify(it.get("id") or it.get("name"))
                meta = {"id": lid, "name": str(it.get("name") or lid), "parent_id": slugify(it["parent_id"]) if it.get("parent_id") else "", "location_type": str(it.get("location_type") or "Place"), "atmosphere": str(it.get("atmosphere") or ""), "secrets_here": str(it.get("secrets_here") or "")}
                target_fp = _resolve_location_path(s_dir / "kb/locations", lid, meta["parent_id"])
                st = _merge_or_create_entity(target_fp, meta, str(it.get("notes") or ""), title)
            elif target_kind == "relationships" and it.get("character_a"):
                rid = slugify(f"{it.get('character_a','a')}-{it.get('character_b','b')}")
                meta = {k: str(it.get(k) or "") for k in ["character_a", "character_b", "public_bond", "secret_dynamic", "power_balance"]}
                meta["id"] = rid
                target_fp = s_dir / "kb/relationships" / f"{rid}.md"
                st = _merge_or_create_entity(target_fp, meta, str(it.get("history") or ""), title)
            elif target_kind == "plotlines" and it.get("title"):
                pid = slugify(it["title"])
                meta = {"id": pid, "title": str(it["title"]), "scope": str(it.get("scope") or "Series"), "status": str(it.get("status") or "active"), "books": "", "characters": str(it.get("characters") or ""), "locations": str(it.get("locations") or ""), "first_appears": str(it.get("first_appears") or ""), "payoff": str(it.get("payoff") or "")}
                target_fp = s_dir / "kb/plotlines" / f"{pid}.md"
                st = _merge_or_create_entity(target_fp, meta, str(it.get("notes") or ""), title)
            else:
                continue
            rel_p = target_fp.relative_to(s_dir).as_posix()
            if st == "created":
                created += 1
                created_paths.append(rel_p)
            else:
                enriched += 1
                enriched_paths.append(rel_p)

        _record_upload_provenance(series_id, job.get("slug", ""), title, created_paths, enriched_paths)
        _auto_commit_series_git(series_id, f"Upload {target_kind}: {title}")
        job.update(status="done", progress="Complete!", summary=f"{target_kind.title()} updated from '{title}': {created} created, {enriched} enriched.")
    except Exception as e:
        job.update(status="error", progress="Failed", error=str(e), summary=f"Error: {e}")


RAG_PLACEHOLDER_RE = re.compile(r"\{\{\s*RAG\s*:\s*([^}]+?)\s*\}\}", flags=re.IGNORECASE)


async def _expand_rag_placeholders(series_id: str, text: str, per_placeholder: int = 3) -> tuple[str, int]:
    """Finds {{RAG: query}} placeholders in uploaded text/chapters and expands them inline with live pgvector research excerpts."""
    matches = list(RAG_PLACEHOLDER_RE.finditer(text))
    if not matches:
        return text, 0
    expanded_count = 0
    out = text
    # Cache identical queries
    cache: Dict[str, str] = {}
    for m in matches:
        full_tag = m.group(0)
        query = m.group(1).strip()
        if query not in cache:
            hits = await _search_research_chunks(series_id, query, limit=per_placeholder)
            if hits:
                block = "\n".join(
                    f"> [{h['title']} ({h['media_type']}, {round(h['score']*100)}%)] {h['content']}"
                    for h in hits
                )
                cache[query] = f"\n[RAG EXPANSION FOR '{query}':\n{block}\n]\n"
                expanded_count += 1
            else:
                cache[query] = f"\n[RAG EXPANSION FOR '{query}': no matching indexed research yet]\n"
        out = out.replace(full_tag, cache[query], 1)
    return out, expanded_count


@app.post("/api/uploads/{slug}/process")
async def process_stored_upload(slug: str, req: ProcessUploadReq):
    target_file = safe_subpath(_uploads_dir(req.series_id), f"{slug}.md")
    if not target_file.exists():
        raise HTTPException(404, "Stored upload not found")
    meta, body = parse_frontmatter(target_file.read_text(encoding="utf-8", errors="ignore"))
    title = meta.get("title") or slug
    effective_model = "planner-deep" if (not req.model or req.model == "smart") else req.model

    # Automatically expand any {{RAG: query}} placeholders using pgvector research
    expanded_body, rag_count = await _expand_rag_placeholders(req.series_id, body)

    job_id = uuid.uuid4().hex[:12]
    AUGMENT_JOBS[job_id] = {
        "job_id": job_id,
        "slug": slug,
        "title": title,
        "target": req.target,
        "status": "running",
        "progress": f"Starting {req.target} on '{title}' ({word_count(expanded_body):,} words" + (f", {rag_count} RAG placeholders expanded)..." if rag_count else ")..."),
        "summary": "",
        "error": None,
    }
    if req.target in {"characters", "locations", "relationships", "plotlines"}:
        asyncio.create_task(_run_single_ontology_pass(job_id, req.series_id, req.target, title, req.instruction, expanded_body, effective_model))
    elif req.target == "books_chapters":
        asyncio.create_task(_run_books_chapters_upload_job(job_id, req.series_id, title, req.instruction, expanded_body, effective_model, slug))
    else:
        asyncio.create_task(_run_augment_job(job_id, req.series_id, req.book_id, req.target, title, req.instruction, expanded_body, [], effective_model))
    return {"job_id": job_id, "status": "running", "title": title, "rag_placeholders_expanded": rag_count}


@app.post("/api/augment")
async def site_wide_augment(
    series_id: str = Form("suburban-secrets"),
    book_id: str = Form(""),
    mode: str = Form("augment_series"),
    title: str = Form("Uploaded Design Material"),
    instruction: str = Form(""),
    text: str = Form(""),
    model: str = Form("planner-deep"),
    files: List[UploadFile] = File(default=[]),
):
    """Cloudflare-proof async augmentation: accepts massive text & multi-file uploads immediately and runs in background with live progress polling."""
    parts: List[str] = []
    file_names: List[str] = []
    if text.strip():
        parts.append(text.strip())
    for uf in files:
        if not uf.filename:
            continue
        raw_bytes = await uf.read()
        extracted = _extract_uploaded_bytes(uf.filename, raw_bytes).strip()
        if extracted:
            file_names.append(uf.filename)
            parts.append(f"=== FILE: {uf.filename} ===\n{extracted}")

    combined = "\n\n".join(parts).strip()
    if not combined:
        raise HTTPException(400, "Please paste text or upload at least one readable file.")

    effective_model = "planner-deep" if (not model or model == "smart") else model
    job_id = uuid.uuid4().hex[:12]
    AUGMENT_JOBS[job_id] = {
        "job_id": job_id,
        "status": "running",
        "progress": f"Queued {word_count(combined):,} words ({len(file_names)} files)...",
        "summary": "",
        "error": None,
    }
    asyncio.create_task(
        _run_augment_job(job_id, series_id, book_id, mode, title, instruction, combined, file_names, effective_model)
    )
    return {"job_id": job_id, "status": "running", "word_count": word_count(combined)}


# ---------------------------------------------------------------------------
# /srv/media Browser, Ingestion Queue & RAG Search
# ---------------------------------------------------------------------------
SUPPORTED_TEXT = {".epub", ".pdf", ".txt", ".md"}
SUPPORTED_AUDIO = {".mp3", ".m4b", ".m4a", ".wav", ".flac", ".ogg"}
SUPPORTED_VIDEO = {".mp4", ".mkv", ".webm", ".avi", ".mov"}


def _classify_media(path: Path) -> Optional[str]:
    ext = path.suffix.lower()
    if ext in SUPPORTED_TEXT:
        return "book"
    if ext in SUPPORTED_AUDIO:
        return "audiobook"
    if ext in SUPPORTED_VIDEO:
        return "video"
    return None


@app.get("/api/media/browse")
def browse_media(path: str = "", q: str = ""):
    if not MEDIA_DIR.exists():
        return {"path": path, "entries": [], "error": "/srv/media not mounted"}
    try:
        target = safe_subpath(MEDIA_DIR, path)
    except ValueError:
        raise HTTPException(400, "Invalid media path")
    if not target.exists() or not target.is_dir():
        raise HTTPException(404, "Directory not found")

    entries = []
    q_low = q.lower().strip()
    for item in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
        if item.name.startswith("."):
            continue
        if q_low and q_low not in item.name.lower():
            continue
        rel = item.relative_to(MEDIA_DIR).as_posix()
        if item.is_dir():
            entries.append({"name": item.name, "path": rel, "is_dir": True, "media_type": "dir"})
        else:
            mtype = _classify_media(item)
            if mtype:
                try:
                    size_mb = round(item.stat().st_size / (1024 * 1024), 2)
                except OSError:
                    size_mb = 0
                entries.append({
                    "name": item.name,
                    "path": rel,
                    "is_dir": False,
                    "media_type": mtype,
                    "size_mb": size_mb,
                })
        if len(entries) >= 250:
            break
    return {"path": path, "entries": entries}


class IngestMediaReq(BaseModel):
    source_path: str
    series_id: str = "suburban-secrets"


@app.post("/api/media/ingest")
def enqueue_media(req: IngestMediaReq):
    try:
        target = safe_subpath(MEDIA_DIR, req.source_path)
    except ValueError:
        raise HTTPException(400, "Invalid path")
    if not target.exists() or not target.is_file():
        raise HTTPException(404, "File not found")
    mtype = _classify_media(target)
    if not mtype:
        raise HTTPException(400, "Unsupported media format")

    with get_conn() as conn:
        row = conn.execute(
            """
            INSERT INTO media_items (series_id, source_path, media_type, title, status)
            VALUES (%s, %s, %s, %s, 'queued')
            ON CONFLICT (source_path) DO UPDATE
            SET status = 'queued', error_message = NULL, updated_at = NOW()
            RETURNING id
            """,
            (req.series_id, req.source_path, mtype, target.stem),
        ).fetchone()
        item_id = row[0]

    r = get_redis()
    r.rpush("inkforge:media_jobs", json.dumps({"media_item_id": item_id}))
    return {"queued": True, "media_item_id": item_id, "media_type": mtype}


@app.get("/api/media/items")
def list_media_items(series_id: str = ""):
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT mi.id, mi.source_path, mi.media_type, mi.title, mi.status, mi.error_message,
                   mi.transcript_preview, mi.chunk_count, mi.duration_seconds, mi.updated_at,
                   (SELECT COUNT(*) FROM research_chunks rc WHERE rc.media_item_id = mi.id AND rc.embedding IS NOT NULL) AS embedded_count
            FROM media_items mi
            ORDER BY mi.updated_at DESC
            LIMIT 100
            """
        ).fetchall()
    return {
        "items": [
            {
                "id": r[0],
                "source_path": r[1],
                "media_type": r[2],
                "title": r[3],
                "status": r[4],
                "error_message": r[5],
                "transcript_preview": r[6],
                "chunk_count": r[7] or 0,
                "embedded_count": r[10] or 0,
                "duration_seconds": r[8] or 0,
                "updated_at": r[9].isoformat() if r[9] else None,
            }
            for r in rows
        ]
    }


@app.get("/api/media/items/{item_id}")
def get_media_item_detail(item_id: int):
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT mi.id, mi.series_id, mi.source_path, mi.media_type, mi.title, mi.status,
                   mi.error_message, mi.full_text, mi.chunk_count, mi.duration_seconds,
                   (SELECT COUNT(*) FROM research_chunks rc WHERE rc.media_item_id = mi.id AND rc.embedding IS NOT NULL) AS embedded_count
            FROM media_items mi
            WHERE mi.id = %s
            """,
            (item_id,),
        ).fetchone()
    if not row:
        raise HTTPException(404, "Media item not found")
    return {
        "id": row[0],
        "series_id": row[1],
        "source_path": row[2],
        "media_type": row[3],
        "title": row[4],
        "status": row[5],
        "error_message": row[6],
        "full_text": row[7] or "",
        "chunk_count": row[8] or 0,
        "duration_seconds": row[9] or 0,
        "embedded_count": row[10] or 0,
    }


@app.delete("/api/media/items/{item_id}")
def delete_media_item(item_id: int):
    with get_conn() as conn:
        conn.execute("DELETE FROM media_items WHERE id = %s", (item_id,))
    return {"deleted": True, "id": item_id}


class IngestFolderReq(BaseModel):
    folder_path: str
    series_id: str = "suburban-secrets"
    max_files: int = 25


@app.post("/api/media/ingest-folder")
def enqueue_media_folder(req: IngestFolderReq):
    try:
        target = safe_subpath(MEDIA_DIR, req.folder_path)
    except ValueError:
        raise HTTPException(400, "Invalid path")
    if not target.exists() or not target.is_dir():
        raise HTTPException(404, "Folder not found")
    queued = []
    r = get_redis()
    with get_conn() as conn:
        for item in sorted(target.rglob("*")):
            if not item.is_file() or item.name.startswith("."):
                continue
            mtype = _classify_media(item)
            if not mtype:
                continue
            rel = item.relative_to(MEDIA_DIR).as_posix()
            row = conn.execute(
                """
                INSERT INTO media_items (series_id, source_path, media_type, title, status)
                VALUES (%s, %s, %s, %s, 'queued')
                ON CONFLICT (source_path) DO UPDATE
                SET status = 'queued', error_message = NULL, updated_at = NOW()
                RETURNING id
                """,
                (req.series_id, rel, mtype, item.stem),
            ).fetchone()
            item_id = row[0]
            r.rpush("inkforge:media_jobs", json.dumps({"media_item_id": item_id}))
            queued.append({"id": item_id, "path": rel, "media_type": mtype})
            if len(queued) >= req.max_files:
                break
    return {"queued_count": len(queued), "items": queued}


SYNC_CATEGORY_FOLDERS = {
    "books": ["books"],
    "audiobooks": ["audiobooks", "podcasts"],
    "podcasts": ["podcasts"],
    "xxx": ["xxx", "AdultTube", "tvshows-nsfw"],
    "all": ["books", "audiobooks", "podcasts", "xxx", "AdultTube", "tvshows-nsfw"],
}


@app.get("/api/media/stats")
def media_stats(series_id: str = "suburban-secrets"):
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT media_type, status, COUNT(*)
            FROM media_items
            WHERE series_id = %s
            GROUP BY media_type, status
            """,
            (series_id,),
        ).fetchall()
        total_chunks_s, embedded_chunks_s = _get_cached_chunk_counts(conn, series_id=series_id)
    by_type: Dict[str, Dict[str, int]] = {}
    totals = {"queued": 0, "processing": 0, "ready": 0, "error": 0}
    for mtype, status, cnt in rows:
        by_type.setdefault(mtype, {"queued": 0, "processing": 0, "ready": 0, "error": 0})
        by_type[mtype][status] = cnt
        if status in totals:
            totals[status] += cnt
    paused = get_redis().get("inkforge:worker_paused") == "1"
    return {
        "paused": paused,
        "totals": totals,
        "by_type": by_type,
        "total_chunks": total_chunks_s,
        "embedded_chunks": embedded_chunks_s,
    }


class SyncMediaReq(BaseModel):
    series_id: str = "suburban-secrets"
    category: str = "books"  # books | audiobooks | xxx | all
    requeue_errors: bool = True


@app.post("/api/media/sync")
def sync_media_library(req: SyncMediaReq):
    folders = SYNC_CATEGORY_FOLDERS.get(req.category)
    if not folders:
        raise HTTPException(400, "Unknown category")
    added = 0
    requeued = 0
    skipped = 0
    pruned = 0
    deduped_hardlinks = 0
    seen_on_disk: set[str] = set()
    seen_inodes: set[tuple[int, int]] = set()
    with get_conn() as conn:
        existing = {
            r[0]: (r[1], r[2])
            for r in conn.execute("SELECT source_path, id, status FROM media_items").fetchall()
        }
        for folder in folders:
            base = MEDIA_DIR / folder
            if not base.exists() or not base.is_dir():
                continue
            # Visit canonical folders before GoogleDrive_Export so Calibre paths win hard-link dedup
            candidates = sorted(
                base.rglob("*"),
                key=lambda p: (1 if "GoogleDrive_Export" in p.parts else 0, p.as_posix()),
            )
            for item in candidates:
                if not item.is_file():
                    continue
                rel_parts = item.relative_to(base).parts
                if any(part.startswith(".") or part == "@eaDir" for part in rel_parts):
                    continue
                mtype = _classify_media(item)
                if not mtype:
                    continue
                try:
                    st_stat = item.stat()
                    ino_key = (st_stat.st_dev, st_stat.st_ino)
                    if ino_key in seen_inodes:
                        deduped_hardlinks += 1
                        continue
                    seen_inodes.add(ino_key)
                except OSError:
                    continue
                rel = item.relative_to(MEDIA_DIR).as_posix()
                seen_on_disk.add(rel)
                if rel in existing:
                    eid, st = existing[rel]
                    if st == "ready" or st in ("queued", "processing"):
                        skipped += 1
                    elif st == "error" and req.requeue_errors:
                        conn.execute(
                            "UPDATE media_items SET status = 'queued', error_message = NULL, updated_at = NOW() WHERE id = %s",
                            (eid,),
                        )
                        requeued += 1
                    else:
                        skipped += 1
                else:
                    conn.execute(
                        """
                        INSERT INTO media_items (series_id, source_path, media_type, title, status)
                        VALUES (%s, %s, %s, %s, 'queued')
                        ON CONFLICT (source_path) DO NOTHING
                        """,
                        (req.series_id, rel, mtype, item.stem),
                    )
                    existing[rel] = (-1, "queued")
                    added += 1
        # Prune moved/deleted files in scanned folders (missing is not an error)
        folder_prefixes = tuple(f"{f}/" for f in folders)
        for rel, (eid, _st) in list(existing.items()):
            if eid > 0 and rel.startswith(folder_prefixes) and rel not in seen_on_disk:
                conn.execute("DELETE FROM media_items WHERE id = %s", (eid,))
                pruned += 1
    return {
        "category": req.category,
        "added": added,
        "requeued_errors": requeued,
        "pruned_missing": pruned,
        "deduped_hardlinks": deduped_hardlinks,
        "skipped_existing": skipped,
    }


@app.post("/api/media/retry-failed")
def retry_failed_media(series_id: str = "suburban-secrets"):
    with get_conn() as conn:
        cur = conn.execute(
            """
            UPDATE media_items
            SET status = 'queued', error_message = NULL, updated_at = NOW()
            WHERE series_id = %s AND status IN ('error', 'processing')
            RETURNING id
            """,
            (series_id,),
        )
        cnt = len(cur.fetchall())
    return {"requeued": cnt}


@app.post("/api/media/worker-pause")
def toggle_worker_pause(paused: bool):
    r = get_redis()
    if paused:
        r.set("inkforge:worker_paused", "1")
    else:
        r.delete("inkforge:worker_paused")
    return {"paused": paused}


class DistillMediaReq(BaseModel):
    item_id: int
    series_id: str = "suburban-secrets"
    focus: str = "Extract key dialogue cadence, sensory details, power dynamics, and procedural/worldbuilding facts useful as writing collateral."


@app.post("/api/media/distill")
async def distill_media_to_collateral(req: DistillMediaReq):
    detail = get_media_item_detail(req.item_id)
    text = detail["full_text"]
    if not text.strip():
        raise HTTPException(400, "Item has no extracted text/transcript yet")
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(420.0, connect=15.0)) as client:
            resp = await client.post(
                f"{LITELLM_BASE_URL}/chat/completions",
                headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
                json={
                    "model": "creative",
                    "messages": [
                        {
                            "role": "system",
                            "content": "You are InkForge's research distiller. Turn raw book excerpts or audio/video transcripts into crisp, structured Markdown writing collateral for a fiction author.",
                        },
                        {
                            "role": "user",
                            "content": f"Source: {detail['title']} ({detail['media_type']})\nGoal: {req.focus}\n\nExcerpt/Transcript:\n{text[:10000]}",
                        },
                    ],
                    "temperature": 0.5,
                },
            )
            resp.raise_for_status()
            notes = resp.json()["choices"][0]["message"]["content"]
    except Exception as e:
        raise HTTPException(502, f"LiteLLM distill failed: {e}")

    slug = "".join(c if c.isalnum() or c == "-" else "-" for c in detail["title"].lower()).strip("-")[:60]
    out_file = safe_subpath(BOOKS_DIR, f"{req.series_id}/kb/research/{slug or 'research-note'}.md")
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(f"# Research Notes: {detail['title']}\n\n*Source: `{detail['source_path']}` ({detail['media_type']})*\n\n{notes}\n", encoding="utf-8")
    return {"saved": True, "path": out_file.relative_to(BOOKS_DIR).as_posix(), "notes": notes}


@app.get("/api/research/search")
async def search_research(q: str, series_id: str = "suburban-secrets"):
    hits = await _search_research_chunks(series_id, q, limit=8)
    return {"query": q, "hits": hits}


# ---------------------------------------------------------------------------
# Public Publishing & Private GitHub Sync
# ---------------------------------------------------------------------------
@app.post("/api/publish/rebuild")
def publish_rebuild():
    catalog = rebuild_published_snapshot()
    return {"published": True, "catalog": catalog, "public_url": PUBLIC_BASE_URL}


class PublishBookReq(BaseModel):
    series_id: str = "suburban-secrets"
    book_id: str = "book-1-the-clean-slate"
    publish: bool = True


@app.post("/api/publish/book")
def publish_book_and_chapters(req: PublishBookReq):
    """Mark a book outline and all drafted chapters as published: true, then rebuild Public Reader + EPUBs."""
    b_dir = safe_subpath(BOOKS_DIR, f"{req.series_id}/{req.book_id}")
    if not b_dir.exists():
        raise HTTPException(404, f"Book not found: {req.series_id}/{req.book_id}")
    outline = b_dir / "outline.md"
    if outline.exists():
        om, ob = parse_frontmatter(outline.read_text(encoding="utf-8", errors="ignore"))
        om["published"] = req.publish
        outline.write_text(dump_frontmatter(om, ob), encoding="utf-8")

    ch_dir = b_dir / "chapters"
    ch_updated = 0
    if ch_dir.exists():
        for cf in sorted(ch_dir.glob("*.md")):
            cm, cb = parse_frontmatter(cf.read_text(encoding="utf-8", errors="ignore"))
            if word_count(cb) >= 150:
                cm["published"] = req.publish
                cf.write_text(dump_frontmatter(cm, cb), encoding="utf-8")
                ch_updated += 1

    _auto_commit_series_git(req.series_id, f"{'Publish' if req.publish else 'Unpublish'} {req.book_id} ({ch_updated} chapters)")
    catalog = rebuild_published_snapshot()
    return {"published": req.publish, "book_id": req.book_id, "chapters_updated": ch_updated, "catalog": catalog, "public_url": PUBLIC_BASE_URL}


# ---------------------------------------------------------------------------
# Substack Reader (Inspiration -> RAG) & Substack Publishing Formatter
# ---------------------------------------------------------------------------
@app.get("/api/substack/feeds")
def get_substack_feeds(series_id: str = "suburban-secrets"):
    return {"feeds": load_saved_feeds(series_id)}


class SubstackFeedReq(BaseModel):
    series_id: str = "suburban-secrets"
    url: str
    name: str = ""


@app.post("/api/substack/feeds")
def add_substack_feed(req: SubstackFeedReq):
    try:
        feeds = save_feed(req.series_id, req.url, req.name)
        return {"feeds": feeds}
    except Exception as e:
        raise HTTPException(400, str(e))


@app.delete("/api/substack/feeds")
def del_substack_feed(feed_url: str, series_id: str = "suburban-secrets"):
    return {"feeds": remove_feed(series_id, feed_url)}


@app.get("/api/substack/fetch")
async def read_substack_feed(url: str):
    try:
        return await fetch_substack_feed(url)
    except Exception as e:
        raise HTTPException(502, f"Could not fetch Substack RSS feed: {e}")


class SubstackIngestReq(BaseModel):
    series_id: str = "suburban-secrets"
    title: str
    link: str = ""
    text: str


@app.post("/api/substack/ingest")
async def substack_ingest(req: SubstackIngestReq):
    try:
        return await ingest_substack_post(req.series_id, req.title, req.link, req.text, _embed_query)
    except Exception as e:
        raise HTTPException(500, f"Ingest failed: {e}")


@app.get("/api/substack/export")
def substack_export(path: str, include_footer: bool = True):
    try:
        return format_chapter_for_substack(path, PUBLIC_BASE_URL, include_footer=include_footer)
    except FileNotFoundError:
        raise HTTPException(404, "Chapter not found")
    except Exception as e:
        raise HTTPException(400, str(e))


def _run_git(args: List[str]) -> str:
    env = os.environ.copy()
    env["GIT_AUTHOR_NAME"] = GIT_AUTHOR_NAME
    env["GIT_AUTHOR_EMAIL"] = GIT_AUTHOR_EMAIL
    env["GIT_COMMITTER_NAME"] = GIT_AUTHOR_NAME
    env["GIT_COMMITTER_EMAIL"] = GIT_AUTHOR_EMAIL
    proc = subprocess.run(
        ["git", "-C", str(WORKSPACE_DIR)] + args,
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip())
    return proc.stdout.strip()


@app.get("/api/git/status")
def git_status(series_id: str = "suburban-secrets"):
    s_dir = safe_subpath(BOOKS_DIR, series_id)
    repo_full = _series_repo_name(series_id)
    if not (s_dir / ".git").exists():
        return {
            "ok": False,
            "initialized": False,
            "repo": repo_full,
            "url": f"https://github.com/{repo_full}",
            "error": "Series Git repo not initialized yet. Tap 'Init Private Repo' to create it.",
        }
    try:
        status = _run_git_in(s_dir, ["status", "--short"])
        log = _run_git_in(s_dir, ["log", "-n", "10", "--oneline"])
        tags = _run_git_in(s_dir, ["tag", "--sort=-creatordate"])
        return {
            "ok": True,
            "initialized": True,
            "repo": repo_full,
            "url": f"https://github.com/{repo_full}",
            "status": status,
            "log": log,
            "tags": tags,
        }
    except Exception as e:
        return {"ok": False, "initialized": True, "error": str(e), "repo": repo_full}


class InitSeriesGitReq(BaseModel):
    series_id: str


@app.post("/api/git/series/init")
async def init_series_git(req: InitSeriesGitReq):
    try:
        return await _ensure_series_github_repo(req.series_id)
    except Exception as e:
        raise HTTPException(500, f"Could not initialize series GitHub repo: {e}")


class GitPushReq(BaseModel):
    series_id: str = "suburban-secrets"
    message: str = "InkForge series update"
    tag: str = ""


class ElaborateCharacterReq(BaseModel):
    series_id: str = "suburban-secrets"
    model: str = "smart"


@app.post("/api/entities/characters/{slug}/elaborate")
async def elaborate_character_tabs_from_body(slug: str, req: ElaborateCharacterReq):
    """Pulls latest Git edits, reads the character's full Backstory/Autobiography, and richly populates
    Public Face, Secret Life & Desires, Voice & Mannerisms, and Character Arc without losing a word of body."""
    s_dir = safe_subpath(BOOKS_DIR, req.series_id)
    # Pull any fresh edits made directly in GitHub first
    if (s_dir / ".git").exists() and GITHUB_TOKEN:
        try:
            repo_full = _series_repo_name(req.series_id)
            auth_url = f"https://x-access-token:{GITHUB_TOKEN}@github.com/{repo_full}.git"
            _run_git_in(s_dir, ["pull", "--rebase", "--autostash", auth_url, "main"])
        except Exception:
            pass
    target = safe_subpath(BOOKS_DIR, f"{req.series_id}/kb/characters/{slug}.md")
    if not target.exists():
        raise HTTPException(404, f"Character '{slug}' not found")
    meta, body = parse_frontmatter(target.read_text(encoding="utf-8", errors="ignore"))
    if len(body.strip()) < 80:
        raise HTTPException(400, "Add biography/notes to Backstory & Notes (or in GitHub under '## Autobiography / Source Material') first.")
    effective_model = _normalize_model(req.model or "smart")
    # Pull live pgvector research excerpts from any RAG_QUERY cues embedded in the character dossier
    char_rag_block = ""
    char_rag_sources: List[str] = []
    char_rag_pending: List[str] = []
    rag_queries = _extract_character_rag_queries(body)
    if rag_queries:
        rag_snippets: List[str] = []
        seen_sigs: set[tuple[str, str]] = set()
        for q in rag_queries[:4]:
            raw_hits = await _search_research_chunks(req.series_id, q, limit=2)
            strong_hits = [h for h in raw_hits if float(h.get("score") or 0.0) >= 0.28]
            if not strong_hits:
                char_rag_pending.append(q)
                continue
            for h in strong_hits:
                sig = (str(h.get("title") or ""), str(h.get("content") or "")[:120])
                if sig in seen_sigs:
                    continue
                seen_sigs.add(sig)
                char_rag_sources.append(h["title"])
                rag_snippets.append(f"[{h['title']}]\n{h['content'][:900]}")
        if rag_snippets:
            char_rag_block = "\n\n=== GROUNDED RESEARCH EXCERPTS (pgvector RAG) ===\n" + "\n\n".join(rag_snippets[:6])

    char_reviews = _collect_linked_reviews(req.series_id, target_id=slug, target_type="characters")
    char_rev_block = (
        "\n\n=== OPEN EDITORIAL CRITIQUE COMMENTS FOR THIS CHARACTER ===\n"
        + "\n\n".join(f"[{r['title']}]\n{r['summary']}" for r in char_reviews)
        if char_reviews
        else ""
    )

    sys_prompt = (
        "You are InkForge's Character Architect. Read the author's full character biography/autobiography and any "
        "pgvector research excerpts below, and richly break them out into the 4 structured character tabs as "
        "multi-paragraph, concrete British English prose (preserving exact physical traits, wardrobe, brands, "
        "fragrances, music, career history, lovers, secrets, clinical/tactical grounding, quotes, and book arcs). "
        "Return ONLY a valid JSON object (no markdown fences):\n"
        '{"age":"","role":"","public_face":"","secret_life":"","voice":"","arc":""}\n'
        "Leave age/role empty if already accurate; never output placeholder text like 'Not specified'."
    )
    async with httpx.AsyncClient(timeout=180.0) as client:
        data = await _llm_json_object(
            client,
            effective_model,
            sys_prompt,
            f"Character: {meta.get('name', slug)}\n\n{body[:18000]}{char_rag_block}{char_rev_block}",
        )
    if not data:
        raise HTTPException(502, "Model did not return structured character fields")
    for k in ["age", "role", "public_face", "secret_life", "voice", "arc"]:
        val = str(data.get(k) or "").strip()
        if val and not _is_placeholder_val(val):
            meta[k] = val
    meta["id"] = slug
    target.write_text(dump_frontmatter(meta, body), encoding="utf-8")
    _auto_commit_series_git(req.series_id, f"Elaborate character tabs for {slug}")
    return {
        "ok": True,
        "id": slug,
        "meta": meta,
        "rag_sources": sorted(set(char_rag_sources)),
        "rag_pending": char_rag_pending,
    }


@app.get("/api/git/diff/{commit_hash}")
def git_commit_diff(commit_hash: str, series_id: str = "suburban-secrets"):
    """Return the stat summary and unified diff of a specific Git commit so authors can inspect version differences."""
    if not re.fullmatch(r"[0-9a-fA-F]{4,40}", commit_hash):
        raise HTTPException(400, "Invalid commit hash")
    s_dir = safe_subpath(BOOKS_DIR, series_id)
    if not (s_dir / ".git").exists():
        raise HTTPException(400, "Series Git repo not initialized")
    try:
        stat = _run_git_in(s_dir, ["show", "--stat", "--format=fuller", commit_hash])
        diff = _run_git_in(s_dir, ["show", "--format=", commit_hash])
        return {"ok": True, "commit": commit_hash, "stat": stat, "diff": diff[:18000]}
    except Exception as e:
        raise HTTPException(500, f"Could not inspect commit {commit_hash}: {e}")


class GitRevertReq(BaseModel):
    series_id: str = "suburban-secrets"
    commit_hash: str


@app.post("/api/git/revert")
async def git_revert_commit(req: GitRevertReq):
    """Non-destructively unpick/revert a specific commit (manual GitHub edit, AI ghostwrite, or augmentation) and push."""
    if not re.fullmatch(r"[0-9a-fA-F]{4,40}", req.commit_hash):
        raise HTTPException(400, "Invalid commit hash")
    s_dir = safe_subpath(BOOKS_DIR, req.series_id)
    if not (s_dir / ".git").exists():
        raise HTTPException(400, "Series Git repo not initialized")
    try:
        with _git_lock(req.series_id):
            _run_git_in(s_dir, ["revert", "--no-edit", req.commit_hash])
            if GITHUB_TOKEN:
                repo_full = _series_repo_name(req.series_id)
                auth_url = f"https://x-access-token:{GITHUB_TOKEN}@github.com/{repo_full}.git"
                _run_git_in(s_dir, ["push", auth_url, "HEAD:main"])
        return {"ok": True, "reverted": req.commit_hash}
    except Exception as e:
        # Abort any half-finished conflict revert cleanly so repo is never left dirty
        try:
            _run_git_in(s_dir, ["revert", "--abort"])
        except Exception:
            pass
        raise HTTPException(500, f"Could not revert commit {req.commit_hash}: {e}")


@app.post("/api/git/pull")
async def git_pull_series(req: InitSeriesGitReq):
    """Pull latest edits authored directly in GitHub/Git into the live InkForge workspace."""
    s_dir = safe_subpath(BOOKS_DIR, req.series_id)
    if not (s_dir / ".git").exists():
        raise HTTPException(400, "Series Git repo not initialized")
    repo_full = _series_repo_name(req.series_id)
    try:
        if GITHUB_TOKEN:
            auth_url = f"https://x-access-token:{GITHUB_TOKEN}@github.com/{repo_full}.git"
            out = _run_git_in(s_dir, ["pull", "--rebase", "--autostash", auth_url, "main"])
        else:
            out = _run_git_in(s_dir, ["pull", "--rebase", "--autostash", "origin", "main"])
        return {"ok": True, "repo": repo_full, "output": out or "Already up to date."}
    except Exception as e:
        raise HTTPException(500, f"Git pull failed: {e}")


@app.post("/api/git/sync")
async def git_sync(req: GitPushReq):
    s_dir = safe_subpath(BOOKS_DIR, req.series_id)
    if not (s_dir / ".git").exists():
        await _ensure_series_github_repo(req.series_id)
    repo_full = _series_repo_name(req.series_id)
    try:
        _run_git_in(s_dir, ["add", "."])
        status = _run_git_in(s_dir, ["status", "--porcelain"])
        committed = False
        if status.strip():
            _run_git_in(s_dir, ["commit", "-m", req.message])
            committed = True
        tag_created = None
        if req.tag.strip():
            clean_tag = "".join(c if c.isalnum() or c in "-._" else "-" for c in req.tag.strip())
            _run_git_in(s_dir, ["tag", "-f", clean_tag])
            tag_created = clean_tag
        pushed = False
        pulled = False
        if GITHUB_TOKEN:
            auth_url = f"https://x-access-token:{GITHUB_TOKEN}@github.com/{repo_full}.git"
            try:
                _run_git_in(s_dir, ["pull", "--rebase", "--autostash", auth_url, "main"])
                pulled = True
            except Exception:
                pass
            _run_git_in(s_dir, ["push", auth_url, "HEAD:main"])
            if tag_created:
                _run_git_in(s_dir, ["push", "-f", auth_url, tag_created])
            pushed = True
        return {"ok": True, "repo": repo_full, "committed": committed, "pulled": pulled, "pushed": pushed, "tag": tag_created}
    except Exception as e:
        raise HTTPException(500, f"Series Git sync failed: {e}")


# ---------------------------------------------------------------------------
# Natural Audiobook Text-to-Speech (Kokoro-FastAPI + Audiobookshelf Sync)
# ---------------------------------------------------------------------------
UK_NARRATOR_VOICES = [
    {"id": "bf_emma", "label": "Emma (British Female — Warm, Poised / Gemma POV)"},
    {"id": "bf_isabella", "label": "Isabella (British Female — Crisp, Deep / Croft & Maria)"},
    {"id": "bf_alice", "label": "Alice (British Female — Clear Literary)"},
    {"id": "bf_lily", "label": "Lily (British Female — Soft, Intimate)"},
    {"id": "bm_george", "label": "George (British Male — Refined / Dr. Vance)"},
    {"id": "bm_lewis", "label": "Lewis (British Male — Grounded Northern/Midlands)"},
    {"id": "bm_daniel", "label": "Daniel (British Male — Measured Thriller)"},
    {"id": "bm_fable", "label": "Fable (British Male — Characterful)"},
]

US_NARRATOR_VOICES = [
    {"id": "af_heart", "label": "Heart (American Female — Warm Expressive)"},
    {"id": "af_bella", "label": "Bella (American Female — Smooth Fiction)"},
    {"id": "af_sarah", "label": "Sarah (American Female — Clear Crisp)"},
    {"id": "af_nova", "label": "Nova (American Female — Modern Bright)"},
    {"id": "am_adam", "label": "Adam (American Male — Deep Authoritative)"},
    {"id": "am_michael", "label": "Michael (American Male — Warm Baritone)"},
    {"id": "am_onyx", "label": "Onyx (American Male — Dark Noir)"},
    {"id": "am_echo", "label": "Echo (American Male — Youthful)"},
]


def _markdown_to_spoken_prose(md_text: str) -> str:
    """Strip HTML comments, markdown syntax, and scene dividers into clean spoken audiobook text."""
    txt = re.sub(r"<!--[\s\S]*?-->", "", md_text or "")
    txt = re.sub(r"^#{1,6}\s+", "", txt, flags=re.MULTILINE)
    txt = re.sub(r"^\s*(?:---|\*\*\*|\*\s+\*\s+\*)\s*$", "\n", txt, flags=re.MULTILINE)
    txt = re.sub(r"\*{1,3}([^*]+)\*{1,3}", r"\1", txt)
    txt = re.sub(r"_{1,2}([^_]+)_{1,2}", r"\1", txt)
    txt = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", txt)
    txt = re.sub(r"\n{3,}", "\n\n", txt)
    return txt.strip()


def _chunk_spoken_text(text: str, max_chars: int = 1500) -> List[str]:
    """Split spoken prose at paragraph/sentence boundaries for smooth TTS synthesis."""
    chunks: List[str] = []
    cur: List[str] = []
    cur_len = 0
    for para in re.split(r"\n\s*\n", text):
        p = para.strip()
        if not p:
            continue
        if len(p) > max_chars:
            # Split long paragraphs by sentence
            sents = re.split(r"(?<=[.!?])\s+", p)
            for s in sents:
                if cur and cur_len + len(s) + 1 > max_chars:
                    chunks.append(" ".join(cur))
                    cur, cur_len = [s], len(s)
                else:
                    cur.append(s)
                    cur_len += len(s) + 1
        elif cur and cur_len + len(p) + 2 > max_chars:
            chunks.append("\n\n".join(cur))
            cur, cur_len = [p], len(p)
        else:
            cur.append(p)
            cur_len += len(p) + 2
    if cur:
        chunks.append("\n\n".join(cur))
    return chunks


class ChapterAudioReq(BaseModel):
    series_id: str = "suburban-secrets"
    chapter_path: str
    voice: Optional[str] = None
    speed: float = 1.0
    soundtrack: str = "auto"
    cast_mode: bool = True


class BookIntroReq(BaseModel):
    series_id: str = "suburban-secrets"
    book_id: str
    voice: Optional[str] = None
    soundtrack: str = "auto"
    include_tease: bool = True


class VoicePreviewReq(BaseModel):
    voice: str = "vv_emma"
    text: str = ""


def _resolve_series_author_voice(series_id: str) -> str:
    """Resolve the linked Author Persona's voice_tts_id for a series, defaulting to vv_emma."""
    if not AUTHORS_DIR.exists():
        return "vv_emma"
    fallback_voice = ""
    for a_dir in sorted(AUTHORS_DIR.iterdir()):
        if not a_dir.is_dir() or not (a_dir / "persona.md").exists():
            continue
        item = _read_author_persona(a_dir)
        meta = item.get("meta") or {}
        v = str(meta.get("voice_tts_id") or "").strip()
        if v and not fallback_voice:
            fallback_voice = v
        linked = meta.get("linked_series") or []
        if isinstance(linked, str):
            linked = [x.strip() for x in linked.split(",") if x.strip()]
        if series_id in linked and v:
            return v
    return fallback_voice or "vv_emma"


SOUNDTRACK_PRESETS = [
    {"id": "auto", "name": "Auto-Match Book Genre & Mood"},
    {"id": "noir_ambient", "name": "Noir Ambient & Rain (-25dB)"},
    {"id": "tension_pulse", "name": "Thriller Tension Drone (-26dB)"},
    {"id": "warm_acoustic", "name": "Warm Late-Night Room (-26dB)"},
    {"id": "none", "name": "Voice Only (No Soundtrack)"},
]


def _pick_book_soundtrack(series_id: str, book_id: str, requested: str) -> str:
    """Resolve 'auto' soundtrack to a book-relevant /srv/media/music track or ambient preset."""
    req_st = (requested or "auto").strip()
    if req_st not in ("auto", "book_auto"):
        return req_st
    text_blob = ""
    try:
        s_dir = safe_subpath(BOOKS_DIR, series_id)
        for p in (s_dir / "series-bible.md", s_dir / book_id / "outline.md"):
            if p.exists():
                text_blob += " " + p.read_text(encoding="utf-8", errors="ignore")[:2500].lower()
    except Exception:
        pass
    music_dir = Path("/srv/media/music")
    if music_dir.exists():
        mood_kw = ["noir", "thriller", "suspense", "piano", "ambient", "dark", "cello", "acoustic", "romance"]
        active_kw = [k for k in mood_kw if k in text_blob]
        if active_kw:
            for mp3 in music_dir.rglob("*.mp3"):
                low = f"{mp3.parent.name} {mp3.stem}".lower()
                if any(k in low for k in active_kw):
                    return str(mp3)
    if any(w in text_blob for w in ("thriller", "extort", "crime", "murder", "police", "blackmail")):
        return "tension_pulse"
    if any(w in text_blob for w in ("romance", "intimate", "warm", "family", "domestic")):
        return "warm_acoustic"
    return "noir_ambient"


@app.get("/api/audio/soundtracks")
def list_audio_soundtracks():
    tracks = list(SOUNDTRACK_PRESETS)
    music_dir = Path("/srv/media/music")
    if music_dir.exists():
        count = 0
        for p in music_dir.rglob("*.mp3"):
            tracks.append({"id": str(p), "name": f"Music: {p.parent.name} — {p.stem}"})
            count += 1
            if count >= 25:
                break
    return {"soundtracks": tracks}


def _mix_soundtrack_ffmpeg(voice_mp3: bytes, soundtrack: str) -> bytes:
    """Mix a subtle ducked ambient underscore or /srv/media/music track behind Kokoro narration."""
    st = (soundtrack or "none").strip()
    if not st or st == "none":
        return voice_mp3
    if not shutil.which("ffmpeg"):
        return voice_mp3

    import tempfile
    with tempfile.TemporaryDirectory(prefix="ink_mix_") as tmp:
        tmp_dir = Path(tmp)
        v_path = tmp_dir / "voice.mp3"
        out_path = tmp_dir / "mixed.mp3"
        v_path.write_bytes(voice_mp3)

        music_path = Path(st) if st.startswith("/srv/media/music/") else None
        if music_path and music_path.exists() and music_path.is_file():
            cmd = [
                "ffmpeg", "-y",
                "-i", str(v_path),
                "-stream_loop", "-1", "-i", str(music_path),
                "-filter_complex",
                "[1:a]volume=0.07,lowpass=f=2200[bg];"
                "[bg][0:a]sidechaincompress=threshold=0.02:ratio=6:attack=40:release=400[ducked];"
                "[0:a][ducked]amix=inputs=2:duration=first:normalize=0,afade=t=in:st=0:d=1.2[out]",
                "-map", "[out]", "-c:a", "libmp3lame", "-b:a", "128k", str(out_path),
            ]
        else:
            if st == "tension_pulse":
                lavfi = "anoisesrc=color=pink:amplitude=0.012:r=24000,lowpass=f=240[n];sine=f=55:r=24000,volume=0.018[s1];sine=f=82.41:r=24000,volume=0.012[s2];[n][s1][s2]amix=inputs=3:normalize=0"
            elif st == "warm_acoustic":
                lavfi = "anoisesrc=color=brown:amplitude=0.012:r=24000,lowpass=f=280[n];sine=f=98:r=24000,volume=0.014[s1];sine=f=146.83:r=24000,volume=0.010[s2];[n][s1][s2]amix=inputs=3:normalize=0"
            else:  # noir_ambient
                lavfi = "anoisesrc=color=brown:amplitude=0.016:r=24000,lowpass=f=320[n];sine=f=73.42:r=24000,volume=0.016[s1];sine=f=110:r=24000,volume=0.011[s2];[n][s1][s2]amix=inputs=3:normalize=0"

            cmd = [
                "ffmpeg", "-y",
                "-i", str(v_path),
                "-f", "lavfi", "-i", lavfi,
                "-filter_complex",
                "[1:a]volume=0.45[bg];"
                "[bg][0:a]sidechaincompress=threshold=0.02:ratio=4:attack=50:release=450[ducked];"
                "[0:a][ducked]amix=inputs=2:duration=first:normalize=0,afade=t=in:st=0:d=1.2[out]",
                "-map", "[out]", "-c:a", "libmp3lame", "-b:a", "128k", str(out_path),
            ]

        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if proc.returncode == 0 and out_path.exists() and out_path.stat().st_size > 1000:
            return out_path.read_bytes()
    return voice_mp3


VIBEVOICE_VOICES = [
    {"id": "vv_emma", "label": "VibeVoice Emma — Expressive Literary F"},
    {"id": "vv_grace", "label": "VibeVoice Grace — Warm Dramatic F"},
    {"id": "vv_carter", "label": "VibeVoice Carter — Crisp Thriller M"},
    {"id": "vv_davis", "label": "VibeVoice Davis — Deep Noir M"},
    {"id": "vv_frank", "label": "VibeVoice Frank — Grounded M"},
    {"id": "vv_mike", "label": "VibeVoice Mike — Conversational M"},
]


async def _resolve_vibevoice_endpoint() -> tuple[str, Dict[str, str], str]:
    """Resolve VibeVoice endpoint in priority order: LiteLLM -> Predator GPU -> local CPU."""
    # 1. Check LiteLLM gateway first if it exposes a vibevoice/tts route
    try:
        headers = {"Authorization": f"Bearer {LITELLM_API_KEY}"} if LITELLM_API_KEY else {}
        async with httpx.AsyncClient(timeout=1.5) as client:
            mr = await client.get(f"{LITELLM_BASE_URL}/models", headers=headers)
            if mr.status_code == 200:
                ids = {str(m.get("id", "")).lower() for m in mr.json().get("data", [])}
                if "vibevoice" in ids:
                    return VIBEVOICE_BASE_URL if not LITELLM_BASE_URL else LITELLM_BASE_URL, headers, "litellm"
    except Exception:
        pass
    # 2. Check Predator RTX 4070S GPU service directly
    if VIBEVOICE_GPU_URL:
        try:
            async with httpx.AsyncClient(timeout=1.5) as client:
                gr = await client.get(f"{VIBEVOICE_GPU_URL.rsplit('/v1', 1)[0]}/health")
                if gr.status_code == 200 and bool(gr.json().get("loaded")):
                    return VIBEVOICE_GPU_URL, {}, "predator_gpu"
        except Exception:
            pass
    # 3. Fallback to local CPU VibeVoice service
    return VIBEVOICE_BASE_URL, {}, "cpu"


_CUSTOM_VOICES_DIR = Path(os.getenv("WORKSPACE_DIR", "/workspace")) / "voices"


def _load_custom_voices() -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if not _CUSTOM_VOICES_DIR.exists():
        return out
    for jf in sorted(_CUSTOM_VOICES_DIR.glob("vv_custom_*.json")):
        try:
            meta = json.loads(jf.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(meta, dict) and meta.get("id"):
                out.append(meta)
        except Exception:
            pass
    return out


def _shape_audio_ffmpeg(audio_bytes: bytes, pitch_semitones: float = 0.0, speed: float = 1.0, warmth: str = "neutral", out_fmt: str = "mp3") -> bytes:
    if not shutil.which("ffmpeg"):
        return audio_bytes
    if abs(pitch_semitones) < 0.05 and abs(speed - 1.0) < 0.02 and warmth == "neutral" and out_fmt == "mp3":
        return audio_bytes
    import tempfile
    with tempfile.TemporaryDirectory(prefix="ink_vshape_") as tmp:
        td = Path(tmp)
        inp = td / "in.mp3"
        out = td / f"out.{out_fmt}"
        inp.write_bytes(audio_bytes)
        filters = []
        sr = 24000
        if abs(pitch_semitones) >= 0.05:
            factor = 2.0 ** (max(-6.0, min(6.0, pitch_semitones)) / 12.0)
            inv = 1.0 / factor
            filters.append(f"asetrate={int(sr * factor)},aresample={sr},atempo={inv:.4f}")
        spd = max(0.75, min(1.35, float(speed or 1.0)))
        if abs(spd - 1.0) >= 0.02:
            filters.append(f"atempo={spd:.4f}")
        if warmth == "warm":
            filters.append("equalizer=f=180:t=q:w=1.2:g=3.5,equalizer=f=4500:t=q:w=1.5:g=-2.5")
        elif warmth == "crisp":
            filters.append("equalizer=f=220:t=q:w=1.2:g=-2.0,equalizer=f=3200:t=q:w=1.5:g=3.5")
        af = ",".join(filters) if filters else "anull"
        cmd = ["ffmpeg", "-y", "-i", str(inp), "-af", af, "-ar", str(sr), "-ac", "1"]
        if out_fmt == "mp3":
            cmd += ["-c:a", "libmp3lame", "-b:a", "128k"]
        else:
            cmd += ["-c:a", "pcm_s16le"]
        cmd.append(str(out))
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if proc.returncode == 0 and out.exists() and out.stat().st_size > 500:
            return out.read_bytes()
    return audio_bytes


class CustomVoiceCreateReq(BaseModel):
    name: str
    source: str = "kokoro"  # kokoro | media
    base_voice: str = "bm_lewis"
    media_path: str = ""
    pitch_semitones: float = 0.0
    speed: float = 1.0
    warmth: str = "neutral"  # neutral | warm | crisp


@app.get("/api/audio/voices")
async def list_audio_voices():
    kokoro_online = False
    vv_online = False
    vv_loaded = False
    vv_backend = "cpu"
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            r = await client.get(f"{TTS_BASE_URL.rsplit('/v1', 1)[0]}/health")
            kokoro_online = r.status_code == 200
    except Exception:
        pass
    vv_url, _, vv_backend = await _resolve_vibevoice_endpoint()
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            if vv_backend == "litellm":
                vv_online, vv_loaded = True, True
            else:
                vr = await client.get(f"{vv_url.rsplit('/v1', 1)[0]}/health")
                if vr.status_code == 200:
                    vv_online = True
                    vv_loaded = bool(vr.json().get("loaded"))
    except Exception:
        pass
    custom = _load_custom_voices()
    return {
        "online": kokoro_online or vv_online,
        "kokoro_online": kokoro_online,
        "vibevoice_online": vv_online,
        "vibevoice_loaded": vv_loaded,
        "vibevoice_on_demand": True,
        "vibevoice_backend": vv_backend,
        "custom_voices": custom,
        "voices": custom + VIBEVOICE_VOICES + UK_NARRATOR_VOICES + US_NARRATOR_VOICES,
        "tts_url": TTS_BASE_URL,
        "vibevoice_url": vv_url,
    }


@app.post("/api/audio/voices/custom")
async def create_custom_voice(req: CustomVoiceCreateReq):
    """Auto-create and lock a custom voice from a Kokoro accent+shaping or a /srv/media audiobook sample (no manual WAV upload)."""
    slug = _slugify(req.name, 40)
    if not slug:
        raise HTTPException(400, "Voice name is required")
    vid = f"vv_custom_{slug}"
    _CUSTOM_VOICES_DIR.mkdir(parents=True, exist_ok=True)
    wav_path = _CUSTOM_VOICES_DIR / f"{vid}.wav"
    json_path = _CUSTOM_VOICES_DIR / f"{vid}.json"

    sample_sentence = "Rain tapped against the window as Detective Croft turned the brass key and stepped into the quiet hall."
    if req.source == "media":
        cand: Optional[Path] = None
        if req.media_path.strip():
            p = safe_subpath(MEDIA_DIR, req.media_path.strip())
            if p.exists() and p.is_file():
                cand = p
        if cand is None:
            for folder in ("audiobooks", "podcasts"):
                d = MEDIA_DIR / folder
                if d.exists():
                    for f in d.rglob("*"):
                        if f.is_file() and f.suffix.lower() in {".mp3", ".m4b", ".m4a", ".wav"}:
                            cand = f
                            break
                if cand:
                    break
        if not cand:
            raise HTTPException(404, "No audio file found in /srv/media/audiobooks or podcasts")
        if not shutil.which("ffmpeg"):
            raise HTTPException(500, "ffmpeg is required to sample audio")
        proc = subprocess.run(
            ["ffmpeg", "-y", "-ss", "45", "-t", "12", "-i", str(cand), "-vn", "-ar", "24000", "-ac", "1", "-c:a", "pcm_s16le", str(wav_path)],
            capture_output=True, text=True, timeout=60,
        )
        if proc.returncode != 0 or not wav_path.exists():
            raise HTTPException(502, f"Failed to extract reference clip: {proc.stderr[-300:]}")
        raw_mp3 = subprocess.run(
            ["ffmpeg", "-y", "-i", str(wav_path), "-c:a", "libmp3lame", "-b:a", "128k", "-f", "mp3", "pipe:1"],
            capture_output=True, timeout=30,
        ).stdout
        shaped_wav = _shape_audio_ffmpeg(raw_mp3, req.pitch_semitones, req.speed, req.warmth, out_fmt="wav")
        wav_path.write_bytes(shaped_wav)
        source_desc = cand.relative_to(MEDIA_DIR).as_posix()
    else:
        async with httpx.AsyncClient(timeout=60.0) as client:
            r = await client.post(
                f"{TTS_BASE_URL}/audio/speech",
                json={"model": "kokoro", "input": sample_sentence, "voice": req.base_voice or "bm_lewis", "response_format": "mp3", "speed": 1.0},
            )
            r.raise_for_status()
        shaped_wav = _shape_audio_ffmpeg(r.content, req.pitch_semitones, req.speed, req.warmth, out_fmt="wav")
        wav_path.write_bytes(shaped_wav)
        source_desc = req.base_voice or "bm_lewis"

    meta = {
        "id": vid,
        "label": f"Custom: {req.name.strip()} ({source_desc})",
        "name": req.name.strip(),
        "source": req.source,
        "base_voice": req.base_voice or "bm_lewis",
        "source_desc": source_desc,
        "pitch_semitones": float(req.pitch_semitones),
        "speed": float(req.speed),
        "warmth": req.warmth,
        "ref_wav": wav_path.name,
    }
    json_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    # Pre-cache preview MP3
    cache_file = PUBLISHED_AUDIO_DIR / "_previews" / f"{vid}.mp3"
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    if shutil.which("ffmpeg"):
        mp3_bytes = subprocess.run(
            ["ffmpeg", "-y", "-i", str(wav_path), "-c:a", "libmp3lame", "-b:a", "128k", "-f", "mp3", "pipe:1"],
            capture_output=True, timeout=30,
        ).stdout
        if mp3_bytes:
            cache_file.write_bytes(mp3_bytes)
    return {"ok": True, "voice": meta, "preview_url": f"/api/audio/file/_previews/{vid}.mp3"}


@app.delete("/api/audio/voices/custom/{voice_id}")
def delete_custom_voice(voice_id: str):
    vid = re.sub(r"[^a-zA-Z0-9_-]", "", voice_id)
    for ext in (".json", ".wav"):
        p = _CUSTOM_VOICES_DIR / f"{vid}{ext}"
        if p.exists():
            p.unlink()
    return {"deleted": True, "id": vid}


@app.post("/api/audio/preview")
async def preview_narrator_voice(req: VoicePreviewReq):
    """Synthesise (and cache) a short narrator voice audition clip for Persona / Studio preview."""
    voice_id = re.sub(r"[^a-zA-Z0-9_-]", "", (req.voice or "vv_emma").strip()) or "vv_emma"
    custom_text = (req.text or "").strip()
    cache_file = PUBLISHED_AUDIO_DIR / "_previews" / f"{voice_id}.mp3"
    if not custom_text and cache_file.exists() and cache_file.stat().st_size > 1000:
        return {
            "ok": True,
            "url": f"/api/audio/file/_previews/{voice_id}.mp3",
            "voice": voice_id,
            "cached": True,
            "bytes": cache_file.stat().st_size,
        }
    sample_text = custom_text or "Rain tapped the glass as she turned the final page."
    if voice_id.startswith("vv_custom_"):
        vv_ep = await _resolve_vibevoice_endpoint()
        async with httpx.AsyncClient(timeout=180.0) as client:
            content = await _synth_tts_segment(client, sample_text[:500], voice_id, 1.0, vv_ep)
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_bytes(content)
        return {"ok": True, "url": f"/api/audio/file/_previews/{voice_id}.mp3", "voice": voice_id, "cached": False, "bytes": len(content)}
    use_vv = voice_id.startswith("vv_")
    vv_headers: Dict[str, str] = {}
    if use_vv:
        base_url, vv_headers, _ = await _resolve_vibevoice_endpoint()
    else:
        base_url = TTS_BASE_URL
    model_name = "vibevoice" if use_vv else "kokoro"
    try:
        async with httpx.AsyncClient(timeout=(180.0 if use_vv else 60.0)) as client:
            r = await client.post(
                f"{base_url}/audio/speech",
                headers=vv_headers,
                json={
                    "model": model_name,
                    "input": sample_text[:500],
                    "voice": voice_id,
                    "response_format": "mp3",
                    "speed": 1.0,
                },
            )
            r.raise_for_status()
    except Exception as e:
        raise HTTPException(502, f"Voice preview failed ({voice_id}): {e}")
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_bytes(r.content)
    return {
        "ok": True,
        "url": f"/api/audio/file/_previews/{voice_id}.mp3",
        "voice": voice_id,
        "cached": False,
        "bytes": len(r.content),
    }


_VIBEVOICE_CLIENT_LOCK = asyncio.Lock()


def _load_character_voice_map(series_id: str) -> Dict[str, str]:
    """Return {lowercase name/first_name/id: voice_tts_id} for characters with an assigned voice."""
    out: Dict[str, str] = {}
    c_dir = safe_subpath(BOOKS_DIR, f"{series_id}/kb/characters")
    if not c_dir.exists():
        return out
    for f in sorted(c_dir.rglob("*.md")):
        if f.name.upper() in ("README.MD", "CAST.MD"):
            continue
        meta, _ = parse_frontmatter(f.read_text(encoding="utf-8", errors="ignore"))
        vid = str(meta.get("voice_tts_id") or "").strip()
        if not vid:
            continue
        for k in (meta.get("id"), meta.get("name"), meta.get("first_name"), f.stem):
            ks = str(k or "").strip().lower()
            if ks:
                out[ks] = vid
        # Also map "First Last" if name is "Last, First"
        nm = str(meta.get("name") or "")
        if "," in nm:
            parts = [p.strip() for p in nm.split(",", 1)]
            if len(parts) == 2 and parts[0] and parts[1]:
                out[f"{parts[1]} {parts[0]}".lower()] = vid
    return out


def _resolve_pov_voice(series_id: str, pov_name: str, fallback_voice: str) -> str:
    if not pov_name:
        return fallback_voice
    cmap = _load_character_voice_map(series_id)
    low = pov_name.strip().lower()
    if low in cmap:
        return cmap[low]
    first = low.split()[0] if low.split() else ""
    return cmap.get(first, fallback_voice)


async def _segment_cast_dialogue(spoken: str, narrator_voice: str, char_voice_map: Dict[str, str]) -> List[tuple[str, str]]:
    """Split chapter text into [(voice_id, segment_text)] so character dialogue switches accent/gender."""
    if not char_voice_map:
        return [(narrator_voice, spoken)]
    cast_lines = ", ".join(f"{k}={v}" for k, v in list(char_voice_map.items())[:24])
    prompt = (
        "Split the story text below into an ordered JSON array of spoken segments so quoted character dialogue uses that character's voice_id, "
        "and all narration / unattributed prose uses the narrator voice_id.\n"
        f"Narrator voice_id: {narrator_voice}\n"
        f"Character voices: {cast_lines}\n"
        "Rules: Preserve EVERY word in exact order (do NOT rewrite or drop text). Return ONLY valid JSON: [{\"voice\":\"...\",\"text\":\"...\"}].\n\n"
        f"TEXT:\n{spoken[:14000]}"
    )
    try:
        async with httpx.AsyncClient(timeout=75.0) as client:
            r = await client.post(
                f"{LITELLM_BASE_URL}/chat/completions",
                headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
                json={
                    "model": "chat-large",
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.1,
                },
            )
            r.raise_for_status()
            raw = r.json()["choices"][0]["message"]["content"].strip()
            m = re.search(r"\[[\s\S]*\]", raw)
            if m:
                arr = json.loads(m.group(0))
                segs: List[tuple[str, str]] = []
                valid_voices = {v["id"] for v in (VIBEVOICE_VOICES + UK_NARRATOR_VOICES + US_NARRATOR_VOICES)}
                for item in arr:
                    if not isinstance(item, dict):
                        continue
                    txt = str(item.get("text") or "").strip()
                    if not txt:
                        continue
                    v = str(item.get("voice") or narrator_voice).strip()
                    if v not in valid_voices:
                        v = narrator_voice
                    if segs and segs[-1][0] == v:
                        segs[-1] = (v, segs[-1][1] + " " + txt)
                    else:
                        segs.append((v, txt))
                if segs and sum(len(t) for _, t in segs) >= len(spoken[:14000]) * 0.7:
                    if len(spoken) > 14000:
                        segs.append((narrator_voice, spoken[14000:]))
                    return segs
    except Exception:
        pass
    return [(narrator_voice, spoken)]


async def _synth_tts_segment(client: httpx.AsyncClient, text: str, voice_id: str, speed: float, vv_endpoint: tuple[str, Dict[str, str], str]) -> bytes:
    if voice_id.startswith("vv_custom_"):
        meta_file = _CUSTOM_VOICES_DIR / f"{voice_id}.json"
        wav_file_p = _CUSTOM_VOICES_DIR / f"{voice_id}.wav"
        cmeta = json.loads(meta_file.read_text(encoding="utf-8", errors="ignore")) if meta_file.exists() else {}
        if vv_endpoint[2] == "predator_gpu" and wav_file_p.exists():
            try:
                import base64
                ref_b64 = base64.b64encode(wav_file_p.read_bytes()).decode("ascii")
                base_url, vv_headers, _ = vv_endpoint
                chunks = _chunk_spoken_text(text, max_chars=450)
                parts: List[bytes] = []
                for ch in chunks:
                    payload = {
                        "model": "vibevoice",
                        "input": ch,
                        "voice": voice_id,
                        "response_format": "mp3",
                        "speed": max(0.75, min(float(speed or 1.0), 1.35)),
                        "reference_wav_b64": ref_b64,
                    }
                    async with _VIBEVOICE_CLIENT_LOCK:
                        r = await client.post(f"{base_url}/audio/speech", headers=vv_headers, json=payload)
                    r.raise_for_status()
                    parts.append(r.content)
                return b"".join(parts)
            except Exception as exc:
                print(f"[TTS] Predator Option A clone fallback for {voice_id}: {exc}")
        base_v = str(cmeta.get("base_voice") or "bm_lewis")
        pitch = float(cmeta.get("pitch_semitones") or 0.0)
        c_spd = float(cmeta.get("speed") or 1.0) * float(speed or 1.0)
        warmth = str(cmeta.get("warmth") or "neutral")
        raw_mp3 = await _synth_tts_segment(client, text, base_v, 1.0, vv_endpoint)
        return _shape_audio_ffmpeg(raw_mp3, pitch, c_spd, warmth, out_fmt="mp3")

    use_vv = voice_id.startswith("vv_")
    base_url, vv_headers, _ = vv_endpoint if use_vv else (TTS_BASE_URL, {}, "kokoro")
    model_name = "vibevoice" if use_vv else "kokoro"
    chunks = _chunk_spoken_text(text, max_chars=(450 if use_vv else 1500))
    parts: List[bytes] = []
    for ch in chunks:
        payload = {
            "model": model_name,
            "input": ch,
            "voice": voice_id,
            "response_format": "mp3",
            "speed": max(0.75, min(float(speed or 1.0), 1.35)),
        }
        if use_vv:
            async with _VIBEVOICE_CLIENT_LOCK:
                r = await client.post(f"{base_url}/audio/speech", headers=vv_headers, json=payload)
        else:
            r = await client.post(f"{base_url}/audio/speech", headers=vv_headers, json=payload)
        r.raise_for_status()
        parts.append(r.content)
    return b"".join(parts)


def _concat_mp3_parts_ffmpeg(mp3_parts: List[bytes]) -> bytes:
    if len(mp3_parts) == 1:
        return mp3_parts[0]
    if not shutil.which("ffmpeg"):
        return b"".join(mp3_parts)
    import tempfile
    with tempfile.TemporaryDirectory(prefix="ink_cat_") as tmp:
        tmp_dir = Path(tmp)
        list_file = tmp_dir / "parts.txt"
        lines = []
        for idx, data in enumerate(mp3_parts):
            p = tmp_dir / f"p{idx:04d}.mp3"
            p.write_bytes(data)
            lines.append(f"file '{p}'")
        list_file.write_text("\n".join(lines), encoding="utf-8")
        out_p = tmp_dir / "joined.mp3"
        proc = subprocess.run(
            ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(list_file), "-c:a", "libmp3lame", "-b:a", "128k", str(out_p)],
            capture_output=True, text=True, timeout=180,
        )
        if proc.returncode == 0 and out_p.exists() and out_p.stat().st_size > 500:
            return out_p.read_bytes()
    return b"".join(mp3_parts)


@app.post("/api/audio/book-intro")
async def generate_book_intro_audio(req: BookIntroReq):
    """Generate an Audible-style spoken opening intro (00-intro.mp3) with a 3s music swell."""
    _assert_research_complete("Book Intro Audio")
    s_dir = safe_subpath(BOOKS_DIR, req.series_id)
    b_dir = safe_subpath(BOOKS_DIR, f"{req.series_id}/{req.book_id}")
    if not b_dir.exists():
        raise HTTPException(404, "Book not found")
    outline = b_dir / "outline.md"
    om, _ = parse_frontmatter(outline.read_text(encoding="utf-8", errors="ignore")) if outline.exists() else ({}, "")
    bible = s_dir / "series-bible.md"
    sm, _ = parse_frontmatter(bible.read_text(encoding="utf-8", errors="ignore")) if bible.exists() else ({}, "")

    book_title = str(om.get("title") or req.book_id)
    book_num = om.get("book_number") or ""
    series_title = str(sm.get("title") or req.series_id.replace("-", " ").title())
    author = str(om.get("author") or _resolve_series_author_info(req.series_id).get("pen_name") or "InkForge Author").strip()
    voice_id = (req.voice or "").strip()
    if not voice_id or voice_id == "auto":
        voice_id = _resolve_series_author_voice(req.series_id)
    v_label = next((v["label"].split("—")[0].strip() for v in (VIBEVOICE_VOICES + UK_NARRATOR_VOICES + US_NARRATOR_VOICES) if v["id"] == voice_id), voice_id)

    intro_parts = [
        f"This is {book_title}.",
        f"Book {book_num} of {series_title}." if book_num else f"Part of {series_title}.",
        f"Written by {author}. Narrated by {v_label}.",
    ]
    tease = str(om.get("jacket_tease") or "").strip()
    if req.include_tease and tease:
        intro_parts.append(tease)
    intro_text = " ".join(intro_parts)

    vv_ep = await _resolve_vibevoice_endpoint()
    async with httpx.AsyncClient(timeout=240.0) as client:
        voice_mp3 = await _synth_tts_segment(client, intro_text, voice_id, 1.0, vv_ep)

    st_resolved = _pick_book_soundtrack(req.series_id, req.book_id, req.soundtrack)
    # Add 2.5s lead-in delay on speech so music swells cleanly before narration starts
    if shutil.which("ffmpeg") and st_resolved != "none":
        import tempfile
        with tempfile.TemporaryDirectory(prefix="ink_intro_") as tmp:
            td = Path(tmp)
            vp = td / "voice.mp3"
            dp = td / "delayed.mp3"
            vp.write_bytes(voice_mp3)
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(vp), "-af", "adelay=2200|2200,apad=pad_dur=1.5", "-c:a", "libmp3lame", "-b:a", "128k", str(dp)],
                capture_output=True, text=True, timeout=60,
            )
            if dp.exists() and dp.stat().st_size > 1000:
                voice_mp3 = dp.read_bytes()
    final_mp3 = _mix_soundtrack_ffmpeg(voice_mp3, st_resolved)

    rel_audio = Path(req.series_id) / req.book_id / "00-intro.mp3"
    pub_out = PUBLISHED_AUDIO_DIR / rel_audio
    pub_out.parent.mkdir(parents=True, exist_ok=True)
    pub_out.write_bytes(final_mp3)
    try:
        if AUDIOBOOKS_DIR.exists():
            abs_out = AUDIOBOOKS_DIR / "InkForge" / rel_audio
            abs_out.parent.mkdir(parents=True, exist_ok=True)
            abs_out.write_bytes(final_mp3)
    except Exception:
        pass
    return {"ok": True, "audio_url": f"/api/audio/file/{rel_audio.as_posix()}", "voice": voice_id, "soundtrack": st_resolved, "bytes": len(final_mp3)}


@app.post("/api/audio/chapter")
async def generate_chapter_audio(req: ChapterAudioReq):
    _assert_research_complete("Chapter Audio")
    target = safe_subpath(BOOKS_DIR, req.chapter_path)
    if not target.exists():
        raise HTTPException(404, "Chapter not found")
    raw = target.read_text(encoding="utf-8", errors="ignore")
    meta, body = parse_frontmatter(raw)
    spoken = _markdown_to_spoken_prose(body)
    if len(spoken) < 40:
        raise HTTPException(400, "Chapter has too little text to narrate")

    voice_id = (req.voice or "").strip()
    if not voice_id or voice_id == "auto":
        voice_id = _resolve_series_author_voice(req.series_id)
    # Switch narrator voice automatically if chapter POV has a dedicated voice_tts_id
    voice_id = _resolve_pov_voice(req.series_id, str(meta.get("pov") or ""), voice_id)

    book_id = next((p for p in Path(req.chapter_path).parts if p.startswith("book-")), "book-1")
    st_resolved = _pick_book_soundtrack(req.series_id, book_id, req.soundtrack)

    char_voice_map = _load_character_voice_map(req.series_id) if req.cast_mode else {}
    segments = await _segment_cast_dialogue(spoken, voice_id, char_voice_map) if char_voice_map else [(voice_id, spoken)]

    vv_ep = await _resolve_vibevoice_endpoint()
    mp3_parts: List[bytes] = []
    try:
        async with httpx.AsyncClient(timeout=900.0) as client:
            for seg_voice, seg_txt in segments:
                mp3_parts.append(await _synth_tts_segment(client, seg_txt, seg_voice, req.speed, vv_ep))
    except Exception as e:
        err_txt = str(e) or repr(e)
        raise HTTPException(502, f"TTS synthesis failed: {err_txt}")

    rel_audio = Path(req.series_id) / book_id / f"{target.stem}.mp3"
    pub_out = PUBLISHED_AUDIO_DIR / rel_audio
    pub_out.parent.mkdir(parents=True, exist_ok=True)
    joined = _concat_mp3_parts_ffmpeg(mp3_parts)
    audio_bytes = _mix_soundtrack_ffmpeg(joined, st_resolved)
    pub_out.write_bytes(audio_bytes)

    abs_path_str = ""
    try:
        if AUDIOBOOKS_DIR.exists():
            abs_out = AUDIOBOOKS_DIR / "InkForge" / rel_audio
            abs_out.parent.mkdir(parents=True, exist_ok=True)
            abs_out.write_bytes(audio_bytes)
            abs_path_str = str(abs_out)
    except Exception:
        pass

    words = len(spoken.split())
    voices_used = sorted({v for v, _ in segments})
    return {
        "ok": True,
        "audio_url": f"/api/audio/file/{rel_audio.as_posix()}",
        "published_path": pub_out.relative_to(PUBLISHED_DIR).as_posix(),
        "audiobookshelf_path": abs_path_str,
        "voice": voice_id,
        "voices_used": voices_used,
        "soundtrack": st_resolved,
        "chunks": len(segments),
        "bytes": len(audio_bytes),
        "duration_est_min": round(words / 150.0, 1),
    }


@app.post("/api/audio/chapter-job")
async def start_chapter_audio_job(req: ChapterAudioReq):
    """Synthesise a full chapter MP3 in the background (zero Cloudflare/HTTP timeout)."""
    _assert_research_complete("Chapter Audio")
    target = safe_subpath(BOOKS_DIR, req.chapter_path)
    if not target.exists():
        raise HTTPException(404, "Chapter not found")
    job_id = str(uuid.uuid4())[:10]
    AUGMENT_JOBS[job_id] = {
        "job_id": job_id,
        "series_id": req.series_id,
        "title": f"Audiobook ({req.voice}): {target.stem}",
        "status": "running",
        "progress": f"Preparing Kokoro TTS ({req.voice})...",
        "summary": "",
        "error": "",
        "audio_url": "",
        "created_at": datetime.utcnow().isoformat() + "Z",
    }

    async def _runner():
        job = AUGMENT_JOBS[job_id]
        try:
            res = await generate_chapter_audio(req)
            job.update(
                status="done",
                progress="Audiobook Ready!",
                audio_url=res["audio_url"],
                summary=f"Saved {res['audio_url']} (~{res['duration_est_min']} min, {res['bytes'] // 1024} KB)"
                + (f"\nAudiobookshelf: {res['audiobookshelf_path']}" if res.get("audiobookshelf_path") else ""),
            )
        except Exception as e:
            job.update(status="error", progress="Failed", error=str(e), summary=f"TTS error: {e}")

    asyncio.create_task(_runner())
    return {"job_id": job_id, "status": "running"}


@app.get("/api/audio/file/{rel_path:path}")
def stream_generated_audio(rel_path: str):
    target = safe_subpath(PUBLISHED_AUDIO_DIR, rel_path)
    if not target.exists():
        raise HTTPException(404, "Audio file not found")
    return FileResponse(target, media_type="audio/mpeg", filename=target.name)


# ---------------------------------------------------------------------------
# Top-Level Author Personas (Above Series: Consistent Avatar, Media & Voice)
# ---------------------------------------------------------------------------
def _list_author_media(a_dir: Path, author_id: str) -> List[Dict[str, Any]]:
    m_dir = a_dir / "media"
    if not m_dir.exists():
        return []
    out: List[Dict[str, Any]] = []
    for f in sorted(m_dir.iterdir()):
        if not f.is_file():
            continue
        ext = f.suffix.lower()
        kind = "video" if ext in {".mp4", ".mov", ".webm", ".mkv"} else ("audio" if ext in {".mp3", ".wav", ".m4a"} else "image")
        out.append({
            "filename": f.name,
            "kind": kind,
            "bytes": f.stat().st_size,
            "url": f"/api/authors/{author_id}/media/{f.name}",
        })
    return out


def _author_secrets_file(a_dir: Path) -> Path:
    return a_dir / ".secrets.json"


def _read_author_secrets(a_dir: Path) -> Dict[str, str]:
    sf = _author_secrets_file(a_dir)
    if not sf.exists():
        return {}
    try:
        return json.loads(sf.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write_author_secrets(a_dir: Path, substack_sid: str = "", substack_lli: str = "") -> None:
    sf = _author_secrets_file(a_dir)
    cur = _read_author_secrets(a_dir)
    if substack_sid:
        cur["substack_sid"] = substack_sid.strip()
    if substack_lli:
        cur["substack_lli"] = substack_lli.strip()
    sf.write_text(json.dumps(cur, indent=2), encoding="utf-8")


def _read_author_persona(a_dir: Path) -> Dict[str, Any]:
    p_file = a_dir / "persona.md"
    raw = p_file.read_text(encoding="utf-8", errors="ignore") if p_file.exists() else ""
    meta, body = parse_frontmatter(raw)
    secrets = _read_author_secrets(a_dir)
    if secrets.get("substack_sid") and not meta.get("substack_sid"):
        meta["substack_sid"] = secrets["substack_sid"]
    aid = str(meta.get("id") or a_dir.name)
    media = _list_author_media(a_dir, aid)
    av_img = str(meta.get("avatar_image") or "").strip()
    av_url = ""
    if av_img and (a_dir / "media" / av_img).exists():
        av_url = f"/api/authors/{aid}/media/{av_img}"
    elif any(m["kind"] == "image" for m in media):
        av_url = next(m["url"] for m in media if m["kind"] == "image")
    return {
        "id": aid,
        "meta": meta,
        "body": body,
        "media": media,
        "avatar_url": av_url,
    }


def _calc_age_from_dob(dob_str: str, fallback: str = "") -> str:
    s = str(dob_str or "").strip()
    if s:
        try:
            from datetime import date, datetime, timezone
            b = date.fromisoformat(s[:10])
            today = datetime.now(timezone.utc).date()
            years = today.year - b.year - ((today.month, today.day) < (b.month, b.day))
            if 0 <= years <= 120:
                return str(years)
        except Exception:
            pass
    return str(fallback or "").strip()


@app.get("/api/authors")
def list_authors(series_id: str = ""):
    AUTHORS_DIR.mkdir(parents=True, exist_ok=True)
    authors = []
    for d in sorted(AUTHORS_DIR.iterdir()):
        if not d.is_dir() or not (d / "persona.md").exists():
            continue
        item = _read_author_persona(d)
        linked = [str(s) for s in (item["meta"].get("linked_series") or [])]
        if series_id and series_id not in linked:
            continue
        dob_val = str(item["meta"].get("dob") or "").strip()
        age_val = _calc_age_from_dob(dob_val, item["meta"].get("age", ""))
        authors.append({
            "id": item["id"],
            "pen_name": item["meta"].get("pen_name") or item["id"],
            "dob": dob_val,
            "age": age_val,
            "location": item["meta"].get("location", ""),
            "linked_series": linked,
            "avatar_url": item["avatar_url"],
            "avatar_image": item["meta"].get("avatar_image", ""),
            "avatar_seed": item["meta"].get("avatar_seed", ""),
            "voice_tts_id": item["meta"].get("voice_tts_id", "vv_emma"),
            "substack_name": item["meta"].get("substack_name", ""),
            "substack_url": item["meta"].get("substack_url", ""),
            "substack_post_email": item["meta"].get("substack_post_email", ""),
            "has_substack_sid": bool(item["meta"].get("substack_sid")),
            "handles": item["meta"].get("handles") or {},
            "media_count": len(item["media"]),
        })
    return {"authors": authors}


@app.get("/api/authors/{author_id}")
def get_author(author_id: str):
    a_dir = safe_subpath(AUTHORS_DIR, author_id)
    if not (a_dir / "persona.md").exists():
        raise HTTPException(404, "Author persona not found")
    item = _read_author_persona(a_dir)
    item["meta"]["age"] = _calc_age_from_dob(item["meta"].get("dob", ""), item["meta"].get("age", ""))
    return item


class AuthorSaveReq(BaseModel):
    pen_name: str
    pronouns: str = "She / Her"
    dob: str = ""
    age: str = ""
    location: str = ""
    linked_series: List[str] = []
    avatar_image: str = ""
    avatar_seed: int = 48291037
    visual_dna_prompt: str = ""
    voice_tts_id: str = "vv_emma"
    substack_name: str = ""
    substack_url: str = ""
    substack_tagline: str = ""
    substack_post_email: str = ""
    substack_sid: str = ""
    handles: Dict[str, str] = {}
    body: str = ""


@app.post("/api/authors")
def create_author(req: AuthorSaveReq):
    slug = "".join(c if c.isalnum() or c == "-" else "-" for c in req.pen_name.lower()).strip("-") or "author"
    a_dir = safe_subpath(AUTHORS_DIR, slug)
    (a_dir / "media").mkdir(parents=True, exist_ok=True)
    meta = {
        "id": slug,
        "pen_name": req.pen_name,
        "pronouns": req.pronouns,
        "dob": req.dob.strip(),
        "location": req.location,
        "linked_series": req.linked_series,
        "avatar_image": req.avatar_image,
        "avatar_seed": req.avatar_seed,
        "visual_dna_prompt": req.visual_dna_prompt,
        "voice_tts_id": req.voice_tts_id,
        "substack_name": req.substack_name,
        "substack_url": req.substack_url,
        "substack_tagline": req.substack_tagline,
        "substack_post_email": req.substack_post_email,
        "handles": req.handles,
    }
    if req.substack_sid:
        _write_author_secrets(a_dir, substack_sid=req.substack_sid)
    body = req.body.strip() or f"# Author Persona Dossier: {req.pen_name}\n\n## 1. Identity & Brand Foundations\n\n## 2. Back of the Book Bios\n\n## 3. Voice & Boundaries\n"
    (a_dir / "persona.md").write_text(dump_frontmatter(meta, body), encoding="utf-8")
    _auto_commit_authors_git(f"Create author persona {aid}")
    return _read_author_persona(a_dir)


@app.put("/api/authors/{author_id}")
def update_author(author_id: str, req: AuthorSaveReq):
    a_dir = safe_subpath(AUTHORS_DIR, author_id)
    (a_dir / "media").mkdir(parents=True, exist_ok=True)
    meta = {
        "id": author_id,
        "pen_name": req.pen_name,
        "pronouns": req.pronouns,
        "dob": req.dob.strip(),
        "location": req.location,
        "linked_series": req.linked_series,
        "avatar_image": req.avatar_image,
        "avatar_seed": req.avatar_seed,
        "visual_dna_prompt": req.visual_dna_prompt,
        "voice_tts_id": req.voice_tts_id,
        "substack_name": req.substack_name,
        "substack_url": req.substack_url,
        "substack_tagline": req.substack_tagline,
        "substack_post_email": req.substack_post_email,
        "handles": req.handles,
    }
    if req.substack_sid:
        _write_author_secrets(a_dir, substack_sid=req.substack_sid)
    (a_dir / "persona.md").write_text(dump_frontmatter(meta, req.body), encoding="utf-8")
    _auto_commit_authors_git(f"Update author persona {author_id}")
    return _read_author_persona(a_dir)


@app.post("/api/authors/{author_id}/media")
async def upload_author_media(
    author_id: str,
    file: UploadFile = File(...),
    set_as_avatar: bool = False,
):
    a_dir = safe_subpath(AUTHORS_DIR, author_id)
    if not (a_dir / "persona.md").exists():
        raise HTTPException(404, "Author persona not found")
    m_dir = a_dir / "media"
    m_dir.mkdir(parents=True, exist_ok=True)
    fname = Path(file.filename or "asset.bin").name
    fname = "".join(c if c.isalnum() or c in "-_." else "_" for c in fname)
    dest = m_dir / fname
    data = await file.read()
    dest.write_bytes(data)
    if set_as_avatar:
        raw = (a_dir / "persona.md").read_text(encoding="utf-8", errors="ignore")
        meta, body = parse_frontmatter(raw)
        meta["avatar_image"] = fname
        (a_dir / "persona.md").write_text(dump_frontmatter(meta, body), encoding="utf-8")
    _auto_commit_authors_git(f"Upload author media {author_id}/{fname}")
    return {"ok": True, "filename": fname, "url": f"/api/authors/{author_id}/media/{fname}"}


@app.get("/api/authors/{author_id}/media/{filename}")
def serve_author_media(author_id: str, filename: str):
    target = safe_subpath(AUTHORS_DIR, f"{author_id}/media/{filename}")
    if not target.exists():
        raise HTTPException(404, "Author media not found")
    return FileResponse(target)


@app.post("/api/authors/{author_id}/generate-avatar")
async def generate_author_avatar(author_id: str):
    """Generates a photorealistic author portrait using InkForge's 3-tier image generator (Local GPU -> Pollinations -> Stable Horde)."""
    a_dir = safe_subpath(AUTHORS_DIR, author_id)
    if not (a_dir / "persona.md").exists():
        raise HTTPException(404, "Author persona not found")
    item = _read_author_persona(a_dir)
    pen_name = str(item["meta"].get("pen_name") or item["meta"].get("name") or author_id)
    dna = str(item["meta"].get("visual_dna_prompt") or "").strip()
    if not dna:
        dna = f"Editorial 35mm portrait photograph of British novelist {pen_name}, natural window light, moody UK interior background, authentic skin texture, sharp focus"
    seed = int(item["meta"].get("avatar_seed") or 48291037)
    try:
        img_bytes = await _generate_photorealistic_bytes(dna, width=768, height=768, seed=seed)
        fname = f"author_profile_{author_id.replace('-', '_')}.jpg"
        m_dir = a_dir / "media"
        m_dir.mkdir(parents=True, exist_ok=True)
        (m_dir / fname).write_bytes(img_bytes)
        meta, body = parse_frontmatter((a_dir / "persona.md").read_text(encoding="utf-8", errors="ignore"))
        meta["avatar_image"] = fname
        (a_dir / "persona.md").write_text(dump_frontmatter(meta, body), encoding="utf-8")
        _auto_commit_authors_git(f"Generate photorealistic avatar for {author_id}")
        return {"ok": True, "filename": fname, "url": f"/api/authors/{author_id}/media/{fname}", "bytes": len(img_bytes)}
    except Exception as e:
        raise HTTPException(502, f"Avatar generation failed: {e}")


@app.post("/api/authors/{author_id}/narrate-bio")
async def narrate_author_bio(author_id: str):
    """Synthesise a natural voice intro for this author persona using VibeVoice (or Kokoro fallback)."""
    a_dir = safe_subpath(AUTHORS_DIR, author_id)
    if not (a_dir / "persona.md").exists():
        raise HTTPException(404, "Author persona not found")
    item = _read_author_persona(a_dir)
    voice = str(item["meta"].get("voice_tts_id") or "vv_emma")
    spoken = _markdown_to_spoken_prose(item["body"])[:1500]
    use_vv = voice.startswith("vv_")
    vv_headers: Dict[str, str] = {}
    if use_vv:
        tts_url, vv_headers, _ = await _resolve_vibevoice_endpoint()
    else:
        tts_url = TTS_BASE_URL
    try:
        async with httpx.AsyncClient(timeout=(240.0 if use_vv else 120.0)) as client:
            r = await client.post(
                f"{tts_url}/audio/speech",
                headers=vv_headers,
                json={"model": ("vibevoice" if use_vv else "kokoro"), "input": spoken, "voice": voice, "response_format": "mp3", "speed": 1.0},
            )
            r.raise_for_status()
            out_file = a_dir / "media" / f"{author_id}_voice_intro.mp3"
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_bytes(r.content)
            _auto_commit_authors_git(f"Narrate bio audio for {author_id}")
            return {"ok": True, "url": f"/api/authors/{author_id}/media/{out_file.name}", "voice": voice, "bytes": len(r.content)}
    except Exception as e:
        raise HTTPException(502, f"Author bio TTS failed: {e}")


@app.get("/api/authors/{author_id}/substack-kit")
def get_author_substack_kit(author_id: str):
    a_dir = safe_subpath(AUTHORS_DIR, author_id)
    kit_file = a_dir / "substack-personalisation-kit.md"
    if not kit_file.exists():
        raise HTTPException(404, "Substack personalisation kit not found for this author")
    raw = kit_file.read_text(encoding="utf-8", errors="ignore")
    _, body = parse_frontmatter(raw)
    # Extract named sections for 1-click Copy buttons in Studio
    def _sec(heading_pat: str) -> str:
        m = re.search(rf"##\s+[^\n]*{heading_pat}[^\n]*\n([\s\S]*?)(?=\n---\s*\n|\n##\s+|\Z)", body, flags=re.IGNORECASE)
        return m.group(1).strip() if m else ""
    return {
        "ok": True,
        "about": _sec("About"),
        "welcome_free": _sec("Welcome Email — Free"),
        "welcome_paid": _sec("Welcome Email — Paid"),
        "start_here": _sec("Start Here"),
        "raw": body,
    }


def _md_to_substack_doc(md_text: str) -> str:
    """Convert Markdown text into Substack ProseMirror JSON string (preserving bold/italic/headings/bullets)."""
    content: List[Dict[str, Any]] = []
    for block in re.split(r"\n\s*\n", (md_text or "").strip()):
        b = block.strip()
        if not b:
            continue
        if b.startswith("#"):
            lvl = min(3, len(b) - len(b.lstrip("#")))
            txt = b[lvl:].strip()
            content.append({"type": "heading", "attrs": {"level": lvl}, "content": [{"type": "text", "text": txt}]})
        elif b.startswith(("- ", "* ")):
            items = []
            for line in b.splitlines():
                lt = re.sub(r"^[-*]\s+", "", line.strip())
                if lt:
                    items.append({"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": lt}]}]})
            if items:
                content.append({"type": "bulletList", "content": items})
        else:
            clean = re.sub(r"\*{1,2}([^*]+)\*{1,2}", r"\1", b)
            content.append({"type": "paragraph", "content": [{"type": "text", "text": clean}]})
    return json.dumps({"type": "doc", "content": content or [{"type": "paragraph", "content": [{"type": "text", "text": ""}]}]})


async def _substack_create_draft(pub_base: str, sid_cookie: str, title: str, subtitle: str, md_body: str, publish_live: bool = False) -> Dict[str, Any]:
    hdrs = {"User-Agent": "Mozilla/5.0", "Origin": pub_base, "Referer": f"{pub_base}/publish/post", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=30.0, cookies={"substack.sid": sid_cookie}) as client:
        pr_pub = await client.get(f"{pub_base}/api/v1/publication", headers=hdrs)
        pr_pub.raise_for_status()
        author_id_num = pr_pub.json().get("author_id")
        payload: Dict[str, Any] = {
            "draft_title": title,
            "draft_subtitle": subtitle,
            "draft_body": _md_to_substack_doc(md_body),
            "type": "newsletter",
        }
        if author_id_num:
            payload["draft_bylines"] = [{"id": author_id_num, "is_guest": False}]
        dr = await client.post(f"{pub_base}/api/v1/drafts", json=payload, headers=hdrs)
        dr.raise_for_status()
        draft_id = dr.json().get("id")
        if publish_live and draft_id:
            pr = await client.post(f"{pub_base}/api/v1/drafts/{draft_id}/publish", json={"send": True}, headers=hdrs)
            pr.raise_for_status()
            return {"ok": True, "method": "substack_sid", "status": "published_live", "draft_id": draft_id, "pub_url": pub_base}
        return {"ok": True, "method": "substack_sid", "status": "draft_created", "draft_id": draft_id, "pub_url": f"{pub_base}/publish/post/{draft_id}"}


@app.post("/api/substack/push-welcome")
async def push_substack_welcome_post(author_id: str = "helena-drake"):
    """Push the author's pinned 'Start Here' Welcome Post directly to Substack Drafts."""
    a_dir = safe_subpath(AUTHORS_DIR, author_id)
    if not (a_dir / "persona.md").exists():
        raise HTTPException(404, "Author persona not found")
    kit = get_author_substack_kit(author_id)
    persona = _read_author_persona(a_dir)
    pm = persona["meta"]
    sid_cookie = str(pm.get("substack_sid") or "").strip()
    sub_url = str(pm.get("substack_url") or "").strip()
    if not sid_cookie:
        raise HTTPException(400, "No substack.sid cookie configured for this author")
    from urllib.parse import urlparse
    parsed = urlparse(sub_url if sub_url.startswith("http") else f"https://{sub_url}")
    pub_base = f"https://{parsed.path.strip('/').lstrip('@')}.substack.com" if parsed.path.strip("/").startswith("@") else f"{parsed.scheme}://{parsed.netloc}"
    try:
        return await _substack_create_draft(
            pub_base,
            sid_cookie,
            "Start Here: Why I Left the Margin Uncut",
            "Suburban noir, neurodivergent pattern recognition, and the women who stop accommodating.",
            kit["start_here"] or kit["about"],
            publish_live=False,
        )
    except Exception as e:
        raise HTTPException(502, f"Substack welcome draft push failed ({pub_base}): {e}")


class SubstackPublishReq(BaseModel):
    series_id: str = "suburban-secrets"
    chapter_path: str
    author_id: str = ""
    publish_live: bool = False
    include_footer: bool = True


@app.post("/api/substack/publish")
async def publish_chapter_to_substack(req: SubstackPublishReq):
    """Auto-push a formatted chapter to Substack as a Draft or Live Post using the linked Author Persona's
    substack_post_email (via SMTP/n8n) or substack_sid cookie."""
    fmt = format_chapter_for_substack(req.chapter_path, PUBLIC_BASE_URL, include_footer=req.include_footer)
    # Resolve Author Persona
    persona = None
    if req.author_id:
        a_dir = safe_subpath(AUTHORS_DIR, req.author_id)
        if (a_dir / "persona.md").exists():
            persona = _read_author_persona(a_dir)
    else:
        AUTHORS_DIR.mkdir(parents=True, exist_ok=True)
        for d in sorted(AUTHORS_DIR.iterdir()):
            if d.is_dir() and (d / "persona.md").exists():
                p = _read_author_persona(d)
                if req.series_id in [str(s) for s in (p["meta"].get("linked_series") or [])]:
                    persona = p
                    break
    if not persona:
        raise HTTPException(400, "No Author Persona linked to this series. Configure one under Author Personas.")

    pm = persona["meta"]
    pen_name = pm.get("pen_name") or persona["id"]
    sub_name = pm.get("substack_name") or "Substack"
    sub_url = str(pm.get("substack_url") or "").strip()
    post_email = str(pm.get("substack_post_email") or "").strip()
    sid_cookie = str(pm.get("substack_sid") or "").strip()

    footer_html = f"<hr><p><em>By <strong>{pen_name}</strong> · {sub_name} ({sub_url})</em></p>"
    full_html = fmt["html"] + (footer_html if req.include_footer else "")

    # Path 1: Official Email-to-Post via n8n webhook or SMTP
    n8n_hook = os.getenv("N8N_SUBSTACK_WEBHOOK", "").strip()
    if post_email and n8n_hook:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.post(n8n_hook, json={"to": post_email, "subject": fmt["title"], "html": full_html, "markdown": fmt["markdown"]})
            r.raise_for_status()
        return {"ok": True, "method": "n8n_email_to_post", "status": "draft_emailed", "title": fmt["title"], "author": pen_name}

    smtp_host = os.getenv("SMTP_HOST", "").strip()
    if post_email and smtp_host:
        import smtplib
        from email.mime.text import MIMEText
        msg = MIMEText(full_html, "html", "utf-8")
        msg["Subject"] = fmt["title"]
        msg["From"] = os.getenv("SMTP_FROM", GIT_AUTHOR_EMAIL)
        msg["To"] = post_email
        port = int(os.getenv("SMTP_PORT", "587"))
        with smtplib.SMTP(smtp_host, port, timeout=20) as srv:
            if os.getenv("SMTP_TLS", "true").lower() == "true":
                srv.starttls()
            if os.getenv("SMTP_USER"):
                srv.login(os.getenv("SMTP_USER", ""), os.getenv("SMTP_PASS", ""))
            srv.send_message(msg)
        return {"ok": True, "method": "smtp_email_to_post", "status": "draft_emailed", "title": fmt["title"], "author": pen_name}

    # Path 2: Substack Session Cookie (substack.sid)
    if sid_cookie:
        # Derive publication subdomain host (e.g. byhelenadrake.substack.com)
        from urllib.parse import urlparse
        parsed = urlparse(sub_url if sub_url.startswith("http") else f"https://{sub_url}")
        if parsed.path.strip("/").startswith("@"):
            handle = parsed.path.strip("/").lstrip("@")
            pub_base = f"https://{handle}.substack.com"
        else:
            pub_base = f"{parsed.scheme}://{parsed.netloc}"
        try:
            res = await _substack_create_draft(
                pub_base,
                sid_cookie,
                fmt["title"],
                fmt.get("subtitle", ""),
                fmt["markdown"] + (f"\n\n---\n\n*By **{pen_name}** · {sub_name} ({sub_url})*" if req.include_footer else ""),
                publish_live=req.publish_live,
            )
            ch_file = safe_subpath(BOOKS_DIR, req.chapter_path)
            if ch_file.exists():
                cm, cb = parse_frontmatter(ch_file.read_text(encoding="utf-8", errors="ignore"))
                cm["substack_draft_id"] = res.get("draft_id")
                cm["substack_status"] = "live" if req.publish_live else "draft"
                ch_file.write_text(dump_frontmatter(cm, cb), encoding="utf-8")
                _auto_commit_series_git(req.series_id, f"Substack {cm['substack_status']} for {ch_file.name}")
            return res
        except Exception as e:
            raise HTTPException(502, f"Substack session-cookie push failed ({pub_base}): {e}")

    raise HTTPException(
        400,
        "Substack auto-publish not yet armed on this Author Persona. Add either your Substack Secret Post Email (with SMTP/N8N_SUBSTACK_WEBHOOK) or your substack.sid session cookie in Author Personas."
    )


# ---------------------------------------------------------------------------
# Photorealistic Image Generator (Covers, Chapters & Illustrations) + Jacket
# ---------------------------------------------------------------------------
IMAGE_GEN_URL = os.getenv("IMAGE_GEN_URL", "").strip()


async def _art_direct_image_prompt(
    series_id: str,
    book_id: str,
    kind: str,
    chapter_path: str = "",
    custom_hint: str = "",
    model: str = "chat-large",
) -> str:
    b_dir = safe_subpath(BOOKS_DIR, f"{series_id}/{book_id}")
    out_f = b_dir / "outline.md"
    bmeta, bbody = parse_frontmatter(out_f.read_text(encoding="utf-8", errors="ignore")) if out_f.exists() else ({}, "")
    btitle = str(bmeta.get("title") or book_id)
    blurb = str(bmeta.get("blurb") or "")

    scene_ctx = ""
    if kind == "chapter" and chapter_path:
        cf = safe_subpath(BOOKS_DIR, chapter_path)
        if cf.exists():
            cm, cb = parse_frontmatter(cf.read_text(encoding="utf-8", errors="ignore"))
            mid = len(cb) // 2
            excerpt = (
                cb[:1600]
                + ("\n\n[...middle scene...]\n\n" + cb[mid : mid + 1600] if len(cb) > 3600 else "")
                + ("\n\n[...climax/ending...]\n\n" + cb[-1600:] if len(cb) > 2200 else "")
            )
            scene_ctx = f"Chapter {cm.get('chapter_number','')}: {cm.get('title', cf.stem)} (POV: {cm.get('pov','')})\nKey Excerpts:\n{excerpt}"
    else:
        scene_ctx = f"Book Title: {btitle}\nSynopsis: {blurb}\nOutline:\n{bbody[:2000]}"

    if custom_hint.strip():
        scene_ctx += f"\nAuthor Visual Direction: {custom_hint.strip()}"

    auth_info = _resolve_series_author_info(series_id)
    sys_prompt = (
        f"You are a film & book-cover Art Director for {auth_info['pen_name']} ({auth_info['genre']}, setting: {auth_info['setting']}). "
        "Write ONE concise, ultra-vivid photorealistic image prompt (60–90 words) for a 35mm cinema / prestige photograph matching this book's genre and setting. "
        "CRITICAL FOR CHAPTER ILLUSTRATIONS: Depict the specific, distinctive interior/location, key props, and dramatic moment FROM THIS CHAPTER'S EXCERPTS. "
        "Do NOT default to generic rainy streets or wet tarmac unless the chapter's central action literally happens outdoors on a street. "
        "CRITICAL: 100% SFW and suitable for a mainstream UK bookshop display (NO nudity, NO lingerie, NO suggestive poses, NO bare skin). "
        "For book covers, focus on atmospheric architecture, glowing windows at dusk, or symbolic mood objects. "
        "Never include any text, letters, book titles, watermarks, or cartoon/illustration styles—pure photorealistic photography only. "
        "Return ONLY the prompt text."
    )
    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            r = await client.post(
                f"{LITELLM_BASE_URL}/chat/completions",
                headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
                json={
                    "model": model or "chat-large",
                    "messages": [
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": f"Target: {kind}\n\n{scene_ctx}"},
                    ],
                    "temperature": 0.6,
                },
            )
            r.raise_for_status()
            return r.json()["choices"][0]["message"]["content"].strip().strip('"')
    except Exception:
        base = custom_hint.strip() or f"British domestic noir thriller scene for {btitle}, misty West Midlands suburban street at night, wet tarmac reflections, 35mm anamorphic film grain, moody chiaroscuro lighting, photorealistic"
        return base


async def _generate_photorealistic_bytes(prompt: str, width: int = 1024, height: int = 1536, seed: Optional[int] = None) -> bytes:
    from urllib.parse import quote
    from PIL import Image

    if seed is None:
        seed = int.from_bytes(os.urandom(3), "big")

    raw_bytes = b""
    # 1. Optional local OpenAI/A1111/Comfy endpoint if configured
    if IMAGE_GEN_URL:
        try:
            async with httpx.AsyncClient(timeout=120.0) as client:
                r = await client.post(
                    IMAGE_GEN_URL,
                    json={"prompt": prompt, "width": width, "height": height, "n": 1, "response_format": "b64_json"},
                )
                r.raise_for_status()
                j = r.json()
                import base64
                if j.get("data") and j["data"][0].get("b64_json"):
                    raw_bytes = base64.b64decode(j["data"][0]["b64_json"])
        except Exception:
            raw_bytes = b""

    # 2. Free community GPU generator via Stable Horde (SDXL / Photorealistic — zero watermark)
    if not raw_bytes:
        # Clamp to multiples of 64 within anonymous Stable Horde limits (max 1024)
        sh_w = max(512, min(1024, (int(width * (768 / max(width, height))) // 64) * 64 or 512))
        sh_h = max(512, min(1024, (int(height * (768 / max(width, height))) // 64) * 64 or 512))
        orient_hint = ""
        neg_extra = ""
        if width > height:
            sh_w, sh_h = 896, 512
            orient_hint = "wide horizontal 16:9 cinematic landscape framing, wide-angle shot, "
            neg_extra = ", portrait, vertical, tall"
        elif height > width:
            sh_w, sh_h = 576, 896
            orient_hint = "vertical 2:3 book cover framing, "
        horde_payload = {
            "prompt": f"{orient_hint}{prompt}, photorealistic 35mm film photography, dramatic cinematic lighting, fully clothed ### nsfw, nude, naked, erotic, lingerie, cleavage, topless, bare skin, sensual, cartoon, anime, text, watermark, logo, signature, blurry, deformed{neg_extra}",
            "nsfw": False,
            "censor_nsfw": True,
            "params": {
                "sampler_name": "k_dpmpp_2m",
                "cfg_scale": 7.0,
                "steps": 24,
                "width": sh_w,
                "height": sh_h,
                "n": 1,
            },
            "models": ["AbsoluteReality", "Deliberate", "AlbedoBase XL (SDXL)"],
            "r2": True,
        }
        headers_sh = {"apikey": os.getenv("STABLE_HORDE_API_KEY", "0000000000"), "Client-Agent": "InkForge:1.0:studio"}
        async with httpx.AsyncClient(timeout=45.0) as client:
            sub = await client.post("https://stablehorde.net/api/v2/generate/async", json=horde_payload, headers=headers_sh)
            sub.raise_for_status()
            gen_id = sub.json()["id"]
            for _ in range(90):
                await asyncio.sleep(3.0)
                chk = await client.get(f"https://stablehorde.net/api/v2/generate/check/{gen_id}", headers=headers_sh)
                if chk.status_code == 200 and chk.json().get("done"):
                    break
            st = await client.get(f"https://stablehorde.net/api/v2/generate/status/{gen_id}", headers=headers_sh)
            st.raise_for_status()
            gens = st.json().get("generations") or []
            if gens and gens[0].get("img"):
                img_ref = gens[0]["img"]
                if img_ref.startswith("http"):
                    dl = await client.get(img_ref, follow_redirects=True)
                    dl.raise_for_status()
                    raw_bytes = dl.content
                else:
                    import base64
                    raw_bytes = base64.b64decode(img_ref)

    if not raw_bytes:
        raise RuntimeError("All photorealistic image generators failed or timed out")

    # Validate & normalize to clean high-quality JPEG
    im = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    out = io.BytesIO()
    im.save(out, format="JPEG", quality=92, optimize=True)
    return out.getvalue()


_IMAGE_QUEUE_FILE = WORKSPACE_DIR / ".inkforge_image_queue.json"
_IMAGE_QUEUE_LOCK = threading.Lock()


def _load_image_queue() -> List[Dict[str, Any]]:
    try:
        if _IMAGE_QUEUE_FILE.exists():
            data = json.loads(_IMAGE_QUEUE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
    except Exception:
        pass
    return []


def _save_image_queue(items: List[Dict[str, Any]]) -> None:
    try:
        _IMAGE_QUEUE_FILE.write_text(json.dumps(items[-200:], indent=2), encoding="utf-8")
    except Exception:
        pass


class EnqueueImageReq(BaseModel):
    series_id: str = "velvet-and-vice"
    book_id: str
    target_rel: str = "assets/cover.jpg"
    prompt: str
    width: int = 576
    height: int = 896
    label: str = ""


async def _enqueue_horde_image(
    prompt: str,
    target_path: Path,
    width: int = 576,
    height: int = 896,
    label: str = "",
    series_id: str = "",
    book_id: str = "",
    job_id: str = "",
) -> Dict[str, Any]:
    """Submit an image job to Stable Horde asynchronously and persist it — never blocks or times out."""
    orient_hint = "wide horizontal 16:9 cinematic landscape framing, " if width > height else "vertical 2:3 book cover framing, "
    sh_w = 896 if width > height else 576
    sh_h = 512 if width > height else 896
    payload = {
        "prompt": f"{orient_hint}{prompt}, photorealistic 35mm film photography, dramatic cinematic lighting, fully clothed ### nsfw, nude, naked, erotic, lingerie, cleavage, topless, bare skin, sensual, cartoon, anime, text, watermark, logo, signature, blurry, deformed",
        "nsfw": False,
        "censor_nsfw": True,
        "params": {"sampler_name": "k_dpmpp_2m", "cfg_scale": 7.0, "steps": 24, "width": sh_w, "height": sh_h, "n": 1},
        "models": ["AbsoluteReality", "Deliberate", "AlbedoBase XL (SDXL)"],
        "r2": True,
    }
    headers = {"apikey": os.getenv("STABLE_HORDE_API_KEY", "0000000000"), "Client-Agent": "InkForge:1.0:studio"}
    async with httpx.AsyncClient(timeout=30.0) as client:
        sub = await client.post("https://stablehorde.net/api/v2/generate/async", json=payload, headers=headers)
        sub.raise_for_status()
        gen_id = sub.json()["id"]
    item = {
        "id": uuid.uuid4().hex[:12],
        "gen_id": gen_id,
        "job_id": job_id,
        "series_id": series_id,
        "book_id": book_id,
        "target_path": str(target_path),
        "label": label or target_path.name,
        "status": "queued",
        "queue_position": None,
        "wait_time": None,
        "error": None,
        "created_at": datetime.utcnow().isoformat() + "Z",
    }
    with _IMAGE_QUEUE_LOCK:
        q = _load_image_queue()
        q.append(item)
        _save_image_queue(q)
    return item


async def _image_queue_poller_loop() -> None:
    """Background poller (every 30s) completing Stable Horde async image jobs across restarts."""
    from PIL import Image

    while True:
        await asyncio.sleep(30)
        with _IMAGE_QUEUE_LOCK:
            q = _load_image_queue()
        pending = [it for it in q if it.get("status") == "queued" and it.get("gen_id")]
        if not pending:
            continue
        headers = {"apikey": os.getenv("STABLE_HORDE_API_KEY", "0000000000"), "Client-Agent": "InkForge:1.0:studio"}
        changed = False
        rebuild_needed = False
        async with httpx.AsyncClient(timeout=30.0) as client:
            for it in pending:
                gid = it["gen_id"]
                try:
                    chk = await client.get(f"https://stablehorde.net/api/v2/generate/check/{gid}", headers=headers)
                    if chk.status_code == 404:
                        it["status"] = "error"
                        it["error"] = "Expired on Stable Horde queue"
                        changed = True
                        continue
                    if chk.status_code != 200:
                        continue
                    cj = chk.json()
                    it["queue_position"] = cj.get("queue_position")
                    it["wait_time"] = cj.get("wait_time")
                    changed = True
                    jid = it.get("job_id")
                    if jid and jid in AUGMENT_JOBS and not cj.get("done"):
                        pos = cj.get("queue_position")
                        wt = int(cj.get("wait_time") or 0)
                        AUGMENT_JOBS[jid]["progress"] = f"Async Horde Queue · pos #{pos} · ~{max(1, wt // 60)}m ETA ({it.get('label')})"
                    if cj.get("faulted"):
                        it["status"] = "error"
                        it["error"] = "Stable Horde generation faulted"
                        if jid and jid in AUGMENT_JOBS:
                            AUGMENT_JOBS[jid].update(status="error", progress="Failed", error=it["error"])
                        continue
                    if cj.get("done"):
                        st = await client.get(f"https://stablehorde.net/api/v2/generate/status/{gid}", headers=headers)
                        st.raise_for_status()
                        gens = st.json().get("generations") or []
                        if not gens or not gens[0].get("img"):
                            it["status"] = "error"
                            it["error"] = "No image returned by Stable Horde"
                            continue
                        img_ref = gens[0]["img"]
                        if img_ref.startswith("http"):
                            dl = await client.get(img_ref, follow_redirects=True)
                            dl.raise_for_status()
                            raw = dl.content
                        else:
                            import base64
                            raw = base64.b64decode(img_ref)
                        im = Image.open(io.BytesIO(raw)).convert("RGB")
                        out = io.BytesIO()
                        im.save(out, format="JPEG", quality=92, optimize=True)
                        tp = Path(it["target_path"])
                        tp.parent.mkdir(parents=True, exist_ok=True)
                        tp.write_bytes(out.getvalue())
                        it["status"] = "done"
                        it["completed_at"] = datetime.utcnow().isoformat() + "Z"
                        if tp.name.startswith("cover."):
                            rebuild_needed = True
                        if jid and jid in AUGMENT_JOBS:
                            AUGMENT_JOBS[jid].update(status="done", progress="Async Image Complete!", summary=f"Saved {tp.name} ({len(out.getvalue()):,} B)")
                        print(f"[inkforge-images] Saved async image: {tp}")
                except Exception as e:
                    print(f"[inkforge-images] Poll warning ({gid}): {e}")
        if changed:
            with _IMAGE_QUEUE_LOCK:
                _save_image_queue(q)
            _save_persisted_jobs()
        if rebuild_needed:
            try:
                await asyncio.to_thread(rebuild_published_snapshot)
            except Exception as e:
                print(f"[inkforge-images] Snapshot rebuild warning: {e}")


@app.get("/api/images/queue")
def list_image_queue():
    items = _load_image_queue()
    return {
        "queued": sum(1 for i in items if i.get("status") == "queued"),
        "done": sum(1 for i in items if i.get("status") == "done"),
        "error": sum(1 for i in items if i.get("status") == "error"),
        "items": list(reversed(items[-50:])),
    }


@app.post("/api/images/enqueue")
async def enqueue_image(req: EnqueueImageReq):
    b_dir = safe_subpath(BOOKS_DIR, f"{req.series_id}/{req.book_id}")
    tp = safe_subpath(b_dir, req.target_rel)
    job_id = uuid.uuid4().hex[:12]
    AUGMENT_JOBS[job_id] = {
        "job_id": job_id,
        "series_id": req.series_id,
        "book_id": req.book_id,
        "action": "async_image",
        "title": f"Async Image: {req.label or tp.name}",
        "target": "image_queue",
        "status": "running",
        "progress": "Submitting to Stable Horde async queue...",
        "summary": "",
        "error": None,
        "acknowledged": False,
        "created_at": datetime.utcnow().isoformat() + "Z",
    }
    item = await _enqueue_horde_image(
        req.prompt, tp, req.width, req.height, req.label or tp.name, req.series_id, req.book_id, job_id
    )
    AUGMENT_JOBS[job_id]["progress"] = f"Queued on Stable Horde (id: {item['gen_id'][:8]}) — polling in background"
    _save_persisted_jobs()
    return {"job_id": job_id, "queue_item": item}


class KaggleExportReq(BaseModel):
    series_id: str = "velvet-and-vice"
    book_id: str
    include_chapters: bool = True
    only_missing: bool = True


@app.post("/api/batch/kaggle/export")
def export_kaggle_batch(req: KaggleExportReq):
    """Export a self-contained batch_manifest.json of cover + chapter prompts for a Kaggle 2xT4 GPU notebook."""
    b_dir = safe_subpath(BOOKS_DIR, f"{req.series_id}/{req.book_id}")
    if not b_dir.exists():
        raise HTTPException(404, f"Book not found: {req.series_id}/{req.book_id}")
    out_f = b_dir / "outline.md"
    bmeta, _ = parse_frontmatter(out_f.read_text(encoding="utf-8", errors="ignore")) if out_f.exists() else ({}, "")
    title = str(bmeta.get("title") or req.book_id)
    genre = str(bmeta.get("genre") or "contemporary British fiction")
    setting = str(bmeta.get("primary_setting") or "London, UK")

    tasks: List[Dict[str, Any]] = []
    has_cover = (b_dir / "assets/cover.jpg").exists() or (b_dir / "assets/cover.png").exists()
    if not (req.only_missing and has_cover):
        tasks.append({
            "kind": "cover",
            "out_rel": "cover.jpg",
            "width": 768,
            "height": 1152,
            "prompt": (
                f"editorial photorealistic 35mm film book cover photograph for '{title}', "
                f"{genre}, set in {setting}, moody cinematic lighting, shallow depth of field, "
                "tasteful atmospheric composition, no text, no title, no watermark, no logo"
            ),
        })
    if req.include_chapters:
        ch_dir = b_dir / "chapters"
        if ch_dir.exists():
            for ch in sorted(ch_dir.glob("*.md")):
                existing = (b_dir / "assets/chapters" / f"{ch.stem}.jpg").exists() or (b_dir / "assets/chapters" / f"{ch.stem}.png").exists()
                if req.only_missing and existing:
                    continue
                cmeta, _ = parse_frontmatter(ch.read_text(encoding="utf-8", errors="ignore"))
                ctitle = str(cmeta.get("title") or ch.stem)
                cset = str(cmeta.get("setting") or setting)
                ctone = str(cmeta.get("tone") or genre)
                tasks.append({
                    "kind": "chapter",
                    "out_rel": f"chapters/{ch.stem}.jpg",
                    "width": 1024,
                    "height": 576,
                    "prompt": (
                        f"wide horizontal 16:9 photorealistic 35mm film scene for chapter '{ctitle}', "
                        f"set in {cset}, mood: {ctone}, dramatic natural lighting, shallow depth of field, "
                        "tasteful atmospheric British interior/location photography, no text, no watermark"
                    ),
                })

    k_dir = PUBLISHED_DIR / "kaggle" / req.book_id
    k_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema": "inkforge-kaggle-batch-v1",
        "series_id": req.series_id,
        "book_id": req.book_id,
        "title": title,
        "created_at": datetime.utcnow().isoformat() + "Z",
        "task_count": len(tasks),
        "tasks": tasks,
    }
    mf_path = k_dir / "batch_manifest.json"
    mf_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return {
        "ok": True,
        "series_id": req.series_id,
        "book_id": req.book_id,
        "task_count": len(tasks),
        "manifest_path": str(mf_path),
        "download_url": f"/api/batch/kaggle/manifest/{req.book_id}",
    }


@app.get("/api/batch/kaggle/manifest/{book_id}")
def download_kaggle_manifest(book_id: str):
    mf_path = safe_subpath(PUBLISHED_DIR / "kaggle", f"{book_id}/batch_manifest.json")
    if not mf_path.exists():
        raise HTTPException(404, "Batch manifest not found — run POST /api/batch/kaggle/export first")
    return FileResponse(mf_path, media_type="application/json", filename=f"{book_id}-batch_manifest.json")


@app.post("/api/batch/kaggle/import")
async def import_kaggle_batch(
    series_id: str = Form(...),
    book_id: str = Form(...),
    file: UploadFile = File(...),
):
    """Upload outputs.zip from a Kaggle batch run to install cover/chapters/audio and republish."""
    b_dir = safe_subpath(BOOKS_DIR, f"{series_id}/{book_id}")
    if not b_dir.exists():
        raise HTTPException(404, f"Book not found: {series_id}/{book_id}")
    raw = await file.read()
    installed: List[str] = []
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = info.filename.replace("\\", "/").lstrip("/")
            if ".." in rel.split("/"):
                continue
            ext = Path(rel).suffix.lower()
            data = zf.read(info)
            if rel in ("cover.jpg", "cover.jpeg", "cover.png") and ext in {".jpg", ".jpeg", ".png"}:
                dest = b_dir / "assets" / f"cover{'.png' if ext == '.png' else '.jpg'}"
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
                installed.append(f"assets/{dest.name}")
            elif rel.startswith("chapters/") and ext in {".jpg", ".jpeg", ".png", ".webp"}:
                dest = b_dir / "assets" / "chapters" / Path(rel).name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
                installed.append(f"assets/chapters/{dest.name}")
            elif rel.startswith("chapters/") and ext == ".md":
                parts_rel = Path(rel).parts
                if len(parts_rel) >= 3:
                    target_book_id = parts_rel[1]
                    ch_name = parts_rel[-1]
                    dest = safe_subpath(BOOKS_DIR, f"{series_id}/{target_book_id}/chapters/{ch_name}")
                else:
                    dest = b_dir / "chapters" / Path(rel).name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
                installed.append(f"chapters/{dest.parent.parent.name}/{dest.name}")
            elif rel.startswith("audio/") and ext == ".mp3":
                dest = PUBLISHED_AUDIO_DIR / series_id / book_id / Path(rel).name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
                installed.append(f"audio/{dest.name}")
    if installed:
        await asyncio.to_thread(rebuild_published_snapshot)
    return {"ok": True, "installed_count": len(installed), "installed": installed}


_KAGGLE_JOBS_FILE = WORKSPACE_DIR / ".inkforge_kaggle_jobs.json"
_KAGGLE_JOBS_LOCK = threading.Lock()


def _kaggle_headers() -> Tuple[str, Dict[str, str]]:
    user = os.getenv("KAGGLE_USERNAME", "").strip()
    key = os.getenv("KAGGLE_KEY", "").strip()
    tok = os.getenv("KAGGLE_API_TOKEN", "").strip()
    if user and key:
        import base64
        b64 = base64.b64encode(f"{user}:{key}".encode()).decode()
        return user, {"Authorization": f"Basic {b64}", "User-Agent": "InkForge/1.0"}
    if user and tok:
        return user, {"Authorization": f"Bearer {tok}", "User-Agent": "InkForge/1.0"}
    raise HTTPException(400, "KAGGLE_USERNAME and KAGGLE_KEY (or KAGGLE_API_TOKEN) must be configured in .env")


def _load_kaggle_jobs() -> List[Dict[str, Any]]:
    try:
        if _KAGGLE_JOBS_FILE.exists():
            data = json.loads(_KAGGLE_JOBS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
    except Exception:
        pass
    return []


def _save_kaggle_jobs(items: List[Dict[str, Any]]) -> None:
    try:
        _KAGGLE_JOBS_FILE.write_text(json.dumps(items[-100:], indent=2), encoding="utf-8")
    except Exception:
        pass


def _build_kaggle_kernel_script(manifest: Dict[str, Any]) -> str:
    manifest_json = json.dumps(manifest)
    return f'''import json, os, zipfile
from pathlib import Path

os.system("pip install -q diffusers transformers accelerate safetensors pillow")

import torch
from diffusers import StableDiffusionXLPipeline, DPMSolverMultistepScheduler

manifest = json.loads({manifest_json!r})
tasks = manifest.get("tasks", [])
print(f"InkForge Kaggle GPU batch: {{len(tasks)}} tasks for {{manifest.get('series_id')}}/{{manifest.get('book_id')}}")

pipe = StableDiffusionXLPipeline.from_pretrained(
    "stabilityai/stable-diffusion-xl-base-1.0",
    torch_dtype=torch.float16,
    use_safetensors=True,
    variant="fp16",
)
pipe.scheduler = DPMSolverMultistepScheduler.from_config(pipe.scheduler.config)
pipe.to("cuda")
pipe.enable_attention_slicing()

out_root = Path("/kaggle/working/batch_out")
out_root.mkdir(parents=True, exist_ok=True)
neg = (
    "text, title, watermark, logo, signature, blurry, lowres, deformed, bad anatomy, "
    "cartoon, anime, 3d render, cgi, explicit nudity"
)

for idx, t in enumerate(tasks, start=1):
    dest = out_root / t["out_rel"]
    dest.parent.mkdir(parents=True, exist_ok=True)
    w, h = int(t.get("width", 1024)), int(t.get("height", 576))
    print(f"[{{idx}}/{{len(tasks)}}] {{t['out_rel']}} ({{w}}x{{h}})")
    img = pipe(prompt=t["prompt"], negative_prompt=neg, width=w, height=h, num_inference_steps=26, guidance_scale=6.5).images[0]
    img.convert("RGB").save(dest, format="JPEG", quality=92, optimize=True)

zip_path = Path("/kaggle/working/outputs.zip")
with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
    for f in sorted(out_root.rglob("*")):
        if f.is_file():
            zf.write(f, f.relative_to(out_root).as_posix())
print(f"DONE: {{zip_path}} ({{zip_path.stat().st_size:,}} B)")
'''


def _install_kaggle_zip(series_id: str, book_id: str, raw: bytes) -> List[str]:
    b_dir = safe_subpath(BOOKS_DIR, f"{series_id}/{book_id}")
    installed: List[str] = []
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = info.filename.replace("\\", "/").lstrip("/")
            if ".." in rel.split("/"):
                continue
            ext = Path(rel).suffix.lower()
            data = zf.read(info)
            if rel in ("cover.jpg", "cover.jpeg", "cover.png") and ext in {".jpg", ".jpeg", ".png"}:
                dest = b_dir / "assets" / f"cover{'.png' if ext == '.png' else '.jpg'}"
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
                installed.append(f"assets/{dest.name}")
            elif rel.startswith("chapters/") and ext in {".jpg", ".jpeg", ".png", ".webp"}:
                dest = b_dir / "assets" / "chapters" / Path(rel).name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
                installed.append(f"assets/chapters/{dest.name}")
            elif rel.startswith("chapters/") and ext == ".md":
                parts_rel = Path(rel).parts
                if len(parts_rel) >= 3:
                    target_book_id = parts_rel[1]
                    ch_name = parts_rel[-1]
                    dest = safe_subpath(BOOKS_DIR, f"{series_id}/{target_book_id}/chapters/{ch_name}")
                else:
                    dest = b_dir / "chapters" / Path(rel).name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
                installed.append(f"chapters/{dest.parent.parent.name}/{dest.name}")
            elif rel.startswith("audio/") and ext == ".mp3":
                dest = PUBLISHED_AUDIO_DIR / series_id / book_id / Path(rel).name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
                if AUDIOBOOKS_DIR.exists():
                    try:
                        abs_dest = AUDIOBOOKS_DIR / "InkForge" / series_id / book_id / Path(rel).name
                        abs_dest.parent.mkdir(parents=True, exist_ok=True)
                        abs_dest.write_bytes(data)
                    except Exception:
                        pass
                installed.append(f"audio/{dest.name}")
    if any(x.startswith("audio/") for x in installed):
        try:
            _sync_abs_book_metadata(series_id, book_id)
        except Exception as _abs_e:
            print(f"[ABS] Metadata/tag sync warning for {series_id}/{book_id}: {_abs_e}")
    return installed


def _sync_abs_book_metadata(series_id: str, book_id: str, narrator_label: str = "InkForge AI Narrator") -> None:
    """Write Audiobookshelf metadata.json/desc.txt/reader.txt, copy cover.jpg, and embed ID3v2.3 tags into MP3s."""
    if not AUDIOBOOKS_DIR.exists():
        return
    abs_dir = AUDIOBOOKS_DIR / "InkForge" / series_id / book_id
    if not abs_dir.exists():
        return
    b_dir = safe_subpath(BOOKS_DIR, f"{series_id}/{book_id}")
    s_dir = safe_subpath(BOOKS_DIR, series_id)
    om, _ = parse_frontmatter((b_dir / "outline.md").read_text(encoding="utf-8", errors="ignore")) if (b_dir / "outline.md").exists() else ({}, "")
    sm, _ = parse_frontmatter((s_dir / "series-bible.md").read_text(encoding="utf-8", errors="ignore")) if (s_dir / "series-bible.md").exists() else ({}, "")

    title = str(om.get("title") or book_id)
    series_title = str(sm.get("title") or series_id.replace("-", " ").title())
    seq = str(om.get("book_number") or 1)
    author = str(om.get("author") or _resolve_series_author_info(series_id).get("pen_name") or "InkForge Author").strip()
    blurb = str(om.get("blurb") or om.get("jacket_tease") or f"Book {seq} of {series_title} by {author}.").strip()
    is_explicit = bool(om.get("adult_content", False) or sm.get("adult_content", False))
    genre_str = str(om.get("genre") or sm.get("genre") or "Audiobook").strip()

    cover_dst = abs_dir / "cover.jpg"
    for cand in (b_dir / "assets/cover.jpg", b_dir / "assets/cover.png"):
        if cand.exists() and cand.is_file():
            shutil.copy2(cand, cover_dst)
            break

    abs_meta = {
        "tags": [t.strip() for t in re.split(r"[,/|]+", genre_str) if t.strip()][:6],
        "chapters": [],
        "title": title,
        "subtitle": f"Book {seq} of {series_title}",
        "authors": [author],
        "narrators": [narrator_label],
        "series": [f"{series_title} #{seq}"],
        "genres": [genre_str],
        "publishedYear": str(datetime.utcnow().year),
        "publisher": str((om.get("front_back_matter") or {}).get("imprint") or "InkForge Press"),
        "description": blurb,
        "language": "en",
        "explicit": is_explicit,
        "abridged": False,
    }
    (abs_dir / "metadata.json").write_text(json.dumps(abs_meta, indent=2, ensure_ascii=False), encoding="utf-8")
    (abs_dir / "desc.txt").write_text(blurb, encoding="utf-8")
    (abs_dir / "reader.txt").write_text(narrator_label, encoding="utf-8")

    if not shutil.which("ffmpeg"):
        return
    mp3s = sorted(abs_dir.glob("*.mp3"))
    total = len(mp3s)
    for idx, mp3 in enumerate(mp3s, start=1):
        ch_title = "Opening Credits & Intro" if mp3.stem == "00-intro" else mp3.stem.replace("-", " ").title()
        ch_md = b_dir / "chapters" / f"{mp3.stem}.md"
        if ch_md.exists():
            cm, _ = parse_frontmatter(ch_md.read_text(encoding="utf-8", errors="ignore"))
            if cm.get("title"):
                ch_title = f"Chapter {cm.get('chapter_number', idx)}: {cm['title']}"
        tmp = mp3.with_suffix(".tagged.mp3")
        cmd = ["ffmpeg", "-y", "-i", str(mp3)]
        if cover_dst.exists():
            cmd += [
                "-i", str(cover_dst), "-map", "0:a", "-map", "1:v",
                "-c:a", "copy", "-c:v", "copy", "-id3v2_version", "3",
                "-metadata:s:v", "title=Album cover", "-metadata:s:v", "comment=Cover (front)",
            ]
        else:
            cmd += ["-c:a", "copy", "-id3v2_version", "3"]
        cmd += [
            "-metadata", f"title={ch_title}",
            "-metadata", f"artist={author}",
            "-metadata", f"album_artist={author}",
            "-metadata", f"album={title}",
            "-metadata", f"track={idx}/{total}",
            "-metadata", f"genre=Audiobook",
            "-metadata", f"date={datetime.utcnow().year}",
            "-metadata", f"composer={narrator_label}",
            "-metadata", f"comment={blurb[:250]}",
            "-metadata", f"SERIES={series_title}",
            "-metadata", f"SERIES-PART={seq}",
            str(tmp),
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        tmp.replace(mp3)


_VV_TO_KOKORO_MAP = {
    "vv_emma": "bf_emma",
    "vv_grace": "bf_lily",
    "vv_carter": "bm_george",
    "vv_davis": "bm_daniel",
    "vv_frank": "bm_lewis",
    "vv_mike": "bm_fable",
}


def _map_voice_to_kokoro(voice_id: str) -> str:
    v = (voice_id or "").strip().lower()
    if v in _VV_TO_KOKORO_MAP:
        return _VV_TO_KOKORO_MAP[v]
    if v.startswith(("bf_", "bm_", "af_", "am_")):
        return v
    return "bf_emma"


class KaggleAudiobookReq(BaseModel):
    series_id: str = "velvet-and-vice"
    book_id: str
    voice: str = "auto"
    engine: str = "chatterbox"  # chatterbox | vibevoice | kokoro
    exaggeration: float = 0.55
    cfg_weight: float = 0.45
    include_intro: bool = True
    theme_music: bool = True
    speed: float = 1.0
    only_missing: bool = True


def _build_kaggle_audiobook_script(manifest: Dict[str, Any]) -> str:
    manifest_json = json.dumps(manifest, ensure_ascii=False)
    return f'''import json, os, re, subprocess, urllib.request, zipfile
from pathlib import Path

subprocess.run(["bash", "-lc", "apt-get update -qq && apt-get install -y -qq espeak-ng ffmpeg git >/dev/null 2>&1"], check=False)
subprocess.run(["pip", "install", "-q", "kokoro-onnx", "onnxruntime-gpu", "soundfile", "numpy"], check=True)

import numpy as np
import soundfile as sf

manifest = json.loads({manifest_json!r})
engine_req = str(manifest.get("engine") or "chatterbox").lower()
exaggeration = float(manifest.get("exaggeration", 0.55))
cfg_weight = float(manifest.get("cfg_weight", 0.45))
theme_music = bool(manifest.get("theme_music", True))
chapters = manifest.get("chapters", [])
intro_text = str(manifest.get("intro_text") or "").strip()
speed = max(0.75, min(float(manifest.get("speed", 1.0)), 1.35))
print(f"InkForge Kaggle GPU Audiobook: engine={{engine_req}}, {{len(chapters)}} chapters for {{manifest.get('series_id')}}/{{manifest.get('book_id')}}")

# --- Engine Loader with guaranteed Kokoro-ONNX fallback ---
active_engine = "kokoro"
chatter_model = None
vv_model = None
vv_proc = None
vv_voices = {{}}
kokoro = None

if engine_req == "chatterbox":
    try:
        subprocess.run(["pip", "install", "-q", "chatterbox-tts"], check=True)
        import torch
        from chatterbox.tts import ChatterboxTTS
        dev = "cuda" if torch.cuda.is_available() else "cpu"
        chatter_model = ChatterboxTTS.from_pretrained(device=dev)
        active_engine = "chatterbox"
        print(f"Loaded Chatterbox-TTS on {{dev}} (exaggeration={{exaggeration}}, cfg_weight={{cfg_weight}})")
    except Exception as exc:
        print(f"WARN: Chatterbox-TTS unavailable ({{exc}}); falling back to kokoro-onnx")

elif engine_req == "vibevoice":
    try:
        subprocess.run(["bash", "-lc", "git clone --depth 1 https://github.com/microsoft/VibeVoice.git /tmp/vibevoice && pip install -q -e /tmp/vibevoice"], check=True)
        import torch
        from vibevoice.modular.modeling_vibevoice_streaming_inference import VibeVoiceStreamingForConditionalGenerationInference
        from vibevoice.processor.vibevoice_streaming_processor import VibeVoiceStreamingProcessor
        dev = "cuda" if torch.cuda.is_available() else "cpu"
        dtype = torch.float16 if dev == "cuda" else torch.float32
        vv_proc = VibeVoiceStreamingProcessor.from_pretrained("microsoft/VibeVoice-Realtime-0.5B")
        vv_model = VibeVoiceStreamingForConditionalGenerationInference.from_pretrained(
            "microsoft/VibeVoice-Realtime-0.5B", torch_dtype=dtype, device_map=dev, attn_implementation="sdpa"
        )
        vv_model.eval()
        vv_model.set_ddpm_inference_steps(num_steps=5)
        vdir = Path("/tmp/vibevoice/demo/voices/streaming_model")
        for p in sorted(vdir.glob("*.pt")):
            vv_voices[p.stem.split("_")[0].split("-")[-1].lower()] = p
        active_engine = "vibevoice"
        print(f"Loaded VibeVoice-Realtime-0.5B on {{dev}} ({{len(vv_voices)}} presets)")
    except Exception as exc:
        print(f"WARN: VibeVoice unavailable ({{exc}}); falling back to kokoro-onnx")

if active_engine == "kokoro":
    from kokoro_onnx import Kokoro
    model_dir = Path("/kaggle/working/kokoro_model")
    model_dir.mkdir(parents=True, exist_ok=True)
    model_onnx = model_dir / "kokoro-v1.0.onnx"
    voices_bin = model_dir / "voices-v1.0.bin"
    base_rel = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0"
    if not model_onnx.exists():
        urllib.request.urlretrieve(f"{{base_rel}}/kokoro-v1.0.onnx", str(model_onnx))
    if not voices_bin.exists():
        urllib.request.urlretrieve(f"{{base_rel}}/voices-v1.0.bin", str(voices_bin))
    os.environ.setdefault("ONNX_PROVIDER", "CUDAExecutionProvider")
    kokoro = Kokoro(str(model_onnx), str(voices_bin))
    print("Loaded Kokoro-ONNX fallback")

def split_chunks(txt: str, max_chars: int = 320):
    chunks = []
    for para in re.split(r"\\n+", txt.strip()):
        para = para.strip()
        if not para:
            continue
        if para in ("---", "***", "* * *"):
            chunks.append("__SCENE_BREAK__")
            continue
        if len(para) <= max_chars:
            chunks.append(para)
            continue
        cur = ""
        for sent in re.split(r"(?<=[.!?])\\s+", para):
            if cur and len(cur) + len(sent) + 1 > max_chars:
                chunks.append(cur.strip())
                cur = sent
            else:
                cur = (cur + " " + sent).strip() if cur else sent
        if cur:
            chunks.append(cur.strip())
        chunks.append("__PARA_BREAK__")
    return chunks

def synth_chunk(text: str, voice: str):
    if active_engine == "chatterbox":
        wav_t = chatter_model.generate(text, exaggeration=exaggeration, cfg_weight=cfg_weight)
        arr = wav_t.squeeze().detach().cpu().numpy().astype(np.float32)
        return arr, int(chatter_model.sr)
    if active_engine == "vibevoice":
        import copy, torch
        vkey = voice.replace("vv_", "").replace("bf_", "").replace("bm_", "").lower()
        vpath = vv_voices.get(vkey) or next(iter(vv_voices.values()))
        prefill = torch.load(vpath, map_location=vv_model.device, weights_only=False)
        inputs = vv_proc.process_input_with_cached_prompt(text=text, cached_prompt=prefill, padding=True, return_tensors="pt", return_attention_mask=True)
        for k, v in list(inputs.items()):
            if torch.is_tensor(v):
                inputs[k] = v.to(vv_model.device)
        with torch.no_grad():
            out = vv_model.generate(**inputs, max_new_tokens=900, cfg_scale=1.5, tokenizer=vv_proc.tokenizer, generation_config={{"do_sample": False}}, all_prefilled_outputs=copy.deepcopy(prefill))
        arr = out.speech_outputs[0].squeeze().detach().cpu().numpy().astype(np.float32)
        return arr, 24000
    lang = "en-gb" if voice.startswith(("bf_", "bm_")) else "en-us"
    samples, sr = kokoro.create(text, voice=voice, speed=speed, lang=lang)
    return np.asarray(samples, dtype=np.float32), int(sr)

def make_theme_pad(out_wav: Path, duration_s: float):
    # Warm low-passed ambient minor-9th chord swell (zero copyright risk)
    fade_out_s = max(0.5, duration_s - 2.5)
    expr = (
        "0.22*sin(2*PI*220*t)+0.16*sin(2*PI*261.63*t)+0.14*sin(2*PI*329.63*t)"
        "+0.12*sin(2*PI*392.00*t)+0.08*sin(2*PI*493.88*t)"
    )
    subprocess.run([
        "ffmpeg", "-y", "-f", "lavfi", "-i", f"aevalsrc={{expr}}:s=24000:d={{duration_s:.2f}}",
        "-af", f"lowpass=f=780,aecho=0.8:0.7:60:0.35,afade=t=in:st=0:d=1.6,afade=t=out:st={{fade_out_s:.2f}}:d=2.4,volume=0.22",
        str(out_wav),
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

# ACX / Audible condenser-mic mastering chain (-18 LUFS, warm lows, smooth highs)
ACX_FILTER = (
    "highpass=f=70,equalizer=f=180:t=q:w=1.2:g=2.0,treble=g=-2.5:f=7500,"
    "acompressor=threshold=-20dB:ratio=2.5:attack=12:release=140,"
    "loudnorm=I=-18:TP=-1.5:LRA=11"
)

out_dir = Path("/kaggle/working/batch_out/audio")
out_dir.mkdir(parents=True, exist_ok=True)
tmp_dir = Path("/kaggle/working/tmp_wav")
tmp_dir.mkdir(parents=True, exist_ok=True)

def render_track(slug: str, text: str, voice: str, is_intro: bool = False):
    parts = split_chunks(text, max_chars=(260 if active_engine == "chatterbox" else 380))
    wavs = []
    sr = 24000
    for p in parts:
        if p == "__SCENE_BREAK__":
            wavs.append(np.zeros(int(sr * 1.2), dtype=np.float32))
            continue
        if p == "__PARA_BREAK__":
            wavs.append(np.zeros(int(sr * 0.42), dtype=np.float32))
            continue
        arr, sr = synth_chunk(p, voice)
        if arr is not None and len(arr) > 0:
            wavs.append(arr)
            wavs.append(np.zeros(int(sr * 0.22), dtype=np.float32))
    if not wavs:
        return
    wavs.append(np.zeros(int(sr * 1.5), dtype=np.float32))
    full_wav = np.concatenate(wavs)
    raw_wav = tmp_dir / f"{{slug}}_raw.wav"
    mp3_path = out_dir / f"{{slug}}.mp3"
    sf.write(str(raw_wav), full_wav, sr)

    if theme_music and is_intro:
        dur = len(full_wav) / float(sr) + 4.0
        pad_wav = tmp_dir / f"{{slug}}_pad.wav"
        make_theme_pad(pad_wav, dur)
        subprocess.run([
            "ffmpeg", "-y", "-i", str(raw_wav), "-i", str(pad_wav),
            "-filter_complex",
            f"[0:a]adelay=2400|2400,{{ACX_FILTER}}[v];[1:a]volume=0.85[m];[v][m]amix=inputs=2:duration=longest:dropout_transition=2,loudnorm=I=-18:TP=-1.5:LRA=11[out]",
            "-map", "[out]", "-c:a", "libmp3lame", "-b:a", "192k", str(mp3_path),
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        pad_wav.unlink(missing_ok=True)
    elif theme_music:
        sting_wav = tmp_dir / f"{{slug}}_sting.wav"
        make_theme_pad(sting_wav, 3.2)
        subprocess.run([
            "ffmpeg", "-y", "-i", str(raw_wav), "-i", str(sting_wav),
            "-filter_complex",
            f"[0:a]adelay=1400|1400,{{ACX_FILTER}}[v];[1:a]volume=0.55[m];[v][m]amix=inputs=2:duration=longest:dropout_transition=2,loudnorm=I=-18:TP=-1.5:LRA=11[out]",
            "-map", "[out]", "-c:a", "libmp3lame", "-b:a", "192k", str(mp3_path),
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        sting_wav.unlink(missing_ok=True)
    else:
        subprocess.run([
            "ffmpeg", "-y", "-i", str(raw_wav), "-af", ACX_FILTER,
            "-c:a", "libmp3lame", "-b:a", "192k", str(mp3_path),
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    raw_wav.unlink(missing_ok=True)
    print(f"  -> {{mp3_path.name}} ({{mp3_path.stat().st_size:,}} B, engine={{active_engine}})")

if intro_text:
    print("[0] Rendering Audible-style spoken intro + theme swell...")
    render_track("00-intro", intro_text, manifest.get("voice") or "bf_emma", is_intro=True)

for idx, ch in enumerate(chapters, start=1):
    print(f"[{{idx}}/{{len(chapters)}}] Narrating {{ch['slug']}}...")
    render_track(ch["slug"], ch["text"], ch.get("voice") or manifest.get("voice") or "bf_emma", is_intro=False)

zip_path = Path("/kaggle/working/outputs.zip")
with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
    for f in sorted(out_dir.glob("*.mp3")):
        zf.write(f, f"audio/{{f.name}}")
print(f"DONE: {{zip_path}} ({{zip_path.stat().st_size:,}} B, active_engine={{active_engine}})")
'''


@app.post("/api/batch/kaggle/audiobook")
async def run_kaggle_audiobook(req: KaggleAudiobookReq):
    """Push a private Chatterbox/VibeVoice/Kokoro GPU notebook to Kaggle with Audible intro, theme music & ACX mastering."""
    user, headers = _kaggle_headers()
    b_dir = safe_subpath(BOOKS_DIR, f"{req.series_id}/{req.book_id}")
    s_dir = safe_subpath(BOOKS_DIR, req.series_id)
    ch_dir = b_dir / "chapters"
    if not ch_dir.exists():
        raise HTTPException(404, f"Book chapters not found: {req.series_id}/{req.book_id}")

    om, _ = parse_frontmatter((b_dir / "outline.md").read_text(encoding="utf-8", errors="ignore")) if (b_dir / "outline.md").exists() else ({}, "")
    sm, _ = parse_frontmatter((s_dir / "series-bible.md").read_text(encoding="utf-8", errors="ignore")) if (s_dir / "series-bible.md").exists() else ({}, "")

    raw_voice = (req.voice or "").strip()
    if not raw_voice or raw_voice == "auto":
        raw_voice = _resolve_series_author_voice(req.series_id)
    kokoro_voice = _map_voice_to_kokoro(raw_voice)

    chapters_payload: List[Dict[str, Any]] = []
    for cf in sorted(ch_dir.glob("*.md")):
        if cf.name.upper() == "README.MD":
            continue
        existing_mp3 = PUBLISHED_AUDIO_DIR / req.series_id / req.book_id / f"{cf.stem}.mp3"
        if req.only_missing and existing_mp3.exists() and existing_mp3.stat().st_size > 10000:
            continue
        cm, cbody = parse_frontmatter(cf.read_text(encoding="utf-8", errors="ignore"))
        spoken = _markdown_to_spoken_prose(sanitize_prose(cbody, strip_duplicate_paras=True, strip_chapter_heading=True))
        if len(spoken.split()) < 80:
            continue
        cnum = cm.get("chapter_number", "")
        ctitle = str(cm.get("title") or "").strip()
        heading = f"Chapter {cnum}. {ctitle}.\n\n" if cnum and ctitle else (f"{ctitle}.\n\n" if ctitle else "")
        chapters_payload.append({
            "slug": cf.stem,
            "voice": kokoro_voice,
            "text": heading + spoken,
        })

    if not chapters_payload:
        return {"ok": True, "skipped": "No missing chapters to narrate", "task_count": 0}

    book_title = str(om.get("title") or req.book_id)
    series_title = str(sm.get("title") or req.series_id.replace("-", " ").title())
    book_num = om.get("book_number") or 1
    author = str(om.get("author") or _resolve_series_author_info(req.series_id).get("pen_name") or "InkForge Author").strip()
    tease = str(om.get("jacket_tease") or "").strip()
    intro_text = ""
    if req.include_intro:
        intro_parts = [
            f"This is {book_title}.",
            f"Book {book_num} of {series_title}.",
            f"Written by {author}.",
        ]
        if tease:
            intro_parts.append(tease)
        intro_text = " ".join(intro_parts)

    manifest = {
        "schema": "inkforge-kaggle-audiobook-v2",
        "series_id": req.series_id,
        "book_id": req.book_id,
        "engine": (req.engine or "chatterbox").strip().lower(),
        "exaggeration": req.exaggeration,
        "cfg_weight": req.cfg_weight,
        "theme_music": req.theme_music,
        "intro_text": intro_text,
        "voice": kokoro_voice,
        "speed": req.speed,
        "chapters": chapters_payload,
    }
    short_book = slugify(req.book_id)[:34].rstrip("-")
    kernel_slug = f"inkforge-audio-{short_book}"
    full_slug = f"{user}/{kernel_slug}"
    script_src = _build_kaggle_audiobook_script(manifest)
    push_payload = {
        "slug": full_slug,
        "newTitle": f"InkForge Audio {short_book}",
        "text": script_src,
        "language": "python",
        "kernelType": "script",
        "isPrivate": True,
        "enableGpu": True,
        "enableInternet": True,
        "datasetDataSources": [],
        "competitionDataSources": [],
        "kernelDataSources": [],
        "categoryIds": [],
    }
    async with httpx.AsyncClient(timeout=45.0) as client:
        r = await client.post("https://www.kaggle.com/api/v1/kernels/push", json=push_payload, headers=headers)
        if r.status_code >= 400:
            raise HTTPException(502, f"Kaggle push failed ({r.status_code}): {r.text[:400]}")
        push_res = r.json()
        if push_res.get("hasError") or push_res.get("error"):
            raise HTTPException(409, f"Kaggle rejected notebook run: {push_res.get('error') or push_res.get('errorNullable')}")

    actual_url = str(push_res.get("url") or f"https://www.kaggle.com/code/{full_slug}").rstrip("/")
    actual_slug = actual_url.rsplit("/", 1)[-1] or kernel_slug
    actual_full = f"{user}/{actual_slug}"
    job_id = uuid.uuid4().hex[:12]
    AUGMENT_JOBS[job_id] = {
        "job_id": job_id,
        "series_id": req.series_id,
        "book_id": req.book_id,
        "action": "kaggle_audiobook",
        "title": f"Kaggle GPU Audiobook: {req.book_id}",
        "target": "kaggle",
        "status": "running",
        "progress": f"Pushed {len(chapters_payload)} chapters ({kokoro_voice}) to Kaggle GPU ({actual_full})...",
        "summary": "",
        "error": None,
        "acknowledged": False,
        "created_at": datetime.utcnow().isoformat() + "Z",
    }
    k_item = {
        "job_id": job_id,
        "user": user,
        "kernel_slug": actual_slug,
        "full_slug": actual_full,
        "url": actual_url,
        "series_id": req.series_id,
        "book_id": req.book_id,
        "task_count": len(chapters_payload),
        "kind": "audiobook",
        "status": "running",
        "kaggle_status": "queued",
        "installed_count": 0,
        "error": None,
        "created_at": datetime.utcnow().isoformat() + "Z",
    }
    with _KAGGLE_JOBS_LOCK:
        jobs = _load_kaggle_jobs()
        jobs.append(k_item)
        _save_kaggle_jobs(jobs)
    _save_persisted_jobs()
    return {"ok": True, "job_id": job_id, "kaggle": k_item}


@app.post("/api/batch/kaggle/run")
async def run_kaggle_batch(req: KaggleExportReq):
    """Export manifest, push a private GPU kernel to Kaggle, and poll/import outputs automatically."""
    user, headers = _kaggle_headers()
    exp = export_kaggle_batch(req)
    mf = json.loads(Path(exp["manifest_path"]).read_text(encoding="utf-8"))
    if not mf.get("tasks"):
        return {"ok": True, "skipped": "No missing cover or chapter images to generate", "task_count": 0}

    short_book = slugify(req.book_id)[:34].rstrip("-")
    kernel_slug = f"inkforge-{short_book}-media"
    full_slug = f"{user}/{kernel_slug}"
    script_src = _build_kaggle_kernel_script(mf)
    push_payload = {
        "slug": full_slug,
        "newTitle": f"InkForge Media {req.book_id}",
        "text": script_src,
        "language": "python",
        "kernelType": "script",
        "isPrivate": True,
        "enableGpu": True,
        "enableInternet": True,
        "datasetDataSources": [],
        "competitionDataSources": [],
        "kernelDataSources": [],
        "categoryIds": [],
    }
    async with httpx.AsyncClient(timeout=45.0) as client:
        r = await client.post("https://www.kaggle.com/api/v1/kernels/push", json=push_payload, headers=headers)
        if r.status_code >= 400:
            raise HTTPException(502, f"Kaggle push failed ({r.status_code}): {r.text[:400]}")
        push_res = r.json()
        if push_res.get("hasError") or push_res.get("error"):
            raise HTTPException(409, f"Kaggle rejected notebook run: {push_res.get('error') or push_res.get('errorNullable')}")

    actual_url = str(push_res.get("url") or f"https://www.kaggle.com/code/{full_slug}").rstrip("/")
    actual_slug = actual_url.rsplit("/", 1)[-1] or kernel_slug
    actual_full = f"{user}/{actual_slug}"
    job_id = uuid.uuid4().hex[:12]
    AUGMENT_JOBS[job_id] = {
        "job_id": job_id,
        "series_id": req.series_id,
        "book_id": req.book_id,
        "action": "kaggle_batch",
        "title": f"Kaggle GPU Media: {req.book_id}",
        "target": "kaggle",
        "status": "running",
        "progress": f"Pushed {len(mf['tasks'])} tasks to Kaggle GPU ({actual_full})...",
        "summary": "",
        "error": None,
        "acknowledged": False,
        "created_at": datetime.utcnow().isoformat() + "Z",
    }
    k_item = {
        "job_id": job_id,
        "user": user,
        "kernel_slug": actual_slug,
        "full_slug": actual_full,
        "url": actual_url,
        "series_id": req.series_id,
        "book_id": req.book_id,
        "task_count": len(mf["tasks"]),
        "status": "running",
        "kaggle_status": "queued",
        "installed_count": 0,
        "error": None,
        "created_at": datetime.utcnow().isoformat() + "Z",
    }
    with _KAGGLE_JOBS_LOCK:
        jobs = _load_kaggle_jobs()
        jobs.append(k_item)
        _save_kaggle_jobs(jobs)
    _save_persisted_jobs()
    return {"ok": True, "job_id": job_id, "kaggle": k_item}


class KaggleGhostwriteReq(BaseModel):
    series_id: str = "velvet-and-vice"
    start_book: int = 2
    end_book: int = 6
    model_repo: str = "Qwen/Qwen2.5-7B-Instruct"
    min_existing_words: int = 1200
    max_new_tokens: int = 2200


def _build_kaggle_ghostwrite_script(manifest: Dict[str, Any]) -> str:
    manifest_json = json.dumps(manifest, ensure_ascii=False)
    return f'''import json, os, re, zipfile
from pathlib import Path

import torch
from transformers import AutoModelForCausalLM, AutoTokenizer

manifest = json.loads({manifest_json!r})
model_repo = manifest.get("model_repo") or "Qwen/Qwen2.5-7B-Instruct"
max_new_tokens = int(manifest.get("max_new_tokens", 2200))
tasks = manifest.get("tasks", [])
print(f"InkForge Kaggle GPU Ghostwriter: {{len(tasks)}} chapters on {{model_repo}}")

tok = AutoTokenizer.from_pretrained(model_repo)
dtype = torch.float16 if torch.cuda.is_available() else torch.float32
model = AutoModelForCausalLM.from_pretrained(model_repo, torch_dtype=dtype, device_map="auto")
model.eval()

out_root = Path("/kaggle/working/batch_out/chapters")
out_root.mkdir(parents=True, exist_ok=True)

for idx, t in enumerate(tasks, start=1):
    b_id = t["book_id"]
    slug = t["slug"]
    print(f"[{{idx}}/{{len(tasks)}}] Ghostwriting {{b_id}}/{{slug}}...")
    msgs = [
        {{"role": "system", "content": t["system_prompt"]}},
        {{"role": "user", "content": t["user_prompt"]}},
    ]
    prompt_txt = tok.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True)
    inputs = tok(prompt_txt, return_tensors="pt").to(model.device)
    with torch.no_grad():
        gen = model.generate(
            **inputs,
            max_new_tokens=max_new_tokens,
            do_sample=True,
            temperature=0.82,
            top_p=0.92,
            repetition_penalty=1.12,
            pad_token_id=tok.eos_token_id,
        )
    new_toks = gen[0][inputs["input_ids"].shape[1]:]
    prose = tok.decode(new_toks, skip_special_tokens=True).strip()
    # Strip any accidental leading markdown chapter heading
    prose = re.sub(r"^\\s*#+\\s+[^\\n]+\\n+", "", prose).strip()
    fm = t.get("frontmatter_raw") or ""
    full_md = (fm.rstrip() + "\\n\\n" + prose + "\\n") if fm else (prose + "\\n")
    dest = out_root / b_id / f"{{slug}}.md"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(full_md, encoding="utf-8")
    print(f"  -> {{dest.name}} ({{len(prose.split())}} words)")

zip_path = Path("/kaggle/working/outputs.zip")
with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
    for f in sorted(out_root.rglob("*.md")):
        rel = f.relative_to(out_root).as_posix()
        zf.write(f, f"chapters/{{rel}}")
print(f"DONE: {{zip_path}} ({{zip_path.stat().st_size:,}} B)")
'''


@app.post("/api/batch/kaggle/ghostwrite")
async def run_kaggle_ghostwrite(req: KaggleGhostwriteReq):
    """Push a private GPU batch ghostwriting notebook to Kaggle for a range of books and auto-import chapters."""
    user, headers = _kaggle_headers()
    s_dir = safe_subpath(BOOKS_DIR, req.series_id)
    if not s_dir.exists():
        raise HTTPException(404, f"Series not found: {req.series_id}")
    sb_file = s_dir / "series-bible.md"
    s_meta, s_body = parse_frontmatter(sb_file.read_text(encoding="utf-8", errors="ignore")) if sb_file.exists() else ({}, "")
    auth_info = _resolve_series_author_info(req.series_id)
    directive = str(s_meta.get("ghostwrite_directive") or "Write immersive, grounded prose with zero AI clichés.").strip()

    tasks: List[Dict[str, Any]] = []
    book_dirs = sorted(d for d in s_dir.iterdir() if d.is_dir() and d.name != "kb" and (d / "outline.md").exists())
    for b_dir in book_dirs:
        om, obody = parse_frontmatter((b_dir / "outline.md").read_text(encoding="utf-8", errors="ignore"))
        try:
            bnum = int(om.get("book_number") or 0)
        except Exception:
            bnum = 0
        if bnum < req.start_book or bnum > req.end_book:
            continue
        ch_dir = b_dir / "chapters"
        if not ch_dir.exists():
            continue
        bible_json = build_story_bible_json(req.series_id, b_dir, s_meta, auth_info, om, obody)
        for cf in sorted(ch_dir.glob("*.md")):
            if cf.name.upper() == "README.MD":
                continue
            raw_txt = cf.read_text(encoding="utf-8", errors="ignore")
            cm, cbody = parse_frontmatter(raw_txt)
            if len(cbody.split()) >= req.min_existing_words:
                continue
            fm_match = re.match(r"^---\s*\n[\s\S]*?\n---\s*", raw_txt)
            fm_raw = fm_match.group(0).strip() if fm_match else ""
            sys_prompt = (
                f"You are {auth_info.get('pen_name', 'Author')}. {directive}\n"
                f"Strict Story Bible JSON:\n{bible_json}\n"
                "Output ONLY clean story prose. No chapter heading, no word-count notes, no meta commentary."
            )
            user_prompt = (
                f"Book: {om.get('title', b_dir.name)} (Book {bnum})\n"
                f"Chapter {cm.get('chapter_number', '')}: {cm.get('title', cf.stem)}\n"
                f"Existing beats / notes:\n{cbody[:2500]}\n\n"
                f"Outline context:\n{obody[:2200]}\n\n"
                "Write the full, rich chapter prose (1,600–2,400 words) advancing the scene with concrete sensory detail and zero clichés."
            )
            tasks.append({
                "book_id": b_dir.name,
                "slug": cf.stem,
                "frontmatter_raw": fm_raw,
                "system_prompt": sys_prompt,
                "user_prompt": user_prompt,
            })

    if not tasks:
        return {"ok": True, "skipped": f"No undrafted chapters in books {req.start_book}..{req.end_book}", "task_count": 0}

    manifest = {
        "schema": "inkforge-kaggle-ghostwrite-v1",
        "series_id": req.series_id,
        "start_book": req.start_book,
        "end_book": req.end_book,
        "model_repo": req.model_repo,
        "max_new_tokens": req.max_new_tokens,
        "tasks": tasks,
    }
    short_s = slugify(req.series_id)[:20].rstrip("-")
    kernel_slug = f"inkforge-gw-{short_s}-b{req.start_book}-b{req.end_book}"
    full_slug = f"{user}/{kernel_slug}"
    script_src = _build_kaggle_ghostwrite_script(manifest)
    push_payload = {
        "slug": full_slug,
        "newTitle": f"InkForge GW {short_s} b{req.start_book} b{req.end_book}",
        "text": script_src,
        "language": "python",
        "kernelType": "script",
        "isPrivate": True,
        "enableGpu": True,
        "enableInternet": True,
        "datasetDataSources": [],
        "competitionDataSources": [],
        "kernelDataSources": [],
        "categoryIds": [],
    }
    async with httpx.AsyncClient(timeout=45.0) as client:
        r = await client.post("https://www.kaggle.com/api/v1/kernels/push", json=push_payload, headers=headers)
        if r.status_code >= 400:
            raise HTTPException(502, f"Kaggle push failed ({r.status_code}): {r.text[:400]}")
        push_res = r.json()
        if push_res.get("hasError") or push_res.get("error"):
            raise HTTPException(409, f"Kaggle rejected notebook run: {push_res.get('error') or push_res.get('errorNullable')}")

    actual_url = str(push_res.get("url") or f"https://www.kaggle.com/code/{full_slug}").rstrip("/")
    actual_slug = actual_url.rsplit("/", 1)[-1] or kernel_slug
    actual_full = f"{user}/{actual_slug}"
    job_id = uuid.uuid4().hex[:12]
    AUGMENT_JOBS[job_id] = {
        "job_id": job_id,
        "series_id": req.series_id,
        "book_id": f"books-{req.start_book}-{req.end_book}",
        "action": "kaggle_ghostwrite",
        "title": f"Kaggle GPU Ghostwrite: {req.series_id} B{req.start_book}-B{req.end_book}",
        "target": "kaggle",
        "status": "running",
        "progress": f"Pushed {len(tasks)} chapters to Kaggle GPU ({actual_full})...",
        "summary": "",
        "error": None,
        "acknowledged": False,
        "created_at": datetime.utcnow().isoformat() + "Z",
    }
    k_item = {
        "job_id": job_id,
        "user": user,
        "kernel_slug": actual_slug,
        "full_slug": actual_full,
        "url": actual_url,
        "series_id": req.series_id,
        "book_id": f"books-{req.start_book}-{req.end_book}",
        "task_count": len(tasks),
        "kind": "ghostwrite",
        "status": "running",
        "kaggle_status": "queued",
        "installed_count": 0,
        "error": None,
        "created_at": datetime.utcnow().isoformat() + "Z",
    }
    with _KAGGLE_JOBS_LOCK:
        jobs = _load_kaggle_jobs()
        jobs.append(k_item)
        _save_kaggle_jobs(jobs)
    _save_persisted_jobs()
    return {"ok": True, "job_id": job_id, "kaggle": k_item}


@app.get("/api/batch/kaggle/jobs")
def list_kaggle_jobs():
    return {"jobs": list(reversed(_load_kaggle_jobs()[-50:]))}


async def _kaggle_poller_loop() -> None:
    """Poll running Kaggle GPU kernels every 45s; auto-download outputs.zip & republish on completion."""
    while True:
        await asyncio.sleep(45)
        try:
            user, headers = _kaggle_headers()
        except HTTPException:
            continue
        with _KAGGLE_JOBS_LOCK:
            jobs = _load_kaggle_jobs()
        active = [j for j in jobs if j.get("status") == "running" and j.get("kernel_slug")]
        if not active:
            continue
        changed = False
        async with httpx.AsyncClient(timeout=60.0) as client:
            for kj in active:
                slug = kj["kernel_slug"]
                jid = kj.get("job_id")
                try:
                    sr = await client.get(
                        "https://www.kaggle.com/api/v1/kernels/status",
                        params={"userName": kj.get("user", user), "kernelSlug": slug},
                        headers=headers,
                    )
                    if sr.status_code != 200:
                        continue
                    sj = sr.json()
                    k_st = str(sj.get("status") or "").lower()
                    kj["kaggle_status"] = k_st
                    changed = True
                    if jid and jid in AUGMENT_JOBS:
                        lbl = "chs" if kj.get("kind") == "audiobook" else "imgs"
                        AUGMENT_JOBS[jid]["progress"] = f"Kaggle GPU ({kj['task_count']} {lbl}): {k_st.upper()} · {kj.get('url', '')}"
                    if k_st in ("error", "cancelacknowledged", "cancelled"):
                        kj["status"] = "error"
                        kj["error"] = sj.get("failureMessage") or f"Kaggle status: {k_st}"
                        if jid and jid in AUGMENT_JOBS:
                            AUGMENT_JOBS[jid].update(status="error", progress="Failed", error=kj["error"])
                    elif k_st == "complete":
                        out_r = await client.get(
                            "https://www.kaggle.com/api/v1/kernels/output",
                            params={"userName": kj.get("user", user), "kernelSlug": slug},
                            headers=headers,
                        )
                        out_r.raise_for_status()
                        files = out_r.json().get("files") or []
                        zip_file = next((f for f in files if str(f.get("fileName", "")).endswith("outputs.zip")), None)
                        if not zip_file or not zip_file.get("url"):
                            kj["status"] = "error"
                            kj["error"] = f"outputs.zip missing in Kaggle output ({len(files)} files)"
                            if jid and jid in AUGMENT_JOBS:
                                AUGMENT_JOBS[jid].update(status="error", progress="Failed", error=kj["error"])
                            continue
                        dl = await client.get(zip_file["url"], follow_redirects=True, timeout=180.0)
                        dl.raise_for_status()
                        installed = _install_kaggle_zip(kj["series_id"], kj["book_id"], dl.content)
                        kj["status"] = "done"
                        kj["installed_count"] = len(installed)
                        kj["completed_at"] = datetime.utcnow().isoformat() + "Z"
                        if installed:
                            await asyncio.to_thread(rebuild_published_snapshot)
                        if jid and jid in AUGMENT_JOBS:
                            AUGMENT_JOBS[jid].update(
                                status="done",
                                progress=f"Installed {len(installed)} Kaggle GPU assets & republished!",
                                summary="\n".join(installed[:40]),
                            )
                        print(f"[inkforge-kaggle] Installed {len(installed)} assets for {kj['book_id']}")
                except Exception as e:
                    print(f"[inkforge-kaggle] Poll warning ({slug}): {e}")
        if changed:
            with _KAGGLE_JOBS_LOCK:
                _save_kaggle_jobs(jobs)
            _save_persisted_jobs()


@app.get("/api/images/list")
def list_book_images(series_id: str = "suburban-secrets", book_id: str = ""):
    if not book_id:
        books = _sorted_book_dirs(safe_subpath(BOOKS_DIR, series_id))
        book_id = books[0][1].name if books else ""
    if not book_id:
        return {"cover": None, "chapters": [], "custom": [], "jacket_tease": "", "blurb": ""}

    b_dir = safe_subpath(BOOKS_DIR, f"{series_id}/{book_id}")
    out_f = b_dir / "outline.md"
    bmeta, _ = parse_frontmatter(out_f.read_text(encoding="utf-8", errors="ignore")) if out_f.exists() else ({}, "")

    cover_rel = None
    for cand in [b_dir / "assets/cover.jpg", b_dir / "assets/cover.png"]:
        if cand.exists():
            cover_rel = cand.relative_to(BOOKS_DIR).as_posix()
            break

    ch_imgs = []
    ch_dir = b_dir / "assets/chapters"
    if ch_dir.exists():
        for f in sorted(ch_dir.iterdir()):
            if f.is_file() and f.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
                ch_imgs.append({"name": f.stem, "file": f.name, "path": f.relative_to(BOOKS_DIR).as_posix()})

    custom_imgs = []
    cu_dir = b_dir / "assets/custom"
    if cu_dir.exists():
        for f in sorted(cu_dir.iterdir()):
            if f.is_file() and f.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
                custom_imgs.append({"name": f.stem, "file": f.name, "path": f.relative_to(BOOKS_DIR).as_posix()})

    return {
        "book_id": book_id,
        "title": bmeta.get("title", book_id),
        "jacket_tease": str(bmeta.get("jacket_tease") or ""),
        "blurb": str(bmeta.get("blurb") or ""),
        "cover": cover_rel,
        "chapters": ch_imgs,
        "custom": custom_imgs,
    }


@app.get("/api/images/file")
def get_studio_image_file(path: str):
    target = safe_subpath(BOOKS_DIR, path)
    if not target.exists() or not target.is_file():
        raise HTTPException(404, "Image not found")
    return FileResponse(target, media_type="image/jpeg")


@app.delete("/api/images/file")
def delete_studio_image_file(path: str):
    target = safe_subpath(BOOKS_DIR, path)
    if not target.exists() or not target.is_file():
        raise HTTPException(404, "Image not found")
    target.unlink()
    rebuild_published_snapshot()
    return {"deleted": True, "path": path}


class GenerateImageReq(BaseModel):
    series_id: str = "suburban-secrets"
    book_id: str
    kind: str = "cover"  # cover | chapter | custom
    chapter_path: str = ""
    custom_name: str = "illustration"
    prompt_override: str = ""
    model: Optional[str] = "chat-large"


@app.post("/api/images/generate")
async def generate_studio_image(req: GenerateImageReq):
    _assert_research_complete("Image Generation")
    b_dir = safe_subpath(BOOKS_DIR, f"{req.series_id}/{req.book_id}")
    if not b_dir.exists():
        raise HTTPException(404, "Book not found")

    prompt = req.prompt_override.strip() or await _art_direct_image_prompt(
        req.series_id, req.book_id, req.kind, chapter_path=req.chapter_path, model=req.model or "chat-large"
    )

    if req.kind == "cover":
        w, h = 1024, 1536
        dest = b_dir / "assets" / "cover.jpg"
    elif req.kind == "chapter":
        if not req.chapter_path:
            raise HTTPException(400, "chapter_path required for chapter illustration")
        cf = safe_subpath(BOOKS_DIR, req.chapter_path)
        w, h = 1280, 720
        ch_assets_dir = b_dir / "assets" / "chapters"
        dest = ch_assets_dir / f"{cf.stem}.jpg"
        if dest.exists():
            n = 2
            while (ch_assets_dir / f"{cf.stem}-{n}.jpg").exists():
                n += 1
            dest = ch_assets_dir / f"{cf.stem}-{n}.jpg"
    else:
        w, h = 1280, 720
        slug_c = _slugify(req.custom_name or "art", 40)
        cu_dir = b_dir / "assets" / "custom"
        dest = cu_dir / f"{slug_c}.jpg"
        if dest.exists():
            n = 2
            while (cu_dir / f"{slug_c}-{n}.jpg").exists():
                n += 1
            dest = cu_dir / f"{slug_c}-{n}.jpg"

    img_bytes = await _generate_photorealistic_bytes(prompt, width=w, height=h)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(img_bytes)

    rebuild_published_snapshot()
    _auto_commit_series_git(req.series_id, f"Generate photorealistic {req.kind} image for {req.book_id}")
    return {
        "generated": True,
        "kind": req.kind,
        "path": dest.relative_to(BOOKS_DIR).as_posix(),
        "prompt_used": prompt,
        "bytes": len(img_bytes),
    }


class BookJacketReq(BaseModel):
    series_id: str = "suburban-secrets"
    book_id: str
    jacket_tease: Optional[str] = None
    blurb: Optional[str] = None
    ai_generate: bool = False
    model: Optional[str] = "chat-large"


@app.post("/api/books/jacket")
async def save_or_generate_book_jacket(req: BookJacketReq):
    out_f = safe_subpath(BOOKS_DIR, f"{req.series_id}/{req.book_id}/outline.md")
    if not out_f.exists():
        raise HTTPException(404, "Book outline not found")
    meta, body = parse_frontmatter(out_f.read_text(encoding="utf-8", errors="ignore"))

    if req.ai_generate:
        ctx = _load_series_context(req.series_id, compact=True)
        prompt = (
            "Write a gripping commercial British thriller book-jacket package for this book. "
            'Return ONLY valid JSON: {"jacket_tease": "1-2 punchy hook sentences for the front/back jacket", '
            '"blurb": "2 crisp paragraphs (120-160 words) of atmospheric back-cover synopsis without spoiling the ending twist."}'
        )
        async with httpx.AsyncClient(timeout=120.0) as client:
            r = await client.post(
                f"{LITELLM_BASE_URL}/chat/completions",
                headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
                json={
                    "model": req.model or "chat-large",
                    "messages": [
                        {"role": "system", "content": prompt + "\n\n" + ctx},
                        {"role": "user", "content": f"Title: {meta.get('title', req.book_id)}\n\nOutline:\n{body[:4000]}"},
                    ],
                    "temperature": 0.65,
                },
            )
            r.raise_for_status()
            raw = r.json()["choices"][0]["message"]["content"].strip()
            s, e = raw.find("{"), raw.rfind("}")
            if s != -1 and e != -1:
                parsed = json.loads(raw[s : e + 1])
                if parsed.get("jacket_tease"):
                    meta["jacket_tease"] = str(parsed["jacket_tease"]).strip()
                if parsed.get("blurb"):
                    meta["blurb"] = str(parsed["blurb"]).strip()
    else:
        if req.jacket_tease is not None:
            meta["jacket_tease"] = req.jacket_tease.strip()
        if req.blurb is not None:
            meta["blurb"] = req.blurb.strip()

    out_f.write_text(dump_frontmatter(meta, body), encoding="utf-8")
    rebuild_published_snapshot()
    _auto_commit_series_git(req.series_id, f"Update jacket tease & synopsis for {req.book_id}")
    return {"saved": True, "jacket_tease": meta.get("jacket_tease", ""), "blurb": meta.get("blurb", "")}


class VisualPackReq(BaseModel):
    series_id: str = "suburban-secrets"
    book_id: str
    include_chapters: bool = False
    overwrite_existing: bool = False
    model: Optional[str] = "chat-large"


async def _run_visual_pack_job(job_id: str, req: VisualPackReq):
    job = AUGMENT_JOBS[job_id]
    try:
        b_dir = safe_subpath(BOOKS_DIR, f"{req.series_id}/{req.book_id}")
        out_f = b_dir / "outline.md"
        meta, _ = parse_frontmatter(out_f.read_text(encoding="utf-8", errors="ignore"))
        generated = []

        if not meta.get("jacket_tease") or not meta.get("blurb"):
            job["progress"] = "Generating Jacket Tease & Synopsis..."
            await save_or_generate_book_jacket(BookJacketReq(series_id=req.series_id, book_id=req.book_id, ai_generate=True, model=req.model))
            generated.append("Jacket Tease & Synopsis")

        if not (b_dir / "assets/cover.jpg").exists():
            job["progress"] = "Generating Photorealistic Book Cover..."
            res = await generate_studio_image(GenerateImageReq(series_id=req.series_id, book_id=req.book_id, kind="cover", model=req.model))
            generated.append(f"Cover ({res['path']})")

        if req.include_chapters:
            chs = [fp for _, fp, _ in _sorted_chapter_files(b_dir)]
            for idx, cf in enumerate(chs, start=1):
                if job_id in CANCELLED_JOBS:
                    break
                if not req.overwrite_existing and (b_dir / "assets/chapters" / f"{cf.stem}.jpg").exists():
                    continue
                job["progress"] = f"Generating Chapter {idx}/{len(chs)} illustration ({cf.stem})..."
                rel = cf.relative_to(BOOKS_DIR).as_posix()
                res = await generate_studio_image(GenerateImageReq(series_id=req.series_id, book_id=req.book_id, kind="chapter", chapter_path=rel, model=req.model))
                generated.append(f"Ch {idx}: {res['path']}")

        rebuild_published_snapshot()
        job.update(status="done", progress="Visual Pack Complete!", summary=f"Generated {len(generated)} asset(s):\n- " + ("\n- ".join(generated) if generated else "All covers & chapter illustrations already exist."))
    except Exception as e:
        job.update(status="error", progress="Failed", error=str(e), summary=f"Visual pack error: {e}")


@app.post("/api/images/generate-job")
async def start_single_image_job(req: GenerateImageReq):
    """Run single cover/chapter/custom image generation in the background (zero Cloudflare 100s timeout)."""
    _assert_research_complete("Image Generation")
    job_id = uuid.uuid4().hex[:12]
    AUGMENT_JOBS[job_id] = {
        "job_id": job_id,
        "series_id": req.series_id,
        "book_id": req.book_id,
        "title": f"Image ({req.kind}): {req.book_id}",
        "target": "image_generate",
        "status": "running",
        "progress": f"Generating {req.kind} image via Stable Horde...",
        "summary": "",
        "error": None,
        "acknowledged": False,
        "created_at": datetime.utcnow().isoformat() + "Z",
    }
    _save_persisted_jobs()

    async def _runner():
        job = AUGMENT_JOBS[job_id]
        try:
            res = await generate_studio_image(req)
            job.update(
                status="done",
                progress=f"Generated {req.kind} image!",
                summary=f"Saved {res['path']} ({res['bytes'] // 1024} KB)\nPrompt: {res['prompt_used']}",
            )
        except Exception as e:
            job.update(status="error", progress="Failed", error=str(e), summary=f"Image error: {e}")
        _save_persisted_jobs()

    asyncio.create_task(_runner())
    return {"job_id": job_id, "status": "running"}


@app.post("/api/images/generate-book-pack")
async def start_visual_pack(req: VisualPackReq):
    _assert_research_complete("Visual Pack Generation")
    for existing in AUGMENT_JOBS.values():
        if (
            existing.get("status") == "running"
            and existing.get("target") == "visual_pack"
            and existing.get("series_id") == req.series_id
            and existing.get("book_id") == req.book_id
            and existing.get("job_id") not in CANCELLED_JOBS
        ):
            return {"job_id": existing["job_id"], "status": "running", "deduplicated": True}
    job_id = uuid.uuid4().hex[:12]
    AUGMENT_JOBS[job_id] = {
        "job_id": job_id,
        "series_id": req.series_id,
        "book_id": req.book_id,
        "action": "visual_pack_book",
        "title": f"Visual Pack: {req.book_id}",
        "target": "visual_pack",
        "status": "running",
        "progress": "Starting Photorealistic Visual Pack...",
        "thoughts": [],
        "summary": "",
        "error": None,
        "acknowledged": False,
        "created_at": datetime.utcnow().isoformat() + "Z",
    }
    _save_persisted_jobs()
    asyncio.create_task(_run_visual_pack_job(job_id, req))
    return {"job_id": job_id, "status": "running"}


@app.get("/api/books/{series_id}/{book_id}/export-pdf")
def export_book_pdf(series_id: str, book_id: str):
    pdf_path = build_illustrated_book_pdf(series_id, book_id)
    return FileResponse(pdf_path, media_type="application/pdf", filename=pdf_path.name)


@app.get("/api/books/{series_id}/{book_id}/audit")
def audit_book_hygiene(series_id: str, book_id: str):
    """Run a fast manuscript hygiene, deduplication, POV-drift, and cliché QA audit across all chapters in a book."""
    b_dir = safe_subpath(BOOKS_DIR, f"{series_id}/{book_id}")
    if not b_dir.exists():
        raise HTTPException(404, "Book not found")
    auth_info = _resolve_series_author_info(series_id)
    protag = auth_info.get("pen_name") or ""
    ch_reports = []
    totals = {"duplicate_paragraphs": 0, "leaked_artifacts_count": 0, "pov_drift_hits": 0, "rain_weather_crutch_hits": 0}
    for _, cf, _ in _sorted_chapter_files(b_dir):
        _, cbody = parse_frontmatter(cf.read_text(encoding="utf-8", errors="ignore"))
        rep = audit_prose_issues(cbody, protagonist_name=protag)
        rep["chapter"] = cf.name
        ch_reports.append(rep)
        for k in totals:
            totals[k] += int(rep.get(k) or 0)
    return {
        "series_id": series_id,
        "book_id": book_id,
        "protagonist": protag,
        "chapters_audited": len(ch_reports),
        "totals": totals,
        "clean": all(r["clean"] for r in ch_reports),
        "chapters": ch_reports,
    }


SPA_VIEWS = {
    "dashboard", "jobs", "pipeline", "autopilot", "research", "idea",
    "world", "characters", "locations", "relationships", "plotlines",
    "authoring", "editorial", "review", "visuals", "publish", "authors", "series", "books",
}


@app.get("/{spa_view}", response_class=HTMLResponse)
def spa_view_route(spa_view: str):
    if spa_view in SPA_VIEWS:
        return index()
    raise HTTPException(404, "Not found")


# ---------------------------------------------------------------------------
# General-purpose InkForge Assistant (model-selectable agent that drives the app's own API)
# ---------------------------------------------------------------------------
class ChatMsg(BaseModel):
    role: str
    content: str


class ChatReq(BaseModel):
    model: str = "chat-large"
    messages: List[ChatMsg]
    context: Dict[str, Any] = {}
    max_steps: int = 8


class ChatConfirmReq(BaseModel):
    method: str = "DELETE"
    path: str
    body: Optional[Dict[str, Any]] = None


_CHAT_SELF_BASE = "http://127.0.0.1:8000"
_CHAT_ALLOWED_METHODS = {"GET", "POST", "PATCH", "PUT", "DELETE"}


def _chat_valid_path(path: str) -> bool:
    p = (path or "").split("?", 1)[0]
    return p.startswith("/api/") and ".." not in p and not p.startswith("/api/chat")


def _chat_body_fields(schema: Dict[str, Any], comps: Dict[str, Any]) -> str:
    ref = (schema or {}).get("$ref", "")
    sch = comps.get(ref.split("/")[-1], {}) if ref else (schema or {})
    props = sch.get("properties") or {}
    required = set(sch.get("required") or [])
    parts = []
    for name, p in list(props.items())[:30]:
        typ = p.get("type") or ("ref" if "$ref" in p else "any")
        dflt = f"={p['default']!r}" if "default" in p and p["default"] not in ("", None, [], {}) else ""
        parts.append(f"{name}:{typ}{dflt}{'*' if name in required else ''}")
    return ", ".join(parts)


def _chat_search_endpoints(query: str, limit: int = 25) -> str:
    schema = app.openapi()
    comps = schema.get("components", {}).get("schemas", {})
    tokens = [t for t in re.split(r"[^a-z0-9]+", (query or "").lower()) if t]
    scored: List[Tuple[int, str]] = []
    for path, ops in schema.get("paths", {}).items():
        if not _chat_valid_path(path):
            continue
        for method, op in ops.items():
            if method.upper() not in _CHAT_ALLOWED_METHODS:
                continue
            hay = f"{method} {path} {op.get('summary', '')} {op.get('operationId', '')}".lower()
            score = sum(1 for t in tokens if t in hay) if tokens else 1
            if score <= 0:
                continue
            body = ""
            rb = (op.get("requestBody") or {}).get("content", {}).get("application/json", {}).get("schema")
            if rb:
                body = " BODY{" + _chat_body_fields(rb, comps) + "}"
            qparams = [p["name"] for p in op.get("parameters", []) if p.get("in") == "query"]
            qtxt = f" QUERY[{', '.join(qparams)}]" if qparams else ""
            scored.append((score, f"{method.upper()} {path}{qtxt}{body}"))
    scored.sort(key=lambda x: (-x[0], x[1]))
    lines = [s for _, s in scored[:limit]]
    return "\n".join(lines) or "No matching endpoints."


def _chat_extract_json(text: str) -> Optional[Dict[str, Any]]:
    start = text.find("{")
    while start != -1:
        depth, in_str, esc_next = 0, False, False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if esc_next:
                    esc_next = False
                elif ch == "\\":
                    esc_next = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[start:i + 1])
                        if isinstance(obj, dict):
                            return obj
                    except Exception:
                        pass
                    break
        start = text.find("{", start + 1)
    return None


async def _chat_call_api(method: str, path: str, body: Optional[Dict[str, Any]]) -> Tuple[bool, str]:
    method = method.upper()
    if method not in _CHAT_ALLOWED_METHODS or not _chat_valid_path(path):
        return False, f"Refused: {method} {path} is not an allowed /api/ call."
    try:
        async with httpx.AsyncClient(timeout=600.0, base_url=_CHAT_SELF_BASE) as client:
            resp = await client.request(method, path, json=body if method != "GET" and body is not None else None)
        txt = resp.text
        ok = resp.status_code < 400
        if len(txt) > 6000:
            txt = txt[:6000] + f"\n...[truncated {len(resp.text) - 6000} chars]"
        return ok, f"HTTP {resp.status_code}: {txt}"
    except Exception as e:
        return False, f"Call failed: {type(e).__name__}: {e}"


_CHAT_SYSTEM = """You are the InkForge Assistant, an agent embedded in the InkForge authoring studio. You can perform ANY action in the app by calling its own HTTP API.

PROTOCOL - every reply must be exactly ONE JSON object and nothing else:
  {"tool":"endpoints","query":"keywords"}            -> search the API catalogue (method, path, query params, BODY{field:type*required})
  {"tool":"api","method":"POST","path":"/api/...","body":{...}}   -> call an endpoint (path may include ?query=string)
  {"final":"message to the user (markdown allowed)"}  -> finish and answer the user
You will receive each result as "TOOL_RESULT: ...". Make one tool call at a time, then continue until you can give a {"final": ...} answer.

RULES
- Never guess request fields: search "endpoints" first unless the endpoint is listed below.
- Use ids/slugs exactly as returned by GET calls (e.g. GET /api/authors, GET /api/series, GET /api/entities/characters?series_id=...).
- DELETE calls are NOT executed directly: they are queued for the user to confirm with a button. Say so in your final answer.
- Be concise. Report exactly what you did and any ids created. If a call fails, read the error, fix the request and retry once or twice before asking the user.
- Character and place names use "Surname, Forename" in the `name` field; use British English.

KNOWN ENDPOINTS
- POST /api/authors {pen_name,...}; GET /api/authors
- POST /api/series {title,genre,setting}; GET /api/series
- POST /api/entities/{characters|locations|relationships|plotlines} {series_id, meta:{...}, body:"markdown"}; GET /api/entities/{kind}?series_id=
- GET /api/jobs ; POST /api/jobs/recover ; POST /api/jobs/studio/{job_id}/resume ; GET/POST /api/schedules
- GET /api/research/search?q=...&series_id=...
"""


@app.post("/api/chat")
async def chat_agent(req: ChatReq):
    ctx = req.context or {}
    ctx_txt = "CURRENT UI CONTEXT: " + json.dumps({k: v for k, v in ctx.items() if v}, default=str)
    msgs: List[Dict[str, str]] = [{"role": "system", "content": _CHAT_SYSTEM + "\n" + ctx_txt}]
    for m in req.messages[-20:]:
        role = m.role if m.role in {"user", "assistant"} else "user"
        msgs.append({"role": role, "content": m.content})

    steps: List[Dict[str, Any]] = []
    pending: List[Dict[str, Any]] = []
    changed = False
    final_text = ""
    model_used = req.model

    async with httpx.AsyncClient(timeout=300.0) as client:
        for _ in range(max(1, min(req.max_steps, 15))):
            try:
                resp = await client.post(
                    f"{LITELLM_BASE_URL}/chat/completions",
                    headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
                    json={"model": req.model, "messages": msgs, "temperature": 0.2},
                )
                resp.raise_for_status()
                data = resp.json()
                model_used = data.get("model", req.model)
                out = data["choices"][0]["message"]["content"].strip()
            except Exception as e:
                raise HTTPException(502, f"Model call failed ({req.model}): {type(e).__name__}: {e}")

            obj = _chat_extract_json(out)
            if not obj or ("final" not in obj and "tool" not in obj):
                final_text = out
                break
            if "final" in obj:
                final_text = str(obj["final"])
                break

            tool = str(obj.get("tool") or "")
            msgs.append({"role": "assistant", "content": json.dumps(obj)})
            if tool == "endpoints":
                found = _chat_search_endpoints(str(obj.get("query") or ""))
                steps.append({"tool": "endpoints", "summary": f"search: {obj.get('query', '')}", "ok": True})
                msgs.append({"role": "user", "content": "TOOL_RESULT:\n" + found})
            elif tool == "api":
                method = str(obj.get("method") or "GET").upper()
                path = str(obj.get("path") or "")
                body = obj.get("body") if isinstance(obj.get("body"), dict) else None
                if method == "DELETE":
                    if _chat_valid_path(path):
                        pending.append({"method": "DELETE", "path": path, "body": body})
                        steps.append({"tool": "api", "summary": f"DELETE {path} (awaiting your confirmation)", "ok": True})
                        msgs.append({"role": "user", "content": "TOOL_RESULT: DELETE queued for user confirmation; it has NOT been executed yet."})
                    else:
                        msgs.append({"role": "user", "content": "TOOL_RESULT: Refused invalid path."})
                    continue
                ok, result = await _chat_call_api(method, path, body)
                if ok and method != "GET":
                    changed = True
                steps.append({"tool": "api", "summary": f"{method} {path}", "ok": ok})
                msgs.append({"role": "user", "content": "TOOL_RESULT:\n" + result})
            else:
                msgs.append({"role": "user", "content": f"TOOL_RESULT: Unknown tool '{tool}'. Use endpoints, api or final."})
        else:
            final_text = "I reached my step limit before finishing. Here's what I did so far - tell me to continue if you'd like me to carry on."

    return {
        "reply": final_text or "(no response)",
        "steps": steps,
        "pending_confirmations": pending,
        "changed": changed,
        "model_used": model_used,
    }


@app.post("/api/chat/confirm")
async def chat_confirm(req: ChatConfirmReq):
    ok, result = await _chat_call_api(req.method, req.path, req.body)
    return {"ok": ok, "result": result}
