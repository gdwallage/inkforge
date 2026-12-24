---
name: inkforge-world-research
description: Harmonised UK/West Midlands realism, crime & vice procedural accuracy, character memory/state tracking, and pgvector RAG grounding.
---
# InkForge World, Procedural & Character Memory

1. **British English & West Midlands Texture:** Strict UK spelling and idiom (`pavement`, `boot`, `chemist`, `A&E`, `solicitor`, `bin day`, `council`, `ring road`); zero Americanisms (`sidewalk`, `attorney`, `ER`, `HOA`, `faucet`, `cell phone`). Contrast commuter-belt cul-de-sacs (Oakridge Green, Sutton Coldfield, Lichfield) with Birmingham urban grit (Digbeth arches, Jewellery Quarter, Broad Street, canal towpaths).
2. **NHS, Legal & UK Underworld Realism:**
   - NHS GP surgery accuracy: EMIS/SystmOne records, FP10 scripts, Controlled Drug registers, CQC/GMC compliance.
   - UK firms & enforcement: property/hospitality/bookmaker laundering fronts, HMRC, FCA, NCA, West Midlands Police, coroner & forensic timelines.
3. **Locked State, Prop & Visual Schema:** Pass and obey the locked Story Bible JSON (`docs/STORY_BIBLE_SCHEMA.md`)—active cast, `forbidden_character_names`, `props_and_wardrobe`, `timeline`, and `visual_assets`—across drafting, editorial continuity gates, and cover/illustration prompts so prose and artwork never contradict canon.
4. **Character Voice & `current_state` Discipline:** Preserve each character's distinct syntax, speech rhythm, and `current_state` (location, injuries, emotional stance, known secrets). Never let a character act on knowledge they haven't learned on-page.
5. **RAG & Lore Grounding:** Ground technical, medical, legal, and subcultural details in pgvector research excerpts (`{{RAG: ...}}`) and `kb/locations/` physical dossiers. Keep Layer 1 (physical place facts) clean of plot spoilers.
