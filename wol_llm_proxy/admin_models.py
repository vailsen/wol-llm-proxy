"""The web UI's model management: list, and for Ollama also download, delete
and a variant with another context size (shares the weights, needs no space)."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import time

import httpx
from fastapi import FastAPI, Request

from .config import Upstream
from .core import Core
from .http import error, json_body
from .listings import Listings, same_model
from .power import DEFAULT

_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,200}$")
KEEP_FINISHED = 10


def add_routes(app: FastAPI, core: Core, listings: Listings) -> None:
    jobs: dict[str, dict] = {}
    tasks: dict[str, asyncio.Task] = {}

    async def target(request: Request) -> tuple[dict, Upstream]:
        """The body and its Ollama. ValueError: what is wrong."""
        data = await json_body(request)
        up = core.cfg.upstreams.get(str(data.get("service") or ""))
        if up is None or up.kind != "ollama" or not up.enabled:
            raise ValueError("choose an Ollama service")
        for field in ("model", "name"):
            if field in data and not _MODEL.match(str(data[field])):
                raise ValueError(f"{data[field]!r} is not a model name")
        if "model" not in data:
            raise ValueError("which model?")
        if not await core.host_of(up).power.host_reachable():
            raise ValueError("the host is off, wake it first")
        return data, up

    async def pull(job: dict, up: Upstream) -> None:
        power = core.host_of(up).power
        power.begin(up.name, DEFAULT)   # a download keeps the host awake
        layers: dict[str, tuple[int, int]] = {}
        try:
            async with core.client.stream("POST", up.base_url.rstrip("/") + "/api/pull", headers=up.auth_headers(),
                                          json={"model": job["model"]}) as r:
                async for line in r.aiter_lines():
                    try:
                        said = json.loads(line)
                    except ValueError:
                        continue
                    if said.get("error"):
                        raise RuntimeError(str(said["error"])[:300])
                    if said.get("total"):
                        layers[said.get("digest", "")] = (said.get("completed") or 0, said["total"])
                        job["done"], job["total"] = (sum(x[i] for x in layers.values()) for i in (0, 1))
                    job["status"] = str(said.get("status") or "")[:100]
            job["state"] = "done" if job["status"] == "success" else "failed"
            job["error"] = "" if job["state"] == "done" else "the download ended early"
        except asyncio.CancelledError:
            job["state"] = "cancelled"
            raise
        except (httpx.HTTPError, RuntimeError) as exc:
            job.update(state="failed", error=str(exc) or type(exc).__name__)
        finally:
            power.end(up.name, DEFAULT)
            tasks.pop(job["id"], None)
            if job["state"] == "done":
                core.spawn(listings.refresh(up.host))

    @app.get("/api/models")
    async def models():
        loaded, _, _ = await asyncio.gather(listings.loaded(), listings.tags(), listings.models())
        out = []
        for u in core.cfg.upstreams.values():
            if not (u.enabled and u.list_models):
                continue
            tags = {m.get("name"): m for m in (core.cache.get("tags_by_upstream") or {}).get(u.name) or []}
            listed = {m.get("id"): m for m in (core.cache.get("models_by_upstream") or {}).get(u.name) or []}
            for name in listings.known_models(u):
                t, v = tags.get(name) or {}, listed.get(name) or {}
                hit = loaded.get(name)
                details = t.get("details") or {}
                out.append({
                    "service": u.name, "host": u.host, "model": name, "size": t.get("size"),
                    "parameters": details.get("parameter_size"), "quantization": details.get("quantization_level"),
                    "context": v.get("context_length") or (v.get("meta") or {}).get("n_ctx"),
                    "loaded": bool(hit and hit["upstream"] == u.name), "can_change": u.kind == "ollama"})
        return {"models": out, "downloads": sorted(jobs.values(), key=lambda j: -j["at"])}

    @app.post("/api/models/{action}")
    async def change(action: str, request: Request):
        if action == "cancel":
            task = tasks.get(str((await json_body(request)).get("id") or ""))
            if task:
                task.cancel()
            return {"ok": bool(task)}
        if action not in ("pull", "delete", "variant"):
            return error(404, "no such action")
        try:
            data, up = await target(request)
        except ValueError as exc:
            return error(400, str(exc))
        model = str(data["model"])
        if action == "pull":
            if any(j["state"] == "running" and j["service"] == up.name and same_model(j["model"], model)
                   for j in jobs.values()):
                return error(409, "this download is running already")
            finished = [i for i, j in jobs.items() if j["state"] != "running"]
            for i in finished[:-KEEP_FINISHED]:
                del jobs[i]
            job = {"id": secrets.token_hex(6), "service": up.name, "model": model, "state": "running", "status": "",
                   "done": 0, "total": 0, "error": "", "at": time.time()}
            jobs[job["id"]] = job
            tasks[job["id"]] = core.spawn(pull(job, up))
            return job
        if action == "delete":
            code, said = await core.fetch_json(up, "DELETE", "/api/delete", json.dumps({"model": model}).encode(), t=60)
        else:
            ctx, name = data.get("context"), str(data.get("name") or "")
            if isinstance(ctx, bool) or not isinstance(ctx, int) or not 512 <= ctx <= 4_194_304:
                return error(400, "context: a whole number from 512")
            if not name or listings.serves(up, name):
                return error(400, "choose a new name")
            code, said = await core.fetch_json(up, "POST", "/api/create", json.dumps(
                {"model": name, "from": model, "parameters": {"num_ctx": ctx}, "stream": False}).encode(), t=120)
        if code != 200:
            return error(502, str((said or {}).get("error") or f"Ollama answered {code or 'nothing'}"))
        await listings.refresh(up.host)
        return {"ok": True}
