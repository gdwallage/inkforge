import copy
import gc
import io
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Dict, Optional

import numpy as np
import torch
from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel
from scipy.io import wavfile
from vibevoice.modular.modeling_vibevoice_streaming_inference import (
    VibeVoiceStreamingForConditionalGenerationInference,
)
from vibevoice.processor.vibevoice_streaming_processor import VibeVoiceStreamingProcessor

MODEL_PATH = os.getenv("VIBEVOICE_MODEL", "microsoft/VibeVoice-Realtime-0.5B")
VOICES_DIR = Path(os.getenv("VIBEVOICE_VOICES_DIR", "/opt/vibevoice/demo/voices/streaming_model"))
CFG_SCALE = float(os.getenv("VIBEVOICE_CFG_SCALE", "1.5"))
DDPM_STEPS = int(os.getenv("VIBEVOICE_DDPM_STEPS", "5"))
IDLE_UNLOAD_SECONDS = int(os.getenv("VIBEVOICE_IDLE_UNLOAD_SECONDS", "300"))

app = FastAPI(title="InkForge VibeVoice TTS", docs_url=None, redoc_url=None, openapi_url=None)

_ENV_DEVICE = os.getenv("VIBEVOICE_DEVICE", "auto").strip().lower()
_DEVICE = "cuda" if (_ENV_DEVICE in {"auto", "cuda"} and torch.cuda.is_available()) else "cpu"
_DTYPE = (torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16) if _DEVICE == "cuda" else torch.float32
_model_lock = threading.Lock()
_processor: Optional[VibeVoiceStreamingProcessor] = None
_model: Optional[VibeVoiceStreamingForConditionalGenerationInference] = None
_voice_cache: Dict[str, object] = {}
_load_error: str = ""
_loading: bool = False
_last_used_at: float = 0.0


_VOICES_CACHE: Dict[str, object] = {"mtime_ns": -1, "data": {}}


def _discover_voices() -> Dict[str, Path]:
    if not VOICES_DIR.exists():
        return {}
    mtime_ns = VOICES_DIR.stat().st_mtime_ns
    if _VOICES_CACHE["mtime_ns"] == mtime_ns and _VOICES_CACHE["data"]:
        return _VOICES_CACHE["data"]  # type: ignore[return-value]
    out: Dict[str, Path] = {}
    for p in sorted(VOICES_DIR.glob("*.pt")):
        stem = p.stem
        short = stem.split("_")[0].split("-")[-1].lower()
        out[short] = p
        out[stem.lower()] = p
    _VOICES_CACHE["mtime_ns"] = mtime_ns
    _VOICES_CACHE["data"] = out
    return out


def _ensure_loaded():
    global _processor, _model, _load_error, _loading, _DEVICE, _DTYPE
    if _model is not None and _processor is not None:
        return
    with _model_lock:
        if _model is not None and _processor is not None:
            return
        _loading = True
        try:
            _processor = VibeVoiceStreamingProcessor.from_pretrained(MODEL_PATH)
            try:
                _model = VibeVoiceStreamingForConditionalGenerationInference.from_pretrained(
                    MODEL_PATH,
                    torch_dtype=_DTYPE,
                    device_map=_DEVICE,
                    attn_implementation="sdpa",
                )
            except Exception as gpu_err:
                if _DEVICE == "cuda" and "out of memory" in str(gpu_err).lower():
                    torch.cuda.empty_cache()
                    _DEVICE = "cpu"
                    _DTYPE = torch.float32
                    _model = VibeVoiceStreamingForConditionalGenerationInference.from_pretrained(
                        MODEL_PATH,
                        torch_dtype=_DTYPE,
                        device_map=_DEVICE,
                        attn_implementation="sdpa",
                    )
                else:
                    raise
            _model.eval()
            _model.set_ddpm_inference_steps(num_steps=DDPM_STEPS)
            _load_error = ""
        except Exception as e:
            _load_error = str(e)
            raise
        finally:
            _loading = False


def _unload_model():
    global _processor, _model, _clone_model, _clone_processor
    with _model_lock:
        if _model is None and _processor is None and _clone_model is None and _clone_processor is None:
            return False
        _model = None
        _processor = None
        _clone_model = None
        _clone_processor = None
        _voice_cache.clear()
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        print("Unloaded idle VibeVoice model(s) from memory", flush=True)
        return True


def _idle_reaper_loop():
    while True:
        time.sleep(30)
        if IDLE_UNLOAD_SECONDS > 0 and (_model is not None or _clone_model is not None) and _last_used_at > 0:
            if (time.monotonic() - _last_used_at) >= IDLE_UNLOAD_SECONDS:
                _unload_model()


@app.on_event("startup")
def _start_idle_reaper():
    # Lazy-load on first /v1/audio/speech request; only run the idle reaper on startup.
    threading.Thread(target=_idle_reaper_loop, daemon=True).start()


@app.post("/unload")
def unload_now():
    unloaded = _unload_model()
    return {"ok": True, "unloaded": unloaded, "loaded": _model is not None}


@app.get("/health")
def health():
    voices = sorted({k for k in _discover_voices().keys() if "-" not in k})
    return {
        "status": "ok",
        "engine": "vibevoice",
        "device": _DEVICE,
        "model": MODEL_PATH,
        "loaded": _model is not None,
        "loading": _loading,
        "idle_unload_seconds": IDLE_UNLOAD_SECONDS,
        "error": _load_error,
        "voices": voices,
    }


@app.get("/v1/voices")
def list_voices():
    voices = sorted({k for k in _discover_voices().keys() if "-" not in k})
    return {"voices": voices}


