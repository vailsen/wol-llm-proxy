# Qwen3-TTS server

An OpenAI-compatible text-to-speech server around
[Qwen3-TTS](https://github.com/QwenLM/Qwen3-TTS) (`Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice`,
Apache-2.0), installed natively with uv + systemd. One file: `qwen3_tts_server.py`.

```
POST /v1/audio/speech   {"model": "qwen3-tts", "input": "Hallo!", "voice": "ryan",
                         "response_format": "mp3", "speed": 1.0,
                         "instructions": "Sprich ruhig und freundlich.", "language": "German"}
GET  /v1/models         GET /v1/audio/voices         GET /health
```

- **Voices:** the model's 9 presets — `aiden`, `dylan`, `eric`, `ono_anna`, `ryan`, `serena`, `sohee`, `uncle_fu`, `vivian` (case-insensitive). OpenAI voice names (`alloy`, …) and unknown names fall back to the default voice.
- **Own voices:** `./record-voice.sh <name>` records 10–15 s of free speech, transcribes it with Whisper (Speaches; you check/edit the text) and installs `<name>.wav` + `.txt` into `/var/lib/qwen3-tts/voices` (private copy in `~/.local/share/qwen3-tts-voices`); use `"voice": "<name>"`. `QWEN3_TTS_CLONE_MODE=icl` continues the recording (pace, tone, loudness) and needs a good one: with a 23 s read-out text and its preset transcript it drifted in 5 of 12 calls, sometimes to a different-sounding speaker; with 10–15 s of free speech and a Whisper transcript (`record-voice.sh`) three takes drifted in 0 of 12 each and spoke ~15 % faster than `xvector`. Default `xvector` (speaker embedding only) is steady with any recording but keeps the model's slower pace. Own voices are synthesised in pieces of ≥300 characters (`QWEN3_TTS_CLONE_CHUNK_CHARS`), because each generation draws the voice anew.
- **VRAM:** presets + own voices = two models, about 9 GB on the GPU. With `QWEN3_TTS_MODEL=` (empty) only the clone model is loaded (about half) and every request uses an own voice; set `QWEN3_TTS_DEFAULT_VOICE` to it. PyTorch's cache is released after each request so a neighbouring LLM gets the memory back.
- **Languages:** Chinese, English, Japanese, Korean, German, French, Russian, Portuguese, Spanish, Italian. A fixed language (`language` field or `QWEN3_TTS_DEFAULT_LANGUAGE`) is faster and steadier than `Auto`.
- **`instructions`** is passed to the model as style prompt (OpenAI's field name). Only the preset voices (CustomVoice model) follow it; the clone model for own voices has no style input.
- **No inline tags:** the open models read `[laughing]`, `(hustet)` etc. out as words (checked with Whisper, also with the `[tag]Text` syntax of third-party guides — that is the Qwen cloud API). The server removes them before speaking: any short `[…]` / `<…>`, and `(…)` / `*…*` when they name a sound (lacht, hustet, laughing, …); other parentheses stay. A request that is only a tag gets 0.1 s of silence.
- **Pauses between sentences:** each generation comes with 0–1 s of silence (sometimes seconds of low hiss) at its ends; clients that fetch sentence by sentence (Open WebUI) played that as ~1 s gaps. The ends are set to 40 ms before / 220 ms after the speech (`QWEN3_TTS_TRIM_LEAD_MS`, `QWEN3_TTS_TRIM_TRAIL_MS`, `-1` = off), detected against the clip's own noise floor.
- **Formats:** `mp3`, `wav`, `pcm` (s16le mono, 24 kHz) are streamed sentence by sentence; `opus`, `flac` come in one piece. `"stream": false` returns everything at once.
- **`/health`** answers 200 only once the model is loaded and warmed up — a caller that starts the unit on demand (wol-llm-proxy) waits for it.

## Measured (RTX 5090, 2026-11-22)

| | |
|---|---|
| VRAM | ~5 GB (bf16, SDPA attention, no flash-attn) |
| Load + warm-up | ~15 s from the local cache (first install: + ~5 min download, 4.5 GB) |
| German, ~10 s of speech | first audio after ~1.4–1.9 s, complete after ~4 s |

## Install

```bash
sudo UV_BIN=$(command -v uv) ./gpu-host/qwen3-tts/install-qwen3-tts.sh
```

Needs an NVIDIA driver with CUDA 12.8+ (Blackwell / RTX 50xx requires the `cu128` PyTorch
build the script installs) and ~10 GB disk. It creates the system user `qwen3tts`, the venv
in `/opt/qwen3-tts/venv`, the model cache in `/var/lib/qwen3-tts/hf`, the settings file
`/etc/qwen3-tts.env` (kept on re-runs) and `qwen3-tts.service`, then runs a real synthesis
as self-test. `REMOVE=1` takes everything away again, but not your own voices. Options: `PROXY_IP` (the only address the firewall lets in), `PORT`, `MODEL`, `TTS_LANGUAGE`, `TORCH_INDEX`, `HF_SEED_DIR` (copy an
existing Hugging Face cache instead of downloading).

The unit is **not enabled at boot**: wol-llm-proxy starts it on the first `/v1/audio/speech`
request with a `qwen3-tts…` model and stops it after `idle_stop_minutes` to free the VRAM.
For standalone use: `systemctl enable --now qwen3-tts`.

## Tests (no GPU)

```bash
pip install fastapi httpx numpy lameenc soundfile librosa pytest
cd gpu-host/qwen3-tts && pytest -q
```
