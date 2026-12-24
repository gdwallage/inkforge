import urllib.parse
import html as html_lib
import json
import mimetypes
import os
import re
import shutil
import markdown
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from ebooklib import epub
from fpdf import FPDF

from .workspace import BOOKS_DIR, PUBLISHED_DIR, parse_frontmatter, safe_subpath, word_count
from .sanitizer import audit_manuscript_continuity, sanitize_prose

_AUTHOR_BIO_RE = re.compile(
    r"##\s*\d*\.\s*Back of the Book (?:Author )?Bios?[\s\S]*?(?:\n>\s*|\n\n)([^\n#][^\n]+)",
    re.IGNORECASE,
)


def _extract_author_bio(body: str) -> str:
    m = _AUTHOR_BIO_RE.search(body)
    if not m:
        return ""
    bio = m.group(1).strip().lstrip(">").strip()
    bio = re.sub(r"\*\*([^*]+)\*\*", r"\1", bio)
    bio = re.sub(r"\*([^*]+)\*", r"\1", bio)
    return bio


def _safe_filename_part(s: Any) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', " ", str(s or "").strip())
    return re.sub(r"\s+", " ", cleaned).strip()


def _format_export_filename(author: str, series_title: str, book_number: Any, title: str, ext: str) -> str:
    """Audiobookshelf-friendly naming: 'Author - Series 01 - Title.ext'."""
    try:
        seq = f"{int(book_number):02d}"
    except (TypeError, ValueError):
        seq = "01"
    a = _safe_filename_part(author) or "Unknown Author"
    s = _safe_filename_part(series_title) or "Standalone"
    t = _safe_filename_part(title) or "Untitled"
    return f"{a} - {s} {seq} - {t}.{ext.lstrip('.')}"


def _safe_chapter_sort_key(ch: Dict[str, Any]) -> tuple[int, str]:
    try:
        return (int(ch.get("chapter_number") or 999), str(ch.get("slug") or ""))
    except (TypeError, ValueError):
        return (999, str(ch.get("slug") or ""))


def _find_book_cover(book_dir: Path) -> Optional[Path]:
    for cand in [book_dir / "assets/cover.jpg", book_dir / "assets/cover.png"]:
        if cand.exists() and cand.is_file():
            return cand
    return None


def _find_chapter_image(book_dir: Path, ch_stem: str) -> Optional[Path]:
    for ext in ("jpg", "jpeg", "png", "webp"):
        cand = book_dir / "assets/chapters" / f"{ch_stem}.{ext}"
        if cand.exists() and cand.is_file():
            return cand
    return None


def _build_front_matter_disclaimer_html(
    title: str,
    author: str,
    adult_content: bool = False,
    imprint: str = "InkForge Press",
    copyright_year: Optional[int] = None,
) -> str:
    """Build standardized copyright, imprint, and optional 18+ consensual-fiction front matter."""
    year = copyright_year or datetime.now(timezone.utc).year
    parts = [
        f"<h1>{html_lib.escape(title)}</h1>",
        f"<p><strong>{html_lib.escape(author)}</strong></p>",
        f"<p>Copyright &copy; {year} {html_lib.escape(author)}. Published by {html_lib.escape(imprint)}. All rights reserved.</p>",
        "<p>This is a work of fiction. Names, characters, places, and incidents are products of the author's imagination or used fictitiously.</p>",
    ]
    if adult_content:
        parts.append(
            "<p><strong>18+ Content &amp; Consensual Fiction Notice:</strong> "
            "This book is intended strictly for mature adult readers (18+). "
            "All intimate scenes depict consenting adults.</p>"
        )
    return "".join(parts)


