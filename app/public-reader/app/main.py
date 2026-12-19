import json
import os
from pathlib import Path
from typing import Any, Dict

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from xml.sax.saxutils import escape as xml_escape

PUBLISHED_DIR = Path(os.getenv("PUBLISHED_DIR", "/published"))
SITE_TITLE = os.getenv("PUBLIC_SITE_TITLE", "InkForge Books")

app = FastAPI(title="InkForge Public Reader", docs_url=None, redoc_url=None, openapi_url=None)


def load_catalog() -> Dict[str, Any]:
    cat_file = PUBLISHED_DIR / "catalog.json"
    if not cat_file.exists():
        return {"updated_at": None, "books": []}
    return json.loads(cat_file.read_text(encoding="utf-8"))


def load_book(book_id: str) -> Dict[str, Any]:
    safe_id = "".join(c for c in book_id if c.isalnum() or c in "-_")
    book_file = PUBLISHED_DIR / "books" / f"{safe_id}.json"
    if not book_file.exists():
        raise HTTPException(404, "Book not found")
    return json.loads(book_file.read_text(encoding="utf-8"))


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
      <div class="card" style="display:flex;gap:16px;align-items:flex-start;cursor:pointer;" onclick="filterBy('author','{a['pen_name']}')">
        {f'<img src="{a["avatar_url"]}" alt="{a["pen_name"]}" style="width:68px;height:68px;border-radius:50%;object-fit:cover;border:2px solid var(--accent);flex-shrink:0;" />' if a.get('avatar_url') else f'<div style="width:68px;height:68px;border-radius:50%;background:var(--border);display:flex;align-items:center;justify-content:center;font-size:1.4rem;font-weight:700;flex-shrink:0;">{a["pen_name"][:1]}</div>'}
        <div style="min-width:0;">
          <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
            <strong style="font-size:1.1rem;">{a['pen_name']}</strong>
            {f'<span class="tag">{a["location"]}</span>' if a.get('location') else ''}
          </div>
          {f'<div style="color:var(--accent);font-style:italic;font-size:0.86rem;margin:4px 0;">{a["tagline"]}</div>' if a.get('tagline') else ''}
          <p style="color:var(--muted);font-size:0.86rem;line-height:1.5;margin:6px 0 8px;">{a.get('bio','')}</p>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            {"".join(f'<span class="tag">{s.replace("-", " ").title()}</span>' for s in (a.get("linked_series") or []))}
          </div>
        </div>
      </div>""" for a in authors)

    series_cards = "".join(f"""
      <div class="card" style="cursor:pointer;" onclick="filterBy('series','{s['series_id']}')">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:6px;">
          <small style="color:var(--accent);font-family:-apple-system,sans-serif;font-weight:600;">{s.get('author','')}</small>
          <span class="tag">{s.get('published_books',0)} published · {s.get('total_books',0)} planned</span>
        </div>
        <h3 style="margin:4px 0 6px;font-size:1.22rem;">{s['title']}</h3>
        {f'<div style="font-family:-apple-system,sans-serif;font-size:0.78rem;color:var(--muted);margin-bottom:6px;">{s["genre"]}</div>' if s.get('genre') else ''}
        <p style="color:var(--muted);font-size:0.84rem;line-height:1.5;margin:0;">{s.get('setting','')}</p>
      </div>""" for s in series_list)

    if not books:
        book_cards = """<div class="card"><h3>Coming Soon</h3><p style="color:var(--muted);">No books have been published yet. Check back soon for upcoming releases.</p></div>"""
    else:
        book_cards = "".join(f"""
        <div class="card book-card" data-author="{b.get('author','')}" data-series="{b.get('series_id','')}" data-search="{(b['title'] + ' ' + b.get('author','') + ' ' + b.get('series_title','') + ' ' + b.get('blurb','')).lower().replace('"', '')}" style="display:flex;flex-direction:column;">
          {f'<a href="/book/{b["book_id"]}"><img src="{b["cover_url"]}" alt="{b["title"]} cover" style="width:100%;aspect-ratio:2/3;object-fit:cover;border-radius:8px;margin-bottom:12px;" /></a>' if b.get('cover_url') else ''}
          <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;">
            <small style="color:var(--muted);font-family:-apple-system,sans-serif;">{b.get('series_title','')} · {b.get('author','')}</small>
            {"<span class='badge'>18+ Mature</span>" if b.get('adult_content') else ""}
          </div>
          <h2 style="margin:8px 0 6px;font-size:1.25rem;line-height:1.3;">{b['title']}</h2>
          {f'<p style="color:var(--accent);font-style:italic;font-size:0.9rem;margin:2px 0 8px;">{b["jacket_tease"]}</p>' if b.get('jacket_tease') else ''}
          <p style="color:var(--muted);font-size:0.87rem;line-height:1.55;flex:1;">{b.get('blurb','')}</p>
          <p style="font-size:0.8rem;color:var(--muted);font-family:-apple-system,sans-serif;margin:8px 0 12px;">{b.get('chapter_count',0)} chapters · {b.get('total_words',0):,} words {"· 🎧 Audiobook" if b.get('has_audio') else ""}{" · 🖼️ Illustrated" if b.get('has_images') else ""}</p>
          <div style="display:flex;gap:10px;">
            <a class="btn" href="/book/{b['book_id']}">Read Now</a>
            {"<a class='btn' style='background:#334155;' href='" + b['epub_url'] + "'>EPUB</a>" if b.get('has_epub') else ""}
          </div>
        </div>""" for b in books)

    author_pills = "".join(f"""<button class="pill" data-kind="author" data-val="{a['pen_name']}" onclick="filterBy('author','{a['pen_name']}',this)">{a['pen_name']}</button>""" for a in authors)
    series_pills = "".join(f"""<button class="pill" data-kind="series" data-val="{s['series_id']}" onclick="filterBy('series','{s['series_id']}',this)">{s['title']}</button>""" for s in series_list)

    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>{SITE_TITLE}</title>{BASE_STYLE}
    <script>
      let curFilter = {{ kind: 'all', val: '' }};
      function applyFilters() {{
        const q = (document.getElementById('bookSearch')?.value || '').trim().toLowerCase();
        document.querySelectorAll('.book-card').forEach(el => {{
          const okKind = curFilter.kind === 'all' || (curFilter.kind === 'author' && el.dataset.author === curFilter.val) || (curFilter.kind === 'series' && el.dataset.series === curFilter.val);
          const okQ = !q || (el.dataset.search || '').includes(q);
          el.style.display = (okKind && okQ) ? 'flex' : 'none';
        }});
      }}
      function filterBy(kind, val, btn) {{
        curFilter = {{ kind, val }};
        document.querySelectorAll('.pill').forEach(p => p.classList.remove('active'));
        if (btn) btn.classList.add('active');
        else {{
          const match = Array.from(document.querySelectorAll('.pill')).find(p => p.dataset.kind === kind && p.dataset.val === val);
          if (match) match.classList.add('active');
        }}
        applyFilters();
        document.getElementById('booksSection')?.scrollIntoView({{ behavior: 'smooth', block: 'start' }});
      }}
    </script></head><body>
    <header>
      <div style="display:flex;align-items:center;gap:14px;flex-wrap:wrap;">
        <strong style="font-size:1.25rem;letter-spacing:0.02em;">{SITE_TITLE}</strong>
        <span class="tag">{len(authors)} Authors · {len(series_list)} Series · {len(books)} Published</span>
      </div>
      <div class="controls">
        <a href="/feed.xml" style="font-size:0.82rem;align-self:center;margin-right:6px;">RSS</a>
        <button onclick="setTheme('')">Dark</button><button onclick="setTheme('sepia')">Sepia</button><button onclick="setTheme('light')">Light</button>
      </div>
    </header>
    <main>
      <div style="margin-bottom:24px;">
        <h1 style="margin:0 0 6px;font-size:2rem;">Original Fiction &amp; Serialised Worlds</h1>
        <p style="color:var(--muted);margin:0;font-size:1rem;">Browse by author, explore ongoing series, or jump straight into published editions.</p>
      </div>
      {f'<div class="section-title">Authors</div><div class="authors-grid">{author_cards}</div>' if authors else ''}
      {f'<div class="section-title">Series</div><div class="series-grid">{series_cards}</div>' if series_list else ''}
      <div id="booksSection" class="section-title">Published Books</div>
      <div class="filter-bar">
        <button class="pill active" data-kind="all" data-val="" onclick="filterBy('all','',this)">All Books ({len(books)})</button>
        {author_pills}
        {series_pills}
        <input id="bookSearch" class="search-inp" type="search" placeholder="Search books, authors, series..." oninput="applyFilters()" />
      </div>
      <div class="books-grid">{book_cards}</div>
    </main></body></html>"""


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

    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>{b['title']} — {SITE_TITLE}</title>{BASE_STYLE}</head><body>
    <header><a href="/">← {SITE_TITLE}</a>
      <div class="controls"><button onclick="setTheme('')">Dark</button><button onclick="setTheme('sepia')">Sepia</button><button onclick="setTheme('light')">Light</button></div>
    </header>
    <main class="reader-body">
      <div style="display:flex;gap:24px;flex-wrap:wrap;align-items:flex-start;margin-bottom:28px;padding-bottom:24px;border-bottom:1px solid var(--border);">
        {cover_html}
        <div style="flex:1;min-width:240px;">
          <small style="color:var(--muted);font-family:-apple-system,sans-serif;">{b.get('series_title','')}</small>
          <h1 style="margin:6px 0 10px;">{b['title']}</h1>
          {tease_html}
          {blurb_html}
          <div style="display:flex;gap:10px;flex-wrap:wrap;margin-top:14px;">
            {f"<a class='btn' href='/book/{book_id}/{chapters[0]['slug']}'>Start Reading</a>" if chapters else ""}
            {"<a class='btn' style='background:#334155;' href='" + b['epub_url'] + "'>Download EPUB</a>" if b.get('has_epub') else ""}
          </div>
        </div>
      </div>
      <h3>Chapters</h3>
      {ch_list}
    </main></body></html>"""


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
    target = (PUBLISHED_DIR / "covers" / safe_name).resolve()
    if not str(target).startswith(str((PUBLISHED_DIR / "covers").resolve())) or not target.exists():
        raise HTTPException(404, "Cover not found")
    return FileResponse(target, media_type="image/jpeg")


@app.get("/authors/{filename}")
def get_author_image(filename: str):
    safe_name = Path(filename).name
    target = (PUBLISHED_DIR / "authors" / safe_name).resolve()
    if not str(target).startswith(str((PUBLISHED_DIR / "authors").resolve())) or not target.exists():
        raise HTTPException(404, "Author image not found")
    return FileResponse(target)


@app.get("/images/{rel_path:path}")
def get_chapter_image(rel_path: str):
    img_root = (PUBLISHED_DIR / "images").resolve()
    target = (img_root / rel_path).resolve()
    if not str(target).startswith(str(img_root)) or not target.exists() or not target.is_file():
        raise HTTPException(404, "Image not found")
    return FileResponse(target, media_type="image/jpeg")


@app.get("/audio/{rel_path:path}")
def stream_audio(rel_path: str):
    audio_root = (PUBLISHED_DIR / "audio").resolve()
    target = (audio_root / rel_path).resolve()
    if not str(target).startswith(str(audio_root)) or not target.exists() or not target.is_file():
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
