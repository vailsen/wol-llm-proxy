"""Several GPU hosts: routing, power per host, settings applied while running."""


import httpx
import pytest
from fastapi.testclient import TestClient

from wol_llm_proxy import config
from wol_llm_proxy import power as power_mod
from wol_llm_proxy import wol
from wol_llm_proxy.app import create_app
from wol_llm_proxy.core import Core

AUTH = {"Authorization": "Bearer secret"}


def raw(tmp_path, **over):
    return {
        "hosts": {
            "big": {"address": "10.0.0.5", "mac": "aa:bb:cc:dd:ee:05", "broadcast": "10.0.0.255", "ssh_user": "pb"},
            "small": {"address": "10.0.0.6", "mac": "aa:bb:cc:dd:ee:06", "broadcast": "10.0.0.255", "priority": 1,
                      "power": {"idle_shutdown_minutes": 7}},
        },
        "power": {"poll_interval_s": 0, "wake_timeout_s": 0.05, "service_boot_grace_s": 0},
        "state_dir": str(tmp_path), "token": "secret",
        "upstreams": {
            "ollama": {"host": "big", "base_url": "http://10.0.0.5:11434", "routes": ["/api/chat", "/v1/chat/completions"]},
            "ollama-small": {"host": "small", "base_url": "http://10.0.0.6:11434",
                             "routes": ["/api/chat", "/v1/chat/completions"]},
            "strata": {"host": "big", "base_url": "http://10.0.0.5:8080", "routes": ["/v1/chat/completions"],
                       "exclusive_with": ["ollama"], "release": "POST /unload?wait=1"},
        }, **over}


class Lan:
    """Two hosts. `on`: which answer; `boots`: which react to a wake packet."""

    MODELS = {"10.0.0.5:11434": ["only-big", "both:latest"], "10.0.0.6:11434": ["only-small", "both:latest"],
              "10.0.0.5:8080": ["strata-flash"]}

    def __init__(self):
        self.on = {"10.0.0.5", "10.0.0.6"}
        self.boots = {"10.0.0.5", "10.0.0.6"}
        self.packets = []
        self.seen = []

    def wake(self, mac, broadcast, port=9):
        address = f"10.0.0.{int(mac[-2:])}"
        self.packets.append(address)
        if address in self.boots:
            self.on.add(address)

    def __call__(self, request):
        where = f"{request.url.host}:{request.url.port}"
        self.seen.append((where, request.url.raw_path.decode()))
        if request.url.host not in self.on:
            raise httpx.ConnectError("off")
        models = self.MODELS[where]
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": m} for m in models]})
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": m} for m in models]})
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": models[0]}]})
        return httpx.Response(200, stream=httpx.ByteStream(where.encode()))


@pytest.fixture
def lan(monkeypatch):
    lan = Lan()

    async def reachable(self, timeout=3.0):
        up = self.cfg.host.address in lan.on
        self._probe = (power_mod.time.monotonic(), up)
        return up

    async def healthy(self, up, timeout=3.0, connect=1.0):
        return self.cfg.host.address in lan.on

    monkeypatch.setattr(power_mod.PowerManager, "host_reachable", reachable)
    monkeypatch.setattr(power_mod.PowerManager, "is_up_cached", reachable)
    monkeypatch.setattr(power_mod.PowerManager, "service_healthy", healthy)
    monkeypatch.setattr(wol, "send_magic_packet", lan.wake)
    return lan


@pytest.fixture
def client(tmp_path, lan):
    cfg = config.from_dict(raw(tmp_path))
    core = Core(cfg, transport=httpx.MockTransport(lan))
    with TestClient(create_app(cfg, core=core, start_watchdog=False)) as c:
        c.get("/v1/models")   # every host was seen once
        c.get("/api/tags")
        yield c


def chat(client, model, path="/v1/chat/completions", **headers):
    return client.post(path, json={"model": model, "messages": []}, headers=headers)


def core_of(client) -> Core:
    return client.app.state.core


def test_a_model_is_found_on_its_host(client):
    assert chat(client, "only-big").text == "10.0.0.5:11434"
    assert chat(client, "only-small").text == "10.0.0.6:11434"
    assert chat(client, "strata-flash").text == "10.0.0.5:8080"      # without model_match