def _build_back_matter_html(
    author: str,
    series_title: str,
    author_bio: str = "",
    next_book_title: str = "",
    next_book_url: str = "",
    reader_magnet_url: str = "",
    newsletter_url: str = "",
    author_central_url: str = "",
) -> str:
    """Build standardized commercial back matter (About, Next Book, Reader Magnet, Alerts, Author Central)."""
    parts: List[str] = []
    if author_bio:
        parts.append(f"<h1>About {html_lib.escape(author)}</h1><p>{html_lib.escape(author_bio)}</p>")
    if next_book_title:
        parts.append(f"<h2>Continue {html_lib.escape(series_title)}</h2>")
        if next_book_url:
            parts.append(
                f'<p>Next in series: <a href="{html_lib.escape(next_book_url)}">{html_lib.escape(next_book_title)}</a></p>'
            )
        else:
            parts.append(f"<p>Next in series: <em>{html_lib.escape(next_book_title)}</em></p>")
    cta_items: List[str] = []
    if reader_magnet_url:
        cta_items.append(
            f'<li><a href="{html_lib.escape(reader_magnet_url)}">Claim your free starter story</a></li>'
        )
    if newsletter_url:
        cta_items.append(
            f'<li><a href="{html_lib.escape(newsletter_url)}">Get $0.99 release-day discount alerts</a></li>'
        )
    if author_central_url:
        cta_items.append(
            f'<li><a href="{html_lib.escape(author_central_url)}">Follow {html_lib.escape(author)} on Author Central</a></li>'
        )
    if cta_items:
        parts.append("<h2>Stay Connected</h2><ul>" + "".join(cta_items) + "</ul>")
    return "".join(parts)


