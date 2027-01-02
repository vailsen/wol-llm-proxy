"""Who may use the graphics card of one host.

- Exclusive upstreams (`exclusive_with`, e.g. Ollama and Basalt) take turns on
  the whole card.
- A service with `stop_for_ctx_above` (the TTS) gives way to a large-context
  model and the other way round.

Nothing here ever cuts off an answer: it waits for requests in flight."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import TYPE_CHECKING

from .config import Upstream

if TYPE_CHECKING:
    from .core import HostRuntime

log = logging.getLogger("wol_llm_proxy.gpu")

#: Ollama routes that load a model. The OpenAI-compatible ones ignore a
#: num_ctx in the request: the model loads with its Modelfile default.
LOAD_PATHS = {"/api/chat", "/api/generate", "/v1/chat/completions", "/v1/completions"}
NATIVE_PATHS = {"/api/chat", "/api/generate"}
#: How long a model's Modelfile num_ctx is cached.
CTX_CACHE_S = 600


class GpuManager:
    def __init__(self, host: "HostRuntime"):
        self.host = host
        #: Exclusive upstreams: which one the proxy last made room for. None after
        #: a start, so the first request checks every partner once.
        self.holder: str | None = None
        self._must_acquire = False
        #: Put to sleep by `free`: wake them before their next request.
        self._slept: set[str] = set()
        #: Requests on the GPU right now, per upstream: forwarded (or a warm-up
        #: load), not those still waiting for the host or for room on the card —
        #: two engines waiting on each other's queue would block each other.
        self.on_gpu: dict[str, int] = {}
        self._lock = asyncio.Lock()
        #: What the proxy last sent to each engine that is no Ollama (Ollama
        #: answers /api/ps itself; Basalt has no such listing): model and when
        #: last used. Dropped when the proxy frees the engine's VRAM or the host
        #: boots fresh — the "status" of each model in /v1/models.
        self.served: dict[str, dict] = {}
        #: model -> (monotonic time, Modelfile num_ctx or None)
        self._default_ctx: dict[str, tuple[float, int | None]] = {}

    @property
    def _power(self):
        return self.host.power

    @property
    def _limits(self):
        return self.host.cfg.power

    def reconfigure(self) -> None:
        """New settings: check the partners again at the next request."""
        self.holder = None
        self._default_ctx.clear()

    def booted(self) -> None:
        """The host was just switched on: nothing holds the card."""
        self.holder = None
        self.served.clear()
        self._slept.clear()

    # ── a large-context model and the voice stack take turns ────────────

    async def _model_default_ctx(self, ollama: Upstream, model: str) -> int | None:
        hit = self._default_ctx.get(model)
        if hit and time.monotonic() - hit[0] < CTX_CACHE_S:
            return hit[1]
        code, data = await self.host.core.fetch_json(ollama, "POST", "/api/show",
                                                     json.dumps({"model": model}).encode())
        ctx = None
        if code == 200 and isinstance(data, dict):
            m = re.search(r"(?m)^\s*num_ctx\s+(\d+)", str(data.get("parameters") or ""))
            ctx = int(m.group(1)) if m else None
        if code:
            self._default_ctx[model] = (time.monotonic(), ctx)
        return ctx

    async def _requested_ctx(self, ollama: Upstream, path: str, body: bytes) -> tuple[str | None, int | None]:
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
        return data["model"], await self._model_default_ctx(ollama, data["model"])

    async def before_load(self, ollama: Upstream, path: str, body: bytes) -> None:
        """Rule 1: before a large-context load, stop what would not fit next to it."""
        yielding = [u for u in self.host.cfg.upstreams.values()
                    if u.stop_for_ctx_above and u.systemd_unit and u.enabled and u.kind != "ollama"]
        if not yielding or path not in LOAD_PATHS:
            return
        model, ctx = await self._requested_ctx(ollama, path, body)
        if not model or not ctx:
            return
        for u in yielding:
            if ctx <= u.stop_for_ctx_above:
                continue
            if self._power.inflight_by.get(u.name):
                log.info("%s needs num_ctx %d, but %s is in use — not stopping it", model, ctx, u.name)
                continue
            if not await self._power.service_healthy(u):
                continue
            ok, why = await self._power.ssh_systemctl("stop", u.systemd_unit)
            log.info("stopping %s for %s at num_ctx %d (limit %d): %s", u.systemd_unit, model, ctx,
                     u.stop_for_ctx_above, "ok" if ok else why)
            if ok:
                self._power.store.update(service_stopped={u.name: True})

    async def _unload_large_ctx(self, up: Upstream) -> None:
        """Rule 2: before `up` starts, unload a model running above its limit.
        Only then it waits for Ollama requests in flight (never cuts an answer
        off), at most service_start_timeout_s. With only small models loaded
        `up` starts at once, even while Ollama answers (a voice call: the
        answer streams while its first sentences already need the TTS)."""
        ollama = self.host.ollama()
        if not up.stop_for_ctx_above or ollama is None or await self._power.service_healthy(up):
            return

        async def large() -> list[tuple[str, int]]:
            code, data = await self.host.core.fetch_json(ollama, "GET", "/api/ps")
            models = (data or {}).get("models", []) if code == 200 else []
            return [(m.get("name"), m.get("context_length") or 0) for m in models
                    if (m.get("context_length") or 0) > up.stop_for_ctx_above]

        if not await large():
            return
        deadline = time.monotonic() + self._limits.service_start_timeout_s
        while self._power.inflight_by.get(ollama.name) and time.monotonic() < deadline:
            await asyncio.sleep(self._limits.poll_interval_s)
        for name, ctx in await large():
            code = await self.host.core.unload(ollama, name)
            log.info("unloading %s (num_ctx %d) to make room for %s: HTTP %s", name, ctx, up.name, code)

    # ── exclusive upstreams take turns on the whole card ────────────────

    async def _call(self, up: Upstream, spec: str) -> tuple[int, bool]:
        """Status, and whether the engine says that it has no model loaded: an
        error to Basalt (503), but then its VRAM is free already."""
        method, path = spec.split(" ", 1)
        code, data = await self.host.core.fetch_json(up, method, path, b"{}" if method != "GET" else None, t=120)
        return code, isinstance(data, dict) and data.get("status") == "not loaded"

    async def _free(self, p: Upstream) -> bool:
        """Free `p`'s VRAM. Never interrupts it: the caller waited for its
        requests in flight. False: it did not work."""
        self.served.pop(p.name, None)
        if not await self._power.service_healthy(p):
            return True
        how = p.release_method()
        if how == "unload":
            code, data = await self.host.core.fetch_json(p, "GET", "/api/ps")
            for m in ((data or {}).get("models") or []) if code == 200 else []:
                c = await self.host.core.unload(p, m.get("name"))
                log.info("unloading %s from %s to free the GPU: HTTP %s", m.get("name"), p.name, c)
            return code == 200
        if how != "stop":
            code, empty = await self._call(p, how)
            log.info("%s on %s to free the GPU: HTTP %s%s", how, p.name, code, " (no model loaded)" if empty else "")
            if 200 <= code < 300 or empty or not p.systemd_unit:
                return 200 <= code < 300 or empty
        ok, why = await self._power.ssh_systemctl("stop", p.systemd_unit)
        log.info("stopping %s to free the GPU: %s", p.systemd_unit, "ok" if ok else why)
        if not ok:
            return False
        if how != "stop":
            # It refused its release call (Basalt does when RAM is short). Such an
            # engine loads on request, so its server comes back without a model.
            ok, why = await self._power.ssh_systemctl("start", p.systemd_unit)
            log.info("starting %s again, without a model: %s", p.systemd_unit, "ok" if ok else why)
            if ok:
                return True
        self._power.store.update(service_stopped={p.name: True})
        return True

    async def free(self, on_card: set[str]) -> dict[str, list[str]]:
        """A person wants the card empty. Services that are answering are left
        alone. `on_card`: units the host's helper sees using the card."""
        out: dict[str, list[str]] = {"freed": [], "busy": [], "failed": []}
        async with self._lock:
            self.holder = None   # whoever comes next waits for the lock
            for u in self.host.cfg.upstreams.values():
                how = u.release_method()
                if not u.enabled or (how == "stop" and not u.systemd_unit):
                    continue
                if u.listen_port and not u.exclusive_with and u.systemd_unit not in on_card:
                    continue   # not known to use the card, e.g. docling on the processor
                if self.on_gpu.get(u.name) or self._power.inflight_by.get(u.name):
                    out["busy"].append(u.name)
                elif await self._power.service_healthy(u, timeout=2):
                    ok = await self._free(u)
                    out["freed" if ok else "failed"].append(u.name)
                    if ok and u.acquire:
                        self._slept.add(u.name)
        return out

    def _reserve(self, up: Upstream) -> bool:
        self.on_gpu[up.name] = self.on_gpu.get(up.name, 0) + 1
        return True

    def drop(self, up: Upstream) -> None:
        self.on_gpu[up.name] = max(0, self.on_gpu.get(up.name, 0) - 1)

    async def take(self, up: Upstream) -> bool:
        """Before a request of `up` runs: free the VRAM of its exclusive
        partners, waiting for their requests on the GPU (at most
        service_start_timeout_s). True = the request is counted on the GPU
        (`drop` when done); False = a partner is still busy, `up` would
        not fit next to it."""
        ups = self.host.cfg.upstreams
        partners = [ups[n] for n in up.exclusive_with if n in ups and ups[n].enabled]
        if not partners or self.holder == up.name:
            return self._reserve(up)   # no await between the check and the count
        async with self._lock:
            if self.holder == up.name:
                return self._reserve(up)
            # Nobody holds the card while we wait: the partner's new requests
            # queue behind this lock instead of keeping it busy forever.
            self.holder = None
            deadline = time.monotonic() + self._limits.service_start_timeout_s
            while any(self.on_gpu.get(p.name) for p in partners) and time.monotonic() < deadline:
                await asyncio.sleep(self._limits.poll_interval_s)
            busy = [p.name for p in partners if self.on_gpu.get(p.name)]
            if busy:
                log.warning("%s needs the GPU, but %s is still answering", up.name, ", ".join(busy))
                return False
            for p in partners:
                await self._free(p)
            self.holder = up.name
            self._must_acquire = bool(up.acquire)
            return self._reserve(up)

    async def ensure_ready(self, up: Upstream, *, just_woken: bool = False) -> bool:
        await self._unload_large_ctx(up)
        if not await self._power.ensure_service(up, just_woken=just_woken):
            return False
        if up.acquire and (self._must_acquire or up.name in self._slept):
            self._must_acquire = False
            self._slept.discard(up.name)
            log.info("%s on %s: HTTP %s", up.acquire, up.name, (await self._call(up, up.acquire))[0])
        return True

    def note_served(self, up: Upstream, model: str) -> None:
        self.served[up.name] = {"model": model, "last_used": time.time()}

    def note_done(self, up: Upstream) -> None:
        if up.name in self.served:
            self.served[up.name]["last_used"] = time.time()
