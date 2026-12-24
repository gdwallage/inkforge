# InkForge Story Bible Schema

Single source of truth shared by:
- **Ghostwriter prompt injection** (`build_story_bible_json()` in `app/studio-api/app/sanitizer.py`)
- **Post-draft continuity & pacing audits** (`audit_manuscript_continuity()`, `audit_prop_wardrobe_drift()`, `audit_cross_chapter_echoes()`, `audit_chapter_pacing()`)
- **Cover & chapter illustration grounding** (`visual_assets` traits)
- **Front & back-matter EPUB assembly** (`front_back_matter`)

## Core Fields (Implemented Today in `build_story_bible_json`)

```json
{
  "series_id": "string",
  "book_number": 1,
  "book_title": "string",
  "author_persona": "string",
  "genre": "string",
  "setting_lock": "string",
  "love_interest_lock": "string",
  "locked_cast": ["string"],
  "forbidden_character_names": ["string"],
  "pov_lock": {
    "mode": "STRICT_FIRST_PERSON_I | 3rd_person_limited | ...",
    "protagonist": "string",
    "rule": "string"
  },
  "tense_lock": "past_tense_consistent | present_tense_consistent",
  "series_arc_rule": "string",
  "negative_constraints": ["string"]
}
```

## Extended Continuity & Production Fields

These fields are supported by the post-draft continuity auditor in `sanitizer.py` and can be placed in a book's `outline.md` frontmatter or JSON Story Bible.

### 1. `props_and_wardrobe`
Locks recurring physical props, vehicles, architecture, and signature wardrobe against mid-book drift (e.g., wool vs. leather jacket, stairs vs. lift).

```json
{
  "props_and_wardrobe": {
    "protagonist_jacket": {
      "canonical": "charcoal wool coat",
      "forbidden": ["leather jacket", "denim jacket"],
      "context_terms": ["jacket", "coat"]
    },
    "office_access": {
      "canonical": "narrow stairs",
      "forbidden": ["lift", "elevator"]
    },
    "pet": {
      "canonical": "Border collie dog",
      "forbidden": ["cat", "tabby", "kitten"],
      "context_terms": ["pet", "dog", "cat", "collar"]
    }
  }
}
```

- `canonical`: The locked canonical description (used for Ghostwriter and image-prompt grounding).
- `forbidden`: List of contradictory phrases/terms flagged by `audit_prop_wardrobe_drift()`.
- `context_terms` *(optional)*: Extra terms indicating the prop is referenced in the sentence (for tighter precision; if omitted, `forbidden` terms are matched directly as whole words/phrases).

### 2. `timeline`
Tracks chronological anchors per chapter to prevent timeline resets (e.g., repeating the same morning wake-up across consecutive chapters).

```json
{
  "timeline": {
    "start_date": "2026-10-14",
    "span_days": 5,
    "chapters": [
      {
        "chapter_number": 1,
        "day": "Wednesday",
        "time_of_day": "evening",
        "anchor_event": "First confrontation after closing"
      }
    ]
  }
}
```

### 3. `visual_assets`
Grounding source for cover and chapter illustration prompts so generated images never contradict canon (e.g., species, hair colour, key location).

```json
{
  "visual_assets": {
    "characters": {
      "protagonist": {
        "appearance": "Mid-30s, dark shoulder-length hair, charcoal wool coat",
        "must_include": ["charcoal wool coat"],
        "must_exclude": ["leather jacket", "blonde hair"]
      }
    },
    "pets": [
      {
        "name": "Bram",
        "species": "dog",
        "breed": "Border collie",
        "must_exclude": ["cat", "feline"]
      }
    ],
    "locations": {
      "flat": "Top-floor Victorian conversion, skylight, steep narrow stairs, no lift"
    }
  }
}
```

### 4. `pacing_and_heat_bounds`
Quantitative gate parameters read by `audit_chapter_pacing()`.

```json
{
  "pacing_and_heat_bounds": {
    "target_min_words": 1500,
    "target_max_words": 5000,
    "heat_level": 3,
    "max_climax_chapters": 1
  }
}
```

### 5. `front_back_matter`
Standardized publishing metadata for EPUB/PDF export assembly.

```json
{
  "front_back_matter": {
    "imprint": "string",
    "copyright_year": 2026,
    "adult_disclaimer": true,
    "also_by_series": ["series-id"],
    "next_book_hook": "string"
  }
}
```

## Usage

```python
from app.sanitizer import audit_manuscript_continuity

report = audit_manuscript_continuity(
    chapters=[
        {"chapter_number": 1, "slug": "ch01", "title": "Opening", "text": ch1_text},
        {"chapter_number": 2, "slug": "ch02", "title": "Turning", "text": ch2_text},
    ],
    story_bible=bible_dict,
    protagonist_name="Claire",
)
assert report["clean"], report
```
