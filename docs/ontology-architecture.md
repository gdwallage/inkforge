# InkForge Three-Layer Ontology Architecture

*Suburban Secrets* is structured into **three distinct, cleanly separated ontology layers** so pure world facts never get polluted by plot spoilers, and external research enriches prose without corrupting canon.

```text
+=============================================================================+
|  LAYER 2 — STORY, PLOTS, SECRETS & TIMELINES (Draws ON Layer 1)             |
|  • Books & Chapters (book outlines + chapter manuscripts)                   |
|  • Plotlines & Story Threads (kb/plotlines/*.md)                            |
|  • Secrets & Knowledge Asymmetry (kb/secrets/matrix.md)                     |
|  • Timelines (chronological pacing linking people, places & plots):         |
|      - Author Timeline:  authors/<author-id>/timeline.md (birth → present)  |
|      - Series Timeline:  books/<series-id>/kb/timeline.md (book pacing)     |
|      - Book Timeline:    books/<series-id>/<book-id>/timeline.md (beats)    |
|  • Story Links (blackmails, investigates, extorted_at, holds_evidence)      |
+=============================================================================+
                                      ▲
                           draws on   │   (typed links in kb/relationships/*.md)
                                      │
+=============================================================================+
|  LAYER 1 — PURE WORLD KNOWLEDGE & FACTS (Story-Independent)                 |
|  • People (kb/characters/<surname-first>.md — 27 dossiers)                  |
|  • Places (kb/locations/<nested>/<slug>.md — 64 image-ready nested places)  |
|  • World Rules & Statutory Facts (kb/worldbuilding/*.md, ground-rules.md)   |
|  • Factual Links (lives_at, works_at, owns, married_to, located_inside)     |
+=============================================================================+
                                      ▲
                      enriches prose  │   (pgvector RAG + {{RAG: query}})
                                      │
+=============================================================================+
|  SHADOW LAYER — EXTERNAL RESEARCH CORPUS (pgvector / /srv/media)            |
|  • Reference Books (EPUB/PDF/TXT), Audiobooks, Audio/Video (faster-whisper) |
|  • Substack Feeds & Craft Reference                                         |
|  • 141,275+ embedded semantic vectors in Postgres `research_chunks`         |
+=============================================================================+
```

## Governing Rules
1. **Layer 1 Purity:** Character and Location pages describe *who someone is* and *what a place looks, sounds, and smells like* (visually concrete enough for AI image generation). Never force plot hooks into pure physical descriptions.
2. **Layer 2 Separation:** Plots, twists, blackmail, and secrets live in `kb/plotlines/`, `kb/secrets/`, and typed `kb/relationships/` edges (`from_type:from_id —[relation]→ to_type:to_id`)—each stored as a single Markdown file in GitHub.
3. **Shadow Layer Grounding:** External research in `pgvector` informs sensory realism, UK police/NHS procedure, and craft during Ghostwriting and explicit `{{RAG: query}}` lookups, while Git remains the sole source of truth for story canon.
