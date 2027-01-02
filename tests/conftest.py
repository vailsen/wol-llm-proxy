import asyncio

import pytest

from wol_llm_proxy import config as config_mod
from wol_llm_proxy import power as power_mod
from wol_llm_proxy import wol


def make_cfg(tmp_path, **over):
    raw = {
        "host": {"address": "10.0.0.5", "mac": "aa:bb:cc:dd:ee:ff", "broadcast": "10.0.0.255",
                 "ssh_user": "pb"},
        "power": {"idle_shutdown_minutes": 30, "background_idle_minutes": 5, "wake_timeout_s": 60,
                  "poll_interval_s": 2, "service_boot_grace_s": 0, "service_start_timeout_s": 10},
        "state_dir": str(tmp_path),
        "token": "secret",
        "upstreams": {
            "ollama": {"base_url": "http://10.0.0.5:11434", "health_path": "/api/version",
                       "routes": ["/api/chat", "/api/generate", "/v1/chat/completions"],
                       "systemd_unit": "ollama.service"},
            "speaches": {"base_url": "http://10.0.0.5:8000", "health_path": "/health",
                         "routes": ["/v1/audio/transcriptions", "/v1/audio/speech"],
                         "systemd_unit": "speaches.service"},
            "qwen3-tts": {"base_url": "http://10.0.0.5:8880", "health_path": "/health",
                          "routes": ["/v1/audio/speech"], "model_match": ["qwen3-tts*"],
                          "enabled": False},
        },
    }
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(raw.get(k), dict):
            raw[k] = {**raw[k], **v}
        else:
            raw[k] = v
    return config_mod.from_dict(raw)


class FakeHost:
    """`up` decides whether the host answers (a list is consumed one value per
    probe, the last value sticks); `packets` records magic packets; `ssh`
    records commands and returns `ssh_result`."""

    def __init__(self):
        self.up = [False]
        self.packets = []
        self.probes = 0
        self.services_up = True
        self.ssh_calls = []

    def next_up(self):
        self.probes += 1
        return self.up.pop(0) if len(self.up) > 1 else self.up[0]


@pytest.fixture
def cfg(tmp_path):
    return make_cfg(tmp_path)


@pytest.fixture
def fake(monkeypatch):
    f = FakeHost()

    async def reachable(self, timeout=3.0):
        up = f.next_up()
        self._probe = (power_mod.time.monotonic(), up)
        return up

    async def healthy(self, up, timeout=3.0, connect=1.0):
        return f.services_up

    async def no_sleep(s):
        await _real_sleep(0)

    monkeypatch.setattr(power_mod.PowerManager, "host_reachable", reachable)
    monkeypatch.setattr(power_mod.PowerManager, "service_healthy", healthy)
    monkeypatch.setattr(wol, "send_magic_packet", lambda mac, bc, port=9: f.packets.append((mac, bc)))
    monkeypatch.setattr(power_mod.asyncio, "sleep", no_sleep)
    return f


_real_sleep = asyncio.sleep


@pytest.fixture
def pm(cfg, fake):
    return power_mod.PowerManager(cfg)
