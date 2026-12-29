"""Manual control: wake mode, shutdown timer, holds, busy host, power log."""

import asyncio
import subprocess
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from wol_llm_proxy import power as power_mod
from wol_llm_proxy.app import create_app
from wol_llm_proxy.power import SHUTDOWN_CMD, PowerManager, utcnow

AUTH = {"Authorization": "Bearer secret"}


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def ssh(pm, monkeypatch):
    calls = []

    async def fake_ssh(command, timeout=15.0):
        calls.append(command)
        return 0, ""

    monkeypatch.setattr(pm, "_ssh", fake_ssh)
    return calls


def test_a_manual_wake_is_never_shut_down_for_idleness(pm, fake, ssh):
    fake.up = [False, True]
    assert run(pm.manual_wake("Alice")) == "woken"
    assert run(pm.watchdog_step(utcnow() + timedelta(hours=20))) == "idle"
    assert ssh == []


def test_the_timer_shuts_down_a_manual_wake(pm, fake, ssh):
    fake.up = [False, True]
    run(pm.manual_wake("Alice", hours=2))
    assert run(pm.watchdog_step(utcnow() + timedelta(hours=1))) == "idle"
    assert run(pm.watchdog_step(utcnow() + timedelta(hours=2, minutes=1))) == "shutdown"
    assert ssh == [power_mod.FORCE_SHUTDOWN_CMD]
    assert pm.state()["shutdown_at"] is None
    assert [(e["action"], e["by"], e["why"]) for e in pm.events.last()] == [
        ("shutdown", "Alice", "timer"), ("wake", "Alice", "manual wake (/proxy/wake)")]


def test_the_timer_survives_a_restart(pm, fake, cfg):
    fake.up = [True]
    at = utcnow() + timedelta(hours=1)
    pm.set_timer(at)
    assert PowerManager(cfg).state()["shutdown_at"] == at


@pytest.mark.parametrize("reason", ["hold", "inflight", "busy"])
def test_the_timer_waits_while_the_host_is_needed(pm, fake, ssh, monkeypatch, reason):
    fake.up = [True]
    pm.set_timer(utcnow())
    late = utcnow() + timedelta(minutes=5)
    if reason == "hold":
        pm.set_hold("stream", late + timedelta(minutes=1))
    elif reason == "inflight":
        pm.begin("ollama", "default")
    else:
        async def busy():
            return True
        monkeypatch.setattr(pm, "host_busy", busy)
    assert run(pm.watchdog_step(late)) == "postponed"
    assert ssh == []


def test_an_expired_hold_no_longer_counts(pm, fake, ssh):
    fake.up = [True]
    pm.set_timer(utcnow())
    pm.set_hold("stream", utcnow() + timedelta(minutes=1))
    assert run(pm.watchdog_step(utcnow() + timedelta(minutes=2))) == "shutdown"


def test_a_timer_does_not_outlive_its_session(pm, fake, ssh):
    pm.set_timer(utcnow() + timedelta(hours=5))
    fake.up = [False]
    t = utcnow()
    run(pm.watchdog_step(t))
    assert pm.state()["shutdown_at"], "a reboot keeps the timer"
    run(pm.watchdog_step(t + timedelta(minutes=6)))
    assert pm.state()["shutdown_at"] is None


def test_a_hold_blocks_the_idle_shutdown_and_restarts_the_idle_time(pm, fake, ssh):
    fake.up = [False, True]
    run(pm.ensure_awake())
    t = utcnow() + timedelta(minutes=31)
    pm.set_hold("work", t + timedelta(minutes=1))
    assert run(pm.watchdog_step(t)) == "busy"
    assert run(pm.watchdog_step(t + timedelta(minutes=5))) == "idle"
    assert run(pm.watchdog_step(t + timedelta(minutes=31))) == "shutdown"


def test_without_an_agent_the_host_is_not_busy(pm):
    assert run(pm.host_busy()) is False


@pytest.mark.parametrize("locked,code", [("no", 75), ("yes", 0)])
def test_only_an_unlocked_session_is_someone_at_the_seat(tmp_path, locked, code):
    (tmp_path / "loginctl").write_text(f"""#!/bin/sh
[ "$1" = list-sessions ] && {{ echo "3 1000 me seat0"; exit; }}
case "$4" in Class) echo user;; Active) echo yes;; Seat) echo seat0;; IdleHint) echo no;; LockedHint) echo {locked};; esac
""")
    (tmp_path / "sudo").write_text("#!/bin/sh\nexit 0\n")
    for f in tmp_path.iterdir():
        f.chmod(0o755)
    r = subprocess.run(["sh", "-c", SHUTDOWN_CMD], env={"PATH": f"{tmp_path}:/usr/bin:/bin"})
    assert r.returncode == code


