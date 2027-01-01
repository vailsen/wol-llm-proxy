"""OpenAI-compatible text-to-speech server around Qwen3-TTS.

    POST /v1/audio/speech     {"model": "qwen3-tts", "input": "...", "voice": "Ryan",
                               "response_format": "mp3", "speed": 1.0,
                               "instructions": "calm, friendly", "language": "German"}
    GET  /v1/models           the model names this server answers to
    GET  /v1/audio/voices     preset speakers and languages of the loaded model
    GET  /health              200 once the model is loaded (503 while loading)

Built for wol-llm-proxy: the proxy routes `/v1/audio/speech` with a model name
starting `qwen3-tts` here, starts `qwen3-tts.service` over SSH when it is down
and waits for `/health`, and stops the unit after some idle minutes to free
the VRAM. Standalone use works the same way.

Stage directions ([laughing], <sigh>, (lacht), *hustet*) are removed before
speaking: Qwen3-TTS has no inline tags and would read them out as words.

Streaming: the text is cut into sentences; each sentence is synthesised and
sent as soon as it is ready (mp3 through one continuous encoder, wav with an
open-ended header, raw pcm). opus/flac are sent in one piece.

Configuration (environment):
    QWEN3_TTS_MODEL            HF repo id or local path   (Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice)
                               empty = own voices only: just the clone model is
                               loaded (about half the VRAM), no preset speakers
    QWEN3_TTS_HOST / _PORT     bind address               (0.0.0.0 / 8880)
    QWEN3_TTS_DEFAULT_VOICE    speaker if none/unknown    (Ryan)
    QWEN3_TTS_DEFAULT_LANGUAGE "Auto" or e.g. "German"    (Auto)
    QWEN3_TTS_DEFAULT_INSTRUCT style prompt if none given ("")
    QWEN3_TTS_DTYPE            bfloat16 | float16 | float32 (bfloat16)
    QWEN3_TTS_ATTN             sdpa | flash_attention_2 | eager (sdpa)
    QWEN3_TTS_DEVICE           cuda:0
    QWEN3_TTS_MAX_CHARS        longest accepted input     (8000)
    QWEN3_TTS_CLONE_MODEL      model for own voices       (Qwen/Qwen3-TTS-12Hz-1.7B-Base)
    QWEN3_TTS_VOICES_DIR       own voices                 (/var/lib/qwen3-tts/voices)
    QWEN3_TTS_CLONE_MODE       xvector | icl               (xvector)
    QWEN3_TTS_CLONE_TEMPERATURE sampling temperature for own voices (model default 0.9)
    QWEN3_TTS_CLONE_CHUNK_CHARS own voices: merge sentences up to this size (300)
    QWEN3_TTS_TRIM_LEAD_MS     silence before each chunk's speech (40)
    QWEN3_TTS_TRIM_TRAIL_MS    silence after it, the pause between sentences
                               (220); cut or padded to that; -1 = untouched. The model pads each
                               generation with up to ~1 s of silence, which
                               clients playing sentence after sentence turn
                               into long gaps.

Own voices (voice cloning): put `<name>.wav` (5–30 s of clean speech) and
`<name>.txt` (exactly what is said in it) into QWEN3_TTS_VOICES_DIR; request
it with "voice": "<name>". Mode `xvector` (default) uses only the speaker
embedding of the recording: steady voice from call to call. Mode `icl` also
feeds the recording and its transcript to the model: it continues the
recording (pace, tone, loudness), so it needs 10-15 s of free speech and an
exact transcript (record-voice.sh); then 0 of 12 calls drifted per take, with a
long read-out text 5 of 12 did. Without a .txt it is always
`xvector`. Each generation draws the voice anew, so own voices are synthesised
in large pieces (QWEN3_TTS_CLONE_CHUNK_CHARS) instead of sentence by sentence. The clone model is loaded on first use (or at start when the
default voice is an own voice); `instructions` do not apply to own voices.
Only clone voices you have the speaker's consent for.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import struct
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import numpy as np
from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

log = logging.getLogger("qwen3_tts_server")

MODEL_NAMES = ["qwen3-tts", "qwen3-tts-1.7b-customvoice"]
#: OpenAI voice names map to the default voice, so stock clients work.
OPENAI_VOICES = {"alloy", "ash", "ballad", "coral", "echo", "fable", "nova", "onyx",
                 "sage", "shimmer", "verse"}
STREAMING_FORMATS = {"mp3", "wav", "pcm"}
ALL_FORMATS = STREAMING_FORMATS | {"opus", "flac"}
MEDIA_TYPES = {"mp3": "audio/mpeg", "wav": "audio/wav", "pcm": "audio/pcm",
               "opus": "audio/ogg", "flac": "audio/flac"}


# ISO 639-1 codes (as sent by many clients) -> Qwen3-TTS language names.
ISO_LANGUAGES = {"zh": "chinese", "en": "english", "fr": "french", "de": "german", "it": "italian",
                 "ja": "japanese", "ko": "korean", "pt": "portuguese", "ru": "russian", "es": "spanish"}


@dataclass
class Settings:
    model: str = os.environ.get("QWEN3_TTS_MODEL", "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice")
    host: str = os.environ.get("QWEN3_TTS_HOST", "0.0.0.0")
    port: int = int(os.environ.get("QWEN3_TTS_PORT", "8880"))
    default_voice: str = os.environ.get("QWEN3_TTS_DEFAULT_VOICE", "Ryan")
    default_language: str = os.environ.get("QWEN3_TTS_DEFAULT_LANGUAGE", "Auto")
    default_instruct: str = os.environ.get("QWEN3_TTS_DEFAULT_INSTRUCT", "")
    dtype: str = os.environ.get("QWEN3_TTS_DTYPE", "bfloat16")
    attn: str = os.environ.get("QWEN3_TTS_ATTN", "sdpa")
    device: str = os.environ.get("QWEN3_TTS_DEVICE", "cuda:0")
    max_chars: int = int(os.environ.get("QWEN3_TTS_MAX_CHARS", "8000"))
    clone_model: str = os.environ.get("QWEN3_TTS_CLONE_MODEL", "Qwen/Qwen3-TTS-12Hz-1.7B-Base")
    voices_dir: str = os.environ.get("QWEN3_TTS_VOICES_DIR", "/var/lib/qwen3-tts/voices")
    clone_mode: str = os.environ.get("QWEN3_TTS_CLONE_MODE", "xvector").lower()
    clone_temperature: str = os.environ.get("QWEN3_TTS_CLONE_TEMPERATURE", "")
    clone_chunk_chars: int = int(os.environ.get("QWEN3_TTS_CLONE_CHUNK_CHARS", "300"))
    trim_lead_ms: int = int(os.environ.get("QWEN3_TTS_TRIM_LEAD_MS", "40"))
    trim_trail_ms: int = int(os.environ.get("QWEN3_TTS_TRIM_TRAIL_MS", "220"))


class SpeechRequest(BaseModel):
    model: str = "qwen3-tts"
    input: str
    voice: str | None = None
    response_format: str = "mp3"
    speed: float = Field(1.0, ge=0.25, le=4.0)
    instructions: str | None = None
    #: Extensions (not in the OpenAI API).
    language: str | None = None
    stream: bool = True


# ── text ────────────────────────────────────────────────────────────────────

_SENTENCE_END = re.compile(r"(?<=[.!?…;:。！？])\s+|\n+")


_SOUND_WORDS = (r"lach|lächel|kicher|grins|schmunzel|hust|seufz|räusper|flüster|atm|gähn|schnief|stöhn"
                r"|laugh|giggl|chuckl|cough|sigh|gasp|whisper|breath|snort|sniff|yawn|groan|clears? throat")
_TAGS = re.compile(
    r"\[[^\[\]\n]{1,40}\]"                                    # [laughing], [excited]
    r"|</?[A-Za-z][\w -]{0,30}/?>"                               # <laugh>, <sigh/>
    rf"|\((?=[^()\n]{{0,40}}\))[^()\n]*?(?:{_SOUND_WORDS})[^()\n]*\)"   # (lacht), (hustet kurz)
    rf"|(?<![*\w])\*(?=[^*\n]{{1,40}}\*)[^*\n]*?(?:{_SOUND_WORDS})[^*\n]*\*(?![*\w])",  # *lacht*
    re.IGNORECASE)


def strip_tags(text: str) -> str:
    """Remove stage directions the model would read out as words: any short
    [tag] or <tag>, and (…) / *…* only when they name a sound (lacht, hustet,
    laughing, …) — other parentheses are content. Qwen3-TTS has no inline tags."""
    text = _TAGS.sub(" ", text)
    text = re.sub(r"[ \t]+([,.!?;:…])", r"\1", text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def split_sentences(text: str, min_chars: int = 20, max_chars: int = 400) -> list[str]:
    """Cut text into chunks for incremental synthesis: sentence boundaries,
    short pieces merged (a lone "Ja." sounds clipped on its own), very long
    sentences cut at a comma or space."""
    parts = [p.strip() for p in _SENTENCE_END.split(text) if p and p.strip()]
    chunks: list[str] = []
    for p in parts:
        while len(p) > max_chars:
            cut = max(p.rfind(", ", 0, max_chars), p.rfind(" ", 0, max_chars))
            cut = cut if cut > max_chars // 3 else max_chars
            chunks.append(p[:cut + 1].strip())
            p = p[cut + 1:].strip()
        if p:
            if chunks and len(chunks[-1]) < min_chars:
                chunks[-1] = f"{chunks[-1]} {p}"
            else:
                chunks.append(p)
    if len(chunks) > 1 and len(chunks[-1]) < min_chars // 2:
        chunks[-2] = f"{chunks[-2]} {chunks.pop()}"
    return chunks


# ── audio ───────────────────────────────────────────────────────────────────


def to_int16(wav: np.ndarray) -> np.ndarray:
    wav = np.asarray(wav, dtype=np.float32).reshape(-1)
    return (np.clip(wav, -1.0, 1.0) * 32767.0).astype(np.int16)


def wav_header(sample_rate: int, data_bytes: int = 0xFFFFFFFF - 36) -> bytes:
    """RIFF header for 16-bit mono PCM. With the default size the stream is
    open-ended, which browsers and ffmpeg accept for streamed wav."""
    return (b"RIFF" + struct.pack("<I", min(data_bytes + 36, 0xFFFFFFFF)) + b"WAVE"
            + b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, sample_rate, sample_rate * 2, 2, 16)
            + b"data" + struct.pack("<I", min(data_bytes, 0xFFFFFFFF)))


def trim_silence(wav: np.ndarray, sr: int, lead_ms: int = 40, trail_ms: int = 220,
                 threshold_db: float = -40.0) -> np.ndarray:
    """Set the silence at both ends to exactly lead_ms / trail_ms: cut what
    is longer, pad with zeros what is shorter (the model leaves anything from
    0 to ~1 s, sometimes seconds of low hiss). Speech = 10 ms frames whose RMS
    (smoothed over 50 ms) is within threshold_db of the loudest frame and 12 dB
    above the noise floor (10th percentile, capped at -20 dB below the peak);
    only the edges are touched, pauses inside stay."""
    if lead_ms < 0 or trail_ms < 0 or len(wav) == 0:
        return wav
    hop = max(1, sr // 100)
    n = len(wav) // hop
    if n == 0:
        return wav
    rms = np.sqrt(np.mean(np.square(wav[:n * hop].reshape(n, hop), dtype=np.float64), axis=1))
    rms = np.convolve(rms, np.ones(5) / 5, "same")  # 50 ms: hiss flickers, speech holds
    peak = float(rms.max())
    if peak <= 0:
        return wav
    floor = float(np.percentile(rms, 10))            # background noise the model sometimes adds
    threshold = max(peak * 10 ** (threshold_db / 20), min(floor * 4, peak * 0.1))   # +12 dB, at most -20 dB
    loud = np.where(rms >= threshold)[0]
    start = max(0, loud[0] * hop - sr * lead_ms // 1000)
    end = min(len(wav), (loud[-1] + 1) * hop + sr * trail_ms // 1000)
    out = wav[start:end].copy()
    fade = min(len(out), sr // 200)                 # 5 ms fade-out: no click where the cut lands
    if fade and end < len(wav):
        out[-fade:] *= np.linspace(1.0, 0.0, fade, dtype=out.dtype)
    pad_lead = max(0, sr * lead_ms // 1000 - loud[0] * hop)
    pad_trail = max(0, (loud[-1] + 1) * hop + sr * trail_ms // 1000 - len(wav))
    if pad_lead or pad_trail:
        out = np.concatenate([np.zeros(pad_lead, out.dtype), out, np.zeros(pad_trail, out.dtype)])
    return out


def change_speed(wav: np.ndarray, speed: float) -> np.ndarray:
    if abs(speed - 1.0) < 1e-3:
        return wav
    import librosa

    return librosa.effects.time_stretch(np.asarray(wav, dtype=np.float32), rate=speed)


class Mp3Stream:
    """One continuous MP3 encoder across all chunks (gapless, valid stream)."""

    def __init__(self, sample_rate: int, bitrate: int = 128):
        import lameenc

        self.enc = lameenc.Encoder()
        self.enc.set_bit_rate(bitrate)
        self.enc.set_in_sample_rate(sample_rate)
        self.enc.set_channels(1)
        self.enc.set_quality(2)

    def feed(self, pcm16: np.ndarray) -> bytes:
        return bytes(self.enc.encode(pcm16.tobytes()))

    def close(self) -> bytes:
        return bytes(self.enc.flush())


def encode_whole(wav: np.ndarray, sample_rate: int, fmt: str) -> bytes:
    if fmt == "pcm":
        return to_int16(wav).tobytes()
    if fmt == "wav":
        pcm = to_int16(wav).tobytes()
        return wav_header(sample_rate, len(pcm)) + pcm
    if fmt == "mp3":
        enc = Mp3Stream(sample_rate)
        return enc.feed(to_int16(wav)) + enc.close()
    import soundfile as sf

    buf = io.BytesIO()
    if fmt == "opus":
        sf.write(buf, wav, sample_rate, format="OGG", subtype="OPUS")
    elif fmt == "flac":
        sf.write(buf, wav, sample_rate, format="FLAC")
    else:
        raise ValueError(fmt)
    return buf.getvalue()


# ── model ───────────────────────────────────────────────────────────────────


@dataclass
class Engine:
    settings: Settings
    model: object = None
    speakers: list[str] = field(default_factory=list)
    languages: list[str] = field(default_factory=list)
    loaded_at: float | None = None
    error: str = ""
    #: Own voices: name → (reference wav path, transcript or "").
    own_voices: dict[str, tuple[str, str]] = field(default_factory=dict)
    clone: object = None
    _prompts: dict = field(default_factory=dict)
    _stamps: dict = field(default_factory=dict)       # name -> (wav mtime, txt mtime, text)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @staticmethod
    def _local_path(repo: str) -> str:
        """A HF repo id → its downloaded snapshot folder. Loading by id makes
        transformers call the Hub API even when everything is cached, which
        fails offline (the service runs with HF_HUB_OFFLINE=1)."""
        if os.path.isdir(repo):
            return repo
        from huggingface_hub import snapshot_download

        try:
            return snapshot_download(repo, local_files_only=True)
        except Exception:  # noqa: BLE001 — not cached: let from_pretrained download it
            return repo

    def _from_pretrained(self, repo: str):
        import torch
        from qwen_tts import Qwen3TTSModel

        s = self.settings
        return Qwen3TTSModel.from_pretrained(
            self._local_path(repo), device_map=s.device, dtype=getattr(torch, s.dtype), attn_implementation=s.attn)

    def load(self) -> None:
        s = self.settings
        t0 = time.monotonic()
        if s.model:
            self.model = self._from_pretrained(s.model)
            self.speakers = list(self._call("get_supported_speakers") or [])
        else:  # own voices only: the clone model is the one model
            self.model = self.clone = self._from_pretrained(s.clone_model)
            self.speakers = []
        self.languages = list(self._call("get_supported_languages") or [])
        log.info("loaded %s in %.1f s; speakers %s", s.model or s.clone_model, time.monotonic() - t0, self.speakers)
        self.scan_voices()
        default = self.resolve_voice(None)
        self.synthesize("Hallo.", default, self.resolve_language(None), "")  # warm-up (+ clone model if default is own)
        self.loaded_at = time.time()
        log.info("ready (warm-up done) after %.1f s; own voices %s", time.monotonic() - t0, sorted(self.own_voices))

    def scan_voices(self) -> None:
        """Own voices from QWEN3_TTS_VOICES_DIR: <name>.wav (+ <name>.txt)."""
        found: dict[str, tuple[str, str]] = {}
        stamps: dict[str, tuple] = {}
        d = self.settings.voices_dir
        try:
            names = sorted(os.listdir(d))
        except OSError:
            names = []
        for f in names:
            if f.lower().endswith(".wav"):
                name = f[:-4]
                txt = os.path.join(d, name + ".txt")
                text = open(txt, encoding="utf-8").read().strip() if os.path.exists(txt) else ""
                found[name] = (os.path.join(d, f), text)
                stamps[name] = (_mtime(found[name][0]), _mtime(txt), text)
        for name in set(self._prompts) - set(found):
            self._prompts.pop(name, None)
        for name, stamp in stamps.items():
            if self._stamps.get(name) != stamp:
                if name in self._prompts:
                    log.info("voice %s: recording changed — new clone prompt", name)
                self._prompts.pop(name, None)       # new or re-recorded → new prompt
        self.own_voices, self._stamps = found, stamps

    def _own(self, name: str) -> str | None:
        for v in self.own_voices:
            if v.lower() == name.lower():
                return v
        return None

    def _clone_prompt(self, name: str):
        """Clone model (lazy) and the cached prompt for an own voice. Caller holds the lock."""
        if self.clone is None:
            t0 = time.monotonic()
            self.clone = self._from_pretrained(self.settings.clone_model)
            log.info("loaded clone model %s in %.1f s", self.settings.clone_model, time.monotonic() - t0)
        if name not in self._prompts:
            wav, text = self.own_voices[name]
            icl = bool(text) and self.settings.clone_mode == "icl"
            self._prompts[name] = self.clone.create_voice_clone_prompt(
                ref_audio=wav, ref_text=text if icl else None, x_vector_only_mode=not icl)
            log.info("voice %s: clone prompt built (%s)", name, "icl, with transcript" if icl else "speaker embedding")
        return self._prompts[name]

    def _call(self, name):
        fn = getattr(self.model, name, None)
        try:
            return fn() if fn else None
        except Exception:  # noqa: BLE001 — informational only
            return None

    def _speaker(self, name: str) -> str | None:
        for s in self.speakers:
            if s.lower() == name.lower():
                return s
        return None

    def resolve_voice(self, voice: str | None) -> str:
        """Own voices first, then presets — case-insensitive (the model lists
        presets lowercase: "ryan"). OpenAI voice names and unknown ones → default.
        The voices folder is looked at on every request (a few stat calls), so a
        new or re-recorded voice works without a restart."""
        self.scan_voices()
        if voice:
            hit = self._own(voice) or self._speaker(voice)
            if hit:
                return hit
            if voice.lower() not in OPENAI_VOICES and self.speakers:
                log.info("unknown voice %r — using %s", voice, self.settings.default_voice)
        d = self.settings.default_voice
        hit = self._own(d) or self._speaker(d)
        if not hit and not self.settings.model and self.own_voices:
            hit = sorted(self.own_voices)[0]           # own voices only: never a preset
        return hit or d

    def resolve_language(self, language: str | None) -> str:
        lang = language or self.settings.default_language or "Auto"
        lang = ISO_LANGUAGES.get(lang.lower().split("-")[0].split("_")[0], lang)  # "de", "de-DE" -> "german"
        for l in self.languages:
            if l.lower() == lang.lower():
                return l
        return lang

    def synthesize(self, text: str, voice: str, language: str, instruct: str) -> tuple[np.ndarray, int]:
        """One chunk → (float32 waveform, sample rate). Serialised: one GPU job at a time."""
        with self._lock:
            if voice in self.own_voices:
                wavs, sr = self._clone_generate(text, language, voice)
            else:
                kwargs = {"text": text, "language": language, "speaker": voice}
                if instruct:
                    kwargs["instruct"] = instruct
                wavs, sr = self.model.generate_custom_voice(**kwargs)
            _release_gpu_cache()
        return np.asarray(wavs[0], dtype=np.float32).reshape(-1), int(sr)

    def _clone_generate(self, text: str, language: str, voice: str):
        prompt = self._clone_prompt(voice)
        kwargs = {}
        if self.settings.clone_temperature:
            t = float(self.settings.clone_temperature)
            kwargs = {"temperature": t, "subtalker_temperature": t}
        return self.clone.generate_voice_clone(text=text, language=language, voice_clone_prompt=prompt, **kwargs)


def _mtime(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _release_gpu_cache() -> None:
    """Hand memory PyTorch keeps cached between requests back to the GPU, so
    the LLM next to us (Ollama) can use it."""
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:  # noqa: BLE001
        pass


# ── app ─────────────────────────────────────────────────────────────────────


def create_app(settings: Settings | None = None, engine: Engine | None = None, load: bool = True) -> FastAPI:
    settings = settings or Settings()
    engine = engine or Engine(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if load and engine.model is None:
            async def _load():
                try:
                    await asyncio.to_thread(engine.load)
                except Exception as exc:  # stays up and reports it on /health
                    engine.error = f"{type(exc).__name__}: {exc}"
                    log.exception("model load failed")
            app.state.loader = asyncio.create_task(_load())
        yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.engine = engine

    def err(status: int, message: str, typ: str = "invalid_request_error") -> JSONResponse:
        return JSONResponse({"error": {"message": message, "type": typ}}, status_code=status)

    @app.get("/health")
    async def health():
        if engine.model is not None and engine.loaded_at:
            return {"status": "ok", "model": settings.model}
        if engine.error:
            return JSONResponse({"status": "error", "error": engine.error}, status_code=500)
        return JSONResponse({"status": "loading", "model": settings.model}, status_code=503)

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [
            {"id": n, "object": "model", "owned_by": "qwen", "task": "text-to-speech"} for n in MODEL_NAMES]}

    @app.get("/v1/audio/voices")
    async def voices():
        engine.scan_voices()
        return {"voices": engine.speakers, "own_voices": sorted(engine.own_voices), "languages": engine.languages,
                "default_voice": settings.default_voice, "default_language": settings.default_language}

    @app.post("/v1/audio/speech")
    async def speech(req: SpeechRequest):
        if engine.model is None or not engine.loaded_at:
            return JSONResponse({"error": {"message": "model is loading", "type": "unavailable"}},
                                status_code=503, headers={"Retry-After": "10"})
        text = (req.input or "").strip()
        if not text:
            return err(400, "input is empty")
        fmt = (req.response_format or "mp3").lower()
        text = strip_tags(text)
        if not text and fmt in ALL_FORMATS:   # a sentence that was only "[laughing]": a short silence, no error
            return Response(encode_whole(np.zeros(2400, np.float32), 24000, fmt), media_type=MEDIA_TYPES[fmt])
        if len(text) > settings.max_chars:
            return err(400, f"input longer than {settings.max_chars} characters")
        if fmt not in ALL_FORMATS:
            return err(400, f"response_format must be one of {sorted(ALL_FORMATS)}")
        voice = engine.resolve_voice(req.voice)
        language = engine.resolve_language(req.language)
        instruct = req.instructions if req.instructions is not None else settings.default_instruct
        if voice in engine.own_voices:   # one generation = one voice; fewer, larger pieces
            n = settings.clone_chunk_chars
            chunks = split_sentences(text, min_chars=n, max_chars=max(n, 400))
        else:
            chunks = split_sentences(text)
        log.info("speech: %d chars, %d chunk(s), voice %s, language %s, %s%s", len(text), len(chunks),
                 voice, language, fmt, f", instruct {instruct!r}" if instruct else "")

        async def synth(chunk: str) -> tuple[np.ndarray, int]:
            wav, sr = await asyncio.to_thread(engine.synthesize, chunk, voice, language, instruct)
            wav = trim_silence(wav, sr, settings.trim_lead_ms, settings.trim_trail_ms)
            return change_speed(wav, req.speed), sr

        if not req.stream or fmt not in STREAMING_FORMATS or len(chunks) == 1:
            parts, sr = [], 24000
            for c in chunks:
                wav, sr = await synth(c)
                parts.append(wav)
            return Response(encode_whole(np.concatenate(parts), sr, fmt), media_type=MEDIA_TYPES[fmt])

        first, sr = await synth(chunks[0])   # errors surface as a 500 before streaming starts

        async def body():
            mp3 = Mp3Stream(sr) if fmt == "mp3" else None
            if fmt == "wav":
                yield wav_header(sr)
            wav = first
            for i in range(len(chunks)):
                if i > 0:
                    wav, _ = await synth(chunks[i])
                pcm = to_int16(wav)
                yield mp3.feed(pcm) if mp3 else pcm.tobytes()
            if mp3:
                yield mp3.close()

        return StreamingResponse(body(), media_type=MEDIA_TYPES[fmt])

    return app


def main() -> None:
    import uvicorn

    logging.basicConfig(level=os.environ.get("QWEN3_TTS_LOG_LEVEL", "INFO"),
                        format="%(levelname)s %(name)s: %(message)s")
    s = Settings()
    uvicorn.run(create_app(s), host=s.host, port=s.port, access_log=False)


if __name__ == "__main__":
    main()
