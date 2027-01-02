"""The web UI's host actions and installers."""

import io
import subprocess
import tarfile

import httpx
import pytest

from wol_llm_proxy import admin_hosts, installers
from wol_llm_proxy.power import PowerManager

from .test_admin import login, ui  # noqa: F401


@pytest.fixture
def admin(ui, monkeypatch):  # noqa: F811
    client, core, path = ui
    login(client)
    monkeypatch.setattr(admin_hosts, "own_address", lambda towards: "192.168.1.10")
    core.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    (path.parent / ".ssh").mkdir()
    (path.parent / ".ssh/id_ed25519.pub").write_text("ssh-ed25519 AAAAkey wol-llm-proxy\n")
    return client, core, path


def test_everything_but_the_installers_needs_the_login(ui):  # noqa: F811
    client, _, _ = ui
    for path in ("wake", "shutdown", "timer", "keep-off", "check"):
        assert client.post(f"/api/hosts/pc/{path}", json={}).status_code == 401
    assert client.post("/api/restart", json={}).status_code == 401
    assert client.get("/install/speaches.tar.gz").status_code == 200


def test_shutdown_warns_first(admin, fake, monkeypatch):
    client, core, _ = admin
    calls = []

    async def ssh(self, force=False):
        calls.append(force)
        return (True, "") if force else (False, "in use")
    monkeypatch.setattr(PowerManager, "ssh_shutdown", ssh)
    power = core.hosts["pc"].power
    power.begin("ollama", "default")
    r = client.post("/api/hosts/pc/shutdown", json={})
    assert r.status_code == 409 and r.json()["reason"] == "running" and calls == []
    assert client.post("/api/hosts/pc/shutdown", json={"cut_off": True}).json()["reason"] == "in_use"
    assert client.post("/api/hosts/pc/shutdown", json={"cut_off": True, "force": True}).status_code == 200


def test_keep_off_and_timer(admin, fake):
    client, core, _ = admin
    fake.up = [True]
    client.post("/api/hosts/pc/keep-off", json={"on": True})
    assert client.get("/api/overview").json()["hosts"][0]["keep_off"] is True
    assert client.post("/api/hosts/pc/timer", json={"hours": 2}).status_code == 200
    assert core.hosts["pc"].power.state()["shutdown_at"]
    client.post("/api/hosts/pc/timer", json={"hours": None})
    assert core.hosts["pc"].power.state()["shutdown_at"] is None
    assert client.post("/api/hosts/pc/timer", json={"hours": True}).status_code == 400


def test_discover_knows_the_services_apart(admin):
    client, core, _ = admin

    def answer(request):
        port = request.url.port
        if port == 11434:
            return httpx.Response(200, json={"version": "0.40"})
        if port == 8090:
            return httpx.Response(200, json={"service": "basalt"})
        if port == 8000:
            return httpx.Response(404)
        raise httpx.ConnectError("no")
    core.client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    found = client.post("/api/discover", json={"address": "10.0.0.9"}).json()["services"]
    assert [f["preset"] for f in found] == ["ollama", "basalt"]
    assert client.post("/api/discover", json={"address": "10.0.0.9/x?y"}).status_code == 400


def test_the_host_installer_names_only_enabled_services(admin):
    client, core, _ = admin
    cmd = client.post("/api/installers/host", json={"host": "pc"}).json()["command"]
    assert cmd == "curl -fsS 'http://192.168.1.10:8484/install/host.sh?host=pc' | sudo bash"
    script = client.get("/install/host.sh?host=pc").text
    assert "PROXY_PUBKEY='ssh-ed25519 AAAAkey wol-llm-proxy'" in script and "PORTS='8090 11434'" in script
    assert "k3y" not in script and "proxy-token" not in script


@pytest.mark.parametrize("name", list(installers.INSTALLERS))
def test_installers_are_whole_and_valid(admin, name):
    client, _, _ = admin
    names = tarfile.open(fileobj=io.BytesIO(client.get(f"/install/{name}.tar.gz").content)).getnames()
    assert installers.INSTALLERS[name]["run"].removeprefix("./") in names
    command = client.post(f"/api/installers/{name}", json={"host": "pc"}).json()["command"]
    r = client.get(command.split("'")[1].split(":8484")[1])
    script = r.text
    assert r.status_code == 200 and "main()" in script
    assert subprocess.run(["bash", "-n"], input=script, text=True).returncode == 0


@pytest.mark.parametrize("value", ["/x; reboot", "$(id)", "a'b", "`id`", "a\nb"])
def test_options_cannot_carry_commands(admin, value):
    client, _, _ = admin
    r = client.post("/api/installers/basalt", json={"host": "pc", "options": {"MODELS_DIR": value}})
    assert r.status_code == 400
    assert client.get("/install/basalt.sh", params={"host": "pc", "MODELS_DIR": value}).status_code == 400


