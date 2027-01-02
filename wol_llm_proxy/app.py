"""The inference port: behaves like Ollama (and OpenAI), wakes a host for
inference, and answers listing/status calls without waking anything."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time  # noqa: F401  (tests shift its clock through this module)
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

from . import control
from .access import KeyGate, may_use
from .activity import SAMPLE_S, Recorder, sample_all
from .cache import MetaCache
from .config import Config, Upstream
from .core import Core
from .http import error
from .listings import Listings
from .power import BACKGROUND, DEFAULT, PowerManager
from .routing import Router, model_of
from .warmup import WarmUp

log = logging.getLogger("wol_llm_proxy.app")

#: Chat/generate routes the optional model pinning applies to.
PINNED_PATHS = {"/api/chat", "/api/generate", "/v1/chat/completions", "/v1/completions"}

HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
    "transfer-encoding", "upgrade", "content-length", "host",
}
STRIP_REQUEST = HOP_BY_HOP | {"x-idle-profile", "x-no-wake", "accept-encoding"}

#: Routes that change the models on a host; they load nothing onto the GPU, so
#: there is no turn-taking for them. Refused unless `allow_model_management`.
MANAGE_PATHS = {"/api/pull", "/api/delete", "/api/copy", "/api/push", "/api/create"}

#: While a host is up, refresh the cached listings this often.
META_REFRESH_S = 300

#: What `ensure_awake` says about a host that did not come up.
NOT_UP = {
    "timeout": "GPU host did not wake up in time",
    "kept_off": "the GPU host is switched off on purpose (keep off)",
    "no_mac": "the GPU host is off and has no MAC address to wake it",
}


def _manages_models(path: str) -> bool:
    clean = re.sub(r"/+", "/", path).rstrip("/").lower()
    return clean in MANAGE_PATHS or clean.startswith("/api/blobs/")


def create_app(cfg: Config, power: PowerManager | None = None, cache: MetaCache | None = None,
               start_watchdog: bool = True, transport: httpx.AsyncBaseTransport | None = None,
               core: Core | None = None) -> FastAPI:
    core = core or Core(cfg, power=power, cache=cache, transport=transport)
    listings = Listings(core)
    router = Router(core, listings)
    warmup = WarmUp(core)

    async def refresher() -> None:
        while True:
            for name, h in list(core.hosts.items()):
                try:
                    if await h.power.is_up_cached() and h.power.host_status() == "up":
                        await listings.refresh(name)
                except Exception as exc:
                    log.warning("cache refresh failed: %s", exc)
            await asyncio.sleep(META_REFRESH_S)

    async def sampler() -> None:
        pruned = -3600.0
        while True:
            try:
                if time.monotonic() - pruned >= 3600:
                    pruned = time.monotonic()
                    core.activity.prune(core.cfg.history_days)
                await sample_all(core)
            except Exception as exc:
                log.warning("sampling failed: %s", exc)
            await asyncio.sleep(SAMPLE_S)

    def key_of(request: Request) -> dict | None:
        return request.scope["state"].get("client_key")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        core.start(watchdog=start_watchdog)
        tasks = [asyncio.create_task(t()) for t in (refresher, sampler)] if start_watchdog else []
        log.info("wol-llm-proxy up on %s:%d → %s", core.cfg.listen_host, core.cfg.listen_port,
                 ", ".join(f"{n} ({h.address})" for n, h in core.cfg.hosts.items()) or "no host yet")
        try:
            yield
        finally:
            for t in tasks:
                t.cancel()
            await core.stop()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(KeyGate, core=core)
    app.add_middleware(Recorder, core=core)   # the last one added is the outermost
    app.state.core, app.state.listings = core, listings

    async def forward(request: Request, up: Upstream, body: bytes, *, stream: bool = True,
                      on_close=None) -> Response:
        url = up.base_url.rstrip("/") + request.url.path
        if request.url.query:
            url += "?" + request.url.query
        strip = STRIP_REQUEST | ({"authorization", "x-api-key"} if up.api_key else set())
        headers = {k: v for k, v in request.headers.items() if k.lower() not in strip}
        headers.update(up.auth_headers())
        req = core.client.build_request(request.method, url, headers=headers, content=body)
        try:
            r = await core.client.send(req, stream=True)
        except httpx.HTTPError as exc:
            if on_close:
                on_close()
            return error(502, f"upstream {up.name} unreachable: {type(exc).__name__}: {exc}")
        out_headers = {k: v for k, v in r.headers.items() if k.lower() not in HOP_BY_HOP}

        async def close():
            await r.aclose()
            if on_close:
                on_close()

        if not stream:
            data = await r.aread()
            await close()
            return Response(data, status_code=r.status_code, headers=out_headers)

        async def chunks():
            try:
                async for chunk in r.aiter_raw():
                    yield chunk
            finally:
                await close()

        # Pass SSE/NDJSON through chunk by chunk, never buffered. `close` runs
        # from the generator (also on a client disconnect) and as background
        # task; both paths are idempotent.
        return StreamingResponse(chunks(), status_code=r.status_code, headers=out_headers,
                                 background=BackgroundTask(close))

    # ── local and metadata routes: never wake, never count as activity ─

    @app.api_route("/", methods=["GET", "HEAD"])
    async def root():
        return PlainTextResponse("Ollama is running")

    @app.get("/api/version")
    async def version():
        return await listings.version()

    @app.get("/api/tags")
    async def tags(request: Request):
        return await listings.tags(key_of(request))

    @app.post("/api/show")
    async def show(request: Request):
        body = await request.body()
        model = model_of(body, "application/json") or ""
        code, data = await listings.show(model, body, key_of(request))
        if data is None:
            return error(404, f"model '{model}' not found (host asleep, not cached)")
        return JSONResponse(data, status_code=code)

    @app.get("/api/ps")
    async def ps(request: Request):
        return await listings.ps(key_of(request))

    @app.get("/v1/models")
    async def v1_models(request: Request):
        return await listings.models_with_status(key_of(request))

    @app.get("/v1/models/{model_id:path}")
    async def v1_model(model_id: str, request: Request):
        for m in (await listings.models_with_status(key_of(request)))["data"]:
            if m.get("id") == model_id:
                return m
        return error(404, f"model '{model_id}' not found")

    control.add_routes(app, core)

    # ── everything else: inference and management, wakes the host ──────

    async def serve(request: Request, path: str, up: Upstream, model: str | None, body: bytes,
                    profile: str, client: str) -> tuple[Response, bool]:
        """One upstream's try. The flag: its host did not come up, so another
        host may answer instead."""
        host = core.host_of(up)
        power, gpu = host.power, host.gpu
        power.begin(up.name, profile)
        released = False
        serving = False

        def release():
            nonlocal released
            if not released:
                released = True
                power.end(up.name, profile)
                if serving:
                    gpu.drop(up)
                    gpu.note_done(up)

        try:
            result = await power.ensure_awake(profile, why=f"{request.method} {path}")
            if result in NOT_UP:
                release()
                return error(503, NOT_UP[result], host="asleep"), True
            if result == "woken":
                gpu.booted()
            if up.warm_on_request:
                core.spawn(warmup.run(up.warm_on_request, client, profile))
            if path not in MANAGE_PATHS:
                if not await gpu.take(up):
                    release()
                    return error(503, f"the GPU is still busy with another engine; "
                                      f"'{up.name}' does not fit next to it"), False
                serving = True
            if not await gpu.ensure_ready(up, just_woken=(result == "woken")):
                release()
                return error(503, f"service '{up.name}' on the GPU host is not available"), False
            if up.kind == "ollama":
                await gpu.before_load(up, path, body)
            if result == "woken":
                core.spawn(listings.refresh(host.name))
            if serving and model and up.kind != "ollama":
                gpu.note_served(up, model)
            return await forward(request, up, body, on_close=release), False
        except BaseException:
            release()
            raise

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD"])
    async def proxied(request: Request, path: str):
        path = request.url.path
        if {".", ".."} & set(request.scope["path"].split("/")):
            return error(400, "no . or .. in the path")   # would reach another path than the one checked here
        if path.startswith("/proxy/"):
            return error(404, "no such proxy endpoint")
        own = router.by_port((request.scope.get("server") or (None, None))[1])
        if not own and not core.cfg.allow_model_management and _manages_models(request.scope["path"]):
            return error(403, "changing models is switched off on this port (allow_model_management)")
        body = await request.body()
        if own:
            model, pool = None, [own]
        else:
            ctype = request.headers.get("content-type", "")
            model = model_of(body, ctype) if (router.needs_model(path) or path in PINNED_PATHS) else None
            pin = core.cfg.pinning
            if pin.mode != "off" and path in PINNED_PATHS and model is not None:
                allowed = pin.allowed_models()
                if model not in allowed:
                    if pin.mode == "reject":
                        return error(400, f"model '{model}' is not allowed here; use one of {allowed}")
                    data = json.loads(body)
                    data["model"] = pin.model
                    body = json.dumps(data).encode()
                    log.info("pinning: %s → %s", model, pin.model)
                    model = pin.model
            pool = await router.pick(path, model)
        if not pool:
            return error(404, f"nothing is configured to serve {path}")
        key = key_of(request)
        pool = [u for u in pool if may_use(key, u.name)]
        if not pool:
            return error(403, f"the API key '{key['name']}' may not use this service")
        up = pool[0]
        if not up.enabled:
            return error(503, f"upstream '{up.name}' is disabled")
        power = core.host_of(up).power
        if own and path in own.quiet_paths:
            # A health check: never wakes, never counts as activity.
            if not await power.host_reachable(timeout=1.5):
                return error(503, "host is asleep", host="asleep")
            return await forward(request, up, body, stream=False)
        if not own and request.method in ("GET", "HEAD") and not router.has_route(path):
            # A program that looks around (LM Studio's /api/v0/models, ...): no
            # reason to wake a host or to take the card from another engine.
            if not await power.host_reachable(timeout=1.5):
                return error(404, f"nothing is configured to serve {path}")
            return await forward(request, up, body)

        profile = BACKGROUND if request.headers.get("x-idle-profile", "").lower() == BACKGROUND else DEFAULT
        no_wake = request.headers.get("x-no-wake", "").strip().lower() in ("1", "true", "yes")
        if no_wake and power.host_status() in ("waking", "shutting_down"):
            return error(503, "host is not up and X-No-Wake is set", host=power.host_status())
        if no_wake and not await power.host_reachable(timeout=1.5):
            return error(503, "host is asleep and X-No-Wake is set", host="asleep")

        client = request.client.host if request.client else ""
        response = None
        for up in pool:
            log.info("%s %s → %s on %s (profile %s%s%s)", request.method, path, up.name, up.host, profile,
                     f", model {model}" if model else "", f", key {key['name']}" if key else "")
            warmup.remember(client, up, path, body)
            if request.method not in ("GET", "HEAD"):   # polling for a result is no use of its own
                request.scope["state"]["rec"].update(service=up.name, host=up.host, model=(model or "")[:200])
            response, try_next = await serve(request, path, up, model, body, profile, client)
            if not try_next or no_wake:
                break
        return response

    return app
