"""The request log, the load history, model lists by key, model management."""

import json
import time

import httpx
import pytest

from wol_llm_proxy import admin_hosts
from wol_llm_proxy.activity import Activity, Meter
from wol_llm_proxy.power import PowerManager

from .test_access import build, chat  # noqa: F401
from .test_admin import login, ui  # noqa: F401
from .test_hosts import lan  # noqa: F401


def meter(*chunks, ctype=b"text/event-stream"):
    m = Meter()
    m.see({"type": "http.response.start", "status": 200, "headers": [(b"content-type", ctype)]})
    for c in chunks:
        m.see({"type": "http.response.body", "body": c})
        time.sleep(0.03)
    return m.result(0)


def test_tokens_and_speed_of_each_api():
    ollama = meter(b'{"response":"a"}\n', b'{"done":true,"prompt_eval_count":7,"eval_count":50,"eval_duration":1000000000}\n')
    assert (ollama["tokens_in"], ollama["tokens_out"], ollama["tps"]) == (7, 50, 50.0)
    openai = meter(b'data: {"x":1}\n', b'data: {"x":1}\n', b'data: {"x":1}\n',
                   b'data: {"usage":{"prompt_tokens":3,"completion_tokens":21}}\n')
    assert openai["tokens_out"] == 21 and 50 < openai["tps"] < 300
    whole = meter(b'{"usage":{"prompt_tokens":3,"completion_tokens":21}}', ctype=b"application/json")
    assert whole["tokens_out"] == 21 and whole["tps"] is None        # the time includes reading the question
    quoted = meter(json.dumps({"content": '"completion_tokens": 999'}).encode())
    assert quoted["tokens_out"] is None


def test_the_log_says_who_and_what_but_not_the_words(build):  # noqa: F811
    client, core, _ = build()
    _, key = core.keys.create("Open WebUI")
    with client:
        client.post("/v1/chat/completions", headers={"authorization": f"Bearer {key}"},
                    json={"model": "only-big", "messages": [{"role": "user", "content": "my secret"}]})
        client.get("/v1/models", headers={"authorization": f"Bearer {key}"})      # a list: no use of a service
        chat(client), chat(client)                                               # refused twice, written once
        rows = core.activity.log()
        assert [(r["status"], r["service"], r["model"] or "", r["key"]) for r in rows] == [
            (401, "", "", ""), (200, "ollama", "only-big", "Open WebUI")]
        assert "secret" not in json.dumps(rows) and key not in json.dumps(rows)
        assert len(core.activity.log(find="only-b")) == 1 and core.activity.log(find="100%") == []
        who = core.activity.clients(1)
        assert sum(c["refused"] for c in who) == 1 and core.activity.running == {}
        assert list(core.activity.history(1)["lanes"]) == ["ollama"]


def test_history_joins_samples_and_forgets_old_ones(tmp_path):
    a = Activity(tmp_path / "h.db")
    a.sample("pc", {"cpu": 10, "mem": 20, "gpu": {"util": 50, "vram_used_gb": 8, "vram_total_gb": 32, "temp": 60}})
    a.sample("pc", None)                                   # up, but nothing reports its load
    got = a.history(1)["hosts"]["pc"][0]
    assert got["gpu"] == 50 and got["vram_total"] == 32 and got["watts"] is None
    a.add({"at": time.time() - 3 * 86400, "dur": 1, "service": "ollama", "status": 200})
    a.prune(2)
    assert a.log() == [] and a.history(1)["hosts"]
    a.close()


def test_a_broken_log_never_breaks_a_request(build):  # noqa: F811
    client, core, _ = build(access={})
    core.activity.path = core.activity.path.parent / "config-dir"
    core.activity.path.mkdir()
    with client:
        assert chat(client).status_code == 200


def test_lists_show_only_what_the_key_may_use(build):  # noqa: F811
    client, core, _ = build()
    _, one = core.keys.create("small only", ["ollama-small"])
    _, every = core.keys.create("all")
    with client:
        def names(path, key):
            d = client.get(path, headers={"authorization": f"Bearer {key}"}).json()
            return {m.get("id") or m.get("name") for m in d.get("data") or d["models"]}
        assert names("/v1/models", one) == {"only-small", "both:latest"} == names("/api/tags", one)
        assert "strata-flash" in names("/v1/models", every)
        assert names("/api/ps", one) == {"only-small"}
        assert client.get("/v1/models/strata-flash", headers={"authorization": f"Bearer {one}"}).status_code == 404


def test_looking_around_neither_wakes_nor_takes_the_card(build, lan):  # noqa: F811
    client, core, seen = build(access={})
    with client:
        assert client.get("/api/v0/models").status_code == 200          # passed on
        assert core.hosts["big"].gpu.holder is None and not any("unload" in str(r.url) for r in seen)
        lan.on.clear()
        core.hosts["big"].power._probe = None
        assert client.get("/api/v0/models").status_code == 404 and lan.packets == []


