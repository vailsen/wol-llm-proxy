"""HTTP behaviour: routing, metadata that never wakes, streaming, headers."""

import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from wol_llm_proxy.app import create_app
from wol_llm_proxy.cache import MetaCache
from wol_llm_proxy.power import PowerManager

from .conftest import make_cfg


class _Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    async def __aiter__(self):
        for c in self.chunks:
            yield c


def streamed(status, chunks, headers=None):
    return httpx.Response(status, headers=headers, stream=_Chunks(chunks))


class Upstreams:
    """Fake upstream servers behind an httpx.MockTransport."""

    def __init__(self):
        self.seen = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        url = str(request.url)
        path = request.url.path
        if path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3.8:27b-mtp-q4_K_M"}]})
        if path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.17"})
        if path == "/v1/models":
            ident = "whisper" if ":8000" in url else "qwen3.8:27b-mtp-q4_K_M"
            return httpx.Response(200, json={"object": "list", "data": [{"id": ident}]})
        if path == "/api/chat":
            lines = [{"message": {"content": "Hal"}}, {"message": {"content": "lo"}, "done": True}]
            return streamed(200, [json.dumps(x).encode() + b"\n" for x in lines],
                            {"content-type": "application/x-ndjson"})
        if path == "/v1/audio/speech":
            return streamed(200, [b"RIFF-", url.encode()])
        body = json.dumps({"echo": path, "body": request.content.decode()}).encode()
        return streamed(200, [body], {"content-type": "application/json"})


@pytest.fixture
def setup(tmp_path, fake):
    def build(**over):
        cfg = make_cfg(tmp_path, **over)
        pm = PowerManager(cfg)
        ups = Upstreams()
        app = create_app(cfg, power=pm, cache=MetaCache(cfg.cache_path), start_watchdog=False,
                         transport=httpx.MockTransport(ups))
        return TestClient(app), pm, ups

    return build


def test_listing_while_asleep_comes_from_cache_and_never_wakes(setup, fake):
    client, pm, ups = setup()
    with client:
        fake.up = [True]
        assert client.get("/api/tags").json()["models"][0]["name"] == "qwen3.8:27b-mtp-q4_K_M"
        assert client.get("/api/version").json() == {"version": "0.40.17"}
        assert client.get("/v1/models").json()["data"] == [   # asleep: nothing in memory
            {"id": "qwen3.8:27b-mtp-q4_K_M", "status": {"value": "unloaded"}},
            {"id": "whisper", "status": {"value": "unloaded"}}]
        before = pm.state()["last_activity"]
        pm._probe = None
        fake.up = [False]
        n = len(ups.seen)
        assert client.get("/api/tags").json()["models"][0]["name"] == "qwen3.8:27b-mtp-q4_K_M"
        assert client.get("/api/version").json() == {"version": "0.40.17"}
        assert len(client.get("/v1/models").json()["data"]) == 2
        assert client.get("/api/ps").json() == {"models": []}
        assert client.get("/proxy/status").json()["host"] == "asleep"
        assert client.get("/").text == "Ollama is running"
    assert fake.packets == [] and len(ups.seen) == n
    assert pm.state()["last_activity"] == before and pm.inflight == 0


def test_a_chat_wakes_the_host_and_streams_through(setup, fake):
    client, pm, ups = setup()
    fake.up = [False, False, True]
    with client:
        r = client.post("/api/chat", json={"model": "qwen3.8:27b-mtp-q4_K_M", "messages": []})
    assert r.status_code == 200
    lines = [json.loads(x) for x in r.text.splitlines()]
    assert lines[-1]["done"] is True
    assert len(fake.packets) == 1
    s = pm.state()
    assert s["wol_active"] and s["idle_profile"] == "default" and pm.inflight == 0
    assert "x-idle-profile" not in ups.seen[-1].headers


def test_background_profile_and_no_wake(setup, fake):
    client, pm, ups = setup()
    with client:
        fake.up = [False]
        r = client.post("/api/generate", json={"model": "m"}, headers={"X-No-Wake": "1"})
        assert r.status_code == 503 and r.headers["retry-after"]
        assert fake.packets == []
        fake.up = [False, True]
        r = client.post("/api/generate", json={"model": "m"}, headers={"X-Idle-Profile": "background"})
        assert r.status_code == 200
    assert pm.state()["idle_profile"] == "background"


