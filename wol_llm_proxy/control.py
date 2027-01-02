"""`/proxy/...`: status and power control for other programs (bearer token).
Programs need not know the hosts. Without `?host=` a shutdown means every host
that is set to obey it (`remote_shutdown`), everything else the preferred host."""

from __future__ import annotations

import asyncio
import hmac
import re
from datetime import timedelta

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .core import Core, HostRuntime
from .http import error, json_body
from .power import DEFAULT, utcnow

MAX_TIMER_HOURS = 48
MAX_HOLD_HOURS = 24
_HOLD_NAME = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


def _text(opts: dict, key: str) -> str:
    return str(opts.get(key) or "")[:80]


def _in_range(value, top: float) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value <= top


async def host_status(h: HostRuntime, services: bool = True) -> dict:
    power = h.power
    up = await power.is_up_cached()
    s = power.state()
    ups = h.cfg.upstreams
    health: dict[str, str] = {}
    checks = {n: u for n, u in ups.items() if u.enabled}
    if services and up:
        # A firewall drops what asks for a stopped service: do not wait long for it.
        res = await asyncio.gather(*(power.service_healthy(u, timeout=2, connect=0.4) for u in checks.values()))
        health = {n: ("up" if ok else "down") for n, ok in zip(checks, res)}
    elif services:
        health = {n: "down" for n in checks}
    health.update({n: "disabled" for n, u in ups.items() if not u.enabled})
    host = power.host_status()
    if host == "unknown":
        host = "up" if up else "asleep"

    def iso(key):
        return s[key].isoformat() if s[key] else None

    return {
        "host": host,
        "woken_by_proxy": s["wol_active"],
        "last_activity": iso("last_activity"),
        "idle_profile": s["idle_profile"],
        "idle_minutes": power.idle_minutes_for(s["idle_profile"]),
        "inflight": power.inflight,
        "gpu_holder": h.gpu.holder,
        "services": health,
        "last_error": s["shutdown_error"] or None,
        "last_shutdown_reason": s["last_shutdown_reason"] or None,
        "shutdown_retry_at": iso("shutdown_retry_at"),
        "shutdown_at": iso("shutdown_at"),
        "holds": power.active_holds(),
        "keep_off": s["keep_off"],
    }


#: `/proxy/status` of a proxy that has no host yet.
NO_HOST = {"host": "none", "inflight": 0, "services": {}, "holds": {}}


