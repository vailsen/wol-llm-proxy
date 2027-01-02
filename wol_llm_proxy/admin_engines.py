"""The web UI's model management for Basalt and Strata, through the helper on
the host. The helper changes files; the restart a change needs is made here,
over SSH, when the engine has no request to answer."""

from __future__ import annotations

import asyncio
import logging
import time

import httpx
from fastapi import FastAPI, Request

from .config import Upstream
from .core import Core, HostRuntime
from .http import error, json_body
from .listings import Listings
from .presets import preset_of

log = logging.getLogger("wol_llm_proxy.engines")

#: What the web UI may ask of the helper. True: the engine reads it only at its start.
ACTIONS = {"basalt": {"search": False, "look": False, "download": False, "cancel": False, "delete": False,
                      "add": True, "change": True, "remove": True},
           "strata": {"choose": True}}
#: How long a restart waits for answers in progress, and for the engine to be back.
WAIT_IDLE_S = 120
WAIT_BACK_S = 60
POLL_S = 1.0
FOLLOW_S = 5.0


class Refused(Exception):
    def __init__(self, status: int, why: str):
        super().__init__(why)
        self.status = status


def add_routes(app: FastAPI, core: Core, listings: Listings) -> None:
    #: One change at a time per host.
    locks: dict[str, asyncio.Lock] = {}
    #: host -> what happens with a download once it is there, and how that went
    after: dict[str, dict] = {}

    async def ask(h: HostRuntime, method: str, path: str, body: dict | None = None) -> dict:
        host = h.cfg.host
        try:
            r = await core.client.request(method, host.agent_url.rstrip("/") + path, json=body, timeout=httpx.Timeout(
                90 if body is not None else 5, connect=2), headers={"authorization": f"Bearer {host.agent_token}"})
            data = r.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise Refused(502, "the helper does not answer") from exc
        if r.status_code != 200 or not isinstance(data, dict):
            raise Refused(r.status_code if r.status_code in (400, 404) else 502,
                          str((data if isinstance(data, dict) else {}).get("error") or "the helper refused"))
        return data

    def service(h: HostRuntime, engine: str) -> Upstream | None:
        return next((u for u in h.cfg.upstreams.values() if u.enabled and preset_of(u.name) == engine), None)

    async def restart(h: HostRuntime, up: Upstream) -> bool:
        """False: it does not answer with the new settings."""
        deadline = time.monotonic() + WAIT_IDLE_S
        while h.power.inflight_by.get(up.name):
            if time.monotonic() > deadline:
                raise Refused(409, f"{up.name} is still answering, try again later")
            await asyncio.sleep(POLL_S)
        for action in ("stop", "start"):
            ok, why = await h.power.ssh_systemctl(action, up.systemd_unit)
            if not ok:
                raise Refused(502, f"the proxy could not {action} {up.systemd_unit}: {why}")
        h.gpu.served.pop(up.name, None)
        deadline = time.monotonic() + WAIT_BACK_S
        while time.monotonic() < deadline:
            await asyncio.sleep(POLL_S)
            if await h.power.service_healthy(up):
                return True
        return False

    async def change(h: HostRuntime, engine: str, action: str, body: dict) -> dict:
        up = service(h, engine)
        if action == "add" and up and up.model_match and not up.matches_model(str(body.get("alias") or "")):
            raise Refused(400, f"the proxy sends only names like {', '.join(up.model_match)} to {up.name}")
        async with locks.setdefault(h.name, asyncio.Lock()):
            runs = bool(up and up.systemd_unit) and await h.power.service_healthy(up)
            said = await ask(h, "POST", f"/models/{engine}/{action}", body)
            if engine == "strata":
                # It may be busy with a long download, and then it answers nothing.
                if up and up.systemd_unit:
                    for step in ("stop", "start"):
                        ok, why = await h.power.ssh_systemctl(step, up.systemd_unit)
                        if not ok:
                            raise Refused(502, f"stored, but the proxy could not {step} {up.systemd_unit}: {why}")
                return said
            if not runs:
                return said   # it reads the file when it starts
            back = False
            try:
                back = await restart(h, up)
            finally:
                if not back:
                    log.warning("%s: %s of a model did not work out, going back", up.name, action)
                    await ask(h, "POST", f"/models/{engine}/undo", {})
            if not back:
                await restart(h, up)
                raise Refused(502, f"{up.name} did not start with this change, so it was taken back")
            await listings.refresh(h.name)
            return said

    async def follow(h: HostRuntime, job: str, file: str, then: dict) -> None:
        """When the download is there, make a model of it."""
        note = after[h.name]
        while True:
            await asyncio.sleep(FOLLOW_S)
            try:
                d = ((await ask(h, "GET", "/models")).get("basalt") or {}).get("download") or {}
            except Refused:
                continue   # the host is busy or off; the file can be set up by hand later
            if d.get("id") != job or d.get("state") in ("failed", "cancelled"):
                note["state"] = "ended"
                return
            if d.get("state") == "done":
                break
        note["state"] = "setting up"
        try:
            await change(h, "basalt", "add", {**then, "file": file})
            note["state"] = "ready"
        except Refused as exc:
            note.update(state="failed", error=str(exc))

    @app.get("/api/engines")
    async def engines():
        """Per host: what its helper manages. `manages` false: it only reads, or there is none."""
        async def one(name: str, h: HostRuntime) -> dict:
            out = {"host": name, "services": {e: u.name for e in ACTIONS if (u := service(h, e))},
                   "manages": False, "on": await h.power.is_up_cached()}
            if h.cfg.host.agent_url and out["on"]:
                try:
                    out.update(engines=await ask(h, "GET", "/models"), manages=True, then=after.get(name))
                except Refused as exc:
                    out["why"] = str(exc) if exc.status != 404 else ""
            return out
        return {"hosts": await asyncio.gather(*(one(n, h) for n, h in core.hosts.items()))}

    @app.post("/api/engines/{host}/{engine}/{action}")
    async def act(host: str, engine: str, action: str, request: Request):
        h, body = core.hosts.get(host), await json_body(request)
        if h is None or action not in ACTIONS.get(engine, {}):
            return error(404, "no such host or action")
        if not h.cfg.host.agent_url:
            return error(409, "set up the helper on this host first")
        if not await h.power.host_reachable():
            return error(409, "the host is off, wake it first")
        try:
            if ACTIONS[engine][action]:
                return await change(h, engine, action, body)
            then = body.pop("then", None)
            if action == "download" and isinstance(then, dict):
                up = service(h, engine)
                if up and up.model_match and not up.matches_model(str(then.get("alias") or "")):
                    return error(400, f"the name must look like {', '.join(up.model_match)}")
            said = await ask(h, "POST", f"/models/{engine}/{action}", body)
            if action == "download" and isinstance(then, dict):
                after[host] = {"job": said["id"], "alias": str(then.get("alias") or ""), "state": "waiting", "error": ""}
                core.spawn(follow(h, said["id"], said["file"], then))
            return said
        except Refused as exc:
            return error(exc.status, str(exc))