def test_wake_timeout_is_a_503_with_retry_after(setup, fake, monkeypatch):
    import itertools

    from wol_llm_proxy import power as power_mod

    client, pm, _ = setup()
    clock = itertools.count(0, 10)
    monkeypatch.setattr(power_mod.time, "monotonic", lambda: next(clock))
    fake.up = [False]
    with client:
        r = client.post("/api/chat", json={"model": "m"})
    assert r.status_code == 503 and r.headers["retry-after"] == "30" and "error" in r.json()
    assert pm.inflight == 0


def test_speech_goes_by_model(setup, fake):
    client, pm, ups = setup()
    fake.up = [True]
    with client:
        r = client.post("/v1/audio/speech", json={"model": "kokoro", "input": "hi"})
        assert r.status_code == 200 and b":8000" in r.content
        r = client.post("/v1/audio/speech", json={"model": "qwen3-tts-0.6b", "input": "hi"})
        assert r.status_code == 503 and "disabled" in r.json()["error"]


def test_pinning_rewrites_or_rejects(setup, fake):
    client, pm, ups = setup(pinning={"mode": "rewrite", "model": "qwen3.8:27b-mtp-q4_K_M"})
    fake.up = [True]
    with client:
        r = client.post("/api/generate", json={"model": "llama3", "prompt": "x"})
        assert json.loads(r.json()["body"])["model"] == "qwen3.8:27b-mtp-q4_K_M"
    client, pm, ups = setup(pinning={"mode": "reject", "model": "qwen3.8:27b-mtp-q4_K_M"})
    with client:
        assert client.post("/v1/chat/completions", json={"model": "llama3"}).status_code == 400
        assert client.post("/v1/chat/completions", json={"model": "qwen3.8:27b-mtp-q4_K_M"}).status_code == 200


def test_proxy_wake_and_shutdown_need_the_token(setup, fake, monkeypatch):
    client, pm, ups = setup()
    with client:
        assert client.post("/proxy/wake").status_code == 401
        assert client.post("/proxy/shutdown", headers={"Authorization": "Bearer nope"}).status_code == 401
        fake.up = [False, True]
        r = client.post("/proxy/wake", headers={"Authorization": "Bearer secret"})
        assert r.json() == {"result": "woken", "woken_by_proxy": True}

        async def in_use():
            return False, "in use"

        monkeypatch.setattr(pm, "ssh_shutdown", in_use)
        r = client.post("/proxy/shutdown", headers={"Authorization": "Bearer secret"})
        assert r.status_code == 409


def test_status_reports_services(setup, fake):
    client, pm, ups = setup()
    fake.up = [True]
    with client:
        s = client.get("/proxy/status").json()
    assert s["host"] == "up" and s["inflight"] == 0
    assert s["services"] == {"ollama": "up", "speaches": "up", "qwen3-tts": "disabled"}
    assert fake.packets == []


def test_status_without_service_checks(setup, fake, monkeypatch):
    client, pm, ups = setup()
    fake.up = [True]

    async def no_check(*a, **k):
        raise AssertionError("health check ran")
    monkeypatch.setattr(pm, "service_healthy", no_check)
    with client:
        s = client.get("/proxy/status?services=false").json()
    assert s["host"] == "up" and s["services"] == {"qwen3-tts": "disabled"}


def _wait_for(cond, timeout=2.0):
    import time
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def _warm_cfg():
    return {"upstreams": {
        "ollama": {"base_url": "http://10.0.0.5:11434", "health_path": "/api/version",
                   "routes": ["/api/chat", "/api/generate", "/v1/chat/completions"]},
        "speaches": {"base_url": "http://10.0.0.5:8000", "health_path": "/health",
                     "routes": ["/v1/audio/transcriptions", "/v1/audio/speech"],
                     "warm_on_request": ["ollama", "qwen3-tts"]},
        "qwen3-tts": {"base_url": "http://10.0.0.5:8880", "health_path": "/health",
                      "routes": ["/v1/audio/speech"], "model_match": ["qwen3-tts*"]},
    }}