def test_a_shared_model_goes_to_the_awake_host_then_by_priority(client, lan):
    assert chat(client, "both").text == "10.0.0.5:11434"
    lan.on = {"10.0.0.6"}
    assert chat(client, "both").text == "10.0.0.6:11434" and lan.packets == []
    lan.on = set()
    assert chat(client, "both").text == "10.0.0.5:11434" and lan.packets == ["10.0.0.5"]


def test_a_host_that_does_not_wake_is_replaced(client, lan):
    lan.on, lan.boots = set(), {"10.0.0.6"}
    assert chat(client, "both").text == "10.0.0.6:11434"
    assert set(lan.packets) == {"10.0.0.5", "10.0.0.6"} and lan.packets[0] == "10.0.0.5"
    lan.on = set()
    lan.boots = set()
    assert chat(client, "only-big").status_code == 503               # no other host has it
    assert core_of(client).inflight == 0


def test_a_sleeping_hosts_models_stay_listed(client, lan):
    lan.on = {"10.0.0.6"}
    ids = {m["id"]: m["status"]["value"] for m in client.get("/v1/models").json()["data"]}
    assert ids == {"only-big": "unloaded", "both:latest": "unloaded", "only-small": "loaded", "strata-flash": "unloaded"}
    assert len(client.get("/api/tags").json()["models"]) == 3 and lan.packets == []


def test_each_host_has_its_own_power_state(client, lan, tmp_path):
    lan.on = set()
    chat(client, "only-small")
    hosts = core_of(client).hosts
    assert hosts["small"].power.state()["wol_active"] and not hosts["big"].power.state()["wol_active"]
    assert hosts["small"].power.idle_minutes_for("default") == 7
    assert hosts["big"].power.idle_minutes_for("default") == 30
    assert (tmp_path / "hosts" / "small" / "state.json").exists()
    s = client.get("/proxy/status").json()
    assert s["host"] == "asleep" and s["hosts"]["small"]["host"] == "up"
    assert client.get("/proxy/status?host=small").json()["host"] == "up"
    assert client.get("/proxy/status?host=nope").status_code == 404


def test_keep_off_stops_wakes_until_someone_wakes_it(client, lan):
    lan.on = set()
    core_of(client).hosts["big"].power.set_keep_off(True)
    r = chat(client, "only-big")
    assert r.status_code == 503 and "on purpose" in r.json()["error"] and lan.packets == []
    assert chat(client, "both").text == "10.0.0.6:11434"             # the other host takes it
    assert client.post("/proxy/wake?host=big", headers=AUTH).status_code == 200
    assert core_of(client).hosts["big"].power.state()["keep_off"] is False


def test_strata_and_ollama_take_turns(client, lan):
    chat(client, "strata-flash")
    chat(client, "only-big")
    assert ("10.0.0.5:8080", "/unload?wait=1") in lan.seen


@pytest.mark.parametrize("path", ["/api/pull", "/api/delete", "/api/pull/", "//api/pull", "/api/%70ull",
                                  "/API/pull", "/api/create", "/api/blobs/sha256:00"])
def test_models_cannot_be_changed_without_a_login(client, lan, path):
    n = len(lan.seen)
    assert client.request("POST", "http://testserver" + path, json={"model": "x"}).status_code == 403
    assert len(lan.seen) == n


def test_a_host_without_a_mac_is_used_while_it_is_on(tmp_path, lan):
    data = raw(tmp_path)
    del data["hosts"]["big"]["mac"]
    cfg = config.from_dict(data)
    with TestClient(create_app(cfg, core=Core(cfg, transport=httpx.MockTransport(lan)), start_watchdog=False)) as c:
        c.get("/v1/models")
        assert chat(c, "only-big").status_code == 200
        lan.on = set()
        assert "no MAC" in chat(c, "only-big").json()["error"] and lan.packets == []


