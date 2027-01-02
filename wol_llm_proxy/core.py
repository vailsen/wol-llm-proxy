"""What the HTTP sides (inference port, web UI) share: the config, one
`HostRuntime` per GPU host, the HTTP client to the upstreams and the cache.

`Core.apply` swaps the config while requests run: a host keeps its runtime
(requests in flight, who holds the GPU), only what it reads changes."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import httpx

from .access import Keys
from .activity import Activity
from .cache import MetaCache
from .config import Config, Upstream
from .gpu import GpuManager
from .power import PowerManager

log = logging.getLogger("wol_llm_proxy.core")

#: How long the proxy's own calls wait for a connection.
CONNECT_S = 1.0
TIMEOUT = httpx.Timeout(connect=10.0, read=900.0, write=120.0, pool=10.0)


class HostRuntime:
    def __init__(self, name: str, core: "Core", power: PowerManager | None = None):
        self.name = name
        self.core = core
        self.power = power or PowerManager(core.cfg.for_host(name))
        self.gpu = GpuManager(self)
        self.watchdog: asyncio.Task | None = None

    @property
    def cfg(self) -> Config:
        """The config of this host alone: its upstreams, its power settings."""
        return self.power.cfg

    def ollama(self) -> Upstream | None:
        """The Ollama on this host, the default one first."""
        ups = [u for u in self.cfg.upstreams.values() if u.kind == "ollama" and u.enabled]
        return next((u for u in ups if u.name == self.core.cfg.default_upstream), ups[0] if ups else None)


class Core:
    def __init__(self, cfg: Config, power: PowerManager | None = None, cache: MetaCache | None = None,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.cfg = cfg
        self.cache = cache or MetaCache(cfg.cache_path)
        self.keys = Keys(Path(cfg.state_dir) / "keys.json")
        self.activity = Activity(Path(cfg.state_dir) / "history.db")
        self.transport = transport
        self.client: httpx.AsyncClient | None = None
        self.background: set[asyncio.Task] = set()
        self.hosts: dict[str, HostRuntime] = {}
        for i, name in enumerate(cfg.hosts):
            self.hosts[name] = HostRuntime(name, self, power if i == 0 else None)
        self._watching = False

    # ── lifecycle ───────────────────────────────────────────────────────

    def start(self, watchdog: bool = True) -> None:
        self.client = httpx.AsyncClient(timeout=TIMEOUT, transport=self.transport)
        self._watching = watchdog
        self._watch()

    async def stop(self) -> None:
        for h in self.hosts.values():
            if h.watchdog:
                h.watchdog.cancel()
        if self.client:
            await self.client.aclose()
        self.activity.close()

    def _watch(self) -> None:
        if not self._watching:
            return
        for h in self.hosts.values():
            if h.watchdog is None:
                h.watchdog = asyncio.create_task(h.power.watchdog())

    def apply(self, cfg: Config) -> None:
        """Use a new config from now on. Requests in flight finish as they began."""
        self.cfg = cfg
        for name in list(self.hosts):
            if name not in cfg.hosts:
                gone = self.hosts.pop(name)
                if gone.watchdog:
                    gone.watchdog.cancel()
        runtimes = {}
        for name in cfg.hosts:
            h = self.hosts.get(name)
            if h is None:
                h = HostRuntime(name, self)
            else:
                h.power.reconfigure(cfg.for_host(name))
                h.gpu.reconfigure()
            runtimes[name] = h
        self.hosts = runtimes
        self._watch()

    # ── helpers ─────────────────────────────────────────────────────────

    def host_of(self, up: Upstream) -> HostRuntime:
        return self.hosts[up.host]

    @property
    def inflight(self) -> int:
        return sum(h.power.inflight for h in self.hosts.values())

    def spawn(self, coro) -> asyncio.Task:
        t = asyncio.create_task(coro)
        self.background.add(t)
        t.add_done_callback(self.background.discard)
        return t

    async def fetch_json(self, up: Upstream, method: str, path: str, body: bytes | None = None,
                         t: float = 10.0) -> tuple[int, dict | None]:
        """A call of the proxy itself. Status 0: no answer. A stopped service
        behind a firewall does not even refuse: give up on it quickly."""
        try:
            headers = {**up.auth_headers(), **({"content-type": "application/json"} if body else {})}
            r = await self.client.request(method, up.base_url.rstrip("/") + path, content=body,
                                          headers=headers or None,
                                          timeout=httpx.Timeout(t, connect=min(t, CONNECT_S)))
            try:
                return r.status_code, r.json()
            except ValueError:
                return r.status_code, None
        except httpx.HTTPError:
            return 0, None

    async def unload(self, up: Upstream, model: str | None) -> int:
        """Ollama: drop a model from memory."""
        code, _ = await self.fetch_json(up, "POST", "/api/generate",
                                        json.dumps({"model": model, "keep_alive": 0}).encode(), t=60)
        return code
