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
    script = client.get(f"/install/{name}.sh?host=pc").text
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
