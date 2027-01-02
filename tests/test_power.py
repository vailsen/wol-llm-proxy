"""The power state machine. Ported from PaperlessBrain
`tests/test_proactive_gate.py` (watchdog_step / _ssh_shutdown cases) and
`tests/test_chat_wake.py`, adapted to the proxy."""

import asyncio
import itertools
import logging
from datetime import timedelta

from wol_llm_proxy import power as power_mod
from wol_llm_proxy.power import BACKGROUND, DEFAULT, IN_USE, SHUTDOWN_CMD, PowerManager, utcnow


def run(coro):
    return asyncio.run(coro)


def woken(pm, fake, profile=DEFAULT):
    fake.up = [False, True]
    assert run(pm.ensure_awake(profile)) == "woken"
    return pm


def idle(pm, minutes):
    return pm.state()["last_activity"] + timedelta(minutes=minutes)


# ── wake ────────────────────────────────────────────────────────────────


def test_a_host_that_answers_is_left_alone_and_never_owned(pm, fake):
    fake.up = [True]
    assert run(pm.ensure_awake()) == "up"
    assert fake.packets == []
    assert not pm.state()["wol_active"]
    # Already on → never shut down, however long it idles.
    pm.touch(force=True)
    assert not pm.shutdown_due(utcnow() + timedelta(days=1))
    assert run(pm.watchdog_step(utcnow() + timedelta(days=1))) == "idle"


def test_an_off_host_is_woken_and_the_request_waits(pm, fake):
    fake.up = [False, False, False, True]
    assert run(pm.ensure_awake()) == "woken"
    assert fake.packets == [("aa:bb:cc:dd:ee:ff", "10.0.0.255")]
    s = pm.state()
    assert s["wol_active"] and s["idle_profile"] == DEFAULT


def test_concurrent_requests_share_one_wake(pm, fake):
    fake.up = [False] * 5 + [True]

    async def many():
        return await asyncio.gather(*(pm.ensure_awake() for _ in range(10)))

    results = run(many())
    assert set(results) == {"woken"}
    assert len(fake.packets) == 1


def test_a_host_that_never_comes_up_times_out(pm, fake, monkeypatch):
    clock = itertools.count(0, 10)
    monkeypatch.setattr(power_mod.time, "monotonic", lambda: next(clock))
    fake.up = [False]
    assert run(pm.ensure_awake()) == "timeout"
    assert len(fake.packets) >= 2  # re-sent while waiting
    assert "did not answer" in pm.state()["shutdown_error"]


def test_a_stopped_service_is_started_over_ssh(pm, fake, monkeypatch):
    calls = []
    health = [False, False, True]

    async def healthy(self, up, timeout=3.0, connect=1.0):
        return health.pop(0) if len(health) > 1 else health[0]

    async def systemctl(action, unit):
        calls.append((action, unit))
        return True, ""

    monkeypatch.setattr(PowerManager, "service_healthy", healthy)
    monkeypatch.setattr(pm, "ssh_systemctl", systemctl)
    assert run(pm.ensure_service(pm.cfg.upstreams["speaches"]))
    assert calls == [("start", "speaches.service")]


def test_a_service_that_stays_down_fails(pm, fake, monkeypatch):
    clock = itertools.count(0, 5)
    monkeypatch.setattr(power_mod.time, "monotonic", lambda: next(clock))
    fake.services_up = False

    async def systemctl(action, unit):
        return True, ""

    monkeypatch.setattr(pm, "ssh_systemctl", systemctl)
    assert not run(pm.ensure_service(pm.cfg.upstreams["ollama"]))


def test_wake_right_after_a_shutdown_waits_for_the_host_to_go_first(pm, fake):
    woken(pm, fake)
    pm.store.update(shutdown_pending_since=utcnow().isoformat())
    fake.up = [True, True, False, False, True]  # still going down, gone, wake, up
    assert run(pm.ensure_awake()) == "woken"
    assert len(fake.packets) == 2
    assert pm.state()["shutdown_pending_since"] is None and pm.state()["wol_active"]


# ── idle profiles ───────────────────────────────────────────────────────


def test_default_wake_sleeps_after_the_normal_idle_time(pm, fake):
    woken(pm, fake)
    assert not pm.shutdown_due(idle(pm, 29))
    assert pm.shutdown_due(idle(pm, 31))


