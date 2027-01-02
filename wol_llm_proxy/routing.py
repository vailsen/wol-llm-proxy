"""Which upstream gets a request: by path, then by model, then by host."""

from __future__ import annotations

import json
import re

from .config import Upstream
from .core import Core
from .listings import Listings


def model_of(body: bytes, content_type: str) -> str | None:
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


class Router:
    def __init__(self, core: Core, listings: Listings):
        self.core = core
        self.listings = listings

    def by_port(self, port: int | None) -> Upstream | None:
        """An upstream with a port of its own: the port alone picks it."""
        return next((u for u in self.core.cfg.upstreams.values() if port and u.listen_port == port), None)

    def _candidates(self, path: str) -> list[Upstream]:
        return [u for u in self.core.cfg.upstreams.values() if path in u.routes]

    def has_route(self, path: str) -> bool:
        return bool(self._candidates(path))

    def needs_model(self, path: str) -> bool:
        return len(self._candidates(path)) > 1

    async def pick(self, path: str, model: str | None) -> list[Upstream]:
        """The upstreams that can take the request, best first; the next one is
        for the case that the host of the one before does not come up. Empty:
        nothing serves this path."""
        cands = self._candidates(path)
        if not cands:
            default = self.core.cfg.default()
            return [default] if default else []
        matched = [u for u in cands if u.matches_model(model)]
        if matched:
            pool = [u for u in matched if u.enabled] or matched[:1]
            listed = [u for u in pool if self.listings.serves(u, model)]
            return await self._by_host(listed or pool)
        listed = [u for u in cands if u.enabled and self.listings.serves(u, model)]
        if listed:
            return await self._by_host(listed)
        plain = [u for u in cands if not u.model_match] or cands
        # Nobody is known to have the model: one try, the engine says if it has it.
        return (await self._by_host([u for u in plain if u.enabled] or plain))[:1]

    async def _by_host(self, ups: list[Upstream]) -> list[Upstream]:
        hosts = {u.host for u in ups}
        if len(hosts) < 2:
            return ups
        rank = {}
        for name in hosts:
            power = self.core.hosts[name].power
            up = await power.is_up_cached()
            can_wake = bool(power.cfg.host.mac) and not power.state()["keep_off"]
            rank[name] = (0 if up else 1 if can_wake else 2, self.core.cfg.hosts[name].priority)
        return sorted(ups, key=lambda u: rank[u.host])   # stable: config order last
