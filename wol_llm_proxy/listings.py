"""Model lists and other questions that never wake a host. Each upstream's last
answer is kept, so models on a sleeping host stay listed — and routable."""

from __future__ import annotations

import asyncio
import time

from .access import may_use
from .config import Upstream
from .core import Core


def same_model(a: str, b: str) -> bool:
    """Ollama: `llama3` is `llama3:latest`."""
    return a.removesuffix(":latest") == b.removesuffix(":latest")


class Listings:
    def __init__(self, core: Core):
        self.core = core

    @property
    def _cache(self):
        return self.core.cache

    def _enabled(self, kind: str | None = None, key: dict | None = None) -> list[Upstream]:
        """`key`: a client's API key; only what it may use."""
        return [u for u in self.core.cfg.upstreams.values()
                if u.enabled and (kind is None or u.kind == kind) and may_use(key, u.name)]

    async def _awake(self, ups: list[Upstream]) -> set[str]:
        """Names of the hosts of `ups` that are on."""
        names = list(dict.fromkeys(u.host for u in ups))
        states = await asyncio.gather(*(self.core.hosts[n].power.is_up_cached() for n in names))
        return {n for n, up in zip(names, states) if up}

    def _remember(self, key: str, up: Upstream, value) -> None:
        self._cache.put(key, {**(self._cache.get(key) or {}), up.name: value})

    def known_models(self, up: Upstream) -> list[str]:
        """The ids this upstream last listed."""
        v1 = [m.get("id") for m in (self._cache.get("models_by_upstream") or {}).get(up.name) or []]
        tags = [m.get("name") for m in (self._cache.get("tags_by_upstream") or {}).get(up.name) or []]
        return [m for m in dict.fromkeys(v1 + tags) if m]

    def serves(self, up: Upstream, model: str | None) -> bool:
        return bool(model) and any(same_model(m, model) for m in self.known_models(up))

    async def _collect(self, ups: list[Upstream], awake: set[str], path: str, field: str, store: str,
                       t: float) -> list[dict]:
        """Ask every upstream on a host that is on; the others count with what
        they last said. So does a stopped service: a request starts it again."""
        async def one(u: Upstream) -> list[dict]:
            if u.host in awake:
                code, data = await self.core.fetch_json(u, "GET", path, t=t)
                if code == 200 and isinstance(data, dict):
                    models = [m for m in data.get(field) or [] if isinstance(m, dict)]
                    self._remember(store, u, models)
                    return models
            return (self._cache.get(store) or {}).get(u.name) or []

        merged, seen = [], set()
        for models in await asyncio.gather(*(one(u) for u in ups)):
            for m in models:
                key = m.get("id") or m.get("name")
                if key not in seen:
                    seen.add(key)
                    merged.append(m)
        return merged

    async def version(self) -> dict:
        ups = self._enabled("ollama")
        awake = await self._awake(ups)
        for u in ups:
            if u.host in awake:
                code, data = await self.core.fetch_json(u, "GET", "/api/version", t=5)
                if code == 200 and data is not None:
                    self._cache.put("version", data)
                    return data
        return self._cache.get("version") or {"version": "0.0.0"}

    async def tags(self, key: dict | None = None) -> dict:
        ups = self._enabled("ollama", key)
        models = await self._collect(ups, await self._awake(ups), "/api/tags", "models", "tags_by_upstream", 10)
        # "tags": written by versions before several hosts
        old = None if key and key["services"] else self._cache.get("tags")
        return {"models": models} if models else old or {"models": []}

    async def ps(self, key: dict | None = None) -> dict:
        ups = self._enabled("ollama", key)
        awake = await self._awake(ups)
        out = []
        for code, data in await asyncio.gather(*(
                self.core.fetch_json(u, "GET", "/api/ps", t=5) for u in ups if u.host in awake)):
            out += ((data or {}).get("models") or []) if code == 200 else []
        return {"models": out}

    async def show(self, model: str, body: bytes, key: dict | None = None) -> tuple[int, dict | None]:
        ups = self._enabled("ollama", key)
        if not ups:
            return 404, None
        awake = await self._awake(ups)
        failed = None
        for u in sorted(ups, key=lambda u: not self.serves(u, model)):
            if u.host not in awake:
                continue
            code, data = await self.core.fetch_json(u, "POST", "/api/show", body, t=15)
            if code == 200 and data is not None:
                self._cache.put_show(model, data)
                return 200, data
            if code and data is not None:
                failed = failed or (code, data)
        cached = self._cache.get_show(model)
        if cached is not None and (failed is None or len(ups) > 1):
            return 200, cached
        return failed or (404, None)

    async def models(self, awake: set[str] | None = None, key: dict | None = None) -> dict:
        ups = [u for u in self._enabled(key=key) if u.list_models]
        if awake is None:
            awake = await self._awake(ups)
        data = await self._collect(ups, awake, "/v1/models", "data", "models_by_upstream", 5)
        old = None if key and key["services"] else self._cache.get("v1_models")
        return {"object": "list", "data": data} if data else old or {"object": "list", "data": []}

    async def refresh(self, host: str) -> None:
        """Keep the cache warm while a host is up (no activity, no wake)."""
        ups = [u for u in self._enabled() if u.host == host]
        ollamas = [u for u in ups if u.kind == "ollama"]
        if ollamas:
            await self.version()
            await self._collect(ollamas, {host}, "/api/tags", "models", "tags_by_upstream", 10)
        await self._collect([u for u in ups if u.list_models], {host}, "/v1/models", "data", "models_by_upstream", 5)

    async def _told(self, host) -> tuple[dict[str, dict], set[str]]:
        """Loaded models of the engines that report it themselves, and which
        engines those are."""
        ups = [u for u in host.cfg.upstreams.values() if u.enabled and u.kind != "ollama" and u.list_models]
        out: dict[str, dict] = {}
        tell = set()
        answers = await asyncio.gather(*(self.core.fetch_json(u, "GET", "/v1/models", t=2) for u in ups))
        for u, (code, data) in zip(ups, answers):
            models = data.get("data") if code == 200 and isinstance(data, dict) else None
            for m in models if isinstance(models, list) else []:
                status = m.get("status") if isinstance(m, dict) else None
                if not isinstance(status, dict) or "value" not in status:
                    continue
                tell.add(u.name)
                if status["value"] == "loaded" and m.get("id"):
                    out[m["id"]] = {"host": host.name, "upstream": u.name, "asleep": bool(m.get("asleep"))}
        return out, tell

    async def loaded(self) -> dict[str, dict]:
        """Models in memory: id → host, upstream, asleep, vram (bytes, Ollama).
        Ollama from its /api/ps, others from the status in their model list
        (Basalt, llama.cpp), else from what the proxy last sent them. With `idle_sleep_s` an engine's model
        idle that long is loaded but asleep (VRAM freed by the engine, kept in
        RAM). Host asleep: nothing loaded."""
        out: dict[str, dict] = {}
        now = time.time()
        for host in self.core.hosts.values():
            if not await host.power.is_up_cached():
                continue
            for u in host.cfg.upstreams.values():
                if u.kind != "ollama" or not u.enabled:
                    continue
                code, data = await self.core.fetch_json(u, "GET", "/api/ps", t=2)
                for m in ((data or {}).get("models") or []) if code == 200 else []:
                    for key in (m.get("name"), m.get("model")):
                        if key:
                            out[key] = {"host": host.name, "upstream": u.name, "asleep": False,
                                        "vram": m.get("size_vram")}
            told = await self._told(host)
            out.update(told[0])
            for name, rec in list(host.gpu.served.items()):
                u = host.cfg.upstreams.get(name)
                if name in told[1]:
                    continue
                if u is None or not await host.power.service_healthy(u, timeout=2):
                    host.gpu.served.pop(name, None)   # stopped (idle stop, crash): nothing in memory
                    continue
                idle = now - float(rec.get("last_used") or now)
                out[rec["model"]] = {"host": host.name, "upstream": name, "asleep": (
                    not host.power.inflight_by.get(name) and u.idle_sleep_s is not None and idle > u.idle_sleep_s)}
        return out

    async def models_with_status(self, key: dict | None = None) -> dict:
        """Mark each model as in memory or not, the way llama.cpp's router does
        (`"status": {"value": "loaded" | "unloaded"}`, `"asleep"`), so a client
        needs only the standard model list to know what is loaded."""
        listing = await self.models(key=key)
        in_memory = await self.loaded()
        data = []
        for m in listing["data"]:
            hit = in_memory.get(m.get("id"))
            entry = {**m, "status": {"value": "loaded" if hit else "unloaded"}}
            if hit:
                entry["asleep"] = hit["asleep"]
            data.append(entry)
        return {**listing, "data": data}
