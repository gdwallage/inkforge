import json
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import urlparse

import httpx
import markdown
from bs4 import BeautifulSoup

from .db import get_conn
from .workspace import BOOKS_DIR, parse_frontmatter, safe_subpath


def _feeds_file(series_id: str) -> Path:
    p = safe_subpath(BOOKS_DIR, f"{series_id}/kb/research/substacks.json")
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def load_saved_feeds(series_id: str) -> List[Dict[str, str]]:
    p = _feeds_file(series_id)
    if not p.exists():
        return []
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []


def save_feed(series_id: str, url: str, name: str = "") -> List[Dict[str, str]]:
    feed_url = normalize_substack_feed_url(url)
    feeds = load_saved_feeds(series_id)
    if not any(f["feed_url"] == feed_url for f in feeds):
        host = urlparse(feed_url).netloc
        feeds.append({"name": name.strip() or host, "feed_url": feed_url})
        _feeds_file(series_id).write_text(json.dumps(feeds, indent=2), encoding="utf-8")
    return feeds


def remove_feed(series_id: str, feed_url: str) -> List[Dict[str, str]]:
    feeds = [f for f in load_saved_feeds(series_id) if f["feed_url"] != feed_url]
    _feeds_file(series_id).write_text(json.dumps(feeds, indent=2), encoding="utf-8")
    return feeds


def normalize_substack_feed_url(raw_url: str) -> str:
    u = raw_url.strip()
    if not u.startswith(("http://", "https://")):
        if "." not in u:
            u = f"https://{u}.substack.com"
        else:
            u = "https://" + u
    parsed = urlparse(u)
    if parsed.path.rstrip("/").endswith("/feed"):
        return u
    return f"{parsed.scheme}://{parsed.netloc}/feed"


def _strip_html(html: str) -> str:
    soup = BeautifulSoup(html or "", "html.parser")
    return "\n".join(line.strip() for line in soup.get_text(separator="\n").splitlines() if line.strip())


async def fetch_substack_feed(raw_url: str, limit: int = 15) -> Dict[str, Any]:
    feed_url = normalize_substack_feed_url(raw_url)
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
        r = await client.get(feed_url, headers={"User-Agent": "InkForge-RSS-Reader/1.0"})
        r.raise_for_status()
        xml_text = r.text

    root = ET.fromstring(xml_text)
    channel = root.find("channel")
    if channel is None:
        raise ValueError("Not a valid RSS feed")

    pub_title = (channel.findtext("title") or urlparse(feed_url).netloc).strip()
    pub_desc = (channel.findtext("description") or "").strip()
    ns_content = "{http://purl.org/rss/1.0/modules/content/}encoded"

    posts = []
    for item in channel.findall("item")[:limit]:
        title = (item.findtext("title") or "Untitled").strip()
        link = (item.findtext("link") or "").strip()
        pub_date = (item.findtext("pubDate") or "").strip()
        raw_html = item.findtext(ns_content) or item.findtext("description") or ""
        plain = _strip_html(raw_html)
        posts.append({
            "title": title,
            "link": link,
            "pub_date": pub_date,
            "preview": plain[:420],
            "text": plain,
        })

    return {
        "feed_url": feed_url,
        "title": pub_title,
        "description": pub_desc,
        "posts": posts,
    }


def _chunk_text(text: str, chunk_size: int = 1200, overlap: int = 180) -> List[str]:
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


async def ingest_substack_post(
    series_id: str,
    title: str,
    link: str,
    text: str,
    embed_fn,
) -> Dict[str, Any]:
    chunks = _chunk_text(text)
    source_key = f"substack:{link or title}"
    # Compute embeddings before opening the DB connection so psycopg isn't held idle across async I/O
    embeddings = [await embed_fn(ch) for ch in chunks]
    with get_conn() as conn:
        row = conn.execute(
            """
            INSERT INTO media_items (series_id, source_path, media_type, title, status, transcript_preview, full_text, chunk_count)
            VALUES (%s, %s, 'substack', %s, 'ready', %s, %s, %s)
            ON CONFLICT (source_path) DO UPDATE
            SET title = EXCLUDED.title, status = 'ready', transcript_preview = EXCLUDED.transcript_preview,
                full_text = EXCLUDED.full_text, chunk_count = EXCLUDED.chunk_count, updated_at = NOW()
            RETURNING id
            """,
            (series_id, source_key, title, text[:800], text[:200000], len(chunks)),
        ).fetchone()
        item_id = row[0]
        conn.execute("DELETE FROM research_chunks WHERE media_item_id = %s", (item_id,))
        for idx, (ch, emb) in enumerate(zip(chunks, embeddings)):
            conn.execute(
                """
                INSERT INTO research_chunks (media_item_id, series_id, chunk_index, content, embedding)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (item_id, series_id, idx, ch, emb),
            )
    return {"ingested": True, "media_item_id": item_id, "chunks": len(chunks)}


def format_chapter_for_substack(rel_path: str, public_base_url: str, include_footer: bool = True) -> Dict[str, Any]:
    target = safe_subpath(BOOKS_DIR, rel_path)
    if not target.exists():
        raise FileNotFoundError("Chapter not found")
    raw = target.read_text(encoding="utf-8", errors="ignore")
    meta, body = parse_frontmatter(raw)
    # Strip internal HTML beat comments before publishing
    clean_md = re.sub(r"<!--.*?-->", "", body, flags=re.DOTALL).strip()
    title = meta.get("title") or target.stem
    ch_num = meta.get("chapter_number")
    full_title = f"Chapter {ch_num}: {title}" if ch_num else title
    subtitle = f"{meta.get('tone', '')}".strip()

    # Prepend chapter illustration (or book cover) if generated
    book_dir = target.parent.parent
    book_id = book_dir.name
    from .publisher import _find_book_cover, _find_chapter_image
    ch_img = _find_chapter_image(book_dir, target.stem)
    cover_img = _find_book_cover(book_dir)
    base_pub = public_base_url.rstrip("/")
    img_md = ""
    if ch_img:
        img_md = f"![{full_title}]({base_pub}/images/{book_id}/{ch_img.name})\n\n"
    elif cover_img:
        img_md = f"![{book_dir.name} Cover]({base_pub}/covers/{book_id}{cover_img.suffix.lower()})\n\n"
    if img_md:
        clean_md = img_md + clean_md

    if include_footer:
        clean_md += f"\n\n---\n\n*Read the full series and download EPUB editions at [{public_base_url}]({public_base_url}).*"

    html = markdown.markdown(clean_md, extensions=["extra", "smarty"])
    return {
        "title": full_title,
        "subtitle": subtitle,
        "markdown": clean_md,
        "html": html,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
