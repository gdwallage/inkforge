import json
import markdown
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List
from ebooklib import epub

from .workspace import BOOKS_DIR, PUBLISHED_DIR, parse_frontmatter, word_count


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

                if chapters_dir.exists():
                    for ch_file in sorted(chapters_dir.glob("*.md")):
                        c_meta, c_body = parse_frontmatter(ch_file.read_text(encoding="utf-8", errors="ignore"))
                        if not c_meta.get("published", False):
                            continue
                        wc = word_count(c_body)
                        total_words += wc
                        html = markdown.markdown(c_body, extensions=["extra", "smarty"])
                        audio_url = None
                        for cand_dir in (book_dir.name, book_id):
                            audio_candidate = PUBLISHED_DIR / "audio" / series_id / cand_dir / f"{ch_file.stem}.mp3"
                            if audio_candidate.exists() and audio_candidate.is_file():
                                audio_url = f"/audio/{series_id}/{cand_dir}/{ch_file.stem}.mp3"
                                break
                        pub_chapters.append({
                            "slug": ch_file.stem,
                            "chapter_number": c_meta.get("chapter_number", len(pub_chapters) + 1),
                            "title": c_meta.get("title", ch_file.stem),
                            "pov": c_meta.get("pov", ""),
                            "word_count": wc,
                            "audio_url": audio_url,
                            "html": html,
                            "markdown": c_body,
                        })

                pub_chapters.sort(key=lambda c: c["chapter_number"])

                # Build downloadable EPUB if there are published chapters
                epub_filename = f"{book_id}.epub"
                epub_path = exports_dir / epub_filename
                has_epub = False
                if pub_chapters:
                    book_epub = epub.EpubBook()
                    book_epub.set_identifier(f"inkforge-{series_id}-{book_id}")
                    book_epub.set_title(b_meta.get("title", book_id))
                    book_epub.set_language("en")
                    book_epub.add_author(b_meta.get("author", "Gary Wallage"))

                    spine = ["nav"]
                    toc = []
                    for ch in pub_chapters:
                        c = epub.EpubHtml(
                            title=f"Chapter {ch['chapter_number']}: {ch['title']}",
                            file_name=f"{ch['slug']}.xhtml",
                            lang="en",
                        )
                        c.content = f"<h1>Chapter {ch['chapter_number']}: {ch['title']}</h1>{ch['html']}"
                        book_epub.add_item(c)
                        spine.append(c)
                        toc.append(c)

                    book_epub.toc = tuple(toc)
                    book_epub.add_item(epub.EpubNcx())
                    book_epub.add_item(epub.EpubNav())
                    book_epub.spine = spine
                    epub.write_epub(str(epub_path), book_epub)
                    has_epub = True

                has_audio = any(c.get("audio_url") for c in pub_chapters)
                book_payload = {
                    "book_id": book_id,
                    "series_id": series_id,
                    "series_title": series_title,
                    "book_number": b_meta.get("book_number", 1),
                    "title": b_meta.get("title", book_id),
                    "author": b_meta.get("author", "Gary Wallage"),
                    "blurb": b_meta.get("blurb", ""),
                    "adult_content": bool(b_meta.get("adult_content", False)),
                    "total_words": total_words,
                    "chapter_count": len(pub_chapters),
                    "has_epub": has_epub,
                    "has_audio": has_audio,
                    "epub_url": f"/exports/{epub_filename}" if has_epub else None,
                    "chapters": [
                        {
                            "slug": c["slug"],
                            "chapter_number": c["chapter_number"],
                            "title": c["title"],
                            "word_count": c["word_count"],
                            "audio_url": c.get("audio_url"),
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
                    "blurb": book_payload["blurb"],
                    "adult_content": book_payload["adult_content"],
                    "has_audio": has_audio,
                    "total_words": total_words,
                    "chapter_count": len(pub_chapters),
                    "has_epub": has_epub,
                    "epub_url": book_payload["epub_url"],
                })

    catalog = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "books": catalog_books,
    }
    (PUBLISHED_DIR / "catalog.json").write_text(
        json.dumps(catalog, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return catalog
