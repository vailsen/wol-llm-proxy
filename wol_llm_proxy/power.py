"""Power state, wake and idle shutdown of the GPU host.

Ported from PaperlessBrain `services/wol.py` (`ensure_awake`) and
`services/ollama_watchdog.py` (`on_wol`, `touch`, `shutdown_due`,
`watchdog_step`, `_ssh_shutdown`, `SHUTDOWN_CMD`). Every rule below comes from
a real failure there; keep them:

- Ownership: `wol_active` is set only when the proxy sent the packet itself
  *and* the host did not answer before. A host that was already on, or that
  someone switched on, is never shut down.
- The state lives in `state.json` (file lock, atomic replace), so a restart
  does not forget a wake.
- No shutdown while a request is in flight (a long stream or a pull).
- Idle profiles: a wake by a background request (`X-Idle-Profile: background`)
  sleeps again after `background_idle_minutes`; one normal request hands the
  host back to `idle_shutdown_minutes` (PaperlessBrain's `wol_by=worker`).
- `SHUTDOWN_CMD` refuses while someone is active at the seat (exit 75): then
  the host is theirs, `wol_active=false`, no retry.
- SSH runs with `BatchMode=yes` (a password prompt used to "succeed" by
  timeout). Exit 255 with "closed by remote host"/"Connection reset" is a
  host going down, i.e. success.
- After an accepted shutdown the host is off once it stays silent for
  `OFF_AFTER_S`; `verify_after_s` is the latest check that it is gone.
  Still up → someone switched it back on → leave it on, never retry.
- A failed shutdown keeps `wol_active` and is retried after `retry_after_s`.
- A manual wake belongs to the person: no idle shutdown (`adopt`).
- The timer is an order, not a guess: it also applies to a host the proxy does
  not own and skips the seat check. A request in flight, a hold or a busy host
  postpones it. It dies with the session: once the host has been off, an old
  timer must not shut down the next one.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import time
from datetime import datetime, timedelta, timezone

import httpx

from . import wol
from .config import Config, Upstream
from .events import EventLog
from .state import StateStore, parse_dt

log = logging.getLogger("wol_llm_proxy.power")

BACKGROUND = "background"
DEFAULT = "default"

#: After an accepted shutdown the host counts as off once it has been silent this long.
OFF_AFTER_S = 15
#: How often the watchdog looks while a shutdown is under way.
PENDING_CHECK_S = 5
#: Exit status of `SHUTDOWN_CMD` when someone is using the machine at its seat.
IN_USE = 75
#: The idle shutdown, run on the host: refuse while a local desktop session is
#: active and not idle (logind: class user, on a seat, foreground, IdleHint no
#: — desktops set the hint once the screen idles). The watchdog cannot see a
#: person at the keyboard; at 01:14 one night it shut the PC down under its
#: owner, who had switched it back on after the worker's wake. A host without
#: logind has no sessions to list and shuts down as before.
#: A locked session counts as unused: with autologin there is always a session,
#: and nobody sits behind the lock screen.
SHUTDOWN_CMD = (
    "for s in $(loginctl list-sessions --no-legend 2>/dev/null | awk '{print $1}'); do "
    'c=$(loginctl show-session "$s" -p Class --value); '
    'a=$(loginctl show-session "$s" -p Active --value); '
    'i=$(loginctl show-session "$s" -p IdleHint --value); '
    'l=$(loginctl show-session "$s" -p LockedHint --value); '
    'st=$(loginctl show-session "$s" -p Seat --value); '
    f'[ "$c" = user ] && [ "$a" = yes ] && [ -n "$st" ] && [ "$i" = no ] && [ "$l" != yes ] && exit {IN_USE}; '
    "done; sudo shutdown -h now"
)

#: On request of a person who was told that the host may be in use.
FORCE_SHUTDOWN_CMD = "sudo shutdown -h now"

#: A host unreachable for this long is off, not rebooting: its timer is void.
TIMER_VOID_AFTER_S = 300.0

#: `touch()` writes the file at most this often; the idle window is minutes.
TOUCH_WRITE_INTERVAL_S = 2.0

_UNIT_RE = re.compile(r"^[A-Za-z0-9@._-]+$")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class PowerManager:
    def __init__(self, cfg: Config, store: StateStore | None = None):
        self.cfg = cfg
        self.store = store or StateStore(cfg.state_path)
        self.events = EventLog(cfg.events_path)
        self._down_since: datetime | None = None
        self.inflight = 0
        self.inflight_by: dict[str, int] = {}
        self._wake_task: asyncio.Task | None = None
        self._wake_lock = asyncio.Lock()
        self._service_locks: dict[str, asyncio.Lock] = {}
        self._probe: tuple[float, bool] | None = None
        self._last_touch_write = 0.0
        self._last_activity_mem: datetime | None = None
        self._watchdog_task: asyncio.Task | None = None
        #: Since when the host has not answered after an accepted shutdown.
        self._silent_since: datetime | None = None

    def reconfigure(self, cfg: Config) -> None:
        """Use new settings; what is known about the host stays."""
        if cfg.host.address != self.cfg.host.address:
            self._probe = None
        self.cfg = cfg

    # ── state ────────────────────────────────────────────────────────────

    def state(self) -> dict:
        d = self.store.read()
        last = parse_dt(d.get("last_activity"))
        if self._last_activity_mem and (last is None or self._last_activity_mem > last):
            last = self._last_activity_mem
        return {
            "wol_active": bool(d.get("wol_active")),
            "last_activity": last,
            "idle_profile": d.get("idle_profile", DEFAULT),
            "shutdown_pending_since": parse_dt(d.get("shutdown_pending_since")),
            "shutdown_retry_at": parse_dt(d.get("shutdown_retry_at")),
            "shutdown_error": d.get("shutdown_error", ""),
            "last_shutdown_reason": d.get("last_shutdown_reason", ""),
            "shutdown_at": parse_dt(d.get("shutdown_at")),
            "holds": d.get("holds", {}),
            "keep_off": bool(d.get("keep_off")),
            "service_last_used": d.get("service_last_used", {}),
            "service_stopped": d.get("service_stopped", {}),
        }

    def on_wol(self, profile: str = DEFAULT, now: datetime | None = None) -> None:
        """Record a wake the proxy itself sent to a host that was off."""
        now = now or utcnow()
        self.store.update(
            wol_active=True, last_activity=now.isoformat(),
            idle_profile=BACKGROUND if profile == BACKGROUND else DEFAULT,
            # A fresh wake starts clean: no leftover retry or verification.
            shutdown_pending_since=None, shutdown_retry_at=None, shutdown_error="",
            woken_at=now.isoformat(), shutdown_at=None,
        )
        self._last_activity_mem = now
        self._last_touch_write = time.monotonic()

    # ── manual control ──────────────────────────────────────────────────

    def adopt(self) -> None:
        """The host belongs to a person now: no idle shutdown."""
        self.store.update(wol_active=False, shutdown_retry_at=None)

    def set_keep_off(self, on: bool) -> None:
        """Requests do not wake the host until a person wakes it or clears this."""
        self.store.update(keep_off=on)

    async def manual_wake(self, by: str = "", hours: float | None = None) -> str:
        self.set_keep_off(False)
        result = await self.ensure_awake(DEFAULT, why="manual wake (/proxy/wake)", by=by)
        if result in ("up", "woken"):
            self.adopt()
            if hours:
                self.set_timer(utcnow() + timedelta(hours=hours), by)
        return result

    def set_timer(self, at: datetime | None, by: str = "") -> None:
        self.store.update(shutdown_at=at.isoformat() if at else None, shutdown_at_by=by)

    def set_hold(self, name: str, until: datetime | None, why: str = "", by: str = "") -> None:
        """Keep the host awake until `until`; None releases the hold."""
        self.store.update(holds={name: {"until": until.isoformat(), "why": why, "by": by} if until else None})

    def active_holds(self, now: datetime | None = None) -> dict[str, dict]:
        now = now or utcnow()
        return {n: h for n, h in self.state()["holds"].items()
                if h and (until := parse_dt(h.get("until"))) and until > now}

    async def host_busy(self) -> bool:
        """Does the host's agent report a stream or a running coding agent? No
        agent or no answer means no: a dead agent must not keep the host on."""
        h = self.cfg.host
        if not h.agent_url:
            return False
        try:
            async with httpx.AsyncClient(timeout=3.0) as c:
                r = await c.get(h.agent_url.rstrip("/") + "/busy",
                                headers={"authorization": f"Bearer {h.agent_token}"})
                return r.status_code == 200 and bool(r.json().get("busy"))
        except Exception:
            return False

    async def _timer_step(self, now: datetime) -> str | None:
        """The shutdown timer. None when there is nothing to do."""
        at = self.state()["shutdown_at"]
        if at is None:
            self._down_since = None
            return None
        if self._wake_task and not self._wake_task.done():
            return None
        if not await self.host_reachable():
            self._down_since = self._down_since or now
            if (now - self._down_since).total_seconds() >= TIMER_VOID_AFTER_S:
                self.set_timer(None)
            return None
        self._down_since = None
        if now < at:
            return None
        if self.inflight > 0 or self.active_holds(now) or await self.host_busy():
            return "postponed"
        ok, why = await self.ssh_shutdown(force=True)
        if not ok:
            log.warning("shutdown by timer failed: %s", why)
            self.store.update(shutdown_error=why)
            return "failed"
        self.store.update(wol_active=False, shutdown_at=None, shutdown_pending_since=now.isoformat(),
                          shutdown_error="", shutdown_retry_at=None, last_shutdown_reason="timer")
        self._probe = None
        self.events.add("shutdown", self.store.read().get("shutdown_at_by") or "", "timer")
        return "shutdown"

    def touch(self, profile: str = DEFAULT, service: str = "", now: datetime | None = None,
              force: bool = False) -> None:
        """An activity request just started or ended."""
        now = now or utcnow()
        self._last_activity_mem = now
        changes: dict = {}
        if profile != BACKGROUND and self.store.read().get("idle_profile") == BACKGROUND:
            # A normal request: a background wake gets the normal idle time.
            changes["idle_profile"] = DEFAULT
            force = True
        mono = time.monotonic()
        if not force and mono - self._last_touch_write < TOUCH_WRITE_INTERVAL_S:
            return
        self._last_touch_write = mono
        changes["last_activity"] = now.isoformat()
        if service:
            changes["service_last_used"] = {service: now.isoformat()}
            changes["service_stopped"] = {service: False}
        try:
            self.store.update(**changes)
        except OSError as exc:
            log.warning("could not write state: %s", exc)

    def begin(self, service: str, profile: str) -> None:
        self.inflight += 1
        self.inflight_by[service] = self.inflight_by.get(service, 0) + 1
        self.touch(profile, service, force=True)

    def end(self, service: str, profile: str) -> None:
        self.inflight = max(0, self.inflight - 1)
        self.inflight_by[service] = max(0, self.inflight_by.get(service, 0) - 1)
        self.touch(profile, service, force=True)

    # ── probing ─────────────────────────────────────────────────────────

    async def _tcp_open(self, host: str, port: int, timeout: float = 3.0) -> bool:
        try:
            _r, w = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
            w.close()
            return True
        except Exception:
            return False

    async def host_reachable(self, timeout: float = 3.0) -> bool:
        """Does the host itself answer (any probe port)?"""
        h = self.cfg.host
        results = await asyncio.gather(*(self._tcp_open(h.address, p, timeout) for p in h.probe_ports))
        up = any(results)
        self._probe = (time.monotonic(), up)
        return up

    async def is_up_cached(self) -> bool:
        if self._probe and time.monotonic() - self._probe[0] < self.cfg.power.probe_cache_s:
            return self._probe[1]
        return await self.host_reachable(timeout=1.5)

    async def service_healthy(self, up: Upstream, timeout: float = 3.0, connect: float = 1.0) -> bool:
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=min(timeout, connect))) as c:
                r = await c.get(up.base_url.rstrip("/") + up.health_path, headers=up.auth_headers())
                return r.status_code < 500
        except Exception:
            return False

    def host_status(self) -> str:
        if self._wake_task and not self._wake_task.done():
            return "waking"
        if self.store.read().get("shutdown_pending_since"):
            return "shutting_down"
        if self._probe is None:
            return "unknown"
        return "up" if self._probe[1] else "asleep"

    # ── wake ────────────────────────────────────────────────────────────

    async def ensure_awake(self, profile: str = DEFAULT, why: str = "a request", by: str = "") -> str:
        """Make sure the host answers, waking it if it does not. Single-flight:
        concurrent callers share one wake. Returns "up" | "woken" | "timeout",
        or "kept_off" | "no_mac" for a host that is off and may or can not be woken."""
        async with self._wake_lock:
            if self._wake_task is None or self._wake_task.done():
                self._wake_task = asyncio.create_task(self._wake(profile, why, by))
            task = self._wake_task
        return await asyncio.shield(task)

    async def _wait_while_shutting_down(self) -> bool:
        """A shutdown was just accepted and the host may still answer while it
        goes down. Wait for it to go before waking it again. Returns False when
        it is still up after the verify window (someone switched it back on)."""
        p = self.cfg.power
        pending = self.state()["shutdown_pending_since"]
        if not pending:
            return True
        deadline = pending + timedelta(seconds=p.verify_after_s)
        while utcnow() < deadline:
            if not await self.host_reachable():
                return True
            await asyncio.sleep(p.poll_interval_s)
        return not await self.host_reachable()

    async def _wake(self, profile: str, why: str, by: str = "") -> str:
        p, h = self.cfg.power, self.cfg.host
        if self.state()["shutdown_pending_since"]:
            if not await self._wait_while_shutting_down():
                log.info("%s still answers after the shutdown command — someone is using it, leaving it on",
                         h.address)
                self.store.update(wol_active=False, shutdown_pending_since=None, shutdown_retry_at=None,
                                  shutdown_error="host was on again after the shutdown — left on")
                return "up"
        if await self.host_reachable():
            return "up"
        if self.state()["keep_off"]:
            return "kept_off"
        if not h.mac:
            return "no_mac"
        broadcast = self.cfg.broadcast()
        wol.send_magic_packet(h.mac, broadcast, h.wol_port)
        self.on_wol(profile)
        self.events.add("wake", by, why)
        log.info("waking %s for %s (magic packet to %s, profile %s)", h.address, why, broadcast, profile)
        started = last_sent = time.monotonic()
        while time.monotonic() - started < p.wake_timeout_s:
            await asyncio.sleep(p.poll_interval_s)
            if await self.host_reachable():
                log.info("%s answers after %d s", h.address, int(time.monotonic() - started))
                return "woken"
            if p.resend_wol_every_s and time.monotonic() - last_sent >= p.resend_wol_every_s:
                wol.send_magic_packet(h.mac, broadcast, h.wol_port)
                last_sent = time.monotonic()
        log.warning("%s did not answer within %d s of the wake", h.address, int(p.wake_timeout_s))
        self.store.update(shutdown_error=f"host did not answer within {int(p.wake_timeout_s)} s of the wake")
        return "timeout"

    async def ensure_service(self, up: Upstream, *, just_woken: bool = False) -> bool:
        """The host is up; make sure the service this route needs answers,
        starting its systemd unit over SSH if it stays down."""
        if await self.service_healthy(up):
            return True
        lock = self._service_locks.setdefault(up.name, asyncio.Lock())
        async with lock:
            p = self.cfg.power
            if just_woken:
                # Freshly booted: give it a moment to come up by itself.
                deadline = time.monotonic() + p.service_boot_grace_s
                while time.monotonic() < deadline:
                    if await self.service_healthy(up):
                        return True
                    await asyncio.sleep(p.poll_interval_s)
            if await self.service_healthy(up):
                return True
            if up.systemd_unit:
                t0 = time.monotonic()
                ok, why = await self.ssh_systemctl("start", up.systemd_unit)
                log.info("starting %s on the host: %s (%.1f s)", up.systemd_unit, "ok" if ok else why,
                         time.monotonic() - t0)
                if not ok:
                    self.store.update(shutdown_error=f"could not start {up.systemd_unit}: {why}")
            deadline = time.monotonic() + p.service_start_timeout_s
            while time.monotonic() < deadline:
                if await self.service_healthy(up):
                    self.store.update(service_stopped={up.name: False})
                    return True
                await asyncio.sleep(p.poll_interval_s)
            log.warning("%s did not become healthy", up.name)
            return False

    # ── SSH ─────────────────────────────────────────────────────────────

    def _ssh_args(self) -> list[str]:
        h = self.cfg.host
        args = [
            "ssh",
            "-o", "ConnectTimeout=5",
            "-o", "BatchMode=yes",
            "-p", str(h.ssh_port),
        ]
        if h.known_hosts:
            args += ["-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={h.known_hosts}"]
        else:
            args += ["-o", "StrictHostKeyChecking=no"]
        if h.ssh_key:
            args += ["-i", h.ssh_key, "-o", "IdentitiesOnly=yes"]
        args.append(f"{h.ssh_user}@{h.address}")
        return args

    @staticmethod
    def remote_command(command: str) -> str:
        """sshd hands the command to the user's login shell. On the GPU host
        that is fish, which cannot parse the POSIX `SHUTDOWN_CMD` (exit 127 —
        the shutdown would fail forever). Ship it base64-encoded into `sh`:
        works under any login shell, no quoting, and `sh`'s exit status (75,
        0, …) is the pipeline's."""
        b64 = base64.b64encode(command.encode()).decode()
        return f"echo {b64} | base64 -d | sh"

    async def _ssh(self, command: str, timeout: float = 15.0) -> tuple[int | None, str]:
        """Run `command` (POSIX sh) on the host. Returns `(returncode, last
        stderr line)`; returncode None when ssh could not run or timed out."""
        try:
            proc = await asyncio.create_subprocess_exec(
                *self._ssh_args(), self.remote_command(command),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            except asyncio.TimeoutError:
                proc.kill()
                return None, f"ssh did not finish within {int(timeout)} s"
        except Exception as exc:
            return None, f"ssh could not run: {exc}"
        detail = (err or b"").decode(errors="replace").strip().splitlines()
        return proc.returncode, (detail[-1] if detail else "")

    async def ssh_shutdown(self, force: bool = False) -> tuple[bool, str]:
        """Run `SHUTDOWN_CMD`. `(True, "")` when accepted (or the connection
        dropped because the host went down), `(False, "in use")` when someone
        is at the machine, `(False, reason)` otherwise. `force` skips the
        check for someone at the machine."""
        if not self.cfg.host.ssh_user:
            return False, "no host.ssh_user configured"
        rc, last = await self._ssh(FORCE_SHUTDOWN_CMD if force else SHUTDOWN_CMD)
        if rc is None:
            return False, last
        if rc == 0:
            return True, ""
        if rc == IN_USE:
            return False, "in use"
        # The host closing the connection while it shuts down is success.
        if rc == 255 and re.search(r"closed by remote host|Connection reset", last, re.I):
            return True, ""
        return False, last or f"ssh exited with {rc}"

    async def ssh_systemctl(self, action: str, unit: str) -> tuple[bool, str]:
        if action not in ("start", "stop") or not _UNIT_RE.match(unit):
            return False, "refused"
        if not self.cfg.host.ssh_user:
            return False, "no host.ssh_user configured"
        rc, last = await self._ssh(f"sudo -n /usr/bin/systemctl {action} {unit}", timeout=60.0)
        if rc == 0:
            return True, ""
        return False, last or f"ssh exited with {rc}"

    # ── idle shutdown ───────────────────────────────────────────────────

    def idle_minutes_for(self, profile: str) -> float:
        p = self.cfg.power
        return p.background_idle_minutes if profile == BACKGROUND else p.idle_shutdown_minutes

    def shutdown_due(self, now: datetime | None = None) -> bool:
        s = self.state()
        if not s["wol_active"] or s["last_activity"] is None:
            return False
        if self.inflight > 0:
            return False
        now = now or utcnow()
        if s["shutdown_retry_at"] and now < s["shutdown_retry_at"]:
            return False
        return now - s["last_activity"] > timedelta(minutes=self.idle_minutes_for(s["idle_profile"]))

    async def watchdog_step(self, now: datetime | None = None) -> str:
        """One check. Returns what it did (for tests and the log):
        `idle` | `busy` | `shutdown` | `failed` | `verified` | `still_up` | `in_use`."""
        now = now or utcnow()
        p, host = self.cfg.power, self.cfg.host.address
        s = self.state()
        pending = s["shutdown_pending_since"]
        if pending:
            up = await self.host_reachable()
            if (now - pending).total_seconds() < p.verify_after_s:
                # Off as soon as it stays silent, so that nobody has to wait
                # for the whole verify window before waking it again.
                if up or self._silent_since is None:
                    self._silent_since = None if up else now
                    return "idle"
                if (now - self._silent_since).total_seconds() < OFF_AFTER_S:
                    return "idle"
            self._silent_since = None
            if up:
                # Up again after an accepted shutdown: almost always a person
                # who switched it back on — theirs now, never shut down again.
                log.info("%s still answers %ds after the shutdown command — someone is using it, leaving it on",
                         host, int(p.verify_after_s))
                self.store.update(wol_active=False, shutdown_pending_since=None, shutdown_retry_at=None,
                                  shutdown_error="host was on again after the shutdown — left on")
                return "still_up"
            self.store.update(shutdown_pending_since=None, shutdown_error="")
            log.info("%s is off", host)
            return "verified"
        self._silent_since = None
        await self._idle_stop_services(now)
        timer = await self._timer_step(now)
        if timer:
            return timer
        if s["wol_active"] and self.inflight > 0:
            return "busy"
        if not self.shutdown_due(now):
            return "idle"
        if self.active_holds(now) or await self.host_busy():
            # Counts as use: the idle time starts again when it ends.
            self.touch(s["idle_profile"], now=now, force=True)
            return "busy"
        idle_min = int((now - s["last_activity"]).total_seconds() // 60)
        reason = f"idle {idle_min} min, profile {s['idle_profile']} (limit {self.idle_minutes_for(s['idle_profile']):g} min)"
        log.info("shutting down %s: %s", host, reason)
        ok, why = await self.ssh_shutdown()
        if not ok and why == "in use":
            log.info("%s is in use at its seat — not shutting down, leaving it on", host)
            self.store.update(wol_active=False, shutdown_pending_since=None, shutdown_retry_at=None,
                              shutdown_error="", last_shutdown_reason="refused: in use at the seat")
            return "in_use"
        if ok:
            self.store.update(wol_active=False, shutdown_pending_since=now.isoformat(), shutdown_error="",
                              shutdown_retry_at=None, last_shutdown_reason=reason)
            self._probe = None
            self.events.add("shutdown", "", reason)
            return "shutdown"
        # Keep `wol_active`: a failed shutdown must be retried, not forgotten.
        log.warning("shutdown failed: %s — retrying in %d min", why, int(p.retry_after_s // 60))
        self.store.update(shutdown_error=why,
                          shutdown_retry_at=(now + timedelta(seconds=p.retry_after_s)).isoformat())
        return "failed"

    async def _idle_stop_services(self, now: datetime) -> None:
        """Stop only a service that has `idle_stop_minutes` (e.g. to free the
        TTS VRAM) once the proxy has not used it for that long."""
        s = None
        for up in self.cfg.upstreams.values():
            if not (up.enabled and up.systemd_unit and up.idle_stop_minutes):
                continue
            s = s or self.state()
            last = parse_dt(s["service_last_used"].get(up.name))
            if self.inflight_by.get(up.name):
                continue
            if last is None or s["service_stopped"].get(up.name):
                # Not running as far as we know. Started by hand or by its
                # installer, it counts as used now and is stopped when idle.
                if await self.service_healthy(up):
                    log.info("%s runs, though the proxy did not start it", up.name)
                    self.store.update(service_last_used={up.name: now.isoformat()}, service_stopped={up.name: False})
                continue
            if now - last <= timedelta(minutes=up.idle_stop_minutes):
                continue
            if not await self.host_reachable():
                continue
            ok, why = await self.ssh_systemctl("stop", up.systemd_unit)
            log.info("stopping idle %s (%g min unused): %s", up.systemd_unit, up.idle_stop_minutes,
                     "ok" if ok else why)
            if ok:
                self.store.update(service_stopped={up.name: True})

    async def manual_shutdown(self, force: bool = False, by: str = "") -> tuple[bool, str]:
        ok, why = await self.ssh_shutdown(force=True) if force else await self.ssh_shutdown()
        if ok:
            self.store.update(wol_active=False, shutdown_pending_since=utcnow().isoformat(),
                              shutdown_retry_at=None, shutdown_error="", shutdown_at=None,
                              last_shutdown_reason="manual (/proxy/shutdown)")
            self._probe = None
            self.events.add("shutdown", by, "manual (/proxy/shutdown)")
        return ok, why

    async def watchdog(self) -> None:
        """Background task: check once a minute, outlive any failed check.
        After a shutdown check often, to notice quickly that the host is off."""
        slept = 0.0
        while True:
            await asyncio.sleep(min(PENDING_CHECK_S, self.cfg.power.watchdog_interval_s))
            slept += PENDING_CHECK_S
            if slept < self.cfg.power.watchdog_interval_s and not self.store.read().get("shutdown_pending_since"):
                continue
            slept = 0.0
            try:
                await self.watchdog_step()
            except Exception as exc:  # the watchdog must outlive one bad check
                log.error("watchdog check failed: %s: %s", type(exc).__name__, exc)
