# InkForge — AI Book Authoring Studio & Public Reader

Public **code-only** repository for the InkForge authoring stack (`gdwallage/inkforge`).
Author personas (`inkforge-authors`), skills (`inkforge-skills`), and per-series story bibles, outlines, and manuscripts (`inkforge-suburban-secrets`, `inkforge-velvet-and-vice`) live in separate **public** companion repositories, while generated `published/` snapshots and runtime state are excluded via `.gitignore`.

## Architecture
- **Private Authoring Studio (`app/studio-api/`)**: Protected by Authentik forward-auth via Caddy. Connects to LiteLLM (`http://litellm:4000/v1`), Postgres (`pgvector`), Redis, `/srv/media` (read-only), and private GitHub sync.
- **Media & Transcription Worker (`app/media-worker/` — `inkforge_worker`)**: Consumes Redis jobs to extract text from ebooks (EPUB/PDF/TXT), extract audio via `ffmpeg` and transcribe audiobooks/video/XXX media with `faster-whisper`, and index embeddings into `pgvector`.
- **Public Reader (`app/public-reader/`)**: Isolated container on `zone_dmz` mounting only `published/:ro`. Serves published books, chapters, 18+ content gates, and EPUB downloads with zero access to private drafts, `kb/`, `/srv/media`, LiteLLM, or GitHub.

## Dependency Manifests
Dependencies are scoped per service container:
- Studio API: [app/studio-api/requirements.txt](app/studio-api/requirements.txt)
- Public Reader: [app/public-reader/requirements.txt](app/public-reader/requirements.txt)
- Media Worker: [app/media-worker/requirements.txt](app/media-worker/requirements.txt)

## AI Skills Included (`.agents/skills/`)
- **Upstream (`scripts/sync-skills.sh`)**: `story-skills`, `Claude-Code-Novel-Writer`, `creative-writing-skills`, `sepia`, `humanizer`, `sloptrim`
- **Custom**: `crime-vice-research`, `intimacy-erotica-craft`, `uk-midlands-realism`
- **Harmonised**: `inkforge-architect`, `inkforge-prose-drafter`, `inkforge-editorial-humaniser`, `inkforge-reader-panel`, `inkforge-world-research`

## Docs & Schema
- [docs/ontology-architecture.md](docs/ontology-architecture.md): Three-layer ontology architecture (Layer 1 world facts, Layer 2 plots/secrets, Shadow Layer RAG).
- [docs/STORY_BIBLE_SCHEMA.md](docs/STORY_BIBLE_SCHEMA.md): Locked Story Bible JSON schema for Ghostwriter, continuity auditing, and visual grounding.

## Runtime Configuration
Copy `.env.example` to `.env` and `.inkforge_schedules.example.json` to `.inkforge_schedules.json` before starting the stack. Both runtime files and live job/cache files are gitignored.

## Tests
Run the standard-library regression suite (sanitizer, continuity/echo/pacing auditors, and publisher helpers):
```bash
python3 -m unittest discover -s tests -v
```

## Deploy
```bash
chmod +x deploy.sh
./deploy.sh
```