def test_only_strata(tmp_path, lan):
    data = raw(tmp_path)
    data["upstreams"] = {"strata": {**data["upstreams"]["strata"], "exclusive_with": []}}
    cfg = config.from_dict(data)
    with TestClient(create_app(cfg, core=Core(cfg, transport=httpx.MockTransport(lan)), start_watchdog=False)) as c:
        assert chat(c, "anything").text == "10.0.0.5:8080"
        assert [m["id"] for m in c.get("/v1/models").json()["data"]] == ["strata-flash"]
        assert c.get("/api/tags").json() == {"models": []}
        assert c.post("/api/chat", json={"model": "x"}).status_code == 404


def test_an_empty_config_runs(tmp_path):
    cfg = config.from_dict({"state_dir": str(tmp_path)})
    with TestClient(create_app(cfg, start_watchdog=False)) as c:
        assert c.get("/proxy/status").json()["host"] == "none"
        assert c.get("/v1/models").json()["data"] == []
        assert chat(c, "x").status_code == 404


def test_new_settings_keep_what_is_running(client, lan, tmp_path):
    core = core_of(client)
    big = core.hosts["big"]
    big.power.begin("ollama", "default")
    data = raw(tmp_path)
    data["power"]["idle_shutdown_minutes"] = 99
    del data["hosts"]["small"], data["upstreams"]["ollama-small"]
    core.apply(config.from_dict(data))
    assert core.hosts["big"] is big and big.power.inflight == 1
    assert big.power.idle_minutes_for("default") == 99 and list(core.hosts) == ["big"]
    big.power.end("ollama", "default")
    assert chat(client, "only-big").status_code == 200


@pytest.mark.parametrize("change, match", [
    (lambda d: d["upstreams"]["strata"].update(host="nope"), "unknown host"),
    (lambda d: d["upstreams"]["strata"].update(exclusive_with=["ollama-small"]), "another host"),
    (lambda d: d["hosts"]["big"].update(mac="xyz"), "not a MAC"),
    (lambda d: d["hosts"]["big"].update(ssh_user="-oProxyCommand=x"), "not valid"),
    (lambda d: d["hosts"]["big"].update(power={"nope": 1}), "unknown keys"),
    (lambda d: d["hosts"].update({"../x": {"address": "10.0.0.9"}}), "valid name"),
    (lambda d: d["upstreams"]["ollama"].update(base_url="10.0.0.5:11434"), "base_url"),
])
def test_mistakes_are_refused(tmp_path, change, match):
    data = raw(tmp_path)
    change(data)
    with pytest.raises(ValueError, match=match):
        config.from_dict(data)


def test_a_shutdown_without_a_host_reaches_all_that_obey(tmp_path, monkeypatch):
    lan, down, seat = Lan(), [], set()

    async def reachable(self, timeout=3.0):
        return self.cfg.host.address in lan.on

    async def ssh_shutdown(self, force=False):
        if self.cfg.host.name in seat and not force:
            return False, "in use"
        down.append(self.cfg.host.name)
        return True, ""
    monkeypatch.setattr(power_mod.PowerManager, "host_reachable", reachable)
    monkeypatch.setattr(power_mod.PowerManager, "ssh_shutdown", ssh_shutdown)
    data = raw(tmp_path)
    core = Core(config.from_dict(data), transport=httpx.MockTransport(lan))
    with TestClient(create_app(core.cfg, core=core, start_watchdog=False)) as client:
        post = lambda q="", **b: client.post("/proxy/shutdown" + q, headers=AUTH, json=b)  # noqa: E731
        assert client.post("/proxy/shutdown").status_code == 401
        r = post().json()
        assert r == {"result": "shutdown", "hosts": {"big": "shutdown", "small": "shutdown"}} and down == ["big", "small"]
        seat.add("small")
        r = post()
        assert r.status_code == 409 and r.json()["hosts"] == {"big": "shutdown", "small": "in_use"}
        assert post(force=True).status_code == 200
        down.clear()
        data["hosts"]["small"]["remote_shutdown"] = False
        core.apply(config.from_dict(data))
        assert post().json()["hosts"] == {"big": "shutdown"} and post("?host=small").status_code == 403
        assert post("?host=big").json()["hosts"] == {"big": "shutdown"} and post("?host=nope").status_code == 404
        data["hosts"]["big"]["remote_shutdown"] = False
        core.apply(config.from_dict(data))
        assert post().status_code == 403 and down == ["big", "big"]