def rebuild_published_snapshot() -> Dict[str, Any]:
    """
    Scans /workspace/books for books & chapters marked `published: true`
    and writes a clean, isolated read-only snapshot into /workspace/published/.
    """
    PUBLISHED_DIR.mkdir(parents=True, exist_ok=True)
    exports_dir = PUBLISHED_DIR / "exports"
    exports_dir.mkdir(parents=True, exist_ok=True)
    books_out_dir = PUBLISHED_DIR / "books"
    books_out_dir.mkdir(parents=True, exist_ok=True)
    covers_dir = PUBLISHED_DIR / "covers"
    covers_dir.mkdir(parents=True, exist_ok=True)
    images_root = PUBLISHED_DIR / "images"
    images_root.mkdir(parents=True, exist_ok=True)

    catalog_books: List[Dict[str, Any]] = []

    if BOOKS_DIR.exists():
        for series_dir in sorted(BOOKS_DIR.iterdir()):
            if not series_dir.is_dir():
                continue
            series_id = series_dir.name
            series_bible = series_dir / "series-bible.md"
            series_title = series_id.replace("-", " ").title()
            if series_bible.exists():
                s_meta, _ = parse_frontmatter(series_bible.read_text(encoding="utf-8", errors="ignore"))
                series_title = s_meta.get("title", series_title)

            for book_dir in sorted(series_dir.iterdir()):
                if not book_dir.is_dir() or book_dir.name == "kb":
                    continue
                outline_file = book_dir / "outline.md"
                if not outline_file.exists():
                    continue
                b_meta, _ = parse_frontmatter(outline_file.read_text(encoding="utf-8", errors="ignore"))
                if not b_meta.get("published", False):
                    continue

                book_id = b_meta.get("book_id") or book_dir.name
                chapters_dir = book_dir / "chapters"
                pub_chapters = []
                total_words = 0

                # Copy cover image to published/covers/
                cover_src = _find_book_cover(book_dir)
                cover_url = None
                if cover_src:
                    cov_dest = covers_dir / f"{book_id}{cover_src.suffix.lower()}"
                    shutil.copy2(cover_src, cov_dest)
                    cover_url = f"/covers/{cov_dest.name}?v={int(cover_src.stat().st_mtime)}"

                book_img_dir = images_root / book_id
                book_img_dir.mkdir(parents=True, exist_ok=True)

                if chapters_dir.exists():
                    for ch_file in sorted(chapters_dir.glob("*.md")):
                        if ch_file.name.upper() == "README.MD":
                            continue
                        c_meta, c_body = parse_frontmatter(ch_file.read_text(encoding="utf-8", errors="ignore"))
                        if not c_meta.get("published", False):
                            continue
                        clean_body = sanitize_prose(c_body, strip_duplicate_paras=True, strip_chapter_heading=True)
                        wc = word_count(clean_body)
                        total_words += wc
                        html = markdown.markdown(clean_body, extensions=["extra", "smarty"])
                        audio_url = None
                        for cand_dir in (book_dir.name, book_id):
                            audio_candidate = PUBLISHED_DIR / "audio" / series_id / cand_dir / f"{ch_file.stem}.mp3"
                            if audio_candidate.exists() and audio_candidate.is_file():
                                audio_url = f"/audio/{series_id}/{cand_dir}/{ch_file.stem}.mp3?v={int(audio_candidate.stat().st_mtime)}"
                                break

                        ch_img_src = _find_chapter_image(book_dir, ch_file.stem)
                        image_url = None
                        if ch_img_src:
                            img_dest = book_img_dir / ch_img_src.name
                            shutil.copy2(ch_img_src, img_dest)
                            image_url = f"/images/{book_id}/{img_dest.name}?v={int(ch_img_src.stat().st_mtime)}"

                        pub_chapters.append({
                            "slug": ch_file.stem,
                            "chapter_number": c_meta.get("chapter_number", len(pub_chapters) + 1),
                            "title": c_meta.get("title", ch_file.stem),
                            "pov": c_meta.get("pov", ""),
                            "word_count": wc,
                            "audio_url": audio_url,
                            "image_url": image_url,
                            "image_src": ch_img_src,
                            "html": html,
                            "markdown": c_body,
                        })

                pub_chapters.sort(key=_safe_chapter_sort_key)

                # Pre-publish continuity, echo, prop-drift & pacing audit
                qa_report = audit_manuscript_continuity(
                    chapters=[
                        {"slug": c["slug"], "chapter_number": c["chapter_number"], "text": c["markdown"]}
                        for c in pub_chapters
                    ],
                    story_bible=b_meta,
                    target_min_words=int((b_meta.get("pacing_and_heat_bounds") or {}).get("target_min_words", 0) or 0),
                    target_max_words=int((b_meta.get("pacing_and_heat_bounds") or {}).get("target_max_words", 0) or 0),
                )
                if os.getenv("INKFORGE_STRICT_QA", "").strip().lower() in ("1", "true", "yes") and not qa_report["clean"]:
                    raise ValueError(
                        f"Pre-publish QA failed for {series_id}/{book_id}: "
                        f"echoes={len(qa_report['cross_chapter_echoes'])}, "
                        f"prop_drift={len(qa_report['prop_wardrobe_drift'])}, "
                        f"pacing_issues={len(qa_report['pacing']['out_of_bounds']) + len(qa_report['pacing']['abstract_endings'])}"
                    )

                jacket_tease = str(b_meta.get("jacket_tease") or "").strip()
                blurb = str(b_meta.get("blurb") or "").strip()

                author = _resolve_series_author(series_id, b_meta)

                # Build downloadable EPUB with Cover, Jacket/Synopsis Page, and Chapter Illustrations
                epub_filename = _format_export_filename(
                    author,
                    s_meta.get("title", series_id),
                    b_meta.get("book_number", 1),
                    b_meta.get("title", book_id),
                    "epub",
                )
                epub_path = exports_dir / epub_filename
                has_epub = False
                if pub_chapters:
                    book_epub = epub.EpubBook()
                    book_epub.set_identifier(f"inkforge-{series_id}-{book_id}")
                    book_epub.set_title(b_meta.get("title", book_id))
                    book_epub.set_language("en")
                    book_epub.add_author(author)

                    if cover_src:
                        book_epub.set_cover(f"cover{cover_src.suffix.lower() or '.jpg'}", cover_src.read_bytes())

                    spine = ["nav"]
                    toc = []

                    # Front-matter Copyright, Imprint & 18+ Disclaimer page
                    fm_meta = b_meta.get("front_back_matter") or {}
                    disclaimer_html = _build_front_matter_disclaimer_html(
                        title=str(b_meta.get("title", book_id)),
                        author=author,
                        adult_content=bool(b_meta.get("adult_content", False)),
                        imprint=str(fm_meta.get("imprint") or "InkForge Press"),
                        copyright_year=fm_meta.get("copyright_year"),
                    )
                    disclaimer_page = epub.EpubHtml(title="Copyright & Notice", file_name="copyright.xhtml", lang="en")
                    disclaimer_page.content = disclaimer_html
                    book_epub.add_item(disclaimer_page)
                    spine.append(disclaimer_page)
                    toc.append(disclaimer_page)

                    # Front-matter Synopsis & Jacket Tease page
                    if jacket_tease or blurb:
                        syn_html = f"<h1>{html_lib.escape(str(b_meta.get('title', book_id)))}</h1>"
                        if jacket_tease:
                            syn_html += f"<blockquote><p><em>{html_lib.escape(jacket_tease)}</em></p></blockquote>"
                        if blurb:
                            syn_html += f"<h3>Synopsis</h3><p>{html_lib.escape(blurb)}</p>"
                        front = epub.EpubHtml(title="Synopsis & Jacket", file_name="synopsis.xhtml", lang="en")
                        front.content = syn_html
                        book_epub.add_item(front)
                        spine.append(front)
                        toc.append(front)

                    for ch in pub_chapters:
                        img_tag = ""
                        if ch.get("image_src") and Path(ch["image_src"]).exists():
                            img_p = Path(ch["image_src"])
                            ep_img_name = f"images/{img_p.name}"
                            ep_img = epub.EpubImage(
                                uid=f"img-{ch['slug']}",
                                file_name=ep_img_name,
                                media_type=mimetypes.guess_type(img_p.name)[0] or "image/jpeg",
                                content=img_p.read_bytes(),
                            )
                            book_epub.add_item(ep_img)
                            img_tag = f'<p><img src="{ep_img_name}" alt="Chapter {ch["chapter_number"]}" style="width:100%;max-width:640px;height:auto;border-radius:6px;" /></p>'

                        c = epub.EpubHtml(
                            title=f"Chapter {ch['chapter_number']}: {ch['title']}",
                            file_name=f"{ch['slug']}.xhtml",
                            lang="en",
                        )
                        c.content = f"{img_tag}<h1>Chapter {ch['chapter_number']}: {ch['title']}</h1>{ch['html']}"
                        book_epub.add_item(c)
                        spine.append(c)
                        toc.append(c)

                    # Back-matter About the Author, Next Book & Newsletter Funnel page
                    author_bio_ep = ""
                    author_meta_ep: Dict[str, Any] = {}
                    authors_base = Path(os.getenv("AUTHORS_DIR", str(Path(os.getenv("WORKSPACE_DIR", "/workspace")) / "authors")))
                    if authors_base.exists():
                        for _pf in sorted(authors_base.glob("*/persona.md")):
                            _am, _ab = parse_frontmatter(_pf.read_text(encoding="utf-8", errors="ignore"))
                            _pen = str(_am.get("pen_name") or "").strip()
                            if _pen.lower() == author.lower() or series_id in (_am.get("linked_series") or []):
                                author_bio_ep = _extract_author_bio(_ab)
                                author_meta_ep = _am
                                break
                    back_html = _build_back_matter_html(
                        author=author,
                        series_title=str(s_meta.get("title", series_id)),
                        author_bio=author_bio_ep,
                        next_book_title=str(fm_meta.get("next_book_title") or b_meta.get("next_book_title") or ""),
                        next_book_url=str(fm_meta.get("next_book_url") or b_meta.get("next_book_url") or ""),
                        reader_magnet_url=str(fm_meta.get("reader_magnet_url") or author_meta_ep.get("reader_magnet_url") or ""),
                        newsletter_url=str(fm_meta.get("newsletter_url") or author_meta_ep.get("substack_url") or ""),
                        author_central_url=str(fm_meta.get("author_central_url") or author_meta_ep.get("author_central_url") or ""),
                    )
                    if back_html:
                        about_ep = epub.EpubHtml(title="About the Author", file_name="about-author.xhtml", lang="en")
                        about_ep.content = back_html
                        book_epub.add_item(about_ep)
                        spine.append(about_ep)
                        toc.append(about_ep)

                    book_epub.toc = tuple(toc)
                    book_epub.add_item(epub.EpubNcx())
                    book_epub.add_item(epub.EpubNav())
                    book_epub.spine = spine
                    epub.write_epub(str(epub_path), book_epub)
                    has_epub = True

                has_audio = any(c.get("audio_url") for c in pub_chapters)
                has_images = any(c.get("image_url") for c in pub_chapters)
                book_payload = {
                    "book_id": book_id,
                    "series_id": series_id,
                    "series_title": series_title,
                    "book_number": b_meta.get("book_number", 1),
                    "title": b_meta.get("title", book_id),
                    "author": author,
                    "jacket_tease": jacket_tease,
                    "blurb": blurb,
                    "cover_url": cover_url,
                    "adult_content": bool(b_meta.get("adult_content", False)),
                    "total_words": total_words,
                    "chapter_count": len(pub_chapters),
                    "has_epub": has_epub,
                    "has_audio": has_audio,
                    "has_images": has_images,
                    "qa_summary": {
                        "clean": qa_report["clean"],
                        "cross_chapter_echoes": len(qa_report["cross_chapter_echoes"]),
                        "prop_wardrobe_drift": len(qa_report["prop_wardrobe_drift"]),
                        "forbidden_name_hits": len(qa_report["forbidden_name_hits"]),
                        "abstract_endings": len(qa_report["pacing"]["abstract_endings"]),
                        "out_of_bounds": len(qa_report["pacing"]["out_of_bounds"]),
                    },
                    "epub_url": f"/exports/{urllib.parse.quote(epub_filename)}" if has_epub else None,
                    "chapters": [
                        {
                            "slug": c["slug"],
                            "chapter_number": c["chapter_number"],
                            "title": c["title"],
                            "word_count": c["word_count"],
                            "audio_url": c.get("audio_url"),
                            "image_url": c.get("image_url"),
                            "html": c["html"],
                        }
                        for c in pub_chapters
                    ],
                }

                (books_out_dir / f"{book_id}.json").write_text(
                    json.dumps(book_payload, indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )

                catalog_books.append({
                    "book_id": book_id,
                    "series_id": series_id,
                    "series_title": series_title,
                    "book_number": book_payload["book_number"],
                    "title": book_payload["title"],
                    "author": book_payload["author"],
                    "jacket_tease": jacket_tease,
                    "blurb": blurb,
                    "cover_url": cover_url,
                    "adult_content": book_payload["adult_content"],
                    "has_audio": has_audio,
                    "has_images": has_images,
                    "total_words": total_words,
                    "chapter_count": len(pub_chapters),
                    "has_epub": has_epub,
                    "epub_url": book_payload["epub_url"],
                })

    authors_out_dir = PUBLISHED_DIR / "authors"
    authors_out_dir.mkdir(parents=True, exist_ok=True)
    authors_dir = Path(os.getenv("AUTHORS_DIR", str(Path(os.getenv("WORKSPACE_DIR", "/workspace")) / "authors")))
    catalog_authors: List[Dict[str, Any]] = []
    if authors_dir.exists():
        for pf in sorted(authors_dir.glob("*/persona.md")):
            am, abody = parse_frontmatter(pf.read_text(encoding="utf-8", errors="ignore"))
            aid = str(am.get("id") or pf.parent.name).strip()
            pen = str(am.get("pen_name") or aid.replace("-", " ").title()).strip()
            # Extract Back of the Book Bio snippet
            bio = _extract_author_bio(abody)
            avatar_url = None
            av_name = str(am.get("avatar_image") or "").strip()
            media_dir = pf.parent / "media"
            av_src = (media_dir / av_name) if av_name and (media_dir / av_name).exists() else None
            if not av_src and media_dir.exists():
                for ext in ("*.jpg", "*.jpeg", "*.png", "*.webp"):
                    hits = sorted(media_dir.glob(ext))
                    if hits:
                        av_src = hits[0]
                        break
            if av_src and av_src.is_file():
                av_dest = authors_out_dir / f"{aid}{av_src.suffix.lower()}"
                shutil.copy2(av_src, av_dest)
                avatar_url = f"/authors/{av_dest.name}?v={int(av_src.stat().st_mtime)}"
            dob_s = str(am.get("dob") or "").strip()
            calc_age = str(am.get("age") or "")
            if dob_s:
                try:
                    bd = date.fromisoformat(dob_s[:10])
                    td = datetime.now(timezone.utc).date()
                    calc_age = str(td.year - bd.year - ((td.month, td.day) < (bd.month, bd.day)))
                except Exception:
                    pass
            catalog_authors.append({
                "id": aid,
                "pen_name": pen,
                "dob": dob_s,
                "age": calc_age,
                "location": str(am.get("location") or ""),
                "tagline": str(am.get("substack_tagline") or ""),
                "bio": bio,
                "linked_series": am.get("linked_series") or [],
                "avatar_url": avatar_url,
            })

    catalog_series: List[Dict[str, Any]] = []
    if BOOKS_DIR.exists():
        for sdir in sorted(BOOKS_DIR.iterdir()):
            if not sdir.is_dir():
                continue
            sid = sdir.name
            sb_file = sdir / "series-bible.md"
            sm = {}
            if sb_file.exists():
                sm, _ = parse_frontmatter(sb_file.read_text(encoding="utf-8", errors="ignore"))
            bdirs = [d for d in sdir.iterdir() if d.is_dir() and d.name != "kb" and (d / "outline.md").exists()]
            pub_cnt = sum(1 for b in catalog_books if b["series_id"] == sid)
            catalog_series.append({
                "series_id": sid,
                "title": str(sm.get("title") or sid.replace("-", " ").title()),
                "genre": str(sm.get("genre") or ""),
                "setting": str(sm.get("setting") or ""),
                "author": _resolve_series_author(sid),
                "total_books": len(bdirs),
                "published_books": pub_cnt,
            })

    catalog = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "authors": catalog_authors,
        "series": catalog_series,
        "books": catalog_books,
    }
    (PUBLISHED_DIR / "catalog.json").write_text(
        json.dumps(catalog, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return catalog


def _resolve_series_author(series_id: str, b_meta: Optional[Dict[str, Any]] = None) -> str:
    """Resolve the pen_name from /workspace/authors/*/persona.md linked to this series."""
    explicit = str((b_meta or {}).get("author") or "").strip()
    if explicit and explicit.lower() != "gary wallage":
        return explicit
    authors_dir = Path(os.getenv("AUTHORS_DIR", str(Path(os.getenv("WORKSPACE_DIR", "/workspace")) / "authors")))
    first_pen = ""
    if authors_dir.exists():
        for pf in sorted(authors_dir.glob("*/persona.md")):
            am, _ = parse_frontmatter(pf.read_text(encoding="utf-8", errors="ignore"))
            pen = str(am.get("pen_name") or "").strip()
            if not pen:
                continue
            if not first_pen:
                first_pen = pen
            linked = am.get("linked_series") or []
            if isinstance(linked, str):
                linked = [x.strip() for x in linked.split(",") if x.strip()]
            if series_id in linked:
                return pen
    return first_pen or explicit or "InkForge Author"


class _InkForgeBookPDF(FPDF):
    def __init__(self, *args, has_cover: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        self._has_cover = has_cover

    def footer(self):
        # Skip page number on cover page (page 1 when has_cover) and title page
        skip_pages = 2 if self._has_cover else 1
        if self.page_no() <= skip_pages:
            return
        self.set_y(-12)
        self.set_font("Times", "", 9)
        self.set_text_color(110, 110, 110)
        self.cell(0, 8, str(self.page_no() - skip_pages), align="C")
        self.set_text_color(0, 0, 0)


def _clean_pdf_text(txt: str) -> str:
    rep = {
        "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
        "\u2014": "--", "\u2013": "-", "\u2026": "...", "\u00a3": "GBP ",
    }
    for k, v in rep.items():
        txt = txt.replace(k, v)
    return txt.encode("latin-1", "replace").decode("latin-1")


def build_illustrated_book_pdf(series_id: str, book_id: str) -> Path:
    """Builds a print-ready Illustrated PDF (Cover + Jacket Tease + Synopsis + Chapter Illustrations + Prose)."""
    b_dir = safe_subpath(BOOKS_DIR, f"{series_id}/{book_id}")
    out_f = b_dir / "outline.md"
    b_meta, _ = parse_frontmatter(out_f.read_text(encoding="utf-8", errors="ignore")) if out_f.exists() else ({}, "")
    title = str(b_meta.get("title") or book_id)
    author = _resolve_series_author(series_id, b_meta)
    tease = str(b_meta.get("jacket_tease") or "").strip()
    blurb = str(b_meta.get("blurb") or "").strip()

    cover_src = _find_book_cover(b_dir)
    pdf = _InkForgeBookPDF(format="A5", has_cover=bool(cover_src))
    pdf.set_auto_page_break(auto=True, margin=18)

    # Cover Page
    if cover_src:
        pdf.add_page()
        pdf.image(str(cover_src), x=12, y=14, w=124)

    # Title / Jacket Tease / Synopsis Page
    pdf.add_page()
    pdf.set_font("Times", "B", 20)
    pdf.multi_cell(0, 10, _clean_pdf_text(title), align="C")
    pdf.ln(3)
    pdf.set_font("Times", "I", 12)
    pdf.multi_cell(0, 7, _clean_pdf_text(f"by {author}"), align="C")
    pdf.ln(8)
    if tease:
        pdf.set_font("Times", "BI", 11)
        pdf.multi_cell(0, 6.5, _clean_pdf_text(tease))
        pdf.ln(5)
    if blurb:
        pdf.set_font("Times", "", 10.5)
        pdf.multi_cell(0, 6, _clean_pdf_text(blurb))

    ch_dir = b_dir / "chapters"
    if ch_dir.exists():
        for ch_file in sorted(ch_dir.glob("*.md")):
            if ch_file.name.upper() == "README.MD":
                continue
            c_meta, c_body = parse_frontmatter(ch_file.read_text(encoding="utf-8", errors="ignore"))
            clean_md = re.sub(r"<!--.*?-->", "", c_body, flags=re.DOTALL).strip()
            if word_count(clean_md) < 40:
                continue
            pdf.add_page()
            ch_img = _find_chapter_image(b_dir, ch_file.stem)
            if ch_img:
                pdf.image(str(ch_img), x=14, y=14, w=120)
                pdf.ln(72)
            cnum = c_meta.get("chapter_number", "")
            ctitle = c_meta.get("title", ch_file.stem)
            pdf.set_font("Times", "B", 15)
            pdf.multi_cell(0, 8, _clean_pdf_text(f"Chapter {cnum}: {ctitle}"))
            pdf.ln(3)
            pdf.set_font("Times", "", 10.5)
            for para in re.split(r"\n\s*\n", clean_md):
                p_clean = re.sub(r"^#+\s*", "", para.strip())
                p_clean = re.sub(r"[*_`]", "", p_clean)
                if p_clean:
                    pdf.multi_cell(0, 5.6, _clean_pdf_text(p_clean))
                    pdf.ln(2.5)

    PUBLISHED_DIR.mkdir(parents=True, exist_ok=True)
    exports_dir = PUBLISHED_DIR / "exports"
    exports_dir.mkdir(parents=True, exist_ok=True)
    s_bible = BOOKS_DIR / series_id / "series-bible.md"
    s_meta, _ = parse_frontmatter(s_bible.read_text(encoding="utf-8", errors="ignore")) if s_bible.exists() else ({}, "")
    pdf_filename = _format_export_filename(
        author,
        s_meta.get("title", series_id),
        b_meta.get("book_number", 1),
        title,
        "pdf",
    )
    out_pdf = exports_dir / pdf_filename
    pdf.output(str(out_pdf))
    return out_pdf
