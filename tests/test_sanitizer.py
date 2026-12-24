import json
import sys
import unittest
from pathlib import Path

STUDIO_API_ROOT = Path(__file__).resolve().parents[1] / "app" / "studio-api"
if str(STUDIO_API_ROOT) not in sys.path:
    sys.path.insert(0, str(STUDIO_API_ROOT))

from app.sanitizer import (  # noqa: E402
    audit_chapter_pacing,
    audit_cross_chapter_echoes,
    audit_manuscript_continuity,
    audit_prop_wardrobe_drift,
    audit_prose_issues,
    build_story_bible_json,
    dedupe_append_prose,
    dedupe_paragraphs,
    sanitize_prose,
)


class SanitizerTests(unittest.TestCase):
    def test_strip_chapter_heading_prevents_duplicate_headings(self):
        raw = "# Chapter 1: The Skylight\n\n## Scene One\n\nThe radiator clicked in the hall."
        cleaned = sanitize_prose(raw, strip_chapter_heading=True)
        self.assertNotIn("# Chapter 1", cleaned)
        self.assertNotIn("## Scene One", cleaned)
        self.assertEqual(cleaned, "The radiator clicked in the hall.")

    def test_strips_meta_lines_and_prompt_tags(self):
        raw = (
            "Here is the rewritten chapter:\n"
            "[SYSTEM_PROMPT] Keep tension high.\n"
            "She locked the door twice. (1,240 words)\n"
            "Word count: 1240\n"
            "--- END OF CHAPTER ---\n"
            "<!-- internal note -->\n"
            "The latch held."
        )
        cleaned = sanitize_prose(raw)
        self.assertNotIn("SYSTEM_PROMPT", cleaned)
        self.assertNotIn("Word count", cleaned)
        self.assertNotIn("1,240 words", cleaned)
        self.assertNotIn("END OF CHAPTER", cleaned)
        self.assertNotIn("internal note", cleaned)
        self.assertIn("She locked the door twice.", cleaned)
        self.assertIn("The latch held.", cleaned)

    def test_dedupe_paragraphs_and_append(self):
        para = (
            "The stairwell smelled of damp wool and old bleach from the ground-floor landing, "
            "and every timber creaked beneath her boots as she climbed."
        )
        deduped, removed = dedupe_paragraphs(f"{para}\n\nA different line.\n\n{para}")
        self.assertEqual(removed, 1)
        self.assertEqual(deduped.count("stairwell smelled"), 1)

        combined, append_removed = dedupe_append_prose(
            para,
            f"# Chapter 1\n\n{para}\n\nShe paused with her hand on the brass handle.",
        )
        self.assertEqual(append_removed, 1)
        self.assertNotIn("# Chapter 1", combined)
        self.assertIn("brass handle", combined)

    def test_audit_prose_issues_flags_cliches_pov_and_weather(self):
        text = (
            "Rain tapped on the skylight as Claire stepped inside. "
            "Claire felt the latch give under her palm. "
            "She was ready for whatever came next."
        )
        report = audit_prose_issues(text, protagonist_name="Claire Bennett")
        self.assertFalse(report["clean"])
        self.assertIn("whatever came next", report["cliche_endings"])
        self.assertEqual(report["pov_drift_hits"], 1)
        self.assertEqual(report["rain_weather_crutch_hits"], 1)

    def test_build_story_bible_json_locks_fields(self):
        raw = build_story_bible_json(
            series_id="suburban-secrets",
            book_dir=Path("/workspace/books/suburban-secrets/book-1"),
            meta={"pov": "1st person 'I'"},
            auth_info={"pen_name": "Elena Vance", "setting": "Birmingham"},
            outline_meta={
                "book_number": 1,
                "title": "Rain on the Skylight",
                "love_interest": "Marcus",
                "locked_cast": "Elena, Marcus, Priya",
                "forbidden_character_names": ["Callum", "Devon"],
            },
        )
        data = json.loads(raw)
        self.assertEqual(data["pov_lock"]["mode"], "STRICT_FIRST_PERSON_I")
        self.assertEqual(data["love_interest_lock"], "Marcus")
        self.assertEqual(data["forbidden_character_names"], ["Callum", "Devon"])

    def test_build_story_bible_json_blog_series_omits_fiction_locks(self):
        raw = build_story_bible_json(
            series_id="linkedin-tech-and-ai",
            book_dir=Path("/workspace/books/linkedin-tech-and-ai/collection-01"),
            meta={"series_type": "blog", "pov": "1st person 'I'"},
            auth_info={"pen_name": "Gary Wallage", "setting": "LinkedIn"},
            outline_meta={"book_number": 1, "title": "LinkedIn Dispatches"},
        )
        data = json.loads(raw)
        self.assertEqual(data["series_type"], "blog")
        self.assertNotIn("love_interest_lock", data)
        self.assertNotIn("forbidden_character_names", data)


