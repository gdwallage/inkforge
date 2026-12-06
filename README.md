# InkForge — Private AI Book Authoring Studio & Public Reader

All stack build materials, AI writing skills, story bibles, outlines, and manuscripts live privately in `gdwallage/inkforge`.

## Architecture
- **Private Authoring Studio (`https://inkforge.wallage.org.uk`)**: Protected by Authentik forward-auth via Caddy. Connects to LiteLLM (`http://litellm:4000/v1`), Postgres (`pgvector`), Redis, `/srv/media` (read-only), and private GitHub sync.
- **Media & Transcription Worker (`inkforge_worker`)**: Consumes Redis jobs to extract text from ebooks (EPUB/PDF/TXT), extract audio via `ffmpeg` and transcribe audiobooks/video/XXX media with `faster-whisper`, and index embeddings into `pgvector`.
- **Public Reader (`https://books.wallage.org.uk`)**: Isolated container on `zone_dmz` mounting only `published/:ro`. Serves published books, chapters, 18+ content gates, and EPUB downloads with zero access to private drafts, `kb/`, `/srv/media`, LiteLLM, or GitHub.

## AI Skills Included (`.agents/skills/`)
- **Upstream (`scripts/sync-skills.sh`)**: `story-skills`, `Claude-Code-Novel-Writer`, `creative-writing-skills`, `sepia`, `humanizer`, `sloptrim`
- **Custom**: `crime-vice-research`, `intimacy-erotica-craft`, `uk-midlands-realism`

## Deploy
```bash
chmod +x deploy.sh
./deploy.sh
```
