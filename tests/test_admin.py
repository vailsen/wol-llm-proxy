"""The web UI's port: login, sessions, settings."""

import json

import pytest
import yaml
from fastapi.testclient import TestClient

from wol_llm_proxy import auth as auth_mod
from wol_llm_proxy import config, setup
from wol_llm_proxy.admin import create_admin_app
from wol_llm_proxy.auth import Auth, hash_password
from wol_llm_proxy.core import Core
from wol_llm_proxy.settings import HIDDEN, Settings

HASH = hash_password("correct horse")
RAW = {
    "token": "proxy-token",
    "hosts": {"pc": {"address": "10.0.0.5", "mac": "aa:bb:cc:dd:ee:ff"}},
    "upstreams": {"ollama": {"base_url": "http://10.0.0.5:11434", "routes": ["/api/chat"]},
                  "basalt": {"base_url": "http://10.0.0.5:8090", "api_key": "k3y"}},
}


@pytest.fixture
def ui(tmp_path, fake):
    path = tmp_path / "config.yaml"
    path.write_text("# my comment\n" + yaml.safe_dump({**RAW, "state_dir": str(tmp_path)}))
    core = Core(config.load(str(path)))
    app = create_admin_app(core, Auth("admin", HASH, tmp_path / "sessions.json"), Settings(path, reserved_port=8484))
    return TestClient(app), core, path


def login(client, password="correct horse", user="admin"):
    return client.post("/api/login", json={"username": user, "password": password})


def test_nothing_without_a_login(ui):
    client, _, _ = ui
    for path in ("/api/settings", "/api/overview", "/api/nope"):
        assert client.get(path).status_code == 401
    assert client.put("/api/settings", json={}).status_code == 401
    assert client.get("/api/session").json()["logged_in"] is False
    r = client.get("/")
    assert r.status_code == 200 and "frame-ancestors 'none'" in r.headers["content-security-policy"]


def test_login_and_logout(ui, tmp_path):
    client, _, _ = ui
    assert login(client, "wrong").status_code == 401 and login(client, user="root").status_code == 401
    r = login(client)
    cookie = r.headers["set-cookie"].lower()
    assert r.status_code == 200 and "httponly" in cookie and "samesite=strict" in cookie
    token = client.cookies["wol_session"]
    assert client.get("/api/settings").status_code == 200
    assert token not in (tmp_path / "sessions.json").read_text()
    assert Auth("admin", HASH, tmp_path / "sessions.json").valid(token)                        # survives a restart
    assert not Auth("admin", hash_password("new one"), tmp_path / "sessions.json").valid(token)  # not a new password
    client.post("/api/logout", json={})
    client.cookies.set("wol_session", token)
    assert client.get("/api/settings").status_code == 401


def test_guessing_is_stopped(ui, monkeypatch):
    client, _, _ = ui
    for _ in range(auth_mod.MAX_FAILS):
        assert login(client, "wrong").status_code == 401
    assert login(client).status_code == 429
    real = auth_mod.time.time
    monkeypatch.setattr(auth_mod.time, "time", lambda: real() + auth_mod.FAIL_WINDOW_S + 1)
    assert login(client).status_code == 200


def test_other_sites_cannot_act(ui):
    client, _, _ = ui
    login(client)
    assert client.post("/api/logout", json={}, headers={"Origin": "http://evil.example"}).status_code == 403
    assert client.post("/api/logout", content=b"{}", headers={"Content-Type": "text/plain"}).status_code == 415
    assert client.post("/api/logout", json={}, headers={"Origin": "http://testserver"}).status_code == 200


def test_secrets_stay_hidden_and_survive_a_save(ui):
    client, core, path = ui
    login(client)
    got = client.get("/api/settings").json()
    assert "k3y" not in json.dumps(got) and "proxy-token" not in json.dumps(got)
    data = got["settings"]
    assert data["token"] == HIDDEN
    data["power"] = {"idle_shutdown_minutes": 12}
    r = client.put("/api/settings", json={"settings": data, "revision": got["revision"]})
    assert r.status_code == 200 and r.json()["restart_needed"] is False
    saved = yaml.safe_load(path.read_text())
    assert saved["token"] == "proxy-token" and saved["upstreams"]["basalt"]["api_key"] == "k3y"
    assert core.cfg.power.idle_shutdown_minutes == 12 and core.hosts["pc"].cfg.power.idle_shutdown_minutes == 12
    backups = list(path.parent.glob("config.yaml.*.bak"))
    assert len(backups) == 1 and "# my comment" in backups[0].read_text()
    # an old page must not overwrite the change
    assert client.put("/api/settings", json={"settings": data, "revision": got["revision"]}).status_code == 409


@pytest.mark.parametrize("change", [
    lambda d: d["hosts"]["pc"].pop("address"),
    lambda d: d.update(hosts=[1]),
    lambda d: d.update(power={"idle_shutdown_minutes": 5, "nope": 1}),
    lambda d: d.update(listen={"port": 8484}),
    lambda d: d["upstreams"].update(new={"base_url": "http://10.0.0.5:1", "api_key": HIDDEN}),
])
def test_bad_settings_change_nothing(ui, change):
    client, core, path = ui
    login(client)
    got = client.get("/api/settings").json()
    before, cfg = path.read_text(), core.cfg
    change(got["settings"])
    r = client.put("/api/settings", json={"settings": got["settings"], "revision": got["revision"]})
    assert r.status_code == 400 and r.json()["error"]
    assert path.read_text() == before and core.cfg is cfg


def test_a_new_port_asks_for_a_restart(ui):
    client, _, _ = ui
    login(client)
    got = client.get("/api/settings").json()
    got["settings"]["listen"] = {"port": 11500}
    assert client.put("/api/settings", json=got).json()["restart_needed"] is True


def test_overview(ui):
    client, _, _ = ui
    login(client)
    host = client.get("/api/overview").json()["hosts"][0]
    assert host["name"] == "pc" and host["host"] == "asleep" and host["can_wake"] and not host["can_shut_down"]


def test_first_start_makes_config_and_key_once(tmp_path):
    path = tmp_path / "data" / "config.yaml"
    setup.init(path, tmp_path / "data")
    first, key = path.read_text(), (tmp_path / "data/.ssh/id_ed25519").read_text()
    assert config.load(str(path)).hosts == {} and config.load(str(path)).token
    setup.init(path, tmp_path / "data")
    assert path.read_text() == first and (tmp_path / "data/.ssh/id_ed25519").read_text() == key


def test_a_hash_survives_docker_compose():
    assert "$" not in HASH and " " not in HASH
    with pytest.raises(ValueError):
        Auth("admin", "$2b$12$abc", "x")
