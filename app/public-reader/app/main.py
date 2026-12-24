import html as html_lib
import json
import os
from pathlib import Path
from typing import Any, Dict

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from xml.sax.saxutils import escape as xml_escape


def _h(s: Any) -> str:
    return html_lib.escape(str(s or ""), quote=True)


def _page_shell(title: str, body_html: str, breadcrumbs: str = "") -> str:
    crumb_bar = f'<nav style="font-family:-apple-system,sans-serif;font-size:0.84rem;color:var(--muted);margin-bottom:18px;display:flex;gap:8px;flex-wrap:wrap;align-items:center;">{breadcrumbs}</nav>' if breadcrumbs else ""
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>{_h(title)} — {_h(SITE_TITLE)}</title>{BASE_STYLE}</head><body>
    <header>
      <a href="/" style="font-size:1.18rem;font-weight:700;letter-spacing:0.02em;color:var(--text);">{_h(SITE_TITLE)}</a>
      <div class="controls">
        <a href="/feed.xml" style="font-size:0.82rem;align-self:center;margin-right:6px;">RSS</a>
        <button onclick="setTheme('')">Dark</button><button onclick="setTheme('sepia')">Sepia</button><button onclick="setTheme('light')">Light</button>
      </div>
    </header>
    <main>{crumb_bar}{body_html}</main></body></html>"""

PUBLISHED_DIR = Path(os.getenv("PUBLISHED_DIR", "/published"))
SITE_TITLE = os.getenv("PUBLIC_SITE_TITLE", "InkForge Books")

app = FastAPI(title="InkForge Public Reader", docs_url=None, redoc_url=None, openapi_url=None)


_CATALOG_CACHE: Dict[str, Any] = {"mtime_ns": -1, "data": None}
_BOOK_CACHE: Dict[str, Dict[str, Any]] = {}


def load_catalog() -> Dict[str, Any]:
    cat_file = PUBLISHED_DIR / "catalog.json"
    if not cat_file.exists():
        return {"updated_at": None, "books": []}
    mtime_ns = cat_file.stat().st_mtime_ns
    if _CATALOG_CACHE["data"] is not None and _CATALOG_CACHE["mtime_ns"] == mtime_ns:
        return _CATALOG_CACHE["data"]
    data = json.loads(cat_file.read_text(encoding="utf-8"))
    _CATALOG_CACHE["mtime_ns"] = mtime_ns
    _CATALOG_CACHE["data"] = data
    return data


def load_book(book_id: str) -> Dict[str, Any]:
    safe_id = "".join(c for c in book_id if c.isalnum() or c in "-_")
    book_file = PUBLISHED_DIR / "books" / f"{safe_id}.json"
    if not book_file.exists():
        raise HTTPException(404, "Book not found")
    mtime_ns = book_file.stat().st_mtime_ns
    cached = _BOOK_CACHE.get(safe_id)
    if cached is not None and cached["mtime_ns"] == mtime_ns:
        return cached["data"]
    data = json.loads(book_file.read_text(encoding="utf-8"))
    _BOOK_CACHE[safe_id] = {"mtime_ns": mtime_ns, "data": data}
    return data


BASE_STYLE = """
<style>
  :root { --bg:#121113; --card:#1b191d; --text:#ece8e1; --muted:#a19a90; --accent:#d97706; --border:#2e2a31; }
  body.theme-light { --bg:#faf8f5; --card:#ffffff; --text:#1d1b18; --muted:#665f55; --accent:#b45309; --border:#e5dfd5; }
  body.theme-sepia { --bg:#f4ecd8; --card:#fbf6e9; --text:#3a2f23; --muted:#786754; --accent:#9a3412; --border:#dfd2b5; }
  body { margin:0; background:var(--bg); color:var(--text); font-family: Georgia, "Times New Roman", serif; line-height:1.8; }
  header { max-width:1160px; margin:0 auto; padding:22px 24px; display:flex; justify-content:space-between; align-items:center; border-bottom:1px solid var(--border); font-family:-apple-system,sans-serif; }
  a { color:var(--accent); text-decoration:none; }
  main { max-width:1160px; margin:0 auto; padding:32px 24px 80px; }
  .section-title { font-family:-apple-system,sans-serif; font-size:0.8rem; text-transform:uppercase; letter-spacing:0.1em; color:var(--muted); margin:34px 0 14px; display:flex; align-items:center; gap:10px; }
  .section-title::after { content:""; flex:1; height:1px; background:var(--border); }
  .authors-grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(320px,1fr)); gap:18px; }
  .series-grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(340px,1fr)); gap:18px; }
  .books-grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(290px,1fr)); gap:22px; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:20px; transition:border-color .15s, transform .15s; }
  .card:hover { border-color:var(--accent); }
  .filter-bar { display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin-bottom:18px; font-family:-apple-system,sans-serif; }
  .pill { background:var(--card); color:var(--text); border:1px solid var(--border); padding:6px 14px; border-radius:999px; font-size:0.82rem; cursor:pointer; }
  .pill.active { background:var(--accent); color:#fff; border-color:var(--accent); font-weight:600; }
  .search-inp { margin-left:auto; background:var(--card); color:var(--text); border:1px solid var(--border); padding:7px 14px; border-radius:999px; font-size:0.85rem; min-width:210px; }
  .badge { font-family:-apple-system,sans-serif; font-size:0.72rem; padding:2px 8px; border-radius:999px; background:#3b1616; color:#fca5a5; }
  .tag { font-family:-apple-system,sans-serif; font-size:0.72rem; padding:2px 9px; border-radius:999px; border:1px solid var(--border); color:var(--muted); }
  .btn { display:inline-block; font-family:-apple-system,sans-serif; font-size:0.85rem; padding:8px 14px; border-radius:6px; background:var(--accent); color:#fff; font-weight:600; cursor:pointer; border:none; }
  .reader-body { max-width:680px; margin:0 auto; font-size:1.12rem; }
  .controls { display:flex; gap:8px; font-family:-apple-system,sans-serif; }
  .controls button { background:var(--card); color:var(--text); border:1px solid var(--border); padding:4px 10px; border-radius:6px; cursor:pointer; }
</style>
<script>
  function setTheme(t){ document.body.className = t ? 'theme-' + t : ''; localStorage.setItem('ink_theme', t); }
  window.addEventListener('DOMContentLoaded', () => { const t = localStorage.getItem('ink_theme'); if(t) setTheme(t); });
</script>
"""


@app.get("/health")
def health():
    return {"status": "ok", "service": "inkforge-public-reader"}


@app.get("/", response_class=HTMLResponse)
def home():
    cat = load_catalog()
    authors = cat.get("authors", [])
    series_list = cat.get("series", [])
    books = cat.get("books", [])

    author_cards = "".join(f"""
      <a class="card" href="/author/{_h(a['id'])}" style="display:flex;gap:18px;align-items:flex-start;color:inherit;">
        {f'<img src="{_h(a["avatar_url"])}" alt="{_h(a["pen_name"])}" style="width:76px;height:76px;border-radius:50%;object-fit:cover;border:2px solid var(--accent);flex-shrink:0;" />' if a.get('avatar_url') else f'<div style="width:76px;height:76px;border-radius:50%;background:var(--border);display:flex;align-items:center;justify-content:center;font-size:1.5rem;font-weight:700;flex-shrink:0;">{_h(a["pen_name"][:1])}</div>'}
        <div style="min-width:0;flex:1;">
          <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
            <strong style="font-size:1.22rem;">{_h(a['pen_name'])}</strong>
            {f'<span class="tag">{_h(a["location"])}</span>' if a.get('location') else ''}
          </div>
          {f'<div style="color:var(--accent);font-style:italic;font-size:0.9rem;margin:6px 0;">{_h(a["tagline"])}</div>' if a.get('tagline') else ''}
          {f'<p style="color:var(--muted);font-size:0.88rem;line-height:1.55;margin:6px 0 10px;">{_h(a["bio"])}</p>' if a.get('bio') else ''}
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            <span class="tag">{len(a.get("linked_series") or [])} series</span>
            <span class="tag">{sum(1 for b in books if str(b.get("author","")).lower() == str(a.get("pen_name","")).lower())} published</span>
          </div>
        </div>
      </a>""" for a in authors)

    body = f"""
      <div style="margin-bottom:26px;">
        <h1 style="margin:0 0 6px;font-size:2rem;">Authors</h1>
        <p style="color:var(--muted);margin:0;font-size:1rem;">Choose an author to browse their series and published books.</p>
      </div>
      <div class="authors-grid">{author_cards or '<div class="card"><h3>No authors published yet.</h3></div>'}</div>
      <p style="margin-top:24px;font-family:-apple-system,sans-serif;font-size:0.82rem;color:var(--muted);">{len(authors)} Authors · {len(series_list)} Series · {len(books)} Published Books</p>
    """
    return _page_shell("Authors", body)


@app.get("/author/{author_id}", response_class=HTMLResponse)
def author_page(author_id: str):
    cat = load_catalog()
    authors = cat.get("authors", [])
    a = next((x for x in authors if x.get("id") == author_id), None)
    if not a:
        raise HTTPException(404, "Author not found")
    linked = set(a.get("linked_series") or [])
    a_series = [s for s in cat.get("series", []) if s.get("series_id") in linked]

    series_cards = "".join(f"""
      <a class="card" href="/series/{_h(s['series_id'])}" style="display:flex;flex-direction:column;gap:6px;color:inherit;">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
          <strong style="font-size:1.25rem;">{_h(s['title'])}</strong>
          <span class="tag">{s.get('published_books',0)} published · {s.get('total_books',0)} total</span>
        </div>
        {f'<div style="font-family:-apple-system,sans-serif;font-size:0.8rem;color:var(--accent);">{_h(s["genre"])}</div>' if s.get('genre') else ''}
        {f'<p style="color:var(--muted);font-size:0.88rem;line-height:1.5;margin:4px 0 0;">{_h(s["setting"])}</p>' if s.get('setting') else ''}
      </a>""" for s in a_series)

    header = f"""
      <div class="card" style="display:flex;gap:22px;align-items:flex-start;flex-wrap:wrap;margin-bottom:26px;">
        {f'<img src="{_h(a["avatar_url"])}" alt="{_h(a["pen_name"])}" style="width:110px;height:110px;border-radius:50%;object-fit:cover;border:2px solid var(--accent);flex-shrink:0;" />' if a.get('avatar_url') else ''}
        <div style="flex:1;min-width:220px;">
          <h1 style="margin:0 0 6px;font-size:1.9rem;">{_h(a['pen_name'])}</h1>
          <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:8px;">
            {f'<span class="tag">{_h(a["location"])}</span>' if a.get('location') else ''}
            {f'<span class="tag">Age {_h(a["age"])}</span>' if a.get('age') else ''}
          </div>
          {f'<p style="color:var(--accent);font-style:italic;margin:6px 0 10px;">{_h(a["tagline"])}</p>' if a.get('tagline') else ''}
          {f'<p style="color:var(--muted);line-height:1.6;margin:0;">{_h(a["bio"])}</p>' if a.get('bio') else ''}
        </div>
      </div>
      <div class="section-title">Series by {_h(a['pen_name'])}</div>
      <div class="series-grid">{series_cards or '<div class="card"><p style="color:var(--muted);">No series linked yet.</p></div>'}</div>
    """
    crumbs = f'<a href="/">Authors</a> <span>/</span> <span>{_h(a["pen_name"])}</span>'
    return _page_shell(a["pen_name"], header, crumbs)


@app.get("/series/{series_id}", response_class=HTMLResponse)
def series_page(series_id: str):
    cat = load_catalog()
    s = next((x for x in cat.get("series", []) if x.get("series_id") == series_id), None)
    if not s:
        raise HTTPException(404, "Series not found")
    author_name = str(s.get("author") or "")
    author_obj = next((a for a in cat.get("authors", []) if str(a.get("pen_name","")).lower() == author_name.lower() or series_id in (a.get("linked_series") or [])), None)
    s_books = [b for b in cat.get("books", []) if b.get("series_id") == series_id]

    if not s_books:
        book_cards = """<div class="card"><h3>Coming Soon</h3><p style="color:var(--muted);">No books in this series have been published yet.</p></div>"""
    else:
        book_cards = "".join(f"""
        <div class="card book-card" style="display:flex;flex-direction:column;">
          {f'<a href="/book/{_h(b["book_id"])}"><img src="{_h(b["cover_url"])}" alt="{_h(b["title"])} cover" style="width:100%;aspect-ratio:2/3;object-fit:cover;border-radius:8px;margin-bottom:12px;" /></a>' if b.get('cover_url') else ''}
          <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;">
            <small style="color:var(--muted);font-family:-apple-system,sans-serif;">Book {b.get('book_number',1)}</small>
            {"<span class='badge'>18+ Mature</span>" if b.get('adult_content') else ""}
          </div>
          <h2 style="margin:8px 0 6px;font-size:1.25rem;line-height:1.3;">{_h(b['title'])}</h2>
          {f'<p style="color:var(--accent);font-style:italic;font-size:0.9rem;margin:2px 0 8px;">{_h(b["jacket_tease"])}</p>' if b.get('jacket_tease') else ''}
          <p style="color:var(--muted);font-size:0.87rem;line-height:1.55;flex:1;">{_h(b.get('blurb',''))}</p>
          <p style="font-size:0.8rem;color:var(--muted);font-family:-apple-system,sans-serif;margin:8px 0 12px;">{b.get('chapter_count',0)} chapters · {b.get('total_words',0):,} words {"· 🎧 Audiobook" if b.get('has_audio') else ""}{" · 🖼️ Illustrated" if b.get('has_images') else ""}</p>
          <div style="display:flex;gap:10px;">
            <a class="btn" href="/book/{_h(b['book_id'])}">Read Now</a>
            {"<a class='btn' style='background:#334155;' href='" + _h(b['epub_url']) + "'>EPUB</a>" if b.get('has_epub') else ""}
          </div>
        </div>""" for b in s_books)

    body = f"""
      <div style="margin-bottom:24px;">
        <h1 style="margin:0 0 6px;font-size:2rem;">{_h(s['title'])}</h1>
        {f'<div style="color:var(--accent);font-family:-apple-system,sans-serif;font-size:0.9rem;margin-bottom:6px;">{_h(s["genre"])}</div>' if s.get('genre') else ''}
        {f'<p style="color:var(--muted);margin:0;">{_h(s["setting"])}</p>' if s.get('setting') else ''}
        <div style="margin-top:10px;display:flex;gap:8px;flex-wrap:wrap;">
          <span class="tag">{len(s_books)} published · {s.get('total_books',0)} total in series</span>
          {f'<a class="tag" href="/author/{_h(author_obj["id"])}">By {_h(author_obj["pen_name"])}</a>' if author_obj else ''}
        </div>
      </div>
      <div class="section-title">Published Books</div>
      <div class="books-grid">{book_cards}</div>
    """
    author_crumb = f'<a href="/author/{_h(author_obj["id"])}">{_h(author_obj["pen_name"])}</a> <span>/</span> ' if author_obj else ""
    crumbs = f'<a href="/">Authors</a> <span>/</span> {author_crumb}<span>{_h(s["title"])}</span>'
    return _page_shell(s["title"], body, crumbs)


@app.get("/book/{book_id}", response_class=HTMLResponse)
def book_page(book_id: str):
    b = load_book(book_id)
    chapters = b.get("chapters", [])
    ch_list = "<ul>" + "".join(
        f"<li><a href='/book/{book_id}/{c['slug']}'>Chapter {c['chapter_number']}: {c['title']}</a> <small style='color:var(--muted);'>({c['word_count']:,} words{' · 🎧 Audio' if c.get('audio_url') else ''}{' · 🖼️ Illustrated' if c.get('image_url') else ''})</small></li>"
        for c in chapters
    ) + "</ul>"

    cover_html = (
        f'<img src="{b["cover_url"]}" alt="{b["title"]} cover" style="width:220px;max-width:100%;border-radius:10px;box-shadow:0 12px 30px rgba(0,0,0,0.45);flex-shrink:0;" />'
        if b.get("cover_url")
        else ""
    )
    tease_html = (
        f'<blockquote style="border-left:3px solid var(--accent);padding-left:14px;margin:10px 0 14px;font-style:italic;color:var(--text);font-size:1.05rem;">{b["jacket_tease"]}</blockquote>'
        if b.get("jacket_tease")
        else ""
    )
    blurb_html = (
        f'<div style="margin:10px 0;"><strong style="font-family:-apple-system,sans-serif;font-size:0.78rem;text-transform:uppercase;letter-spacing:0.06em;color:var(--muted);">Synopsis</strong><p style="color:var(--muted);margin-top:6px;">{b["blurb"]}</p></div>'
        if b.get("blurb")
        else ""
    )

    cat = load_catalog()
    author_name = str(b.get("author") or "").strip()
    author_obj = next(
        (a for a in cat.get("authors", []) if str(a.get("pen_name") or "").strip().lower() == author_name.lower()),
        None,
    )
    author_bio = str((author_obj or {}).get("bio") or "").strip()
    author_avatar = (author_obj or {}).get("avatar_url") or ""
    author_card_html = (
        f'<div style="margin-top:28px;padding:18px;border:1px solid var(--border);border-radius:12px;background:var(--card);display:flex;gap:16px;align-items:flex-start;flex-wrap:wrap;">'
        + (f'<img src="{_h(author_avatar)}" alt="{_h(author_name)}" style="width:68px;height:68px;border-radius:50%;object-fit:cover;flex-shrink:0;" />' if author_avatar else "")
        + f'<div style="flex:1;min-width:200px;"><strong style="font-family:-apple-system,sans-serif;font-size:0.78rem;text-transform:uppercase;letter-spacing:0.06em;color:var(--accent);">About the Author</strong>'
        + f'<h3 style="margin:4px 0 6px;">' + (f'<a href="/author/{_h(author_obj["id"])}" style="color:var(--text);">{_h(author_name)}</a>' if author_obj else _h(author_name)) + '</h3>'
        + f'<p style="color:var(--muted);margin:0;font-size:0.95rem;line-height:1.55;">{_h(author_bio)}</p></div></div>'
        if author_bio
        else ""
    )
    crumbs_parts = ['<a href="/">Authors</a>']
    if author_obj:
        crumbs_parts.append(f'<a href="/author/{_h(author_obj["id"])}">{_h(author_obj["pen_name"])}</a>')
    if b.get("series_id"):
        crumbs_parts.append(f'<a href="/series/{_h(b["series_id"])}">{_h(b.get("series_title") or b["series_id"])}</a>')
    crumbs_parts.append(f'<span>{_h(b["title"])}</span>')
    crumbs_html = " <span>/</span> ".join(crumbs_parts)

    book_body = f"""
      <div class="reader-body">
        <div style="display:flex;gap:24px;flex-wrap:wrap;align-items:flex-start;margin-bottom:28px;padding-bottom:24px;border-bottom:1px solid var(--border);">
          {cover_html}
          <div style="flex:1;min-width:240px;">
            <small style="color:var(--muted);font-family:-apple-system,sans-serif;">{_h(b.get('series_title',''))} · {_h(b.get('author',''))}</small>
            <h1 style="margin:6px 0 10px;">{_h(b['title'])}</h1>
            {tease_html}
            {blurb_html}
            <div style="display:flex;gap:10px;flex-wrap:wrap;margin-top:14px;">
              {f"<a class='btn' href='/book/{_h(book_id)}/{_h(chapters[0]['slug'])}'>Start Reading</a>" if chapters else ""}
              {"<a class='btn' style='background:#334155;' href='" + _h(b['epub_url']) + "'>Download EPUB</a>" if b.get('has_epub') else ""}
            </div>
          </div>
        </div>
        <h3>Chapters</h3>
        {ch_list}
        {author_card_html}
      </div>"""
    return _page_shell(b["title"], book_body, crumbs_html)


@app.get("/book/{book_id}/{slug}", response_class=HTMLResponse)
def chapter_page(book_id: str, slug: str):
    b = load_book(book_id)
    chapters = b.get("chapters", [])
    idx = next((i for i, c in enumerate(chapters) if c["slug"] == slug), None)
    if idx is None:
        raise HTTPException(404, "Chapter not found")
    ch = chapters[idx]
    prev_link = f"<a class='btn' href='/book/{book_id}/{chapters[idx-1]['slug']}'>← Previous</a>" if idx > 0 else ""
    next_link = f"<a class='btn' href='/book/{book_id}/{chapters[idx+1]['slug']}'>Next →</a>" if idx + 1 < len(chapters) else ""
    audio_player = (
        f"""<div class="card" style="margin:14px 0 24px;padding:14px 16px;">
          <div style="font-family:-apple-system,sans-serif;font-size:0.82rem;color:var(--muted);margin-bottom:8px;">🎧 Listen to Chapter {ch['chapter_number']} (British Audiobook + Underscore)</div>
          <audio controls preload="metadata" style="width:100%;" src="{ch['audio_url']}"></audio>
        </div>"""
        if ch.get("audio_url")
        else ""
    )

    ch_img_html = (
        f'<figure style="margin:12px 0 24px;"><img src="{ch["image_url"]}" alt="Chapter {ch["chapter_number"]}: {ch["title"]}" style="width:100%;border-radius:10px;box-shadow:0 8px 24px rgba(0,0,0,0.35);" /></figure>'
        if ch.get("image_url")
        else ""
    )

    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>Ch {ch['chapter_number']}: {ch['title']} — {b['title']}</title>{BASE_STYLE}</head><body>
    <header><a href="/book/{book_id}">← {b['title']}</a>
      <div class="controls"><button onclick="setTheme('')">Dark</button><button onclick="setTheme('sepia')">Sepia</button><button onclick="setTheme('light')">Light</button></div>
    </header>
    <main class="reader-body">
      <div style="color:var(--muted);font-family:-apple-system,sans-serif;font-size:0.85rem;">Chapter {ch['chapter_number']}</div>
      {ch_img_html}
      {audio_player}
      {ch['html']}
      <div style="display:flex;justify-content:space-between;margin-top:48px;padding-top:20px;border-top:1px solid var(--border);">
        <div>{prev_link}</div><div>{next_link}</div>
      </div>
    </main></body></html>"""


@app.get("/covers/{filename}")
def get_cover_image(filename: str):
    safe_name = Path(filename).name
    covers_root = (PUBLISHED_DIR / "covers").resolve()
    target = (covers_root / safe_name).resolve()
    if not target.is_relative_to(covers_root) or not target.exists():
        raise HTTPException(404, "Cover not found")
    return FileResponse(target)


@app.get("/authors/{filename}")
def get_author_image(filename: str):
    safe_name = Path(filename).name
    authors_root = (PUBLISHED_DIR / "authors").resolve()
    target = (authors_root / safe_name).resolve()
    if not target.is_relative_to(authors_root) or not target.exists():
        raise HTTPException(404, "Author image not found")
    return FileResponse(target)


@app.get("/images/{rel_path:path}")
def get_chapter_image(rel_path: str):
    img_root = (PUBLISHED_DIR / "images").resolve()
    target = (img_root / rel_path).resolve()
    if not target.is_relative_to(img_root) or not target.exists() or not target.is_file():
        raise HTTPException(404, "Image not found")
    return FileResponse(target)


@app.get("/audio/{rel_path:path}")
def stream_audio(rel_path: str):
    audio_root = (PUBLISHED_DIR / "audio").resolve()
    target = (audio_root / rel_path).resolve()
    if not target.is_relative_to(audio_root) or not target.exists() or not target.is_file():
        raise HTTPException(404, "Audio not found")
    return FileResponse(target, media_type="audio/mpeg", filename=target.name)


@app.get("/exports/{filename}")
def download_export(filename: str):
    safe_name = Path(filename).name
    target = PUBLISHED_DIR / "exports" / safe_name
    if not target.exists() or not target.is_file():
        raise HTTPException(404, "Export not found")
    return FileResponse(target, filename=safe_name)


@app.get("/feed.xml")
def rss_feed(request: Request):
    base = str(request.base_url).rstrip("/")
    cat = load_catalog()
    items = []
    for b in cat.get("books", []):
        try:
            full = load_book(b["book_id"])
            for ch in full.get("chapters", []):
                link = f"{base}/book/{b['book_id']}/{ch['slug']}"
                title = xml_escape(f"{b['title']} — Chapter {ch['chapter_number']}: {ch['title']}")
                items.append(
                    f"<item><title>{title}</title><link>{link}</link><guid>{link}</guid>"
                    f"<description><![CDATA[{ch['html']}]]></description></item>"
                )
        except Exception:
            continue
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0"><channel>'
        f"<title>{xml_escape(SITE_TITLE)}</title>"
        f"<link>{base}</link>"
        f"<description>Published chapters from {xml_escape(SITE_TITLE)}</description>"
        + "".join(items)
        + "</channel></rss>"
    )
    return Response(content=xml, media_type="application/rss+xml")
