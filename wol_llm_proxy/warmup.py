"""Warm-up (`warm_on_request`): a voice message means that a chat and speech
follow within seconds, so their services and the chat model load meanwhile."""

from __future__ import annotations

import asyncio
import json
import logging

from .config import Upstream
from .core import Core

log = logging.getLogger("wol_llm_proxy.warmup")


class WarmUp:
    def __init__(self, core: Core):
        self.core = core
        #: Per client address: upstream, model and num_ctx of its last Ollama
        #: chat, so a warm-up loads exactly what that client will ask for (another
        #: num_ctx would make Ollama load the model a second time).
        self.last_chat: dict[str, dict] = {}

    def remember(self, client: str, up: Upstream, path: str, body: bytes) -> None:
        if up.kind != "ollama" or path not in ("/api/chat", "/api/generate") or not client:
            return
        try:
            data = json.loads(body)
        except ValueError:
            return
        if isinstance(data, dict) and data.get("model"):
            opts = data.get("options") if isinstance(data.get("options"), dict) else {}
            self.last_chat[client] = {"upstream": up.name, "model": data["model"], "num_ctx": opts.get("num_ctx")}

    async def _one(self, up: Upstream, client: str, profile: str) -> None:
        if not up.enabled:
            return
        host = self.core.host_of(up)
        power, gpu = host.power, host.gpu
        chat = None
        if up.kind == "ollama":
            chat = self.last_chat.get(client)
            if not chat or chat["upstream"] != up.name or power.inflight_by.get(up.name):
                return  # nothing known to load, or someone is using Ollama right now
        if up.exclusive_with and gpu.holder not in (None, up.name):
            return  # another engine holds the card: a warm-up never takes it away
        if not await power.is_up_cached():
            return  # a service on another host: a warm-up wakes nothing
        power.begin(up.name, profile)
        reserved = False
        try:
            reserved = await gpu.take(up)
            if not reserved or not await gpu.ensure_ready(up):
                return
            if chat:
                req = {"model": chat["model"]}
                if chat["num_ctx"]:
                    req["options"] = {"num_ctx": chat["num_ctx"]}
                code, _ = await self.core.fetch_json(up, "POST", "/api/generate", json.dumps(req).encode(), t=300)
                log.info("warm-up: %s loaded for %s (num_ctx %s): HTTP %s", chat["model"], client,
                         chat["num_ctx"] or "default", code)
        except Exception as exc:  # a warm-up must never hurt the request that caused it
            log.warning("warm-up of %s failed: %s: %s", up.name, type(exc).__name__, exc)
        finally:
            if reserved:
                gpu.drop(up)
            power.end(up.name, profile)

    async def run(self, names: list[str], client: str, profile: str) -> None:
        log.info("warm-up for %s: %s", client or "?", ", ".join(names))
        ups = [self.core.cfg.upstreams[n] for n in names if n in self.core.cfg.upstreams]
        # Ollama first: reloading the client's model at its (smaller) num_ctx
        # frees the VRAM the others may need; afterwards they start together.
        for u in ups:
            if u.kind == "ollama":
                await self._one(u, client, profile)
        await asyncio.gather(*(self._one(u, client, profile) for u in ups if u.kind != "ollama"))