@pytest.fixture
def client(cfg, pm, ssh):
    with TestClient(create_app(cfg, power=pm, start_watchdog=False)) as c:
        yield c


@pytest.mark.parametrize("method,path", [
    ("PUT", "/proxy/timer"), ("DELETE", "/proxy/timer"), ("PUT", "/proxy/hold/a"),
    ("DELETE", "/proxy/hold/a"), ("GET", "/proxy/events"), ("POST", "/proxy/wake"), ("POST", "/proxy/shutdown")])
def test_control_needs_the_token(client, method, path):
    assert client.request(method, path).status_code == 401


def test_timer_and_hold_over_http(client, fake):
    fake.up = [True]
    first = client.put("/proxy/timer", json={"hours": 1}, headers=AUTH).json()["shutdown_at"]
    later = client.put("/proxy/timer", json={"extend_hours": 1}, headers=AUTH).json()["shutdown_at"]
    assert later > first
    assert client.get("/proxy/status").json()["shutdown_at"] == later
    client.put("/proxy/hold/web", json={"why": "work"}, headers=AUTH)
    assert "web" in client.get("/proxy/status").json()["holds"]
    client.delete("/proxy/hold/web", headers=AUTH)
    client.delete("/proxy/timer", headers=AUTH)
    status = client.get("/proxy/status").json()
    assert status["holds"] == {} and status["shutdown_at"] is None


@pytest.mark.parametrize("body", [{}, {"hours": 0}, {"hours": 49}, {"hours": "2"}, {"hours": True}])
def test_a_bad_timer_is_refused(client, fake, body):
    fake.up = [True]
    assert client.put("/proxy/timer", json=body, headers=AUTH).status_code == 400


def test_no_timer_for_a_host_that_is_off(client, fake):
    fake.up = [False]
    assert client.put("/proxy/timer", json={"hours": 1}, headers=AUTH).status_code == 409


def test_wake_without_a_body_still_owns_the_host(client, fake):
    fake.up = [False, True]
    assert client.post("/proxy/wake", headers=AUTH).json() == {"result": "woken", "woken_by_proxy": True}


def test_manual_wake_over_http(client, fake):
    fake.up = [False, True]
    r = client.post("/proxy/wake", json={"mode": "manual", "hours": 3, "by": "Alice"}, headers=AUTH)
    assert r.json() == {"result": "woken", "woken_by_proxy": False}
    assert client.get("/proxy/status").json()["shutdown_at"]
    assert client.get("/proxy/events", headers=AUTH).json()["events"][0]["by"] == "Alice"


def test_forced_shutdown_skips_the_seat_check(client, fake, ssh):
    fake.up = [True]
    assert client.post("/proxy/shutdown", json={"force": True}, headers=AUTH).json() == {"result": "shutdown"}
    assert client.post("/proxy/shutdown", headers=AUTH).json() == {"result": "shutdown"}
    assert ssh == [power_mod.FORCE_SHUTDOWN_CMD, SHUTDOWN_CMD]


def test_a_host_that_went_silent_is_off_long_before_the_verify_window_ends(pm, fake, ssh):
    fake.up = [True]
    assert run(pm.manual_shutdown(force=True))[0]
    t = utcnow()
    assert run(pm.watchdog_step(t)) == "idle"
    assert pm.host_status() == "shutting_down"
    fake.up = [False]
    assert run(pm.watchdog_step(t + timedelta(seconds=5))) == "idle"
    assert run(pm.watchdog_step(t + timedelta(seconds=10))) == "idle"
    assert pm.host_status() == "shutting_down"
    assert run(pm.watchdog_step(t + timedelta(seconds=20))) == "verified"
    assert pm.host_status() == "asleep"


def test_one_missed_probe_does_not_count_as_off(pm, fake, ssh):
    fake.up = [True]
    run(pm.manual_shutdown(force=True))
    t = utcnow()
    for after, up in ((5, False), (10, True), (25, False), (30, False)):
        fake.up = [up]
        assert run(pm.watchdog_step(t + timedelta(seconds=after))) == "idle"
    assert pm.host_status() == "shutting_down"


def test_the_watchdog_notices_a_finished_shutdown_between_its_minute_checks(pm, fake, ssh, monkeypatch):
    monkeypatch.setattr(power_mod, "OFF_AFTER_S", 0)
    pm.cfg.power.watchdog_interval_s = 60
    fake.up = [False]

    async def go():
        await pm.manual_shutdown(force=True)
        task = asyncio.create_task(pm.watchdog())
        for _ in range(6):   # sleeps are faked: six checks, half a minute
            await asyncio.sleep(0)
        task.cancel()

    run(go())
    assert pm.host_status() == "asleep"
