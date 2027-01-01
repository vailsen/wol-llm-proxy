"""Two engines that each fill the whole card (Ollama and e.g. Basalt) take turns."""

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from wol_llm_proxy.app import create_app
from wol_llm_proxy.cache import MetaCache
from wol_llm_proxy.power import PowerManager

from .conftest import make_cfg
from .test_app import streamed

MODEL = "qwen3.8:27b-mtp-q4_K_M"
BIG = "basalt-flash-next"


class Card:
    """Ollama (port 11434) and Basalt (port 8090) on one GPU. Records what
    each was asked to do and what credentials reached it."""

    def __init__(self):
        self.ollama_loaded = {MODEL}
        self.basalt_asleep = False
        self.sleep_status = 200
        self.events = []
        self.auth = []
        self.ollama_auth = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        r = self.answer(request)
        return streamed(r.status_code, [r.content], {"content-type": "application/json"})

    def answer(self, request: httpx.Request) -> httpx.Response:
        path, port = request.url.path, request.url.port
        body = json.loads(request.content) if request.content else {}
        if port == 8090:
            self.auth.append((path, request.headers.get("authorization"), request.headers.get("x-api-key")))
            if path == "/v1/models":
                return httpx.Response(200, json={"object": "list", "data": [{"id": BIG}]})
            if path == "/sleep":
                self.events.append("basalt sleep")
                self.basalt_asleep = self.sleep_status == 200
                return httpx.Response(self.sleep_status, json={"status": "asleep"})
            if path == "/wake":
                self.events.append("basalt wake")
                self.basalt_asleep = False
                return httpx.Response(200, json={"status": "awake"})
            if self.basalt_asleep:
                return httpx.Response(503, json={"error": "asleep"})
            self.events.append(f"basalt {path}")
            return httpx.Response(200, json={"ok": True})
        self.ollama_auth.append(request.headers.get("authorization"))
        if path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": m} for m in sorted(self.ollama_loaded)]})
        if path == "/v1/models":
            return httpx.Response(200, json={"object": "list", "data": [{"id": MODEL}]})
        if path in ("/api/chat", "/api/generate", "/v1/chat/completions"):
            if body.get("keep_alive") == 0:
                self.ollama_loaded.discard(body["model"])
                self.events.append(f"unload {body['model']}")
            else:
                self.ollama_loaded.add(body["model"])
                self.events.append(f"ollama {body['model']}")
        return httpx.Response(200, json={"ok": True})


def _cfg(**basalt):
    return {
        "power": {"service_start_timeout_s": 0.2},
        "upstreams": {
            "ollama": {"base_url": "http://10.0.0.5:11434", "health_path": "/api/version",
                       "routes": ["/api/chat", "/api/generate", "/v1/chat/completions", "/api/pull"],
                       "systemd_unit": "ollama.service"},
            "basalt": {"base_url": "http://10.0.0.5:8090", "health_path": "/health",
                       "routes": ["/v1/chat/completions", "/v1/messages"], "model_match": ["basalt-*"],
                       "systemd_unit": "basalt.service", "exclusive_with": ["ollama"],
                       "release": "POST /sleep", "acquire": "POST /wake", "api_key": "k3y", **basalt},
        },
    }


@pytest.fixture
def card(tmp_path, fake, monkeypatch):
    def build(**basalt):
        cfg = make_cfg(tmp_path, **_cfg(**basalt))
        pm = PowerManager(cfg)
        gpu = Card()
        up = {"ollama": True, "basalt": True}

        async def healthy(self, u, timeout=3.0):
            return up.get(u.name, True)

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

    return build


def chat(client, model, path="/v1/chat/completions", **headers):
    return client.post(path, json={"model": model, "messages": []}, headers=headers)


def test_the_big_engine_gets_the_card_after_ollama_unloads(card):
    client, pm, gpu, up = card()
    with client:
        assert chat(client, BIG).status_code == 200
        assert client.get("/proxy/status").json()["gpu_holder"] == "basalt"
    assert gpu.events == [f"unload {MODEL}", "basalt wake", "basalt /v1/chat/completions"]


def test_they_take_turns_and_the_engine_is_woken_only_after_a_sleep(card):
    client, pm, gpu, up = card()
    with client:
        chat(client, BIG)
        chat(client, BIG)                      # holds the card already: nothing to do
        chat(client, MODEL)                    # Ollama: Basalt sleeps first
        chat(client, BIG)                      # back: Ollama unloads, Basalt wakes
    assert gpu.events == [
        f"unload {MODEL}", "basalt wake", "basalt /v1/chat/completions",
        "basalt /v1/chat/completions",
        "basalt sleep", f"ollama {MODEL}",
        f"unload {MODEL}", "basalt wake", "basalt /v1/chat/completions",
    ]


def test_a_failed_sleep_stops_the_unit(card):
    client, pm, gpu, up = card()
    with client:
        chat(client, BIG)
        gpu.sleep_status = 501
        chat(client, MODEL)
    assert gpu.events[-3:] == ["basalt sleep", "stop basalt", f"ollama {MODEL}"]
    assert pm.state()["service_stopped"]["basalt"] is True


