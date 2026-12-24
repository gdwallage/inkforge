import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import wave
import zipfile
from pathlib import Path
from typing import List, Optional

import httpx
import numpy as np
import psycopg
import redis
from bs4 import BeautifulSoup
from ebooklib import epub
from faster_whisper import WhisperModel
from pgvector.psycopg import register_vector
from pypdf import PdfReader

POSTGRES_HOST = os.getenv("POSTGRES_HOST", "databases_postgres")
POSTGRES_PORT = int(os.getenv("POSTGRES_PORT", "5432"))
POSTGRES_DB = os.getenv("POSTGRES_DB", "inkforge")
POSTGRES_USER = os.getenv("POSTGRES_USER", "postgres")
POSTGRES_PASSWORD = os.getenv("POSTGRES_PASSWORD", "")
REDIS_URL = os.getenv("REDIS_URL", "redis://databases_redis:6379/3")
LITELLM_BASE_URL = os.getenv("LITELLM_BASE_URL", "http://litellm:4000/v1").rstrip("/")
LITELLM_API_KEY = os.getenv("LITELLM_API_KEY", "sk-local-gateway-key")
MEDIA_DIR = Path(os.getenv("MEDIA_DIR", "/srv/media"))
WHISPER_MODEL_NAME = os.getenv("WHISPER_MODEL", "small")
WHISPER_DEVICE = os.getenv("WHISPER_DEVICE", "cpu")
WHISPER_COMPUTE = os.getenv("WHISPER_COMPUTE_TYPE", "int8")
WORKER_MODE = os.getenv("WORKER_MODE", "all").lower().strip()  # all | cpu | transcribe

_whisper_model: Optional[WhisperModel] = None


def get_dsn() -> str:
    return (
        f"host={POSTGRES_HOST} port={POSTGRES_PORT} dbname={POSTGRES_DB} "
        f"user={POSTGRES_USER} password={POSTGRES_PASSWORD} connect_timeout=10"
    )


_DB_ERR_LOCK = threading.Lock()
_CONSECUTIVE_DB_ERRS = 0
_MAX_DB_ERRS_BEFORE_RESTART = int(os.getenv("MAX_DB_ERRS_BEFORE_RESTART", "6"))


def _is_conn_error(exc: Exception) -> bool:
    if isinstance(exc, psycopg.OperationalError):
        return True
    msg = str(exc).lower()
    return any(tok in msg for tok in (
        "name or service not known",
        "connection refused",
        "could not translate host name",
        "server closed the connection",
        "timeout expired",
        "network is unreachable",
    ))


def _record_db_error(exc: Exception) -> None:
    """Exit non-zero after repeated DB/DNS failures so Docker Swarm refreshes the container's overlay DNS/network."""
    global _CONSECUTIVE_DB_ERRS
    if not _is_conn_error(exc):
        return
    with _DB_ERR_LOCK:
        _CONSECUTIVE_DB_ERRS += 1
        cnt = _CONSECUTIVE_DB_ERRS
    if cnt >= _MAX_DB_ERRS_BEFORE_RESTART:
        print(f"[worker] Fatal: {cnt} consecutive DB/DNS errors ({exc}). Exiting for Swarm restart to refresh network DNS.")
        sys.stdout.flush()
        os._exit(1)


def _reset_db_errors() -> None:
    global _CONSECUTIVE_DB_ERRS
    if _CONSECUTIVE_DB_ERRS:
        with _DB_ERR_LOCK:
            _CONSECUTIVE_DB_ERRS = 0


def get_conn():
    try:
        conn = psycopg.connect(get_dsn(), autocommit=True)
        _reset_db_errors()
    except Exception as e:
        _record_db_error(e)
        raise
    try:
        register_vector(conn)
    except Exception:
        pass
    return conn