def test_transcription_warms_tts_and_loads_the_clients_last_chat_model(setup, fake, monkeypatch):
    client, pm, ups = setup(**_warm_cfg())
    fake.up = [True]
    ensured = []
    real = PowerManager.ensure_service

    async def spy(self, up, **kw):
        ensured.append(up.name)
        return await real(self, up, **kw)

    monkeypatch.setattr(PowerManager, "ensure_service", spy)
    with client:
        client.post("/api/chat", json={"model": "qwen3.8:27b-mtp-q4_K_M", "messages": [],
                                       "options": {"num_ctx": 65536}})
        ups.seen.clear()
        ensured.clear()
        r = client.post("/v1/audio/transcriptions", files={"file": ("a.wav", b"RIFF")}, data={"model": "whisper"})
        assert r.status_code == 200
        loads = lambda: [q for q in ups.seen if q.url.path == "/api/generate"]
        assert _wait_for(lambda: loads() and "qwen3-tts" in ensured)
        assert json.loads(loads()[0].content) == {"model": "qwen3.8:27b-mtp-q4_K_M",
                                                  "options": {"num_ctx": 65536}}
    assert pm.inflight == 0


def test_no_warm_load_without_a_known_chat(setup, fake):
    client, pm, ups = setup(**_warm_cfg())
    fake.up = [True]
    with client:
        client.post("/v1/audio/transcriptions", files={"file": ("a.wav", b"RIFF")}, data={"model": "whisper"})
        _wait_for(lambda: False, timeout=0.2)
        assert not [q for q in ups.seen if q.url.path == "/api/generate"]


def test_warm_on_request_names_must_exist(tmp_path):
    with pytest.raises(ValueError, match="warm_on_request"):
        make_cfg(tmp_path, upstreams={"ollama": {"base_url": "http://x:1", "warm_on_request": ["nope"]}})


# ── VRAM: large-context model vs. voice stack ───────────────────────────


class Gpu(Upstreams):
    """Ollama that remembers what it loaded: /api/show gives the Modelfile
    num_ctx, a chat or generate loads (native: its num_ctx, /v1: the default),
    keep_alive 0 unloads."""

    DEFAULT_CTX = 147456

    def __init__(self):
        super().__init__()
        self.loaded = {}   # model -> num_ctx
        self.events = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        try:
            body = json.loads(request.content) if request.content else {}
        except ValueError:   # multipart audio
            body = {}
        if path == "/api/show":
            return httpx.Response(200, json={"parameters": f"top_k 20\nnum_ctx {self.DEFAULT_CTX}\n"})
        if path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": m, "context_length": c}
                                                        for m, c in self.loaded.items()]})
        if path in ("/api/chat", "/api/generate", "/v1/chat/completions"):
            if body.get("keep_alive") == 0:
                self.loaded.pop(body["model"], None)
                self.events.append(f"unload {body['model']}")
            else:
                native = path.startswith("/api/")
                ctx = (body.get("options") or {}).get("num_ctx") if native else None
                self.loaded = {body["model"]: ctx or self.DEFAULT_CTX}
                self.events.append(f"load {body['model']} {ctx or self.DEFAULT_CTX}")
        return super().__call__(request)


def _vram_cfg():
    c = _warm_cfg()
    c["upstreams"]["qwen3-tts"].update(systemd_unit="qwen3-tts.service", stop_for_ctx_above=65536)
    return c


@pytest.fixture
def vram(tmp_path, fake, monkeypatch):
    cfg = make_cfg(tmp_path, **_vram_cfg())
    pm = PowerManager(cfg)
    gpu = Gpu()
    up = {"ollama": True, "speaches": True, "qwen3-tts": True}

    async def healthy(self, u, timeout=3.0, connect=1.0):
        return up[u.name]

    async def systemctl(self, action, unit):
        name = unit.removesuffix(".service")
        gpu.events.append(f"{action} {name}")
        up[name] = action == "start"
        return True, ""

    monkeypatch.setattr(PowerManager, "service_healthy", healthy)
    monkeypatch.setattr(PowerManager, "ssh_systemctl", systemctl)
    fake.up = [True]
    app = create_app(cfg, power=pm, cache=MetaCache(cfg.cache_path), start_watchdog=False,
                     transport=httpx.MockTransport(gpu))
    return TestClient(app), pm, gpu, up


MODEL = "qwen3.8:27b-mtp-q4_K_M"