def test_an_engine_without_a_loaded_model_stays_up(card):
    """Basalt answers /sleep with 503 "not loaded" then: nothing to free, and no
    reason to stop its server."""
    client, pm, gpu, up = card()
    real = gpu.answer

    def answer(request):
        if request.url.path == "/sleep":
            return httpx.Response(503, json={"status": "not loaded"})
        return real(request)

    gpu.answer = answer
    with client:
        assert chat(client, MODEL).status_code == 200
    assert "stop basalt" not in gpu.events and up["basalt"] is True


def test_release_stop_by_default(card):
    client, pm, gpu, up = card(release="", acquire="")
    with client:
        chat(client, BIG)
        chat(client, MODEL)
        chat(client, BIG)
    assert gpu.events == [
        f"unload {MODEL}", "basalt /v1/chat/completions",
        "stop basalt", f"ollama {MODEL}",
        f"unload {MODEL}", "start basalt", "basalt /v1/chat/completions",
    ]


def test_a_stopped_partner_is_left_alone(card):
    client, pm, gpu, up = card()
    up["basalt"] = False
    with client:
        chat(client, MODEL)
    assert gpu.events == [f"ollama {MODEL}"]


def test_a_busy_partner_is_never_cut_off(card):
    client, pm, gpu, up = card()
    with client:
        chat(client, MODEL)
        # an Ollama answer is still streaming
        on_gpu = _on_gpu(client)
        on_gpu["ollama"] = 1
        r = chat(client, BIG)
        assert r.status_code == 503 and "busy" in r.json()["error"]
        assert f"unload {MODEL}" not in gpu.events
        on_gpu["ollama"] = 0
        assert chat(client, BIG).status_code == 200


def test_management_routes_do_not_take_the_card(card):
    client, pm, gpu, up = card()
    with client:
        chat(client, BIG)
        client.post("/api/pull", json={"model": MODEL})
        assert client.get("/proxy/status").json()["gpu_holder"] == "basalt"
    assert "basalt sleep" not in gpu.events


def test_the_upstream_key_replaces_the_clients(card):
    client, pm, gpu, up = card()
    with client:
        chat(client, BIG, path="/v1/messages", **{"x-api-key": "anything", "authorization": "Bearer nope"})
        models = client.get("/v1/models").json()["data"]
    assert ("/v1/messages", "Bearer k3y", None) in gpu.auth
    assert all(a == "Bearer k3y" for _, a, _ in gpu.auth)
    assert {m["id"] for m in models} == {MODEL, BIG}


def test_ollama_requests_keep_their_headers(card):
    client, pm, gpu, up = card()
    with client:
        chat(client, MODEL, path="/api/chat", authorization="Bearer mine")
    assert gpu.ollama_auth[-1] == "Bearer mine"


def _on_gpu(client):
    """The app's per-upstream count of requests on the GPU (closure state)."""
    for route in client.app.routes:
        fn = getattr(route, "endpoint", None)
        if fn and fn.__name__ == "proxied":
            cells = dict(zip(fn.__code__.co_freevars, (c.cell_contents for c in fn.__closure__)))
            take = cells["take_gpu"]
            inner = dict(zip(take.__code__.co_freevars, (c.cell_contents for c in take.__closure__)))
            return inner["on_gpu"]
    raise AssertionError("proxied route not found")


# ── config ──────────────────────────────────────────────────────────────


def test_exclusive_with_is_symmetric(tmp_path):
    cfg = make_cfg(tmp_path, **_cfg())
    assert cfg.upstreams["ollama"].exclusive_with == ["basalt"]
    assert cfg.upstreams["ollama"].release_method("ollama") == "unload"


@pytest.mark.parametrize("over, match", [
    ({"exclusive_with": ["nope"]}, "unknown upstreams"),
    ({"release": "sleep please"}, "is not"),
    ({"acquire": "stop"}, "acquire must be"),
    ({"release": "", "systemd_unit": ""}, "needs a systemd_unit"),
])
def test_bad_exclusive_config(tmp_path, over, match):
    with pytest.raises(ValueError, match=match):
        make_cfg(tmp_path, **_cfg(**over))


def _loaded(client):
    return {m["id"]: m.get("asleep", False) for m in client.get("/v1/models").json()["data"]
            if m["status"]["value"] == "loaded"}


def test_the_model_list_marks_what_is_in_memory_for_every_engine(card):
    client, pm, gpu, up = card(idle_sleep_s=300)
    with client:
        assert _loaded(client) == {MODEL: False}
        chat(client, BIG)
        assert _loaded(client) == {BIG: False}              # Ollama unloaded for it
        chat(client, MODEL)                                 # Basalt sleeps for Ollama
        assert _loaded(client) == {MODEL: False}
        statuses = {m["id"]: m["status"]["value"] for m in client.get("/v1/models").json()["data"]}
        assert statuses == {MODEL: "loaded", BIG: "unloaded"}


def test_an_idle_engine_with_its_own_sleep_is_marked_asleep(card, monkeypatch):
    client, pm, gpu, up = card(idle_sleep_s=300)
    with client:
        chat(client, BIG)
        import wol_llm_proxy.app as appmod

        real = appmod.time.time
        monkeypatch.setattr(appmod.time, "time", lambda: real() + 301)
        assert _loaded(client) == {BIG: True}
        up["basalt"] = False                                # unit stopped: nothing in memory
        assert BIG not in _loaded(client)
