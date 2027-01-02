"""The web UI's own port: login, settings, live overview, static files."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import admin_engines, admin_hosts, admin_models, connect
from .activity import usage_soon as usage_of
from .auth import SESSION_S, Auth
from .control import host_status
from .core import Core, HostRuntime
from .http import error, json_body
from .listings import Listings
from .presets import PRESETS, preset_of
from .power import utcnow
from .settings import Conflict, Settings, needs_restart

log = logging.getLogger("wol_llm_proxy.admin")

COOKIE = "wol_session"
WEB = Path(__file__).parent / "web"
MAX_BODY = 1024 * 1024
OPEN_PATHS = {"/api/login", "/api/session"}
HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                               "frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}


def what_runs(h: HostRuntime, status: dict, loaded: dict[str, dict], usage: dict | None) -> list[dict]:
    """Every service of a host: what it is doing, its models in memory, its
    graphics memory, and the requests it is answering."""
    apps = ((usage or {}).get("gpu") or {}).get("apps") or []
    running = list(h.core.activity.running.values())
    out = []
    for u in h.cfg.upstreams.values():
        if not u.enabled:
            continue
        models = {m: x for m, x in loaded.items() if x["host"] == h.name and x["upstream"] == u.name}
        work = [r for r in running if r.get("service") == u.name]
        vram = sum(a.get("vram_gb") or 0 for a in apps if u.systemd_unit and a.get("unit") == u.systemd_unit)
        if h.power.inflight_by.get(u.name):
            state = "working"
        elif status["services"].get(u.name) != "up":
            state = "stopped"
        elif models:
            state = "asleep" if all(x["asleep"] for x in models.values()) else "loaded"
        else:
            state = "ready"
        out.append({"service": u.name, "state": state, "models": list(models), "vram_gb": round(vram, 1) or None,
                    "requests": [{"model": r["model"] if "model" in r else "", "key": r["key"], "ip": r["ip"],
                                  "seconds": round(utcnow().timestamp() - r["at"])} for r in work]})
    return out


def create_admin_app(core: Core, auth: Auth, settings: Settings, port: int = 8484, restart=None) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    listings = Listings(core)
    #: The config the ports were opened with.
    started = core.cfg
    saving = asyncio.Lock()

    async def change_settings(change) -> None:
        """A change the proxy makes itself. `change` gets the settings."""
        async with saving:
            now = settings.read()
            change(now["settings"])
            core.apply(settings.save(now["settings"], now["revision"]))

    async def learn_models() -> None:
        """New services: ask at once which models they have."""
        for name, h in list(core.hosts.items()):
            if await h.power.is_up_cached():
                await listings.refresh(name)

    def refusal(request: Request) -> JSONResponse | None:
        if not request.url.path.startswith("/api/"):
            return None
        if request.method not in ("GET", "HEAD"):
            # A page elsewhere must not act in the admin's name.
            origin = request.headers.get("origin")
            if origin and urlsplit(origin).netloc != request.headers.get("host"):
                return error(403, "request from another site")
            if not request.headers.get("content-type", "").startswith("application/json"):
                return error(415, "send application/json")
            size = request.headers.get("content-length", "")
            if not size.isdigit() or int(size) > MAX_BODY:
                return error(413, "body missing or too large")
        if request.url.path not in OPEN_PATHS and not auth.valid(request.cookies.get(COOKIE)):
            return error(401, "log in first")
        return None

    @app.middleware("http")
    async def guard(request: Request, call_next):
        response = refusal(request) or await call_next(request)
        response.headers.update(HEADERS)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/api/session")
    async def session(request: Request):
        ok = auth.valid(request.cookies.get(COOKIE))
        return {"logged_in": ok, "username": auth.username if ok else None}

    @app.post("/api/login")
    async def login(request: Request):
        client = request.client.host if request.client else ""
        if auth.blocked(client):
            return error(429, "too many wrong logins, wait a few minutes")
        data = await json_body(request)
        auth.count_attempt(client)
        if not await asyncio.to_thread(auth.check, str(data.get("username") or ""), str(data.get("password") or "")):
            log.warning("wrong login from %s", client)
            return error(401, "wrong name or password")
        response = JSONResponse({"logged_in": True, "username": auth.username})
        https = "https" in (request.url.scheme, request.headers.get("x-forwarded-proto"))
        response.set_cookie(COOKIE, auth.login(client), max_age=SESSION_S, httponly=True,
                            samesite="strict", secure=https)
        return response

    @app.post("/api/logout")
    async def logout(request: Request):
        auth.logout(request.cookies.get(COOKIE))
        response = JSONResponse({"logged_in": False})
        response.delete_cookie(COOKIE)
        return response

    @app.get("/api/overview")
    async def overview():
        names = list(core.hosts)
        states, loaded, usage = await asyncio.gather(
            asyncio.gather(*(host_status(core.hosts[n]) for n in names)), listings.loaded(),
            asyncio.gather(*(usage_of(core.hosts[n]) for n in names)))
        return {"revision": settings.revision(), "hosts": [{
            **s, "name": n, "now": what_runs(core.hosts[n], s, loaded, use), "label": core.cfg.hosts[n].label or n, "address": core.cfg.hosts[n].address,
            "usage": use,
            "can_wake": bool(core.cfg.hosts[n].mac), "can_shut_down": bool(core.cfg.hosts[n].ssh_user),
            "loaded": [{"model": m, "upstream": x["upstream"], "asleep": x["asleep"]}
                       for m, x in loaded.items() if x["host"] == n],
        } for n, s, use in zip(names, states, usage)], "restart_needed": needs_restart(started, core.cfg)}

    @app.get("/api/presets")
    async def presets():
        return {"presets": PRESETS, "of": {n: preset_of(n) for n in core.cfg.upstreams}}

    @app.post("/api/restart")
    async def restart_when_idle():
        """For settings that count from the start only. Answers finish first."""
        if not restart:
            return error(501, "restart the proxy by hand")

        async def later():
            while core.inflight:
                await asyncio.sleep(1)
            restart()
        core.spawn(later())
        return {"ok": True, "waiting_for": core.inflight}

    @app.get("/api/settings")
    async def read_settings():
        return settings.read()

    @app.put("/api/settings")
    async def save_settings(request: Request):
        data = await json_body(request)
        async with saving:
            try:
                cfg = settings.save(data.get("settings"), str(data.get("revision") or ""))
            except Conflict:
                return error(409, "the settings were changed meanwhile, reload the page")
            except ValueError as exc:
                return error(400, str(exc))
            except OSError as exc:
                return error(500, f"could not write {settings.path}: {exc.strerror}")
            core.apply(cfg)
            core.spawn(learn_models())
        log.info("settings changed in the web UI")
        return {**settings.read(), "restart_needed": needs_restart(started, cfg)}

    @app.get("/api/connect")
    async def connect_info(request: Request):
        return connect.describe(core.cfg, request.url.hostname or core.cfg.listen_host)

    admin_hosts.add_routes(app, core, port, change_settings)
    admin_models.add_routes(app, core, listings)
    admin_engines.add_routes(app, core, listings)

    # ── what happened ───────────────────────────────────────────────────

    def key_names() -> list[str]:
        """Of today's keys, and of deleted ones that are still in the log."""
        names = {k["name"] for k in core.keys.list()} | set(core.activity.keys())
        return sorted(names - {""}, key=str.lower) + [""]

    @app.get("/api/history")
    async def history(hours: float = 24, key: str | None = None):
        """`key`: the name of an API key; empty: requests without one."""
        return {**core.activity.history(min(max(hours, 0.1), 24 * 31), key=key), "keys": key_names()}

    @app.get("/api/log")
    async def request_log(before: int | None = None, find: str = "", key: str | None = None):
        return {"requests": core.activity.log(before, find.strip()[:100], key=key), "keys": key_names()}

    @app.get("/api/clients")
    async def clients(hours: float = 24, key: str | None = None):
        return {"clients": core.activity.clients(min(max(hours, 0.1), 24 * 366), key), "keys": key_names()}

    # ── API keys of the clients ─────────────────────────────────────────

    def key_changes(data: dict) -> dict:
        out = {}
        if "name" in data:
            out["name"] = str(data["name"] or "").strip()[:60]
            if not out["name"]:
                raise ValueError("give the key a name")
        if "services" in data:
            out["services"] = data["services"]
            if not isinstance(out["services"], list) or not set(map(str, out["services"])) <= set(core.cfg.upstreams):
                raise ValueError("unknown service")
        if "enabled" in data:
            out["enabled"] = data["enabled"] is True
        return out

    @app.get("/api/keys")
    async def list_keys():
        return {"keys": core.keys.list(), "require_api_key": core.cfg.access.require_api_key}

    @app.post("/api/keys")
    async def create_key(request: Request):
        try:
            new = key_changes({"name": "", **await json_body(request)})
        except ValueError as exc:
            return error(400, str(exc))
        ident, key = core.keys.create(new["name"], new.get("services"))
        return {"id": ident, "key": key}   # the only time it is shown

    @app.patch("/api/keys/{ident}")
    async def change_key(ident: str, request: Request):
        try:
            changes = key_changes(await json_body(request))
        except ValueError as exc:
            return error(400, str(exc))
        return {"ok": True} if core.keys.change(ident, **changes) else error(404, "no such key")

    @app.post("/api/keys/{ident}/rotate")
    async def rotate_key(ident: str):
        key = core.keys.rotate(ident)
        return {"key": key} if key else error(404, "no such key")

    @app.delete("/api/keys/{ident}")
    async def delete_key(ident: str):
        return {"ok": True} if core.keys.delete(ident) else error(404, "no such key")

    app.mount("/", StaticFiles(directory=WEB, html=True))
    return app
