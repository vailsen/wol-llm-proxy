"""The HTTP side: one port that behaves like Ollama (and OpenAI), wakes the host
for inference, and answers listing/status calls without waking it."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
import time
from contextlib import asynccontextmanager
from datetime import timedelta

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

from .cache import MetaCache
from .config import Config, Upstream
from .power import BACKGROUND, DEFAULT, PowerManager, utcnow

log = logging.getLogger("wol_llm_proxy.app")

#: Chat/generate routes the optional model pinning applies to.
PINNED_PATHS = {"/api/chat", "/api/generate", "/v1/chat/completions", "/v1/completions"}

HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
    "transfer-encoding", "upgrade", "content-length", "host",
}
STRIP_REQUEST = HOP_BY_HOP | {"x-idle-profile", "x-no-wake", "accept-encoding"}

#: Ollama routes that load a model. The OpenAI-compatible ones ignore a
#: num_ctx in the request: the model loads with its Modelfile default.
LOAD_PATHS = {"/api/chat", "/api/generate", "/v1/chat/completions", "/v1/completions"}
NATIVE_PATHS = {"/api/chat", "/api/generate"}
#: Management routes that load nothing onto the GPU: no turn-taking for them.
NO_GPU_PATHS = {"/api/pull", "/api/delete", "/api/copy", "/api/push", "/api/create"}
#: How long a model's Modelfile num_ctx is cached.
CTX_CACHE_S = 600

RETRY_AFTER_S = 30
#: While the host is up, refresh the cached listings this often.
META_REFRESH_S = 300


def _error(status: int, message: str, **extra) -> JSONResponse:
    headers = {"Retry-After": str(RETRY_AFTER_S)} if status == 503 else None
    return JSONResponse({"error": message, **extra}, status_code=status, headers=headers)


def _model_of(body: bytes, content_type: str) -> str | None:
    if not body:
        return None
    if "json" in content_type or body[:1] == b"{":
        try:
            data = json.loads(body)
            return data.get("model") or data.get("name") if isinstance(data, dict) else None
        except ValueError:
            return None
    if "multipart/form-data" in content_type:
        m = re.search(rb'name="model"\r\n(?:[^\r\n]*\r\n)*\r\n([^\r\n]*)\r\n', body)
        return m.group(1).decode(errors="replace") if m else None
    return None


MAX_TIMER_HOURS = 48
MAX_HOLD_HOURS = 24
_HOLD_NAME = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


async def _json_body(request: Request) -> dict:
    """The body as an object; no body or no object means no options."""
    try:
        data = json.loads(await request.body() or b"{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _text(opts: dict, key: str) -> str:
    return str(opts.get(key) or "")[:80]


def _in_range(value, top: float) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value <= top


def create_app(cfg: Config, power: PowerManager | None = None, cache: MetaCache | None = None,
               start_watchdog: bool = True, transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    power = power or PowerManager(cfg)
    cache = cache or MetaCache(cfg.cache_path)
    timeout = httpx.Timeout(connect=10.0, read=900.0, write=120.0, pool=10.0)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.client = httpx.AsyncClient(timeout=timeout, transport=transport)
        tasks = [asyncio.create_task(power.watchdog()), asyncio.create_task(refresher())] if start_watchdog else []
        log.info("wol-llm-proxy up on %s:%d → host %s", cfg.listen_host, cfg.listen_port, cfg.host.address)
        try:
            yield
        finally:
            for t in tasks:
                t.cancel()
            await app.state.client.aclose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.cfg, app.state.power, app.state.cache = cfg, power, cache
    ollama = cfg.ollama()
    background: set[asyncio.Task] = set()
    #: Per client address: the model and num_ctx of its last Ollama chat, so a
    #: warm-up loads exactly what that client will ask for (another num_ctx
    #: would make Ollama load the model a second time).
    last_chat: dict[str, dict] = {}
    #: model -> (monotonic time, Modelfile num_ctx or None)
    default_ctx: dict[str, tuple[float, int | None]] = {}
    #: Services that give way to a large-context model (stop_for_ctx_above).
    yielding = [u for u in cfg.upstreams.values() if u.stop_for_ctx_above and u.systemd_unit and u is not ollama]
    #: Exclusive upstreams: which one the proxy last made room for. None after
    #: a start, so the first request checks every partner once.
    gpu = {"holder": None}
    #: Requests on the GPU right now, per upstream: forwarded (or a warm-up
    #: load), not those still waiting for the host or for room on the card —
    #: two engines waiting on each other's queue would block each other.
    on_gpu: dict[str, int] = {}
    gpu_lock = asyncio.Lock()
    #: What the proxy last sent to each engine that is not the default one
    #: (Ollama answers /api/ps itself; Basalt has no such listing): model and
    #: when last used. Dropped when the proxy frees the engine's VRAM or the
    #: host boots fresh — the "status" of each model in /v1/models.
    served: dict[str, dict] = {}
    #: Upstreams with a port of their own: the port alone picks them.
    by_port = {u.listen_port: u for u in cfg.upstreams.values() if u.listen_port}

    # ── helpers ─────────────────────────────────────────────────────────

    def authorized(request: Request) -> bool:
        if not cfg.token:
            return False
        auth = request.headers.get("authorization", "")
        return auth.startswith("Bearer ") and hmac.compare_digest(auth[7:].strip(), cfg.token)

    def pick_upstream(path: str, model: str | None) -> Upstream:
        cands = [u for u in cfg.upstreams.values() if path in u.routes]
        if not cands:
            return ollama
        for u in cands:
            if u.matches_model(model):
                return u
        defaults = [u for u in cands if not u.model_match and u.enabled] or [u for u in cands if not u.model_match]
        return defaults[0] if defaults else cands[0]

    def needs_model(path: str) -> bool:
        return sum(1 for u in cfg.upstreams.values() if path in u.routes) > 1

    async def forward(request: Request, up: Upstream, body: bytes, *, stream: bool = True,
                      on_close=None) -> Response:
        url = up.base_url.rstrip("/") + request.url.path
        if request.url.query:
            url += "?" + request.url.query
        strip = STRIP_REQUEST | ({"authorization", "x-api-key"} if up.api_key else set())
        headers = {k: v for k, v in request.headers.items() if k.lower() not in strip}
        headers.update(up.auth_headers())
        req = app.state.client.build_request(request.method, url, headers=headers, content=body)
        try:
            r = await app.state.client.send(req, stream=True)
        except httpx.HTTPError as exc:
            if on_close:
                on_close()
            return _error(502, f"upstream {up.name} unreachable: {type(exc).__name__}: {exc}")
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

    async def fetch_json(up: Upstream, method: str, path: str, body: bytes | None = None,
                         t: float = 10.0) -> tuple[int, dict | None]:
        try:
            headers = {**up.auth_headers(), **({"content-type": "application/json"} if body else {})}
            r = await app.state.client.request(method, up.base_url.rstrip("/") + path, content=body,
                                              headers=headers or None, timeout=t)
            try:
                return r.status_code, r.json()
            except ValueError:
                return r.status_code, None
        except httpx.HTTPError:
            return 0, None

    def spawn(coro) -> None:
        t = asyncio.create_task(coro)
        background.add(t)
        t.add_done_callback(background.discard)

    def remember_chat(client: str, path: str, body: bytes) -> None:
        if path not in ("/api/chat", "/api/generate") or not client:
            return
        try:
            data = json.loads(body)
        except ValueError:
            return
        if isinstance(data, dict) and data.get("model"):
            opts = data.get("options") if isinstance(data.get("options"), dict) else {}
            last_chat[client] = {"model": data["model"], "num_ctx": opts.get("num_ctx")}

    # ── VRAM: a large-context model and the voice stack take turns ─────

    async def model_default_ctx(model: str) -> int | None:
        hit = default_ctx.get(model)
        if hit and time.monotonic() - hit[0] < CTX_CACHE_S:
            return hit[1]
        code, data = await fetch_json(ollama, "POST", "/api/show", json.dumps({"model": model}).encode())
        ctx = None
        if code == 200 and isinstance(data, dict):
            m = re.search(r"(?m)^\s*num_ctx\s+(\d+)", str(data.get("parameters") or ""))
            ctx = int(m.group(1)) if m else None
        if code:
            default_ctx[model] = (time.monotonic(), ctx)
        return ctx

    async def requested_ctx(path: str, body: bytes) -> tuple[str | None, int | None]:
        """The model and the context size this request makes Ollama load."""
        try:
            data = json.loads(body)
        except ValueError:
            return None, None
        if not isinstance(data, dict) or not data.get("model"):
            return None, None
        if path in NATIVE_PATHS and isinstance(data.get("options"), dict) and data["options"].get("num_ctx"):
            try:
                return data["model"], int(data["options"]["num_ctx"])
            except (TypeError, ValueError):
                pass
        return data["model"], await model_default_ctx(data["model"])

    async def stop_for_large_ctx(model: str, ctx: int) -> None:
        """Rule 1: before a large-context load, stop what would not fit next to it."""
        for u in yielding:
            if ctx <= u.stop_for_ctx_above or not u.enabled:
                continue
            if power.inflight_by.get(u.name):
                log.info("%s needs num_ctx %d, but %s is in use — not stopping it", model, ctx, u.name)
                continue
            if not await power.service_healthy(u):
                continue
            ok, why = await power.ssh_systemctl("stop", u.systemd_unit)
            log.info("stopping %s for %s at num_ctx %d (limit %d): %s", u.systemd_unit, model, ctx,
                     u.stop_for_ctx_above, "ok" if ok else why)
            if ok:
                power.store.update(service_stopped={u.name: True})

    async def unload_large_ctx(up: Upstream) -> None:
        """Rule 2: before `up` starts, unload a model running above its limit.
        Only then it waits for Ollama requests in flight (never cuts an answer
        off), at most service_start_timeout_s. With only small models loaded
        `up` starts at once, even while Ollama answers (a voice call: the
        answer streams while its first sentences already need the TTS)."""
        if not up.stop_for_ctx_above or await power.service_healthy(up):
            return

        async def large() -> list[tuple[str, int]]:
            code, data = await fetch_json(ollama, "GET", "/api/ps")
            models = (data or {}).get("models", []) if code == 200 else []
            return [(m.get("name"), m.get("context_length") or 0) for m in models
                    if (m.get("context_length") or 0) > up.stop_for_ctx_above]

        if not await large():
            return
        deadline = time.monotonic() + cfg.power.service_start_timeout_s
        while power.inflight_by.get(ollama.name) and time.monotonic() < deadline:
            await asyncio.sleep(cfg.power.poll_interval_s)
        for name, ctx in await large():
            c, _ = await fetch_json(ollama, "POST", "/api/generate",
                                    json.dumps({"model": name, "keep_alive": 0}).encode(), t=60)
            log.info("unloading %s (num_ctx %d) to make room for %s: HTTP %s", name, ctx, up.name, c)

    # ── VRAM: exclusive upstreams take turns on the whole card ─────────

    async def call(up: Upstream, spec: str) -> tuple[int, bool]:
        """Status, and whether the engine says that it has no model loaded: an
        error to Basalt (503), but then its VRAM is free already."""
        method, path = spec.split(" ", 1)
        code, data = await fetch_json(up, method, path, b"{}" if method != "GET" else None, t=120)
        return code, isinstance(data, dict) and data.get("status") == "not loaded"

    async def free_gpu(p: Upstream) -> None:
        """Free `p`'s VRAM. Never interrupts it: the caller waited for its
        requests in flight."""
        served.pop(p.name, None)
        if not await power.service_healthy(p):
            return
        how = p.release_method(cfg.default_upstream)
        if how == "unload":
            code, data = await fetch_json(p, "GET", "/api/ps")
            for m in ((data or {}).get("models") or []) if code == 200 else []:
                c, _ = await fetch_json(p, "POST", "/api/generate",
                                        json.dumps({"model": m.get("name"), "keep_alive": 0}).encode(), t=60)
                log.info("unloading %s from %s to free the GPU: HTTP %s", m.get("name"), p.name, c)
            return
        if how != "stop":
            code, empty = await call(p, how)
            log.info("%s on %s to free the GPU: HTTP %s%s", how, p.name, code, " (no model loaded)" if empty else "")
            if 200 <= code < 300 or empty or not p.systemd_unit:
                return
        ok, why = await power.ssh_systemctl("stop", p.systemd_unit)
        log.info("stopping %s to free the GPU: %s", p.systemd_unit, "ok" if ok else why)
        if ok:
            power.store.update(service_stopped={p.name: True})

    def _reserve(up: Upstream) -> bool:
        on_gpu[up.name] = on_gpu.get(up.name, 0) + 1
        return True

    def drop_gpu(up: Upstream) -> None:
        on_gpu[up.name] = max(0, on_gpu.get(up.name, 0) - 1)

    async def take_gpu(up: Upstream) -> bool:
        """Before a request of `up` runs: free the VRAM of its exclusive
        partners, waiting for their requests on the GPU (at most
        service_start_timeout_s). True = the request is counted on the GPU
        (`drop_gpu` when done); False = a partner is still busy, `up` would
        not fit next to it."""
        partners = [cfg.upstreams[n] for n in up.exclusive_with if cfg.upstreams[n].enabled]
        if not partners or gpu["holder"] == up.name:
            return _reserve(up)   # no await between the check and the count
        async with gpu_lock:
            if gpu["holder"] == up.name:
                return _reserve(up)
            # Nobody holds the card while we wait: the partner's new requests
            # queue behind this lock instead of keeping it busy forever.
            gpu["holder"] = None
            deadline = time.monotonic() + cfg.power.service_start_timeout_s
            while any(on_gpu.get(p.name) for p in partners) and time.monotonic() < deadline:
                await asyncio.sleep(cfg.power.poll_interval_s)
            busy = [p.name for p in partners if on_gpu.get(p.name)]
            if busy:
                log.warning("%s needs the GPU, but %s is still answering", up.name, ", ".join(busy))
                return False
            for p in partners:
                await free_gpu(p)
            gpu["holder"] = up.name
            gpu["acquire"] = bool(up.acquire)
            return _reserve(up)

    async def ensure_ready(up: Upstream, *, just_woken: bool = False) -> bool:
        await unload_large_ctx(up)
        if not await power.ensure_service(up, just_woken=just_woken):
            return False
        if up.acquire and gpu.pop("acquire", False):
            log.info("%s on %s: HTTP %s", up.acquire, up.name, (await call(up, up.acquire))[0])
        return True

    async def warm_one(up: Upstream, client: str, profile: str) -> None:
        if not up.enabled:
            return
        chat = last_chat.get(client) if up is ollama else None
        if up is ollama and (not chat or power.inflight_by.get(up.name)):
            return  # nothing known to load, or someone is using Ollama right now
        if up.exclusive_with and gpu["holder"] not in (None, up.name):
            return  # another engine holds the card: a warm-up never takes it away
        power.begin(up.name, profile)
        reserved = False
        try:
            reserved = await take_gpu(up)
            if not reserved or not await ensure_ready(up):
                return
            if chat:
                req = {"model": chat["model"]}
                if chat["num_ctx"]:
                    req["options"] = {"num_ctx": chat["num_ctx"]}
                code, _ = await fetch_json(up, "POST", "/api/generate", json.dumps(req).encode(), t=300)
                log.info("warm-up: %s loaded for %s (num_ctx %s): HTTP %s", chat["model"], client,
                         chat["num_ctx"] or "default", code)
        except Exception as exc:  # a warm-up must never hurt the request that caused it
            log.warning("warm-up of %s failed: %s: %s", up.name, type(exc).__name__, exc)
        finally:
            if reserved:
                drop_gpu(up)
            power.end(up.name, profile)

    async def warm(names: list[str], client: str, profile: str) -> None:
        log.info("warm-up for %s: %s", client or "?", ", ".join(names))
        # Ollama first: reloading the client's model at its (smaller) num_ctx
        # frees the VRAM the others may need; afterwards they start together.
        if ollama.name in names:
            await warm_one(ollama, client, profile)
        await asyncio.gather(*(warm_one(cfg.upstreams[n], client, profile) for n in names if n != ollama.name))

    # ── local and metadata routes: never wake, never count as activity ─

    @app.api_route("/", methods=["GET", "HEAD"])
    async def root():
        return PlainTextResponse("Ollama is running")

    @app.get("/api/version")
    async def version(request: Request):
        if await power.is_up_cached():
            code, data = await fetch_json(ollama, "GET", "/api/version", t=5)
            if code == 200 and data is not None:
                cache.put("version", data)
                return data
        return cache.get("version") or {"version": "0.0.0"}

    @app.get("/api/tags")
    async def tags(request: Request):
        if await power.is_up_cached():
            code, data = await fetch_json(ollama, "GET", "/api/tags", t=10)
            if code == 200 and data is not None:
                cache.put("tags", data)
                return data
        return cache.get("tags") or {"models": []}

    @app.post("/api/show")
    async def show(request: Request):
        body = await request.body()
        model = _model_of(body, "application/json") or ""
        if await power.is_up_cached():
            code, data = await fetch_json(ollama, "POST", "/api/show", body, t=15)
            if code == 200 and data is not None:
                cache.put_show(model, data)
                return data
            if code and data is not None:
                return JSONResponse(data, status_code=code)
        cached = cache.get_show(model)
        if cached is not None:
            return cached
        return _error(404, f"model '{model}' not found (host asleep, not cached)")

    @app.get("/api/ps")
    async def ps(request: Request):
        if await power.is_up_cached():
            code, data = await fetch_json(ollama, "GET", "/api/ps", t=5)
            if code == 200 and data is not None:
                return data
        return {"models": []}

    async def refresh_meta() -> None:
        """Keep the cache warm while the host is up (no activity, no wake)."""
        code, data = await fetch_json(ollama, "GET", "/api/version", t=5)
        if code == 200 and data is not None:
            cache.put("version", data)
        code, data = await fetch_json(ollama, "GET", "/api/tags", t=10)
        if code == 200 and data is not None:
            cache.put("tags", data)
        await models_union(force_up=True)

    async def refresher() -> None:
        while True:
            try:
                if await power.is_up_cached() and power.host_status() == "up":
                    await refresh_meta()
            except Exception as exc:
                log.warning("cache refresh failed: %s", exc)
            await asyncio.sleep(META_REFRESH_S)

    async def models_union(*, force_up: bool = False) -> dict:
        if force_up or await power.is_up_cached():
            ups = [u for u in cfg.upstreams.values() if u.enabled and u.list_models]
            results = await asyncio.gather(*(fetch_json(u, "GET", "/v1/models", t=5) for u in ups))
            seen, merged, any_ok = set(), [], False
            for code, data in results:
                if code != 200 or not isinstance(data, dict):
                    continue
                any_ok = True
                for m in data.get("data") or []:
                    if isinstance(m, dict) and m.get("id") not in seen:
                        seen.add(m.get("id"))
                        merged.append(m)
            if any_ok:
                out = {"object": "list", "data": merged}
                cache.put("v1_models", out)
                return out
        return cache.get("v1_models") or {"object": "list", "data": []}

    async def with_status(listing: dict) -> dict:
        """Mark each model of the union as in memory or not, the way llama.cpp's
        router does (`"status": {"value": "loaded" | "unloaded"}`, `"asleep"`),
        so a client needs only the standard model list to know what is loaded —
        for every engine: Ollama from its /api/ps, the others (Basalt, which has
        no such listing) from what the proxy last sent them (`served`). With
        `idle_sleep_s` an engine's model idle that long is loaded but asleep
        (VRAM freed by the engine, kept in RAM). Host asleep: nothing loaded."""
        up = await power.is_up_cached()
        in_memory: dict[str, bool] = {}   # model id → asleep
        if up:
            code, data = await fetch_json(ollama, "GET", "/api/ps", t=2)
            for m in ((data or {}).get("models") or []) if code == 200 else []:
                for key in (m.get("name"), m.get("model")):
                    if key:
                        in_memory[key] = False
            now = time.time()
            for name, rec in list(served.items()):
                u = cfg.upstreams.get(name)
                if u is None or not await power.service_healthy(u, timeout=2):
                    served.pop(name, None)   # stopped (idle stop, crash): nothing in memory
                    continue
                idle = now - float(rec.get("last_used") or now)
                in_memory[rec["model"]] = (not power.inflight_by.get(name) and u.idle_sleep_s is not None
                                           and idle > u.idle_sleep_s)
        data = []
        for m in listing.get("data") or []:
            if not isinstance(m, dict):
                continue
            mid = m.get("id")
            entry = {**m, "status": {"value": "loaded" if mid in in_memory else "unloaded"}}
            if mid in in_memory:
                entry["asleep"] = in_memory[mid]
            data.append(entry)
        return {**listing, "data": data}

    @app.get("/v1/models")
    async def v1_models(request: Request):
        return await with_status(await models_union())

    @app.get("/v1/models/{model_id:path}")
    async def v1_model(model_id: str, request: Request):
        for m in (await with_status(await models_union())).get("data", []):
            if m.get("id") == model_id:
                return m
        return _error(404, f"model '{model_id}' not found")

    # ── proxy endpoints ─────────────────────────────────────────────────

    @app.get("/proxy/status")
    async def status(services: bool = True):
        # services=false skips the health checks: a stopped service costs its full timeout.
        check = services
        up = await power.is_up_cached()
        s = power.state()
        health: dict[str, str] = {}
        checks = {n: u for n, u in cfg.upstreams.items() if u.enabled}
        if not check:
            pass
        elif up:
            res = await asyncio.gather(*(power.service_healthy(u, timeout=2) for u in checks.values()))
            health = {n: ("up" if ok else "down") for n, ok in zip(checks, res)}
        else:
            health = {n: "down" for n in checks}
        health.update({n: "disabled" for n, u in cfg.upstreams.items() if not u.enabled})
        host = power.host_status()
        if host == "unknown":
            host = "up" if up else "asleep"
        return {
            "host": host,
            "woken_by_proxy": s["wol_active"],
            "last_activity": s["last_activity"].isoformat() if s["last_activity"] else None,
            "idle_profile": s["idle_profile"],
            "idle_minutes": power.idle_minutes_for(s["idle_profile"]),
            "inflight": power.inflight,
            "gpu_holder": gpu["holder"],
            "services": health,
            "last_error": s["shutdown_error"] or None,
            "last_shutdown_reason": s["last_shutdown_reason"] or None,
            "shutdown_retry_at": s["shutdown_retry_at"].isoformat() if s["shutdown_retry_at"] else None,
            "shutdown_at": s["shutdown_at"].isoformat() if s["shutdown_at"] else None,
            "holds": power.active_holds(),
        }

    @app.post("/proxy/wake")
    async def wake(request: Request):
        if not authorized(request):
            return _error(401, "bearer token required")
        # Without a body: as before, the proxy owns the wake and shuts down when idle.
        # {"mode": "manual"}: the host stays on; "hours" sets the shutdown timer,
        # "wait": false answers at once instead of when the host is up.
        opts = await _json_body(request)
        by = _text(opts, "by")
        if opts.get("mode", "auto") not in ("auto", "manual"):
            return _error(400, "mode must be auto or manual")
        hours = opts.get("hours")
        if hours is not None and not _in_range(hours, MAX_TIMER_HOURS):
            return _error(400, f"hours must be a number above 0 and up to {MAX_TIMER_HOURS}")
        if opts.get("mode") == "manual":
            job = asyncio.create_task(power.manual_wake(by, hours))
        else:
            job = asyncio.create_task(power.ensure_awake(DEFAULT, why="manual wake (/proxy/wake)", by=by))
        background.add(job)
        job.add_done_callback(background.discard)
        if opts.get("wait") is False:
            return JSONResponse({"result": "waking"}, status_code=202)
        result = await asyncio.shield(job)
        if result == "timeout":
            return _error(503, "host did not answer within the wake timeout", result=result)
        return {"result": result, "woken_by_proxy": power.state()["wol_active"]}

    @app.post("/proxy/shutdown")
    async def shutdown(request: Request):
        if not authorized(request):
            return _error(401, "bearer token required")
        if not await power.host_reachable():
            return {"result": "already_off"}
        opts = await _json_body(request)
        # "force": the caller was told that someone may be using the host.
        ok, why = await power.manual_shutdown(force=opts.get("force") is True, by=_text(opts, "by"))
        if ok:
            return {"result": "shutdown"}
        if why == "in use":
            return _error(409, "someone is active at the host's seat — not shutting down", result="in_use")
        return _error(502, f"shutdown failed: {why}", result="failed")

    @app.put("/proxy/timer")
    async def set_timer(request: Request):
        """{"hours": 2}: shut down in two hours. {"extend_hours": 1}: one hour
        later than set."""
        if not authorized(request):
            return _error(401, "bearer token required")
        opts = await _json_body(request)
        now = utcnow()
        base, value = now, opts.get("hours")
        if value is None:
            value = opts.get("extend_hours")
            base = max(now, power.state()["shutdown_at"] or now)
        if not _in_range(value, MAX_TIMER_HOURS):
            return _error(400, f"hours or extend_hours: a number above 0 and up to {MAX_TIMER_HOURS}")
        at = min(base + timedelta(hours=value), now + timedelta(hours=MAX_TIMER_HOURS))
        if not await power.host_reachable():
            return _error(409, "the host is off")
        power.set_timer(at, _text(opts, "by"))
        return {"shutdown_at": at.isoformat()}

    @app.delete("/proxy/timer")
    async def clear_timer(request: Request):
        if not authorized(request):
            return _error(401, "bearer token required")
        power.set_timer(None)
        return {"shutdown_at": None}

    @app.put("/proxy/hold/{name}")
    async def set_hold(name: str, request: Request):
        """Keep the host on. A hold always ends, so a forgotten one cannot keep
        the host on for good."""
        if not authorized(request):
            return _error(401, "bearer token required")
        opts = await _json_body(request)
        hours = opts.get("hours", 12)
        if not _HOLD_NAME.match(name) or not _in_range(hours, MAX_HOLD_HOURS):
            return _error(400, f"name: letters, digits, - and _; hours: above 0 and up to {MAX_HOLD_HOURS}")
        power.set_hold(name, utcnow() + timedelta(hours=hours), _text(opts, "why"), _text(opts, "by"))
        return {"holds": power.active_holds()}

    @app.delete("/proxy/hold/{name}")
    async def clear_hold(name: str, request: Request):
        if not authorized(request):
            return _error(401, "bearer token required")
        if name in power.state()["holds"]:
            power.set_hold(name, None)
        return {"holds": power.active_holds()}

    @app.get("/proxy/events")
    async def events(request: Request, limit: int = 50):
        if not authorized(request):
            return _error(401, "bearer token required")
        return {"events": power.events.last(max(1, min(limit, 500)))}

    # ── everything else: inference and management, wakes the host ──────

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD"])
    async def proxied(request: Request, path: str):
        path = request.url.path
        body = await request.body()
        ctype = request.headers.get("content-type", "")
        server = request.scope.get("server") or (None, None)
        own = by_port.get(server[1])
        if own:
            model = None
            up = own
        else:
            model = _model_of(body, ctype) if (needs_model(path) or path in PINNED_PATHS) else None
            up = pick_upstream(path, model)
        if not up.enabled:
            return _error(503, f"upstream '{up.name}' is disabled")
        if own and path in own.quiet_paths:
            # A health check: never wakes, never counts as activity.
            if not await power.host_reachable(timeout=1.5):
                return _error(503, "host is asleep", host="asleep")
            return await forward(request, up, body, stream=False)

        pin = cfg.pinning
        if not own and pin.mode != "off" and path in PINNED_PATHS and model is not None:
            allowed = pin.allowed_models()
            if model not in allowed:
                if pin.mode == "reject":
                    return _error(400, f"model '{model}' is not allowed here; use one of {allowed}")
                data = json.loads(body)
                data["model"] = pin.model
                body = json.dumps(data).encode()
                log.info("pinning: %s → %s", model, pin.model)

        profile = BACKGROUND if request.headers.get("x-idle-profile", "").lower() == BACKGROUND else DEFAULT
        no_wake = request.headers.get("x-no-wake", "").strip().lower() in ("1", "true", "yes")
        if no_wake and power.host_status() in ("waking", "shutting_down"):
            return _error(503, "host is not up and X-No-Wake is set", host=power.host_status())
        if no_wake and not await power.host_reachable(timeout=1.5):
            return _error(503, "host is asleep and X-No-Wake is set", host="asleep")

        log.info("%s %s → %s (profile %s%s)", request.method, path, up.name, profile,
                 f", model {model}" if model else "")
        client = request.client.host if request.client else ""
        if up is ollama:
            remember_chat(client, path, body)
        power.begin(up.name, profile)
        released = False
        serving = False

        def release():
            nonlocal released
            if not released:
                released = True
                power.end(up.name, profile)
                if serving:
                    drop_gpu(up)
                    if up.name in served:
                        served[up.name]["last_used"] = time.time()

        try:
            result = await power.ensure_awake(profile, why=f"{request.method} {path}")
            if result == "timeout":
                release()
                return _error(503, "GPU host did not wake up in time", host="asleep")
            if result == "woken":
                gpu["holder"] = None   # freshly booted: nothing holds the card
                served.clear()
            if up.warm_on_request:
                spawn(warm(up.warm_on_request, client, profile))
            if path not in NO_GPU_PATHS:
                if not await take_gpu(up):
                    release()
                    return _error(503, f"the GPU is still busy with another engine; '{up.name}' does not fit next to it")
                serving = True
            if not await ensure_ready(up, just_woken=(result == "woken")):
                release()
                return _error(503, f"service '{up.name}' on the GPU host is not available")
            if up is ollama and yielding and path in LOAD_PATHS:
                model_, ctx = await requested_ctx(path, body)
                if model_ and ctx:
                    await stop_for_large_ctx(model_, ctx)
            if result == "woken":
                spawn(refresh_meta())
            if serving and model and up is not ollama:
                now = time.time()
                served[up.name] = {"model": model, "last_used": now}
            return await forward(request, up, body, on_close=release)
        except BaseException:
            release()
            raise

    return app