def get_whisper() -> WhisperModel:
    global _whisper_model
    if _whisper_model is None:
        dev = WHISPER_DEVICE.lower().strip()
        comp = WHISPER_COMPUTE.strip()
        if dev in {"cuda", "auto"}:
            candidates = []
            for c in [comp, "float16", "int8", "float32"]:
                if c and c not in candidates:
                    candidates.append(c)
            for cuda_comp in candidates:
                try:
                    print(f"[worker] Loading faster-whisper model={WHISPER_MODEL_NAME} (cuda/{cuda_comp})...")
                    _whisper_model = WhisperModel(WHISPER_MODEL_NAME, device="cuda", compute_type=cuda_comp)
                    print(f"[worker] ✓ faster-whisper loaded on CUDA ({cuda_comp}).")
                    return _whisper_model
                except Exception as e:
                    print(f"[worker] CUDA {cuda_comp} unsupported ({e})")
            print("[worker] All CUDA compute types failed; falling back to cpu/int8...")
        print(f"[worker] Loading faster-whisper model={WHISPER_MODEL_NAME} (cpu/int8)...")
        _whisper_model = WhisperModel(WHISPER_MODEL_NAME, device="cpu", compute_type="int8")
    return _whisper_model


def extract_book_text(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in {".txt", ".md"}:
        return path.read_text(encoding="utf-8", errors="ignore")
    if ext == ".pdf":
        reader = PdfReader(str(path), strict=False)
        pages_out = []
        for page in (reader.pages or []):
            try:
                t = page.extract_text()
                if t:
                    pages_out.append(t)
            except Exception:
                continue
        txt = "\n\n".join(pages_out).strip()
        return txt
    if ext == ".epub":
        parts = []
        try:
            book = epub.read_epub(str(path))
            for item in book.get_items():
                try:
                    if item.get_type() == 9:  # ITEM_DOCUMENT
                        soup = BeautifulSoup(item.get_content() or b"", "html.parser")
                        parts.append(soup.get_text(separator="\n"))
                except Exception:
                    continue
        except Exception:
            # Fallback for Apple/Calibre EPUBs with missing iTunesMetadata.plist or broken OPF
            with zipfile.ZipFile(str(path), "r") as zf:
                for name in sorted(zf.namelist()):
                    if name.lower().endswith((".xhtml", ".html", ".htm")):
                        try:
                            raw_html = zf.read(name)
                            soup = BeautifulSoup(raw_html, "html.parser")
                            parts.append(soup.get_text(separator="\n"))
                        except Exception:
                            continue
        return "\n\n".join(parts)
    raise ValueError(f"Unsupported book extension: {ext}")


_SRT_TS_RE = re.compile(r"(\d{1,2}:)?(\d{2}):(\d{2})[.,]\d{3}\s*-->")
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _parse_srt_or_vtt(raw: str) -> str:
    """Convert SRT/VTT/ASS subtitle text into clean [MM:SS] lines without markup."""
    lines_out = []
    cur_ts = ""
    last_txt = ""
    for raw_line in raw.splitlines():
        line = raw_line.strip()
        if not line or line.isdigit() or line.upper().startswith(("WEBVTT", "KIND:", "LANGUAGE:", "STYLE", "NOTE")):
            continue
        m = _SRT_TS_RE.search(line)
        if m:
            hrs = int(m.group(1)[:-1]) if m.group(1) else 0
            mins = hrs * 60 + int(m.group(2))
            secs = int(m.group(3))
            cur_ts = f"[{mins:02d}:{secs:02d}] "
            continue
        txt = _HTML_TAG_RE.sub("", line).replace("&nbsp;", " ").strip()
        if not txt or txt.lower() == last_txt.lower():
            continue
        last_txt = txt
        lines_out.append(f"{cur_ts}{txt}")
    return "\n".join(lines_out)


def _probe_duration(path: Path) -> float:
    try:
        p = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
        return float((p.stdout or "0").strip() or 0.0)
    except Exception:
        return 0.0


def _format_srt_ts(sec: float) -> str:
    ms_total = max(0, int(round(sec * 1000)))
    h, rem = divmod(ms_total, 3600000)
    m, rem = divmod(rem, 60000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _write_srt_sidecar(video_path: Path, cues: List[tuple[float, float, str]]) -> None:
    if not cues or video_path.suffix.lower() not in {".mp4", ".mkv", ".avi", ".mov", ".m4v", ".webm", ".ts", ".wmv"}:
        return
    srt_path = video_path.with_suffix(".srt")
    if srt_path.exists():
        return
    try:
        blocks = []
        for idx, (st, en, txt) in enumerate(cues, 1):
            en_safe = max(en, st + 0.2)
            blocks.append(f"{idx}\n{_format_srt_ts(st)} --> {_format_srt_ts(en_safe)}\n{txt}\n")
        srt_path.write_text("\n".join(blocks), encoding="utf-8")
        print(f"[worker] Wrote SRT sidecar: {srt_path.name} ({len(cues)} cues)")
    except Exception as e:
        print(f"[worker] Could not write SRT sidecar {srt_path}: {e}")


def _write_txt_sidecar(audio_path: Path, text: str) -> None:
    if not text.strip() or audio_path.suffix.lower() not in {".mp3", ".m4b", ".m4a", ".flac", ".ogg", ".wav", ".opus", ".aac", ".wma"}:
        return
    txt_path = audio_path.with_suffix(".txt")
    if txt_path.exists():
        return
    try:
        txt_path.write_text(text.strip() + "\n", encoding="utf-8")
        print(f"[worker] Wrote TXT sidecar: {txt_path.name}")
    except Exception as e:
        print(f"[worker] Could not write TXT sidecar {txt_path}: {e}")


def _try_extract_subtitles(path: Path) -> Optional[tuple[str, float]]:
    """Fast-path: read sidecar .srt/.vtt or embedded text subtitle stream without running Whisper."""
    for ext in (".srt", ".en.srt", ".eng.srt", ".en-US.srt", ".en-GB.srt", ".vtt", ".en.vtt", ".eng.vtt", ".en-US.vtt", ".en-GB.vtt"):
        cand = path.with_suffix(ext) if ext.count(".") == 1 else path.parent / f"{path.stem}{ext}"
        if cand.exists():
            parsed = _parse_srt_or_vtt(cand.read_text(encoding="utf-8", errors="ignore"))
            if len(parsed) >= 80:
                print(f"[worker] Subtitle sidecar fast-path ({cand.name}) for {path.name}")
                return parsed, _probe_duration(path)
    try:
        pr = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "s", "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
        codecs = [c.strip().lower() for c in (pr.stdout or "").splitlines() if c.strip()]
        text_codecs = {"subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text"}
        if any(c in text_codecs for c in codecs):
            ex = subprocess.run(
                ["ffmpeg", "-y", "-i", str(path), "-map", "0:s:0", "-f", "srt", "pipe:1"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
            )
            if ex.returncode == 0 and ex.stdout:
                parsed = _parse_srt_or_vtt(ex.stdout)
                if len(parsed) >= 80:
                    srt_path = path.with_suffix(".srt")
                    if not srt_path.exists() and path.suffix.lower() in {".mp4", ".mkv", ".avi", ".mov", ".m4v", ".webm", ".ts", ".wmv"}:
                        try:
                            srt_path.write_text(ex.stdout, encoding="utf-8")
                        except Exception:
                            pass
                    print(f"[worker] Embedded subtitle fast-path for {path.name}")
                    return parsed, _probe_duration(path)
    except Exception:
        pass
    return None


def extract_and_transcribe(path: Path) -> tuple[str, float]:
    sub_hit = _try_extract_subtitles(path)
    if sub_hit is not None:
        return sub_hit
    with tempfile.TemporaryDirectory() as tmpdir:
        wav_path = Path(tmpdir) / "audio.wav"
        # Clean speech bandpass without trimming silence so Whisper timestamps match the exact video timeline
        af_chain = "highpass=f=85,lowpass=f=7800"
        cmd = [
            "ffmpeg", "-y", "-i", str(path),
            "-vn", "-af", af_chain,
            "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1",
            str(wav_path),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)
        if proc.returncode != 0:
            # Fallback to plain extraction with corrupt-frame tolerance & no filter reinit
            cmd_plain = [
                "ffmpeg", "-y", "-err_detect", "ignore_err", "-fflags", "+genpts+discardcorrupt",
                "-i", str(path), "-vn",
                "-af", "aresample=async=1:first_pts=0",
                "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1",
                str(wav_path),
            ]
            proc = subprocess.run(cmd_plain, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)
            if proc.returncode != 0:
                err_tail = proc.stderr[-500:]
                if "does not contain any stream" in err_tail.lower() or "no audio" in err_tail.lower():
                    return "", _probe_duration(path)
                # Final raw fallback without any -af filter graph
                cmd_raw = [
                    "ffmpeg", "-y", "-err_detect", "ignore_err", "-fflags", "+genpts+discardcorrupt",
                    "-i", str(path), "-vn",
                    "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1",
                    str(wav_path),
                ]
                proc2 = subprocess.run(cmd_raw, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)
                if proc2.returncode != 0:
                    raise RuntimeError(f"ffmpeg failed: {proc2.stderr[-500:]}")

        model = get_whisper()
        whisper_lang = os.getenv("WHISPER_LANGUAGE", "en").strip() or None
        whisper_beam_size = int(os.getenv("WHISPER_BEAM_SIZE", "1"))
        lines = []
        srt_cues: List[tuple[float, float, str]] = []
        last_txt = ""
        with wave.open(str(wav_path), "rb") as wf:
            sr = int(wf.getframerate() or 16000)
            total_frames = wf.getnframes()
            duration = total_frames / float(sr)
            chunk_frames = sr * 600  # 10-minute slices (~38 MB peak RAM per slice)
            processed_frames = 0
            while processed_frames < total_frames:
                frames = wf.readframes(chunk_frames)
                if not frames or len(frames) < 2:
                    break
                if len(frames) % 2:
                    frames = frames[:-1]
                audio = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
                offset_sec = processed_frames / float(sr)
                processed_frames += len(audio)
                segments, _info = model.transcribe(
                    audio,
                    language=whisper_lang,
                    beam_size=whisper_beam_size,
                    condition_on_previous_text=False,
                    repetition_penalty=1.15,
                    no_repeat_ngram_size=3,
                    no_speech_threshold=0.75,
                    log_prob_threshold=-1.2,
                    compression_ratio_threshold=2.2,
                    vad_filter=True,
                    vad_parameters={
                        "threshold": 0.28,
                        "min_speech_duration_ms": 200,
                        "min_silence_duration_ms": 600,
                        "speech_pad_ms": 400,
                    },
                )
                for seg in segments:
                    txt = seg.text.strip()
                    if not txt or txt.lower() == last_txt.lower():
                        continue
                    last_txt = txt
                    st = offset_sec + float(seg.start)
                    en = offset_sec + float(seg.end)
                    m1, s1 = divmod(int(st), 60)
                    lines.append(f"[{m1:02d}:{s1:02d}] {txt}")
                    srt_cues.append((st, en, txt))
        _write_srt_sidecar(path, srt_cues)
        out_text = "\n".join(lines)
        _write_txt_sidecar(path, out_text)
        return out_text, float(duration)


def chunk_text(text: str, chunk_size: int = 1200, overlap: int = 180) -> List[str]:
    clean = " ".join(text.split())
    if not clean:
        return []
    chunks = []
    start = 0
    n = len(clean)
    while start < n:
        end = min(start + chunk_size, n)
        chunks.append(clean[start:end])
        if end == n:
            break
        start = max(0, end - overlap)
    return chunks


def embed_chunk(text: str) -> Optional[List[float]]:
    try:
        r = httpx.post(
            f"{LITELLM_BASE_URL}/embeddings",
            headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
            json={"model": "embed", "input": text},
            timeout=25.0,
        )
        r.raise_for_status()
        return r.json()["data"][0]["embedding"]
    except Exception:
        return None


def embed_chunks_batch(texts: List[str], batch_size: int = 24) -> List[Optional[List[float]]]:
    """Batch-embed chunks via LiteLLM for ~10x throughput, falling back per-chunk on error."""
    out: List[Optional[List[float]]] = []
    for i in range(0, len(texts), batch_size):
        batch = texts[i : i + batch_size]
        try:
            r = httpx.post(
                f"{LITELLM_BASE_URL}/embeddings",
                headers={"Authorization": f"Bearer {LITELLM_API_KEY}"},
                json={"model": "embed", "input": batch},
                timeout=60.0,
            )
            r.raise_for_status()
            data = sorted(r.json().get("data", []), key=lambda d: d.get("index", 0))
            if len(data) == len(batch):
                out.extend(d.get("embedding") for d in data)
                continue
        except Exception:
            pass
        for t in batch:
            out.append(embed_chunk(t))
    return out


def recover_interrupted_jobs():
    """On worker boot, return interrupted 'processing' rows owned by this WORKER_MODE back to 'queued'."""
    try:
        types = None
        if WORKER_MODE == "cpu":
            types = ["book"]
        elif WORKER_MODE == "transcribe":
            types = ["audiobook", "video"]
        with get_conn() as conn:
            if types:
                cur = conn.execute(
                    "UPDATE media_items SET status = 'queued', updated_at = NOW() WHERE status = 'processing' AND media_type = ANY(%s) RETURNING id",
                    (types,),
                )
            else:
                cur = conn.execute(
                    "UPDATE media_items SET status = 'queued', updated_at = NOW() WHERE status = 'processing' RETURNING id"
                )
            recovered = cur.fetchall()
            if recovered:
                print(f"[worker] Recovered {len(recovered)} interrupted job(s) back to queued (mode={WORKER_MODE}).")
    except Exception as e:
        print(f"[worker] Recovery check warning: {e}")


def claim_next_job(media_types: Optional[tuple[str, ...]] = None) -> Optional[int]:
    """Durably claim next queued item from Postgres (optionally filtered by media_type)."""
    with psycopg.connect(get_dsn(), autocommit=False) as conn:
        if media_types:
            row = conn.execute(
                """
                SELECT id FROM media_items
                WHERE status = 'queued' AND media_type = ANY(%s)
                ORDER BY id ASC
                LIMIT 1
                FOR UPDATE SKIP LOCKED
                """,
                (list(media_types),),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT id FROM media_items
                WHERE status = 'queued'
                ORDER BY CASE media_type WHEN 'book' THEN 0 ELSE 1 END, id ASC
                LIMIT 1
                FOR UPDATE SKIP LOCKED
                """
            ).fetchone()
        if not row:
            conn.commit()
            return None
        item_id = row[0]
        conn.execute(
            "UPDATE media_items SET status = 'processing', error_message = NULL, updated_at = NOW() WHERE id = %s",
            (item_id,),
        )
        conn.commit()
        return item_id


def backfill_missing_embeddings(batch_size: int = 48) -> int:
    """Fills any NULL embeddings in research_chunks when idle using batched requests."""
    filled = 0
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, content FROM research_chunks WHERE embedding IS NULL ORDER BY id ASC LIMIT %s",
            (batch_size,),
        ).fetchall()
        if not rows:
            return 0
        embs = embed_chunks_batch([c for _, c in rows], batch_size=24)
        for (chunk_id, _), emb in zip(rows, embs):
            if emb is None:
                continue
            conn.execute("UPDATE research_chunks SET embedding = %s WHERE id = %s", (emb, chunk_id))
            filled += 1
    if filled:
        print(f"[worker] Backfilled {filled} missing pgvector embeddings.")
    return filled


def process_job(item_id: int):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT series_id, source_path, media_type FROM media_items WHERE id = %s",
            (item_id,),
        ).fetchone()
        if not row:
            return
        series_id, rel_path, media_type = row

    full_path = (MEDIA_DIR / rel_path).resolve()
    if MEDIA_DIR.resolve() not in full_path.parents or not full_path.exists():
        with get_conn() as conn:
            conn.execute("DELETE FROM media_items WHERE id = %s", (item_id,))
        print(f"[worker] Pruned missing file ({rel_path}) — not treated as error.")
        return

    try:
        duration = 0.0
        if media_type == "book":
            text = extract_book_text(full_path)
        else:
            text, duration = extract_and_transcribe(full_path)

        text = text.replace("\x00", "")
        chunks = chunk_text(text)
        preview = text[:800] if chunks else "[No extractable text / speech]"

        with get_conn() as conn:
            conn.execute("DELETE FROM research_chunks WHERE media_item_id = %s", (item_id,))
            if chunks:
                with conn.cursor() as cur:
                    cur.executemany(
                        """
                        INSERT INTO research_chunks (media_item_id, series_id, chunk_index, content, embedding)
                        VALUES (%s, %s, %s, %s, NULL)
                        """,
                        [(item_id, series_id, idx, ch) for idx, ch in enumerate(chunks)],
                    )
            conn.execute(
                """
                UPDATE media_items
                SET status = 'ready', transcript_preview = %s, full_text = %s,
                    chunk_count = %s, duration_seconds = %s, error_message = NULL, updated_at = NOW()
                WHERE id = %s
                """,
                (preview, text[:200000], len(chunks), duration, item_id),
            )
        print(f"[worker] ✓ Processed item {item_id} ({rel_path}): {len(chunks)} chunks")
    except Exception as e:
        print(f"[worker] ✗ Error on item {item_id}: {e}")
        with get_conn() as conn:
            conn.execute(
                "UPDATE media_items SET status = 'error', error_message = %s, updated_at = NOW() WHERE id = %s",
                (str(e)[:1000], item_id),
            )


def _is_paused(r: redis.Redis) -> bool:
    try:
        return r.get("inkforge:worker_paused") == "1"
    except Exception:
        return False


def _book_worker_loop(worker_idx: int, r: redis.Redis):
    print(f"[worker] Parallel book-extractor #{worker_idx} started.")
    while True:
        try:
            if _is_paused(r):
                time.sleep(3)
                continue
            item_id = claim_next_job(("book",))
            if item_id is not None:
                process_job(item_id)
            else:
                time.sleep(4)
        except Exception as e:
            print(f"[worker] Book worker #{worker_idx} error: {e}")
            time.sleep(5)


def _has_pending_media(media_types: Optional[tuple] = None) -> bool:
    with get_conn() as conn:
        if media_types:
            return bool(conn.execute(
                "SELECT EXISTS(SELECT 1 FROM media_items WHERE status IN ('queued', 'processing') AND media_type = ANY(%s))",
                (list(media_types),),
            ).fetchone()[0])
        return bool(conn.execute(
            "SELECT EXISTS(SELECT 1 FROM media_items WHERE status IN ('queued', 'processing'))"
        ).fetchone()[0])


def _backfill_loop(r: redis.Redis):
    print("[worker] Background pgvector backfill loop started (waits until all transcribing finishes).")
    while True:
        try:
            if _is_paused(r) or _has_pending_media():
                time.sleep(5)
                continue
            filled = backfill_missing_embeddings(batch_size=96)
            time.sleep(0.5 if filled else 5)
        except Exception as e:
            print(f"[worker] Backfill loop error: {e}")
            time.sleep(5)


def main():
    print(f"[worker] InkForge Worker started (mode={WORKER_MODE}).")
    time.sleep(2)
    for attempt in range(1, 7):
        try:
            recover_interrupted_jobs()
            break
        except Exception as e:
            print(f"[worker] Startup recover attempt {attempt}/6 failed: {e}")
            time.sleep(5)
    r = redis.Redis.from_url(REDIS_URL, decode_responses=True)

    if WORKER_MODE in {"all", "cpu"}:
        book_threads = max(1, int(os.getenv("BOOK_WORKER_THREADS", "1")))
        for i in range(1, book_threads + 1):
            threading.Thread(target=_book_worker_loop, args=(i, r), daemon=True).start()
        threading.Thread(target=_backfill_loop, args=(r,), daemon=True).start()

    if WORKER_MODE == "cpu":
        while True:
            time.sleep(30)

    while True:
        try:
            if _is_paused(r):
                time.sleep(3)
                continue
            if _has_pending_media(("book",)):
                time.sleep(3)
                continue

            item_id = claim_next_job(("audiobook",))
            if item_id is None:
                item_id = claim_next_job(("video",))
            if item_id is not None:
                process_job(item_id)
            else:
                time.sleep(4)
        except Exception as e:
            print(f"[worker] Loop error: {e}")
            time.sleep(5)


if __name__ == "__main__":
    main()