class ContinuityAuditorTests(unittest.TestCase):
    def test_cross_chapter_echo_detection(self):
        echo = "his crooked smile always showed up three drinks too late"
        chapters = [
            {"slug": "ch01", "text": f"She laughed because {echo}, right before closing."},
            {"slug": "ch02", "text": "The street stayed empty and cold until dawn broke over the roofs."},
            {"slug": "ch03", "text": f"Across the bar, {echo}, unchanged since October."},
        ]
        echoes = audit_cross_chapter_echoes(chapters, min_words=7)
        self.assertTrue(echoes)
        self.assertEqual(echoes[0]["chapters"], ["ch01", "ch03"])

    def test_prop_wardrobe_drift_detection(self):
        locked = {
            "jacket": {
                "canonical": "charcoal wool coat",
                "forbidden": ["leather jacket"],
                "context_terms": ["jacket", "coat"],
            },
            "access": {
                "canonical": "narrow stairs",
                "forbidden": ["lift", "elevator"],
            },
        }
        text = "He hung his leather jacket by the door.\nShe took the lift straight to the top flat."
        findings = audit_prop_wardrobe_drift(text, locked)
        self.assertEqual(len(findings), 2)
        props = {f["prop"] for f in findings}
        self.assertEqual(props, {"jacket", "access"})

    def test_chapter_pacing_flags_bounds_abstract_ending_and_climax(self):
        chapters = [
            {
                "slug": "ch01",
                "text": "Short opening. Deep down, she knew nothing would ever be the same.",
                "is_climax": True,
            },
            {
                "slug": "ch02",
                "text": " ".join(["word"] * 2500),
                "is_climax": True,
            },
        ]
        pacing = audit_chapter_pacing(
            chapters,
            target_min_words=100,
            target_max_words=2000,
            max_climax_chapters=1,
        )
        self.assertFalse(pacing["clean"])
        issues = {(x["chapter"], x["issue"]) for x in pacing["out_of_bounds"]}
        self.assertEqual(issues, {("ch01", "too_short"), ("ch02", "too_long")})
        self.assertTrue(pacing["climax_exceeded"])
        self.assertEqual(pacing["abstract_endings"][0]["chapter"], "ch01")

    def test_unified_manuscript_continuity_audit(self):
        bible = {
            "forbidden_character_names": ["Callum"],
            "props_and_wardrobe": {
                "pet": {"canonical": "Border collie dog", "forbidden": ["cat", "kitten"]}
            },
            "pacing_and_heat_bounds": {
                "target_min_words": 5,
                "target_max_words": 500,
                "max_climax_chapters": 1,
            },
        }
        chapters = [
            {"slug": "ch01", "text": "The dog slept near the radiator while the kettle cooled."},
            {"slug": "ch02", "text": "Callum stepped past the cat and closed the heavy door."},
        ]
        report = audit_manuscript_continuity(chapters, story_bible=bible, protagonist_name="Elena")
        self.assertFalse(report["clean"])
        self.assertEqual(report["forbidden_name_hits"][0]["name"], "Callum")
        self.assertEqual(report["prop_wardrobe_drift"][0]["forbidden_term"], "cat")


if __name__ == "__main__":
    unittest.main()
