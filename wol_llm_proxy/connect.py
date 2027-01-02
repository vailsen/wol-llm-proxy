"""What to type into a client: addresses, and the endpoints with an example."""

from __future__ import annotations

from .config import Config
from .presets import preset_of

#: method, path, title, what it does, wakes a host, example body
CATALOGUE = [
    ("OpenAI", "POST", "/v1/chat/completions", "Chat", "Chat with any model, with or without streaming.", True,
     {"model": "MODEL", "messages": [{"role": "user", "content": "Hello"}]}),
    ("OpenAI", "POST", "/v1/responses", "Responses", "OpenAI's newer API, used by Codex.", True,
     {"model": "MODEL", "input": "Hello"}),
    ("OpenAI", "POST", "/v1/completions", "Text completion", "Continues a plain text.", True,
     {"model": "MODEL", "prompt": "Once upon a time"}),
    ("OpenAI", "POST", "/v1/embeddings", "Embeddings", "Turns text into vectors for search.", True,
     {"model": "MODEL", "input": "Hello"}),
    ("OpenAI", "GET", "/v1/models", "Models", "All models of all hosts, and which are in memory.", False, None),
    ("Anthropic", "POST", "/v1/messages", "Messages", "Anthropic's chat API, used by Claude Code.", True,
     {"model": "MODEL", "max_tokens": 200, "messages": [{"role": "user", "content": "Hello"}]}),
    ("Ollama", "POST", "/api/chat", "Chat", "Ollama's own chat API, with options such as num_ctx.", True,
     {"model": "MODEL", "messages": [{"role": "user", "content": "Hello"}]}),
    ("Ollama", "POST", "/api/generate", "Generate", "Answers one prompt.", True, {"model": "MODEL", "prompt": "Hello"}),
    ("Ollama", "POST", "/api/embed", "Embeddings", "Turns text into vectors for search.", True,
     {"model": "MODEL", "input": "Hello"}),
    ("Ollama", "GET", "/api/tags", "Models", "All Ollama models of all hosts.", False, None),
    ("Ollama", "GET", "/api/ps", "In memory", "The Ollama models loaded right now.", False, None),
    ("Ollama", "POST", "/api/show", "Model details", "Parameters and context size of a model.", False,
     {"model": "MODEL"}),
    ("Speech", "POST", "/v1/audio/transcriptions", "Speech to text", "Send an audio file as a form field.", True, None),
    ("Speech", "POST", "/v1/audio/speech", "Text to speech", "Returns audio.", True,
     {"model": "MODEL", "input": "Hello", "voice": "ryan"}),
    ("Proxy", "GET", "/proxy/status", "Status", "Is a host asleep, waking or up. Needs no token.", False, None),
    ("Proxy", "POST", "/proxy/shutdown", "Shut down", "Shuts down every host that allows it in its settings. Answers "
     "409 while somebody is using the PC; {\"force\": true} does it anyway.", False, {"by": "my dashboard"}),
    ("Proxy", "POST", "/proxy/wake", "Wake", "Wakes the preferred host. mode manual: it stays on; hours: for that long. "
     "An empty body: it sleeps again when unused.", True, {"mode": "manual", "hours": 3}),
    ("Proxy", "PUT", "/proxy/timer", "Timer", "Shuts the host down in so many hours. DELETE cancels it.", False,
     {"hours": 2}),
    ("Proxy", "PUT", "/proxy/hold/my-job", "Hold", "Keeps the host on for a job with a name of your choice, for at most "
     "24 hours. DELETE ends it.", False, {"hours": 6, "why": "training"}),
    ("Proxy", "GET", "/proxy/events", "Events", "When the host was woken and shut down, by whom and why.", False, None),
]
#: docling-serve on its own port. Only the common ones: the port passes every
#: path of docling-serve through.
DOCLING = [
    ("POST", "/v1/convert/file", "Send a PDF or Office file, get Markdown, HTML or JSON.", True,
     ["-F files=@document.pdf", "-F to_formats=md"]),
    ("POST", "/v1/convert/source", "The same for a file on the web. Works only if docling may reach the internet.", True,
     {"sources": [{"kind": "http", "url": "https://example.com/document.pdf"}], "options": {"to_formats": ["md"]}}),
    ("POST", "/v1/convert/file/async", "For long files: answers at once with a task_id.", True,
     ["-F files=@document.pdf", "-F to_formats=md"]),
    ("GET", "/v1/status/poll/{task_id}", "Is the task done?", True, None),
    ("GET", "/v1/result/{task_id}", "The result of a task.", True, None),
    ("GET", "/docs", "docling-serve's own documentation with every endpoint and option.", True, None),
    ("GET", "/health", "Is it running? Needs no key.", False, None),
]
#: Answered by the proxy itself when an engine of that kind exists.
LISTS = {"/v1/models": None, "/api/tags": "ollama", "/api/ps": "ollama", "/api/show": "ollama"}


def describe(cfg: Config, hostname: str) -> dict:
    """`hostname`: how the browser reached the web UI, so it works for others too."""
    host = f"[{hostname}]" if ":" in hostname else hostname
    base = f"http://{host}:{cfg.listen_port}"
    ups = [u for u in cfg.upstreams.values() if u.enabled]

    def served_by(path: str) -> list[str]:
        if path in LISTS:
            return [u.name for u in ups if LISTS[path] in (None, u.kind) and (path != "/v1/models" or u.list_models)]
        return [u.name for u in ups if path in u.routes]

    return {
        "addresses": [
            {"for": "OpenAI-compatible programs", "url": base + "/v1"},
            {"for": "Ollama programs", "url": base},
            {"for": "Anthropic-compatible programs", "url": base},
            *({"for": u.name, "url": f"http://{host}:{u.listen_port}"} for u in ups if u.listen_port),
        ],
        "hosts": list(cfg.hosts),
        "obey_shutdown": [n for n, h in cfg.hosts.items() if h.remote_shutdown],
        "require_api_key": cfg.access.require_api_key,
        "endpoints": [
            {"group": g, "method": m, "path": p, "title": t, "text": d, "wakes": w, "example": x,
             "services": served_by(p), "available": g == "Proxy" or bool(served_by(p)), "base": base}
            for g, m, p, t, d, w, x in CATALOGUE] + [
            {"group": "Documents", "method": m, "path": p, "title": p, "text": d, "wakes": w and p not in u.quiet_paths,
             "example": x, "services": [u.name], "available": True, "base": f"http://{host}:{u.listen_port}"}
            for u in ups if u.listen_port and preset_of(u.name) == "docling" for m, p, d, w, x in DOCLING],
    }