def test_a_large_context_chat_stops_the_tts_before_the_model_loads(vram):
    client, pm, gpu, up = vram
    with client:
        r = client.post("/v1/chat/completions", json={"model": MODEL, "messages": []})   # /v1: Modelfile default
        assert r.status_code == 200
    assert gpu.events == ["stop qwen3-tts", f"load {MODEL} 147456"]
    assert pm.state()["service_stopped"]["qwen3-tts"] is True


def test_a_chat_within_the_limit_leaves_the_tts_alone(vram):
    client, pm, gpu, up = vram
    with client:
        client.post("/api/chat", json={"model": MODEL, "messages": [], "options": {"num_ctx": 65536}})
    assert gpu.events == [f"load {MODEL} 65536"]


def test_a_tts_in_use_is_not_stopped(vram):
    client, pm, gpu, up = vram
    pm.inflight_by["qwen3-tts"] = 1
    with client:
        client.post("/api/chat", json={"model": MODEL, "messages": []})
    assert "stop qwen3-tts" not in gpu.events


def test_speech_unloads_a_large_context_model_before_the_tts_starts(vram):
    client, pm, gpu, up = vram
    gpu.loaded = {MODEL: 147456}
    up["qwen3-tts"] = False
    with client:
        r = client.post("/v1/audio/speech", json={"model": "qwen3-tts", "input": "Hallo"})
        assert r.status_code == 200
    assert gpu.events == [f"unload {MODEL}", "start qwen3-tts"]


def test_speech_starts_the_tts_at_once_while_a_small_model_answers(vram):
    client, pm, gpu, up = vram
    gpu.loaded = {MODEL: 65536}
    up["qwen3-tts"] = False
    pm.inflight_by["ollama"] = 1          # the answer is still streaming
    t0 = time.monotonic()
    with client:
        r = client.post("/v1/audio/speech", json={"model": "qwen3-tts", "input": "Hallo"})
        assert r.status_code == 200
    assert time.monotonic() - t0 < 1
    assert gpu.events == ["start qwen3-tts"]


def test_a_voice_message_reloads_the_clients_model_small_then_starts_the_tts(vram):
    client, pm, gpu, up = vram
    with client:
        client.post("/api/chat", json={"model": MODEL, "messages": [], "options": {"num_ctx": 65536}})
        gpu.loaded = {MODEL: 147456}          # meanwhile another client loaded it large
        up["qwen3-tts"] = False
        gpu.events.clear()
        client.post("/v1/audio/transcriptions", files={"file": ("a.wav", b"RIFF")}, data={"model": "whisper"})
        assert _wait_for(lambda: "start qwen3-tts" in gpu.events)
    # the small reload replaced the large one: nothing left to unload
    assert gpu.events == [f"load {MODEL} 65536", "start qwen3-tts"]


def test_an_upstream_with_its_own_port_gets_every_path_there(setup, fake):
    # TestClient's requests arrive on port 80: docling listens there.
    client, pm, ups = setup(upstreams={
        "ollama": {"base_url": "http://10.0.0.5:11434", "health_path": "/api/version",
                   "routes": ["/api/chat"], "systemd_unit": "ollama.service"},
        "docling": {"base_url": "http://10.0.0.5:5001", "health_path": "/health",
                    "systemd_unit": "docling.service", "list_models": False,
                    "listen_port": 80, "quiet_paths": ["/health"]},
    })
    with client:
        fake.up = [False]
        n = len(ups.seen)
        r = client.get("/health")
        assert r.status_code == 503 and r.json()["host"] == "asleep"
        assert fake.packets == [] and len(ups.seen) == n and pm.inflight == 0
        fake.up = [False, True]
        r = client.post("/v1/convert/file", content=b"pdf")
        assert r.status_code == 200 and r.json()["echo"] == "/v1/convert/file"
        assert any(":5001/v1/convert/file" in str(q.url) for q in ups.seen)
        assert len(fake.packets) == 1 and pm.inflight == 0
        n = len(fake.packets)
        r = client.get("/health")
        assert r.status_code == 200 and len(fake.packets) == n


def test_listen_ports_must_be_unique(tmp_path):
    import pytest as _pytest
    from .conftest import make_cfg as _mk
    with _pytest.raises(ValueError):
        _mk(tmp_path, upstreams={
            "ollama": {"base_url": "http://a:1", "routes": [], "listen_port": 11434}})
