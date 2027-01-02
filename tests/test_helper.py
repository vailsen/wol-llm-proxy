"""The helper on the GPU host (standard library only, so it runs here too)."""

import http.client
import importlib.util
import threading
import time
from pathlib import Path

import pytest

FILE = Path(__file__).parent.parent / "wol_llm_proxy/gpu_host/helper/wol_llm_helper.py"


@pytest.fixture
def helper(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("wol_llm_helper", FILE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "TOKEN", "t0ken")
    monkeypatch.setattr(mod.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(mod, "streaming", lambda: False)
    return mod


def test_reasons_to_stay_on(helper, tmp_path, monkeypatch):
    assert helper.busy() == []
    log = tmp_path / ".claude/projects/x/session.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text("")
    assert helper.busy() == ["Claude Code"]
    import os
    os.utime(log, (time.time() - 3600,) * 2)
    assert helper.busy() == []
    monkeypatch.setattr(helper, "PROGRAMS", {helper.name_of("self").lower(), "no-such-program"})
    assert len(helper.busy()) == 1


def test_which_unit_a_process_belongs_to(helper, tmp_path, monkeypatch):
    monkeypatch.setattr(helper, "PROC", tmp_path)
    (tmp_path / "7").mkdir()
    (tmp_path / "7/cgroup").write_text("0::/system.slice/basalt.service\n")
    assert helper.unit_of(7) == "basalt.service" and helper.unit_of(8) == ""


def test_several_cards_count_as_one(helper, monkeypatch):
    card = {"name": "A", "util": 10, "used": 2, "total": 24, "temp": 40, "watts": None}
    monkeypatch.setattr(helper.shutil, "which", lambda _: "/usr/bin/nvidia-smi")
    monkeypatch.setattr(helper, "nvidia", lambda: ([card, {**card, "util": 90, "temp": 70}], []))
    monkeypatch.setattr(helper, "amd", lambda: ([{**card, "name": "in the processor", "total": 2, "util": 99}], []))
    assert helper.gpu() == {"name": "A + A", "util": 90, "vram_used_gb": 4, "vram_total_gb": 48, "temp": 70,
                            "watts": None, "apps": []}


def test_only_with_the_token_and_from_the_proxy(helper, monkeypatch):
    monkeypatch.setattr(helper, "gpu", lambda: None)
    server = helper.ThreadingHTTPServer(("127.0.0.1", 0), helper.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def get(path, token="t0ken"):
        c = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        c.request("GET", path, headers={"Authorization": f"Bearer {token}"})
        r = c.getresponse()
        return r.status, r.read()
    try:
        assert get("/status")[0] == 200 and b'"mem"' in get("/status")[1] and get("/busy")[0] == 200
        assert get("/status", "wrong")[0] == 403 and get("/etc/passwd")[0] == 404
        monkeypatch.setattr(helper, "ALLOWED", {"192.0.2.1"})
        assert get("/status")[0] == 403
    finally:
        server.shutdown()