def test_background_wake_sleeps_sooner_until_a_normal_request(pm, fake):
    woken(pm, fake, BACKGROUND)
    assert pm.state()["idle_profile"] == BACKGROUND
    assert not pm.shutdown_due(idle(pm, 4))
    assert pm.shutdown_due(idle(pm, 6))
    pm.touch(BACKGROUND, force=True)  # more background work: still short
    assert pm.state()["idle_profile"] == BACKGROUND
    pm.touch(DEFAULT)  # a user: the normal idle time from now on
    assert pm.state()["idle_profile"] == DEFAULT
    assert not pm.shutdown_due(idle(pm, 29))
    assert pm.shutdown_due(idle(pm, 31))


def test_activity_keeps_the_host_up(pm, fake):
    woken(pm, fake)
    t = idle(pm, 20)
    pm.touch(now=t, force=True)
    assert not pm.shutdown_due(t + timedelta(minutes=29))
    assert pm.shutdown_due(t + timedelta(minutes=31))


def test_a_request_in_flight_blocks_the_shutdown(pm, fake):
    woken(pm, fake)
    pm.begin("ollama", DEFAULT)
    t = idle(pm, 120)
    assert not pm.shutdown_due(t)
    assert run(pm.watchdog_step(t)) == "busy"
    pm.end("ollama", DEFAULT)
    assert pm.shutdown_due(idle(pm, 31))


def test_the_wake_survives_a_proxy_restart(pm, fake, cfg):
    woken(pm, fake)
    t = idle(pm, 31)
    again = PowerManager(cfg)
    assert again.state()["wol_active"]
    assert again.shutdown_due(t)


# ── watchdog: verified, retried, logged ─────────────────────────────────


def test_failed_shutdown_is_retried_not_forgotten(pm, fake, monkeypatch, caplog):
    woken(pm, fake)
    calls = []

    async def ssh():
        calls.append(1)
        return (False, "Permission denied (publickey).") if len(calls) == 1 else (True, "")

    monkeypatch.setattr(pm, "ssh_shutdown", ssh)
    t = idle(pm, 31)
    with caplog.at_level(logging.INFO):
        assert run(pm.watchdog_step(t)) == "failed"
        assert pm.state()["wol_active"]                                   # still ours to shut down
        assert run(pm.watchdog_step(t + timedelta(minutes=1))) == "idle"   # waits to retry
        assert run(pm.watchdog_step(t + timedelta(minutes=6))) == "shutdown"
    assert len(calls) == 2
    assert "shutdown failed: Permission denied" in caplog.text and "idle 31 min" in caplog.text


def test_a_host_that_is_on_again_after_the_shutdown_is_left_on(pm, fake, monkeypatch):
    """Someone switched it back on: never shut it down again (01:14, the owner at it)."""
    woken(pm, fake)

    async def ssh():
        return True, ""

    monkeypatch.setattr(pm, "ssh_shutdown", ssh)
    t = idle(pm, 31)
    assert run(pm.watchdog_step(t)) == "shutdown"
    assert pm.host_status() == "shutting_down"
    fake.up = [True]
    assert run(pm.watchdog_step(t + timedelta(minutes=1))) == "idle"   # give it time
    assert run(pm.watchdog_step(t + timedelta(minutes=4))) == "still_up"
    assert not pm.state()["wol_active"]
    assert run(pm.watchdog_step(t + timedelta(minutes=30))) == "idle"  # no second shutdown


def test_shutdown_is_verified_when_the_host_goes_down(pm, fake, monkeypatch):
    woken(pm, fake)

    async def ssh():
        return True, ""

    monkeypatch.setattr(pm, "ssh_shutdown", ssh)
    t = idle(pm, 31)
    assert run(pm.watchdog_step(t)) == "shutdown"
    fake.up = [False]
    assert run(pm.watchdog_step(t + timedelta(minutes=4))) == "verified"
    assert "idle 31 min" in pm.state()["last_shutdown_reason"]


def test_a_host_in_use_at_its_seat_is_not_shut_down(pm, fake, monkeypatch):
    woken(pm, fake)
    calls = []

    async def ssh():
        calls.append(1)
        return False, "in use"

    monkeypatch.setattr(pm, "ssh_shutdown", ssh)
    t = idle(pm, 31)
    assert run(pm.watchdog_step(t)) == "in_use"
    assert not pm.state()["wol_active"]
    assert run(pm.watchdog_step(t + timedelta(minutes=30))) == "idle"
    assert calls == [1]


def test_the_watchdog_outlives_a_failed_check(pm, fake, monkeypatch):
    steps = []

    async def boom(now=None):
        steps.append(1)
        if len(steps) == 1:
            raise RuntimeError("disk full")
        raise asyncio.CancelledError

    monkeypatch.setattr(pm, "watchdog_step", boom)
    try:
        run(pm.watchdog())
    except asyncio.CancelledError:
        pass
    assert len(steps) == 2