@pytest.fixture
def models(ui, fake):  # noqa: F811
    client, core, _ = ui
    login(client)
    fake.up = [True]
    sent = []

    def ollama(request):
        sent.append((request.method, request.url.path, json.loads(request.content or b"{}")))
        if request.url.path == "/api/pull":
            if sent[-1][2]["model"] == "nope":
                return httpx.Response(200, text='{"error":"file does not exist"}\n')
            return httpx.Response(200, text='{"status":"pulling","digest":"a","total":10,"completed":4}\n{"status":"success"}\n')
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "gemma:1b", "size": 5}]})
        return httpx.Response(200, json={})
    core.client = httpx.AsyncClient(transport=httpx.MockTransport(ollama))
    return client, core, sent


def test_download_delete_and_context_size(models):
    client, core, sent = models
    with client:
        post = lambda action, **body: client.post(f"/api/models/{action}", json={"service": "ollama", **body})  # noqa: E731
        assert post("pull", model="gemma:1b").status_code == 200 and post("pull", model="nope").status_code == 200
        for _ in range(100):
            jobs = {j["model"]: j for j in client.get("/api/models").json()["downloads"]}
            if all(j["state"] != "running" for j in jobs.values()):
                break
            time.sleep(0.02)
        assert jobs["gemma:1b"]["state"] == "done" and jobs["nope"]["error"] == "file does not exist"
        assert core.hosts["pc"].power.inflight == 0
        assert post("variant", model="gemma:1b", name="gemma:1b-32k", context=32768).status_code == 200
        assert ("POST", "/api/create", {"model": "gemma:1b-32k", "from": "gemma:1b", "stream": False,
                                        "parameters": {"num_ctx": 32768}}) in sent
        assert post("variant", model="gemma:1b", name="gemma:1b", context=32768).status_code == 400   # would replace it
        assert post("delete", model="gemma:1b").status_code == 200
        assert ("DELETE", "/api/delete", {"model": "gemma:1b"}) in sent
        assert post("delete", model="../x y").status_code == 400
        assert client.post("/api/models/delete", json={"service": "basalt", "model": "x"}).status_code == 400


def test_a_sleeping_host_is_not_woken_for_it(models, fake):
    client, _, sent = models
    fake.up = [False]
    r = client.post("/api/models/pull", json={"service": "ollama", "model": "gemma:1b"})
    assert r.status_code == 400 and "wake" in r.json()["error"] and fake.packets == [] and sent == []


def test_what_is_installed(ui, fake, monkeypatch):  # noqa: F811
    client, core, _ = ui
    login(client)
    fake.up = [True]
    core.hosts["pc"].cfg.host.ssh_user = "me"
    said = ("ollama.service=loaded,active,enabled,;docling.service=loaded,inactive,disabled,;"
            "strata.service=not-found,inactive,,;free=2097152;models=/data/models")

    async def ssh(self, command, timeout=15.0):
        assert command == admin_hosts.INSTALLED_CMD
        return 0, said
    monkeypatch.setattr(PowerManager, "_ssh", ssh)
    d = client.post("/api/hosts/pc/installed", json={}).json()
    by = {s["preset"]: s for s in d["services"]}
    assert by["ollama"]["running"] and by["ollama"]["connected"] and not by["docling"]["running"]
    assert by["docling"]["installed"] and not by["strata"]["installed"]
    assert d["ollama_models"] == "/data/models" and d["free_gb"] == 2


def test_only_one_api_key(tmp_path):
    from wol_llm_proxy.activity import Activity
    a = Activity(tmp_path / "h.db")
    now = time.time()
    for key, service, tps in (("Chat", "ollama", 50), ("", "basalt", 90), ("Chat", "basalt", 100)):
        a.add({"at": now - 60, "dur": 5, "ip": "10.0.0.1", "key": key, "service": service, "status": 200, "tps": tps})
    a.running[1] = {"at": now, "service": "speaches", "key": ""}
    assert set(a.history(1, key="Chat")["lanes"]) == {"ollama", "basalt"}
    assert set(a.history(1, key="")["lanes"]) == {"basalt", "speaches"} and len(a.history(1)["lanes"]) == 3
    assert a.history(1, key="Chat")["speed"]["basalt"][0]["tps"] == 100
    assert [r["service"] for r in a.log(key="Chat")] == ["basalt", "ollama"] and len(a.log()) == 3
    assert [r["service"] for r in a.log(key="Chat", find="oll")] == ["ollama"]
    assert [c["key"] for c in a.clients(1, key="")] == [""] and a.keys() == ["", "Chat"]
    a.close()


def test_the_web_ui_does_not_wait_for_a_silent_helper(monkeypatch):
    import asyncio
    import time
    from types import SimpleNamespace

    from wol_llm_proxy import activity

    answer = {"delay": 0.0}

    async def usage(h):
        await asyncio.sleep(answer["delay"])
        return {"cpu": answer["delay"]}

    monkeypatch.setattr(activity, "usage", usage)
    h = SimpleNamespace(name="pc", core=SimpleNamespace(activity=SimpleNamespace(usage_seen={}, asking={})))

    async def run():
        assert await activity.usage_soon(h) == {"cpu": 0.0}
        answer["delay"] = 0.3
        start = time.monotonic()
        assert await activity.usage_soon(h, wait=0.05) == {"cpu": 0.0}   # the last answer
        assert time.monotonic() - start < 0.25
        await asyncio.sleep(0.35)
        assert h.core.activity.usage_seen["pc"] == {"cpu": 0.3}

    asyncio.run(run())
