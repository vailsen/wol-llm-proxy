"""The web UI's API for hosts: power, checks, finding services, installers."""

from __future__ import annotations

import asyncio
import re
import socket
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlencode

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse, Response

from . import installers
from .control import MAX_TIMER_HOURS
from .core import Core, HostRuntime
from .http import error, json_body
from .power import utcnow
from .presets import PRESETS, preset_of

_ADDRESS = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.:-]{0,252}$")
BY = "web UI"


def own_address(towards: str) -> str:
    """The address this machine has in the eyes of a host. Sends nothing."""
    family = socket.AF_INET6 if ":" in towards else socket.AF_INET
    with socket.socket(family, socket.SOCK_DGRAM) as s:
        s.connect((towards, 9))
        return s.getsockname()[0]


def public_key(cfg) -> str:
    try:
        return (Path(cfg.state_dir) / ".ssh" / "id_ed25519.pub").read_text().strip()
    except OSError:
        return ""


#: What is known of the services on a host: installed, running, started at boot.
#: The last line of stderr comes back, so it is all one line. Of Ollama also its
#: model folder and the free space there.
_UNITS = {n: p["settings"].get("systemd_unit") or f"{n}.service" for n, p in PRESETS.items()}
INSTALLED_CMD = f"""o=
for u in {' '.join(_UNITS.values())}; do
  o="$o$u=$(systemctl show -p LoadState -p ActiveState -p UnitFileState --value "$u" | tr '\\n' ,);"
done
d=$(systemctl show -p Environment --value ollama.service | tr ' "' '\\n\\n' | sed -n 's/^OLLAMA_MODELS=//p' | tail -n 1)
h=$(getent passwd "$(systemctl show -p User --value ollama.service)" | cut -d: -f6)
[ -n "$d" ] || d="$h/.ollama/models"
p="$d"; while [ -n "$p" ] && [ ! -d "$p" ]; do p="${{p%/*}}"; done
f=$(df -P -k "${{p:-/}}" | awk 'NR==2{{print $4}}')
echo "${{o}}free=$f;models=$d" >&2
"""


