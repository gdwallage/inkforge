import sys
import types
import unittest
from pathlib import Path

STUDIO_API_ROOT = Path(__file__).resolve().parents[1] / "app" / "studio-api"
if str(STUDIO_API_ROOT) not in sys.path:
    sys.path.insert(0, str(STUDIO_API_ROOT))

# Allow running publisher helper tests outside Docker where ebooklib/fpdf may be absent.
if "ebooklib" not in sys.modules:
    ebooklib_mod = types.ModuleType("ebooklib")
    ebooklib_mod.epub = types.SimpleNamespace()
    sys.modules["ebooklib"] = ebooklib_mod
if "fpdf" not in sys.modules:
    fpdf_mod = types.ModuleType("fpdf")
    fpdf_mod.FPDF = object
    sys.modules["fpdf"] = fpdf_mod

from app.publisher import (  # noqa: E402
    _build_back_matter_html,
    _build_front_matter_disclaimer_html,
    _extract_author_bio,
    _format_export_filename,
    _safe_chapter_sort_key,
)
from app.sanitizer import sanitize_prose  # noqa: E402


class PublisherHelperTests(unittest.TestCase):
    def test_format_export_filename(self):
        name = _format_export_filename(
            "Elena Vance",
            "Suburban Secrets",
            2,
            "Camera: Shy?",
            ".epub",
        )
        self.assertEqual(name, "Elena Vance - Suburban Secrets 02 - Camera Shy.epub")

    def test_safe_chapter_sort_key_orders_numerically(self):
        chapters = [
            {"chapter_number": 10, "slug": "ch10"},
            {"chapter_number": 2, "slug": "ch02"},
            {"chapter_number": "bad", "slug": "epilogue"},
        ]
        ordered = sorted(chapters, key=_safe_chapter_sort_key)
        self.assertEqual([c["slug"] for c in ordered], ["ch02", "ch10", "epilogue"])

    def test_extract_author_bio_strips_markdown_emphasis(self):
        body = (
            "## 4. Back of the Book Author Bio\n\n"
            "> **Elena Vance** writes sharp *British* suspense set in the Midlands.\n"
        )
        self.assertEqual(
            _extract_author_bio(body),
            "Elena Vance writes sharp British suspense set in the Midlands.",
        )

    def test_publisher_heading_strip_avoids_duplicate_h1(self):
        chapter_md = "# Chapter 3: Dead Drop\n\nThe envelope sat dry inside the phone box."
        clean_body = sanitize_prose(
            chapter_md,
            strip_duplicate_paras=True,
            strip_chapter_heading=True,
        )
        self.assertNotIn("Chapter 3: Dead Drop", clean_body)
        self.assertEqual(clean_body, "The envelope sat dry inside the phone box.")

    def test_front_matter_disclaimer_includes_adult_notice(self):
        html = _build_front_matter_disclaimer_html(
            title="Rain on the Skylight",
            author="Tessa Wren",
            adult_content=True,
            copyright_year=2026,
        )
        self.assertIn("2026", html)
        self.assertIn("18+ Content", html)
        self.assertIn("consenting adults", html)

    def test_back_matter_html_includes_funnel_links(self):
        html = _build_back_matter_html(
            author="Tessa Wren",
            series_title="Velvet and Vice",
            author_bio="London nights and negotiated power.",
            next_book_title="The Morning Train Home",
            next_book_url="https://example.com/book-2",
            reader_magnet_url="https://example.com/free",
            newsletter_url="https://example.com/news",
            author_central_url="https://example.com/author",
        )
        self.assertIn("About Tessa Wren", html)
        self.assertIn("The Morning Train Home", html)
        self.assertIn("Claim your free starter story", html)
        self.assertIn("$0.99 release-day discount alerts", html)
        self.assertIn("Author Central", html)


if __name__ == "__main__":
    unittest.main()
