"""The services the proxy knows: how to reach them, what they answer, and how
they share the graphics card. Adding one in the web UI starts from here."""

from __future__ import annotations

OPENAI_CHAT = ["/v1/chat/completions", "/v1/completions", "/v1/messages", "/v1/responses"]

#: name -> title, text, port, and the upstream's settings without host and base_url
PRESETS: dict[str, dict] = {
    "ollama": {
        "title": "Ollama", "text": "Chat and embeddings", "port": 11434,
        "settings": {"kind": "ollama", "health_path": "/api/version", "systemd_unit": "ollama.service",
                     "routes": ["/api/chat", "/api/generate", "/api/embed", "/api/embeddings", "/v1/chat/completions",
                                "/v1/completions", "/v1/embeddings", "/v1/messages", "/v1/responses", "/api/pull",
                                "/api/delete", "/api/create", "/api/copy", "/api/push"]}},
    "basalt": {
        "title": "Basalt", "text": "Large models on RTX 50 cards, takes turns with Ollama", "port": 8090, "needs_key": True,
        "settings": {"health_path": "/health", "systemd_unit": "basalt.service", "routes": OPENAI_CHAT,
                     "release": "POST /sleep", "acquire": "POST /wake"},
        "shares_gpu_with": ["ollama", "strata"]},
    "strata": {
        "title": "Strata", "text": "One large model, takes turns with Ollama", "port": 8080, "needs_key": True,
        "settings": {"health_path": "/health", "systemd_unit": "strata.service", "routes": OPENAI_CHAT,
                     "release": "POST /unload?wait=1"},
        "shares_gpu_with": ["ollama", "basalt"]},
    "speaches": {
        "title": "Speaches", "text": "Speech to text", "port": 8000,
        "settings": {"health_path": "/health", "systemd_unit": "speaches.service",
                     "routes": ["/v1/audio/transcriptions", "/v1/audio/translations", "/v1/audio/speech"]}},
    "qwen3-tts": {
        "title": "Qwen3-TTS", "text": "Text to speech, with your own voices", "port": 8880,
        "settings": {"health_path": "/health", "systemd_unit": "qwen3-tts.service", "routes": ["/v1/audio/speech"],
                     "model_match": ["qwen3-tts*"], "idle_stop_minutes": 10, "stop_for_ctx_above": 65536}},
    "docling": {
        "title": "Docling", "text": "docling-serve: reads PDFs and Office files, with OCR", "port": 5001,
        "settings": {"health_path": "/health", "systemd_unit": "docling.service", "listen_port": 5001,
                     "quiet_paths": ["/health"], "list_models": False}},
}


def preset_of(name: str) -> str | None:
    """`ollama-attic` is an `ollama`."""
    return next((p for p in PRESETS if name == p or name.startswith(p + "-")), None)