class SpeechReq(BaseModel):
    model: str = "vibevoice"
    input: str
    voice: str = "emma"
    response_format: str = "mp3"
    speed: float = 1.0
    reference_wav_b64: str = ""


_clone_model = None
_clone_processor = None
_clone_error: str | None = None


def _ensure_clone_loaded():
    global _clone_model, _clone_processor, _clone_error
    if _clone_model is not None and _clone_processor is not None:
        return
    import os
    clone_model_id = os.getenv("VIBEVOICE_CLONE_MODEL", "microsoft/VibeVoice-1.5B")
    with _model_lock:
        if _clone_model is not None and _clone_processor is not None:
            return
        try:
            from vibevoice.modular.modeling_vibevoice_inference import VibeVoiceForConditionalGenerationInference
            from vibevoice.processor.vibevoice_processor import VibeVoiceProcessor
            _clone_processor = VibeVoiceProcessor.from_pretrained(clone_model_id)
            dtype = torch.bfloat16 if _DEVICE == "cuda" else torch.float32
            try:
                _clone_model = VibeVoiceForConditionalGenerationInference.from_pretrained(
                    clone_model_id,
                    torch_dtype=dtype,
                    device_map=_DEVICE,
                    attn_implementation="sdpa",
                )
            except Exception:
                _clone_model = VibeVoiceForConditionalGenerationInference.from_pretrained(
                    clone_model_id,
                    torch_dtype=dtype,
                    device_map=_DEVICE,
                )
            _clone_model.eval()
            _clone_model.set_ddpm_inference_steps(num_steps=10)
            _clone_error = None
        except Exception as exc:
            _clone_error = str(exc)
            raise HTTPException(500, f"Failed to load VibeVoice clone model ({clone_model_id}): {exc}")


@app.post("/v1/audio/speech")
def synthesize(req: SpeechReq):
    text = (req.input or "").strip()
    if not text:
        raise HTTPException(400, "Empty input text")
    global _last_used_at
    _last_used_at = time.monotonic()

    clean_script = text.replace("’", "'").replace("“", '"').replace("”", '"')

    if req.reference_wav_b64:
        import base64
        import tempfile
        from pathlib import Path
        _ensure_clone_loaded()
        _last_used_at = time.monotonic()
        try:
            ref_bytes = base64.b64decode(req.reference_wav_b64)
        except Exception as exc:
            raise HTTPException(400, f"Invalid reference_wav_b64: {exc}")
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
            tf.write(ref_bytes)
            ref_path = tf.name
        try:
            formatted_text = f"Speaker 1: {clean_script}"
            with _model_lock:
                inputs = _clone_processor(
                    text=[formatted_text],
                    voice_samples=[[ref_path]],
                    padding=True,
                    return_tensors="pt",
                    return_attention_mask=True,
                )
                inputs = {k: (v.to(_DEVICE) if isinstance(v, torch.Tensor) else v) for k, v in inputs.items()}
                outputs = _clone_model.generate(
                    **inputs,
                    max_new_tokens=None,
                    cfg_scale=CFG_SCALE,
                    tokenizer=_clone_processor.tokenizer,
                    generation_config={"do_sample": False},
                    verbose=False,
                    is_prefill=True,
                )
        finally:
            try:
                Path(ref_path).unlink(missing_ok=True)
            except Exception:
                pass
    else:
        _ensure_loaded()
        _last_used_at = time.monotonic()

        voices = _discover_voices()
        v_key = (req.voice or "emma").lower().replace("vv_", "").strip()
        v_path = voices.get(v_key) or voices.get("emma") or next(iter(voices.values()), None)
        if not v_path or not v_path.exists():
            raise HTTPException(404, f"Voice preset not found: {req.voice}")

        cache_key = str(v_path)
        with _model_lock:
            if cache_key not in _voice_cache:
                _voice_cache[cache_key] = torch.load(v_path, map_location=_DEVICE, weights_only=False)
            cached_prompt = _voice_cache[cache_key]

            inputs = _processor.process_input_with_cached_prompt(
                text=clean_script,
                cached_prompt=cached_prompt,
                padding=True,
                return_tensors="pt",
                return_attention_mask=True,
            )
            inputs = {k: (v.to(_DEVICE) if isinstance(v, torch.Tensor) else v) for k, v in inputs.items()}
            outputs = _model.generate(
                **inputs,
                max_new_tokens=None,
                cfg_scale=CFG_SCALE,
                tokenizer=_processor.tokenizer,
                generation_config={"do_sample": False},
                verbose=False,
                all_prefilled_outputs=copy.deepcopy(cached_prompt),
            )

    if not outputs.speech_outputs or outputs.speech_outputs[0] is None:
        raise HTTPException(500, "VibeVoice produced no audio output")

    wav_tensor = outputs.speech_outputs[0].detach().cpu().float().squeeze()
    wav_np = np.clip(wav_tensor.numpy(), -1.0, 1.0)
    pcm16 = (wav_np * 32767.0).astype(np.int16)

    wav_buf = io.BytesIO()
    wavfile.write(wav_buf, 24000, pcm16)
    wav_bytes = wav_buf.getvalue()

    if req.response_format.lower() == "wav":
        return Response(content=wav_bytes, media_type="audio/wav")

    proc = subprocess.run(
        ["ffmpeg", "-y", "-f", "wav", "-i", "pipe:0", "-c:a", "libmp3lame", "-b:a", "128k", "-f", "mp3", "pipe:1"],
        input=wav_bytes,
        capture_output=True,
        timeout=60,
    )
    if proc.returncode != 0:
        raise HTTPException(500, f"ffmpeg MP3 encode failed: {proc.stderr.decode('utf-8', 'ignore')[-300:]}")
    return Response(content=proc.stdout, media_type="audio/mpeg")
