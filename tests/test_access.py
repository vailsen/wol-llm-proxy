"""API keys of the clients, and the Connect page."""

import httpx
import pytest
from fastapi.testclient import TestClient

from wol_llm_proxy import access, config
from wol_llm_proxy.app import create_app
from wol_llm_proxy.connect import describe
from wol_llm_proxy.core import Core

from .test_admin import login, ui  # noqa: F401
from .test_hosts import AUTH, lan, raw  # noqa: F401


@pytest.fixture
def build(tmp_path, lan):  # noqa: F811
    seen = []

    def transport(request):
        seen.append(request)
        return lan(request)

    def make(**over):
        cfg = config.from_dict(raw(tmp_path, **{"access": {"require_api_key": True}, **over}))
        core = Core(cfg, transport=httpx.MockTransport(transport))
        return TestClient(create_app(cfg, core=core, start_watchdog=False)), core, seen

    return make


def chat(client, model="only-big", **headers):
    return client.post("/v1/chat/completions", json={"model": model}, headers=headers)


def test_without_a_key_nothing_but_the_status(build):
    client, core, seen = build()
    with client:
        for r in (chat(client), client.get("/v1/models"), client.get("/api/tags"), client.get("/nope"),
                  client.get("/proxy/nope"), chat(client, authorization="Bearer wlp_wrong")):
            assert r.status_code == 401
        assert client.get("/").status_code == 200 and client.get("/proxy/status").status_code == 200
        assert client.post("/proxy/wake?host=big", headers=AUTH).status_code == 200   # its own token
    assert seen == []


@pytest.mark.parametrize("header", ["bearer", "x-api-key"])
def test_a_key_opens_the_port_and_stays_here(build, header):
    client, core, seen = build()
    _, key = core.keys.create("Open WebUI")
    headers = {"Authorization": f"Bearer {key}"} if header == "bearer" else {"x-api-key": key}
    with client:
        assert chat(client, **headers).status_code == 200
    assert not any(key in str(r.headers.raw) for r in seen)
    assert core.keys.list()[0]["last_used"] and "hash" not in core.keys.list()[0]
    assert key not in core.keys.path.read_text()


def test_a_key_can_be_limited_switched_off_and_deleted(build):
    client, core, seen = build()
    ident, key = core.keys.create("voice", ["strata"])
    headers = {"authorization": f"Bearer {key}"}
    with client:
        client.get("/v1/models", headers=headers)
        assert chat(client, "strata-flash", **headers).status_code == 200
        assert chat(client, "only-big", **headers).status_code == 403
        core.keys.change(ident, enabled=False)
        assert "switched off" in chat(client, "strata-flash", **headers).json()["error"]
        core.keys.delete(ident)
        assert chat(client, "strata-flash", **headers).status_code == 401
    assert access.Keys(core.keys.path).list() == []


def test_an_open_port_passes_other_credentials_on(build):
    client, core, seen = build(access={})
    with client:
        assert chat(client, authorization="Bearer mine").status_code == 200
    assert seen[-1].headers["authorization"] == "Bearer mine"


def test_trusted_addresses():
    nets = ["192.168.1.30", "10.1.0.0/16"]
    assert access._trusted("192.168.1.30", nets) and access._trusted("::ffff:10.1.2.3", nets)
    assert not access._trusted("192.168.1.31", nets) and not access._trusted("testclient", nets)


@pytest.mark.parametrize("path", ["/api/%2e/pull", "/api/x/%2e%2e/pull", "/proxy/%2e%2e/api/pull"])
def test_no_way_around_by_dots(build, path):
    client, core, seen = build(access={})
    with client:
        assert client.post(path, json={"model": "x"}).status_code == 400
    assert seen == []


def test_keys_over_the_web_ui(ui):  # noqa: F811
    client, core, _ = ui
    assert client.post("/api/keys", json={"name": "x"}).status_code == 401
    login(client)
    assert client.post("/api/keys", json={}).status_code == 400
    assert client.post("/api/keys", json={"name": "x", "services": ["nope"]}).status_code == 400
    new = client.post("/api/keys", json={"name": "Open WebUI", "services": ["ollama"]}).json()
    assert core.keys.find(new["key"])["services"] == ["ollama"]
    listed = client.get("/api/keys")
    assert new["key"] not in listed.text and listed.json()["keys"][0]["name"] == "Open WebUI"
    change = {"name": "WebUI", "services": []}
    assert client.patch(f"/api/keys/{new['id']}", json=change).status_code == 200
    found = core.keys.find(new["key"])   # the key itself stays
    assert (found["name"], found["services"]) == ("WebUI", [])
    old, new["key"] = new["key"], client.post(f"/api/keys/{new['id']}/rotate", json={}).json()["key"]
    assert core.keys.find(old) is None and core.keys.find(new["key"])["name"] == "WebUI"
    assert len(client.get("/api/keys").json()["keys"]) == 1
    assert client.post("/api/keys/nope/rotate", json={}).status_code == 404
    assert client.patch(f"/api/keys/{new['id']}", json={"enabled": False}).status_code == 200
    assert core.keys.find(new["key"])["enabled"] is False
    assert client.request("DELETE", f"/api/keys/{new['id']}", json={}).status_code == 200
    assert client.get("/api/keys").json()["keys"] == []


def test_connect_names_addresses_and_who_answers(ui):  # noqa: F811
    client, core, _ = ui
    login(client)
    info = client.get("/api/connect").json()
    assert info["addresses"][0]["url"] == "http://testserver:11434/v1"
    chat_ = next(e for e in info["endpoints"] if e["path"] == "/api/chat")
    assert chat_["services"] == ["ollama"] and chat_["available"] and chat_["wakes"]
    assert not next(e for e in info["endpoints"] if e["path"] == "/v1/audio/speech")["available"]
    assert describe(core.cfg, "fd00::1")["addresses"][1]["url"] == "http://[fd00::1]:11434"
