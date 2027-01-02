"""The web UI's model management of Basalt and Strata through the helper."""

import json

import httpx
import pytest

from wol_llm_proxy import admin_engines
from wol_llm_proxy.power import PowerManager

from .test_admin import login, ui  # noqa: F401


@pytest.fixture
def world(ui, fake, monkeypatch):  # noqa: F811
    client, core, _ = ui
    login(client)
    fake.up = [True]
    w = {"helper": [], "systemctl": [], "healthy": True, "answer": {"ok": True}, "status": 200, "download": {}}
    cfg = core.hosts["pc"].cfg
    cfg.host.agent_url = "http://pc:8771"
    from wol_llm_proxy.config import Upstream
    for name, match in (("basalt", ["basalt-*"]), ("strata", [])):
        up = Upstream(name=name, base_url=f"http://pc/{name}", host="pc", systemd_unit=f"{name}.service", model_match=match)
        cfg.upstreams[name] = core.cfg.upstreams[name] = up

    def answer(request):
        if request.url.port == 8771:
            w["helper"].append((request.method, request.url.path))
            if request.method == "GET":
                return httpx.Response(w["status"], json={"basalt": {"models": [], "download": w["download"]}})
            w["body"] = json.loads(request.content)
            return httpx.Response(w["status"], json=w["answer"])
        return httpx.Response(200, json={})

    async def systemctl(self, action, unit):
        w["systemctl"].append(f"{action} {unit}")
        return True, ""

    async def healthy(self, up, timeout=3.0, connect=1.0):
        return w["healthy"] if not w["systemctl"] else w.get("back", True)
    core.client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    monkeypatch.setattr(PowerManager, "ssh_systemctl", systemctl)
    monkeypatch.setattr(PowerManager, "service_healthy", healthy)
    for name in ("POLL_S", "FOLLOW_S", "WAIT_BACK_S", "WAIT_IDLE_S"):
        monkeypatch.setattr(admin_engines, name, 0.02)
    return client, core, w


def test_needs_the_login(ui):  # noqa: F811
    assert ui[0].get("/api/engines").status_code == 401
    assert ui[0].post("/api/engines/pc/basalt/delete", json={}).status_code == 401


def test_a_change_restarts_basalt(world):
    client, _, w = world
    r = client.post("/api/engines/pc/basalt/change", json={"alias": "basalt-x", "context": 4096})
    assert r.status_code == 200 and w["systemctl"] == ["stop basalt.service", "start basalt.service"]
    assert w["helper"] == [("POST", "/models/basalt/change")]


def test_a_stopped_basalt_stays_stopped(world):
    client, _, w = world
    w["healthy"] = False
    assert client.post("/api/engines/pc/basalt/change", json={}).status_code == 200 and w["systemctl"] == []


def test_goes_back_if_basalt_does_not_start(world):
    client, _, w = world
    w["back"] = False
    r = client.post("/api/engines/pc/basalt/change", json={})
    assert r.status_code == 502 and "taken back" in r.json()["error"]
    assert w["helper"][-1] == ("POST", "/models/basalt/undo") and len(w["systemctl"]) == 4


def test_never_restarts_while_it_answers(world):
    client, core, w = world
    core.hosts["pc"].power.begin("basalt", "default")
    r = client.post("/api/engines/pc/basalt/remove", json={"alias": "basalt-x"})
    assert r.status_code == 409 and w["systemctl"] == [] and w["helper"][-1][1] == "/models/basalt/undo"


def test_names_the_proxy_would_not_route(world):
    client, _, w = world
    assert client.post("/api/engines/pc/basalt/add", json={"alias": "qwen"}).status_code == 400
    assert client.post("/api/engines/pc/basalt/download", json={"then": {"alias": "qwen"}}).status_code == 400
    assert w["helper"] == []


def test_a_download_becomes_a_model(world):
    import time
    client, _, w = world
    w["answer"] = {"id": "j1", "file": "/m/x.basalt"}
    w["download"] = {"id": "j1", "state": "done"}
    with client:
        client.post("/api/engines/pc/basalt/download", json={"repo": "a/b", "then": {"alias": "basalt-x", "context": 4096}})
        assert "then" not in w["body"]
        for _ in range(100):
            if ("POST", "/models/basalt/add") in w["helper"] and len(w["systemctl"]) == 2:
                break
            time.sleep(0.02)
    assert w["body"] == {"alias": "basalt-x", "context": 4096, "file": "/m/x.basalt"}


def test_overview_and_refusals(world):
    client, core, w = world
    h = client.get("/api/engines").json()["hosts"][0]
    assert h["manages"] and h["services"] == {"basalt": "basalt", "strata": "strata"}
    w["status"] = 404   # a helper that only reads, or an agent of one's own
    h = client.get("/api/engines").json()["hosts"][0]
    assert not h["manages"] and h["why"] == ""
    for path in ("basalt/undo", "basalt/overview", "strata/delete", "ollama/add"):
        assert client.post(f"/api/engines/pc/{path}", json={}).status_code == 404
    core.hosts["pc"].cfg.host.agent_url = ""
    assert client.post("/api/engines/pc/basalt/change", json={}).status_code == 409


def test_strata_restarts_with_its_new_model(world):
    client, _, w = world
    assert client.post("/api/engines/pc/strata/choose", json={"family": "qwen", "model": "q2_0", "context": 65536}).status_code == 200
    assert w["systemctl"] == ["stop strata.service", "start strata.service"]