def add_routes(app: FastAPI, core: Core, port: int) -> None:
    def runtime(name: str) -> HostRuntime | None:
        return core.hosts.get(name)

    @app.post("/api/hosts/{name}/{action}")
    async def act(name: str, action: str, request: Request):
        h = runtime(name)
        if not h:
            return error(404, "no such host")
        power, opts = h.power, await json_body(request)
        if action == "wake":
            if not h.cfg.host.mac and not await power.host_reachable():
                return error(409, "this host has no MAC address, so it cannot be woken")
            core.spawn(power.manual_wake(BY))
            return {"ok": True}
        if action == "shutdown":
            if power.inflight and opts.get("cut_off") is not True:
                return error(409, "a request is running", reason="running", running=power.inflight)
            ok, why = await power.manual_shutdown(force=opts.get("force") is True, by=BY)
            if ok:
                return {"ok": True}
            if why == "in use":
                return error(409, "someone is using this PC", reason="in_use")
            return error(502, f"shutting down failed: {why}", reason="failed")
        if action == "timer":
            hours = opts.get("hours")
            if hours is None:
                power.set_timer(None)
                return {"ok": True}
            if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not 0 < hours <= MAX_TIMER_HOURS:
                return error(400, f"hours: above 0 and up to {MAX_TIMER_HOURS}")
            if not await power.host_reachable():
                return error(409, "the host is off")
            power.set_timer(utcnow() + timedelta(hours=hours), BY)
            return {"ok": True}
        if action == "keep-off":
            power.set_keep_off(opts.get("on") is True)
            return {"ok": True}
        if action == "check":
            return await check(h)
        if action == "installed":
            return await installed(h)
        return error(404, "no such action")

    async def check(h: HostRuntime) -> dict:
        """What works, and for each thing that does not, what to do."""
        host, out = h.cfg.host, []
        up = await h.power.host_reachable()
        out.append({"what": "The host answers", "ok": up,
                    "help": "" if up else "It is off, or the address is wrong."})
        out.append({"what": "It can be woken", "ok": bool(host.mac),
                    "help": "" if host.mac else "Enter its MAC address."})
        if up and host.ssh_user:
            rc, why = await h.power._ssh("true")
            out.append({"what": "The proxy can log in", "ok": rc == 0, "help": "" if rc == 0 else
                        f"Run the command under “Access and wake-up” on the host. ({why or rc})"})
            if rc == 0:
                rc, why = await h.power._ssh("sudo -n -l shutdown >/dev/null")
                out.append({"what": "The proxy may shut it down", "ok": rc == 0, "help": "" if rc == 0 else
                            "Run the command under “Access and wake-up” on the host."})
        elif not host.ssh_user:
            out.append({"what": "The proxy may shut it down", "ok": False, "help": "Enter an SSH user."})
        return {"checks": out}

    async def installed(h: HostRuntime) -> dict:
        if not await h.power.host_reachable():
            return {"known": False, "why": "The host is off."}
        rc, said = await h.power._ssh(INSTALLED_CMD) if h.cfg.host.ssh_user else (1, "no SSH user")
        facts = dict(f.split("=", 1) for f in said.split(";") if "=" in f)
        if rc != 0 or "free" not in facts:
            return {"known": False, "why": "The proxy cannot log in yet: use “Set up access”."}
        out = []
        for name, unit in _UNITS.items():
            load, active, boot = (facts.get(unit, "").split(",") + ["", "", ""])[:3]
            out.append({"preset": name, "installed": load == "loaded", "running": active == "active",
                        "at_boot": boot == "enabled", "installer": name in installers.INSTALLERS,
                        "connected": any(preset_of(u.name) == name for u in h.cfg.upstreams.values())})
        free = facts["free"]
        return {"known": True, "services": out, "ollama_models": facts.get("models", ""),
                "free_gb": round(int(free) / 1024 ** 2) if free.isdigit() else None}

    @app.post("/api/discover")
    async def discover(request: Request):
        """Which known services answer at an address."""
        address = str((await json_body(request)).get("address") or "").strip()
        if not _ADDRESS.match(address):
            return error(400, "enter an IP address or a name")
        at = f"[{address}]" if ":" in address else address

        async def probe(name: str, p: dict) -> dict | None:
            base = f"http://{at}:{p['port']}"
            try:
                r = await core.client.get(base + p["settings"]["health_path"], timeout=3)
            except (httpx.HTTPError, httpx.InvalidURL):
                return None
            if r.status_code >= 400 and r.status_code not in (401, 403):
                return None
            says = r.text[:300].lower()
            if (name == "ollama" and '"version"' not in says) or (name == "basalt") != ("basalt" in says):
                return None
            return {"preset": name, "base_url": base}

        found = await asyncio.gather(*(probe(n, p) for n, p in PRESETS.items()))
        return {"services": [f for f in found if f]}

    @app.get("/api/events")
    async def events():
        merged = [{**e, "host": n} for n, h in core.hosts.items() for e in h.power.events.last(100)]
        return {"events": sorted(merged, key=lambda e: e.get("at", ""), reverse=True)[:100]}

    # ── installers ──────────────────────────────────────────────────────

    def environment(name: str, h: HostRuntime, given: dict) -> dict[str, str]:
        host = h.cfg.host
        me = own_address(host.address)
        env = installers.options_of(name, given)
        if name == "host":
            key = public_key(core.cfg)
            if not key:
                raise ValueError("the proxy has no SSH key yet")
            ups = [u for u in h.cfg.upstreams.values() if u.enabled]
            env.update(PROXY_IP=me, PROXY_PUBKEY=key, UNITS=" ".join(u.systemd_unit for u in ups if u.systemd_unit),
                       PORTS=" ".join(str(p) for p in dict.fromkeys(u.port for u in ups)))
            if host.ssh_user:
                env["SSH_USER"] = host.ssh_user
        elif name == "docling":
            env["PROXY_IP"] = me
        elif name == "basalt":
            env["LAN"] = installers.lan_of(me)
        return env

    @app.get("/api/installers")
    async def list_installers():
        return {"installers": [{"name": n, **{k: s[k] for k in ("title", "text", "needs", "options")}}
                               for n, s in installers.INSTALLERS.items()]}

    @app.post("/api/installers/{name}")
    async def command(name: str, request: Request):
        data = await json_body(request)
        h = runtime(str(data.get("host") or ""))
        if name not in installers.INSTALLERS or not h:
            return error(404, "no such installer or host")
        given = data.get("options") if isinstance(data.get("options"), dict) else {}
        try:
            opts = installers.options_of(name, given)
            environment(name, h, given)
            me = own_address(h.cfg.host.address)
        except (ValueError, OSError) as exc:
            return error(400, str(exc))
        query = urlencode({"host": h.name, **opts})
        at = f"[{me}]" if ":" in me else me
        return {"command": f"curl -fsS 'http://{at}:{port}/install/{name}.sh?{query}' | sudo bash"}

    @app.get("/install/{file}")
    async def install(file: str, request: Request):
        """Open without a login: `curl` on the host has none, and nothing here is secret."""
        name, _, kind = file.partition(".")
        if name not in installers.INSTALLERS:
            return error(404, "no such installer")
        if kind == "tar.gz":
            return Response(await asyncio.to_thread(installers.archive, name), media_type="application/gzip")
        h = runtime(request.query_params.get("host", ""))
        if kind != "sh" or not h:
            return error(404, "no such installer or host")
        try:
            env = environment(name, h, dict(request.query_params))
            me = own_address(h.cfg.host.address)
        except (ValueError, OSError) as exc:
            return error(400, str(exc))
        at = f"[{me}]" if ":" in me else me
        return PlainTextResponse(installers.script(name, f"http://{at}:{port}", env))