def test_an_idle_tts_service_is_stopped_alone(tmp_path, fake, monkeypatch):
    from .conftest import make_cfg

    cfg = make_cfg(tmp_path)
    cfg.upstreams["qwen3-tts"].enabled = True
    cfg.upstreams["qwen3-tts"].systemd_unit = "qwen3-tts.service"
    cfg.upstreams["qwen3-tts"].idle_stop_minutes = 10
    pm = PowerManager(cfg)
    fake.up = [True]
    calls = []

    async def systemctl(action, unit):
        calls.append((action, unit))
        return True, ""

    running = False

    async def healthy(up, timeout=3.0, connect=1.0):
        return running

    monkeypatch.setattr(pm, "service_healthy", healthy)
    monkeypatch.setattr(pm, "ssh_systemctl", systemctl)
    pm.touch(service="qwen3-tts", force=True)
    t = utcnow()
    run(pm.watchdog_step(t + timedelta(minutes=5)))
    assert calls == []
    run(pm.watchdog_step(t + timedelta(minutes=11)))
    run(pm.watchdog_step(t + timedelta(minutes=20)))
    assert calls == [("stop", "qwen3-tts.service")]

    # Its installer or somebody by hand starts it: the idle time begins anew.
    running = True
    run(pm.watchdog_step(t + timedelta(minutes=30)))
    run(pm.watchdog_step(t + timedelta(minutes=39)))
    assert len(calls) == 1
    run(pm.watchdog_step(t + timedelta(minutes=41)))
    assert len(calls) == 2


# ── SSH ─────────────────────────────────────────────────────────────────


class _Proc:
    def __init__(self, rc, err=b""):
        self.returncode, self.err = rc, err

    async def communicate(self):
        return b"", self.err

    def kill(self):
        pass


def _fake_exec(monkeypatch, rc, err=b"", seen=None):
    async def fake_exec(*args, **kw):
        if seen is not None:
            seen["args"] = args
        return _Proc(rc, err)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)


def test_in_use_exit_status_is_reported(pm, monkeypatch):
    _fake_exec(monkeypatch, IN_USE)
    assert run(pm.ssh_shutdown()) == (False, "in use")
    assert "loginctl" in SHUTDOWN_CMD and "IdleHint" in SHUTDOWN_CMD and "sudo shutdown -h now" in SHUTDOWN_CMD


def test_ssh_runs_in_batch_mode(pm, monkeypatch):
    """Without BatchMode ssh can sit at a prompt until the timeout."""
    seen = {}
    _fake_exec(monkeypatch, 0, seen=seen)
    assert run(pm.ssh_shutdown()) == (True, "")
    assert "BatchMode=yes" in seen["args"] and "ConnectTimeout=5" in seen["args"]
    assert "pb@10.0.0.5" in seen["args"] and seen["args"][-1] == PowerManager.remote_command(SHUTDOWN_CMD)


def test_connection_closed_by_the_going_host_is_success(pm, monkeypatch):
    _fake_exec(monkeypatch, 255, b"Connection to 10.0.0.5 closed by remote host.\n")
    assert run(pm.ssh_shutdown()) == (True, "")
    _fake_exec(monkeypatch, 255, b"ssh: connect to host 10.0.0.5 port 22: No route to host\n")
    assert run(pm.ssh_shutdown()) == (False, "ssh: connect to host 10.0.0.5 port 22: No route to host")


def test_systemctl_refuses_odd_unit_names(pm, monkeypatch):
    seen = {}
    _fake_exec(monkeypatch, 0, seen=seen)
    assert run(pm.ssh_systemctl("start", "x; rm -rf /")) == (False, "refused")
    assert run(pm.ssh_systemctl("restart", "ollama.service")) == (False, "refused")
    assert run(pm.ssh_systemctl("start", "ollama.service")) == (True, "")
    assert seen["args"][-1] == PowerManager.remote_command("sudo -n /usr/bin/systemctl start ollama.service")


def test_the_remote_command_survives_any_login_shell():
    """fish (the GPU host's login shell) cannot parse SHUTDOWN_CMD itself."""
    import base64
    import re

    wrapped = PowerManager.remote_command(SHUTDOWN_CMD)
    assert re.fullmatch(r"echo [A-Za-z0-9+/=]+ \| base64 -d \| sh", wrapped)
    assert base64.b64decode(wrapped.split()[1]).decode() == SHUTDOWN_CMD