def test_a_single_host_config_is_shown_as_hosts_and_keeps_its_state(tmp_path):
    import yaml

    from wol_llm_proxy import config
    from wol_llm_proxy.settings import Settings
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"host": {"address": "10.0.0.5", "agent_token": "s3cret"}, "state_dir": str(tmp_path),
                                    "upstreams": {"ollama": {"base_url": "http://10.0.0.5:11434"}}}))
    before = config.load(str(path)).for_host("default").state_path
    s = Settings(path)
    got = s.read()
    assert got["settings"]["upstreams"]["ollama"]["host"] == "default"
    cfg = s.save(got["settings"], got["revision"])
    assert cfg.hosts["default"].agent_token == "s3cret" and cfg.for_host("default").state_path == before


def test_the_helper_connects_itself(admin):
    client, core, path = admin
    command = client.post("/api/installers/helper", json={"host": "pc", "options": {"BUSY_PROGRAMS": "blender"}}).json()["command"]
    url = command.split("'")[1].split(":8484")[1]
    assert client.get(url.replace("code=", "code=x")).status_code == 400   # the token needs the right code
    assert client.get("/install/helper.sh?host=pc").status_code == 400
    script = client.get(url).text
    env = dict(line[7:].split("=", 1) for line in script.splitlines() if line.startswith("export "))
    token, done = env["HELPER_TOKEN"], env["DONE_URL"].strip("'").split(":8484")[1]
    assert env["BUSY_PROGRAMS"] == "blender" and len(token) > 40 and token not in command

    seen = []

    def helper(request):
        seen.append((str(request.url), request.headers["authorization"]))
        return httpx.Response(200 if len(seen) > 1 else 403, json={})
    core.client = httpx.AsyncClient(transport=httpx.MockTransport(helper))
    client.cookies.clear()
    assert client.post(done.replace("code=", "code=x")).status_code == 403 and seen == []
    assert client.post(done).status_code == 502 and core.cfg.hosts["pc"].agent_url == ""
    assert client.post(done).status_code == 200
    assert seen[1] == ("http://10.0.0.5:8771/status", f"Bearer {token}")
    assert core.cfg.hosts["pc"].agent_url == "http://10.0.0.5:8771" and core.cfg.hosts["pc"].agent_token == token
    assert core.cfg.token == "proxy-token" and core.cfg.upstreams["basalt"].api_key == "k3y"
    assert client.post(done).status_code == 403 and client.get(url).status_code == 400   # once only


def test_removing(admin):
    client, _, _ = admin
    command = client.post("/api/installers/docling", json={"host": "pc", "remove": True}).json()["command"]
    script = client.get(command.split("'")[1].split(":8484")[1]).text
    assert "export REMOVE=1" in script and "DEVICE" not in script
    command = client.post("/api/installers/speaches", json={"host": "pc", "remove": True}).json()["command"]
    script = client.get(command.split("'")[1].split(":8484")[1]).text
    assert "export REMOVE=1" in script and "export PROXY_IP=" in script
    assert client.post("/api/installers/basalt", json={"host": "pc", "remove": True}).status_code == 400


def test_docling_on_the_card(admin):
    client, _, _ = admin
    ask = lambda d: client.post("/api/installers/docling", json={"host": "pc", "options": {"DEVICE": d}})  # noqa: E731
    assert "DEVICE=nvidia" in ask("nvidia").json()["command"] and ask("toaster").status_code == 400


def test_free_the_card_and_what_runs(admin, fake):
    client, core, _ = admin
    fake.up = [True]
    calls = []

    def engines(request):
        calls.append((request.url.port, request.method, request.url.path))
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": "gemma:1b", "size_vram": 5}]})
        if request.url.path == "/v1/models" and request.url.port == 8090:
            return httpx.Response(200, json={"data": [{"id": "big", "status": {"value": "loaded"}, "asleep": True},
                                                      {"id": "other", "status": {"value": "unloaded"}}]})
        return httpx.Response(200, json={})
    core.client = httpx.AsyncClient(transport=httpx.MockTransport(engines))
    b = core.cfg.upstreams["basalt"]
    b.release, b.acquire = "POST /sleep", "POST /wake"
    now = {s["service"]: s for s in client.get("/api/overview").json()["hosts"][0]["now"]}
    assert now["ollama"]["state"] == "loaded" and now["ollama"]["models"] == ["gemma:1b"]
    assert now["basalt"]["state"] == "asleep" and now["basalt"]["models"] == ["big"]
    power = core.hosts["pc"].power
    power.begin("ollama", "default")
    now = {s["service"]: s for s in client.get("/api/overview").json()["hosts"][0]["now"]}
    assert now["ollama"]["state"] == "working"
    assert client.post("/api/hosts/pc/free", json={}).json() == {"freed": ["basalt"], "busy": ["ollama"], "failed": []}
    assert (8090, "POST", "/sleep") in calls and (11434, "POST", "/api/generate") not in calls
    power.end("ollama", "default")
    assert client.post("/api/hosts/pc/free", json={}).json()["freed"] == ["basalt", "ollama"]
    assert (11434, "POST", "/api/generate") in calls
    # its sleep holds until told otherwise
    import asyncio
    asyncio.run(core.hosts["pc"].gpu.ensure_ready(b))
    assert calls[-1] == (8090, "POST", "/wake")
    fake.up = [False]
    assert client.post("/api/hosts/pc/free", json={}).status_code == 409