def add_routes(app: FastAPI, core: Core) -> None:
    def refuse(request: Request) -> JSONResponse | None:
        auth = request.headers.get("authorization", "")
        token = core.cfg.token
        if token and auth.startswith("Bearer ") and hmac.compare_digest(
                auth[7:].strip().encode(), token.encode()):
            return None
        return error(401, "bearer token required")

    def runtime(request: Request) -> HostRuntime | None:
        name = request.query_params.get("host")
        return core.hosts.get(name) if name else min(
            core.hosts.values(), key=lambda h: h.cfg.host.priority, default=None)

    def guarded(handler):
        """Token, then the host; the handler gets both."""
        async def route(request: Request):
            no = refuse(request)
            if no:
                return no
            h = runtime(request)
            return await handler(request, h) if h else error(404, "no such host")
        return route

    @app.get("/proxy/status")
    async def status(request: Request, services: bool = True):
        # services=false skips the health checks: a stopped service costs its full timeout.
        if request.query_params.get("host"):
            h = runtime(request)
            return await host_status(h, services) if h else error(404, "no such host")
        names = list(core.hosts)
        all_ = dict(zip(names, await asyncio.gather(*(host_status(core.hosts[n], services) for n in names))))
        if not all_:
            return NO_HOST
        first = all_[runtime(request).name]
        if len(all_) == 1:
            return first
        return {**first, "hosts": all_, "inflight": core.inflight,
                "services": {n: v for s in all_.values() for n, v in s["services"].items()}}

    @app.post("/proxy/wake")
    @guarded
    async def wake(request: Request, h: HostRuntime):
        # Without a body: the proxy owns the wake and shuts down when idle.
        # {"mode": "manual"}: the host stays on; "hours" sets the shutdown timer,
        # "wait": false answers at once instead of when the host is up.
        power = h.power
        opts = await json_body(request)
        by = _text(opts, "by")
        if opts.get("mode", "auto") not in ("auto", "manual"):
            return error(400, "mode must be auto or manual")
        hours = opts.get("hours")
        if hours is not None and not _in_range(hours, MAX_TIMER_HOURS):
            return error(400, f"hours must be a number above 0 and up to {MAX_TIMER_HOURS}")
        if opts.get("mode") == "manual":
            job = core.spawn(power.manual_wake(by, hours))
        else:
            power.set_keep_off(False)
            job = core.spawn(power.ensure_awake(DEFAULT, why="manual wake (/proxy/wake)", by=by))
        if opts.get("wait") is False:
            return JSONResponse({"result": "waking"}, status_code=202)
        result = await asyncio.shield(job)
        if result == "no_mac":
            return error(409, "no MAC address configured for this host", result=result)
        if result not in ("up", "woken"):
            return error(503, "host did not answer within the wake timeout", result=result)
        return {"result": result, "woken_by_proxy": power.state()["wol_active"]}

    async def shut_down(h: HostRuntime, opts: dict) -> tuple[str, str]:
        """Result and, if it failed, the reason."""
        if not await h.power.host_reachable():
            return "already_off", ""
        # "force": the caller was told that someone may be using the host.
        ok, why = await h.power.manual_shutdown(force=opts.get("force") is True, by=_text(opts, "by"))
        return ("shutdown", "") if ok else ("in_use", "") if why == "in use" else ("failed", why)

    @app.post("/proxy/shutdown")
    async def shutdown(request: Request):
        no = refuse(request)
        if no:
            return no
        name = request.query_params.get("host")
        if name and name not in core.hosts:
            return error(404, "no such host")
        hosts = [h for n, h in core.hosts.items() if h.cfg.host.remote_shutdown and name in (None, "", n)]
        if not hosts:
            return error(403, "programs may not shut down this host" if name else
                         "no host is set to shut down on this command", result="not_allowed")
        opts = await json_body(request)
        done = dict(zip([h.name for h in hosts], await asyncio.gather(*(shut_down(h, opts) for h in hosts))))
        results = [r for r, _ in done.values()]
        more = {"hosts": {n: r for n, (r, _) in done.items()}} if len(core.hosts) > 1 else {}
        if "failed" in results:
            why = "; ".join(w for _, w in done.values() if w)
            return error(502, f"shutdown failed: {why}", result="failed", **more)
        if "in_use" in results:
            return error(409, "someone is active at the host's seat — not shutting down", result="in_use", **more)
        return {"result": "shutdown" if "shutdown" in results else "already_off", **more}

    @app.put("/proxy/timer")
    @guarded
    async def set_timer(request: Request, h: HostRuntime):
        """{"hours": 2}: shut down in two hours. {"extend_hours": 1}: one hour
        later than set."""
        opts = await json_body(request)
        now = utcnow()
        base, value = now, opts.get("hours")
        if value is None:
            value = opts.get("extend_hours")
            base = max(now, h.power.state()["shutdown_at"] or now)
        if not _in_range(value, MAX_TIMER_HOURS):
            return error(400, f"hours or extend_hours: a number above 0 and up to {MAX_TIMER_HOURS}")
        at = min(base + timedelta(hours=value), now + timedelta(hours=MAX_TIMER_HOURS))
        if not await h.power.host_reachable():
            return error(409, "the host is off")
        h.power.set_timer(at, _text(opts, "by"))
        return {"shutdown_at": at.isoformat()}

    @app.delete("/proxy/timer")
    @guarded
    async def clear_timer(request: Request, h: HostRuntime):
        h.power.set_timer(None)
        return {"shutdown_at": None}

    @app.put("/proxy/hold/{name}")
    @guarded
    async def set_hold(request: Request, h: HostRuntime):
        """Keep the host on. A hold always ends, so a forgotten one cannot keep
        the host on for good."""
        name = request.path_params["name"]
        opts = await json_body(request)
        hours = opts.get("hours", 12)
        if not _HOLD_NAME.match(name) or not _in_range(hours, MAX_HOLD_HOURS):
            return error(400, f"name: letters, digits, - and _; hours: above 0 and up to {MAX_HOLD_HOURS}")
        h.power.set_hold(name, utcnow() + timedelta(hours=hours), _text(opts, "why"), _text(opts, "by"))
        return {"holds": h.power.active_holds()}

    @app.delete("/proxy/hold/{name}")
    @guarded
    async def clear_hold(request: Request, h: HostRuntime):
        name = request.path_params["name"]
        if name in h.power.state()["holds"]:
            h.power.set_hold(name, None)
        return {"holds": h.power.active_holds()}

    @app.get("/proxy/events")
    @guarded
    async def events(request: Request, h: HostRuntime):
        try:
            limit = int(request.query_params.get("limit", 50))
        except ValueError:
            return error(400, "limit must be a number")
        return {"events": h.power.events.last(max(1, min(limit, 500)))}
