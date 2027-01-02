#!/usr/bin/env python3
"""wol-llm-helper: tells wol-llm-proxy how busy this PC is.

Reads only: load of processor, memory and graphics card (NVIDIA, AMD), which
service uses how much graphics memory, and whether somebody is working here, so
that the proxy does not shut the PC down under them. Needs nothing but Python 3.8.

If you allowed it when installing, it also manages the models of Basalt and
Strata: see wol_llm_models.py. Otherwise it cannot change anything.

GET /status  {"cpu", "mem", "gpu": {..., "apps": [...]}, "busy": [reasons]}
GET /busy    {"busy": true, "reasons": [...]}
GET /models  what there is to manage, and POST /models/<engine>/<action>
All want `Authorization: Bearer <HELPER_TOKEN>` and an allowed address.
"""

import hmac
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

VERSION = "2"
PROC = Path("/proc")
DRM = Path("/sys/class/drm")
TOKEN = os.environ.get("HELPER_TOKEN", "")
ALLOWED = set(os.environ.get("HELPER_ALLOWED", "").replace(",", " ").split()) | {"127.0.0.1", "::1"}
PROGRAMS = {p[:15].lower() for p in os.environ.get("BUSY_PROGRAMS", "").replace(",", " ").split()}
WATCH_AGENTS = os.environ.get("WATCH_AGENTS", "yes") == "yes"
STREAM_PORT = 47998              # Sunshine binds it only while somebody streams
AGENT_IDLE_S = 600               # a coding agent that wrote within this time is working
AGENTS = [(".claude/projects", "*/*.jsonl", "Claude Code"), (".local/share/opencode", "*.db*", "OpenCode"),
          (".codex/sessions", "*/*/*/*.jsonl", "Codex")]
CPU_EVERY_S = 3
MANAGE = os.environ.get("MANAGE_MODELS", "no") == "yes"
MODEL_DIRS = [d for d in os.environ.get("MODEL_DIRS", "").split(":") if d]
MAX_BODY = 20_000

models, engines = None, {}
if MANAGE:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import wol_llm_models as models
    engines = models.engines(MODEL_DIRS)


class Cpu(threading.Thread):
    """Average load since the last look."""

    def __init__(self):
        super().__init__(daemon=True)
        self.percent = 0.0

    @staticmethod
    def times():
        fields = [int(x) for x in (PROC / "stat").read_text().split("\n", 1)[0].split()[1:9]]
        return sum(fields), fields[3] + fields[4]   # all, idle + waiting for the disk

    def run(self):
        before = self.times()
        while True:
            time.sleep(CPU_EVERY_S)
            now = self.times()
            total = now[0] - before[0]
            if total > 0:
                self.percent = round(100 * (1 - (now[1] - before[1]) / total), 1)
            before = now


def memory():
    info = {}
    for line in (PROC / "meminfo").read_text().splitlines():
        name, _, value = line.partition(":")
        info[name] = int(value.split()[0])
    return round(100 * (1 - info["MemAvailable"] / info["MemTotal"]), 1)


def unit_of(pid):
    """The systemd unit a process belongs to, such as `ollama.service`."""
    try:
        path = (PROC / str(pid) / "cgroup").read_text().strip().splitlines()[-1]
    except (OSError, IndexError):
        return ""
    return next((p for p in reversed(path.split("/")) if p.endswith(".service")), "")


def name_of(pid):
    try:
        return (PROC / str(pid) / "comm").read_text().strip()
    except OSError:
        return ""


def _number(text):
    try:
        return float(text)
    except ValueError:   # "[N/A]" on some cards
        return None


def nvidia():
    def ask(what):
        out = subprocess.run(["nvidia-smi", "--format=csv,noheader,nounits", what],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5, check=True)
        return [[x.strip() for x in line.split(",")] for line in out.stdout.decode().splitlines() if line.strip()]
    cards = []
    for name, *values in ask("--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw"):
        util, used, total, temp, watts = (_number(v) for v in values)
        cards.append({"name": name, "util": util or 0, "used": (used or 0) / 1024, "total": (total or 0) / 1024,
                      "temp": temp, "watts": watts})
    apps = {}
    for pid, used in ask("--query-compute-apps=pid,used_memory"):
        key = (unit_of(pid), name_of(pid))
        apps[key] = apps.get(key, 0) + (_number(used) or 0) / 1024
    return cards, [{"unit": u, "name": n, "vram_gb": round(v, 2)} for (u, n), v in apps.items()]


def amd():
    def read(path):
        try:
            return float(path.read_text())
        except (OSError, ValueError):
            return None
    cards = []
    for dev in sorted(DRM.glob("card[0-9]*/device")):
        total = read(dev / "mem_info_vram_total")
        if not total:
            continue
        sensor = next(iter(sorted(dev.glob("hwmon/hwmon*"))), dev)
        temp, watts = read(sensor / "temp1_input"), read(sensor / "power1_average")
        cards.append({"name": "AMD", "util": read(dev / "gpu_busy_percent") or 0,
                      "used": (read(dev / "mem_info_vram_used") or 0) / 1024 ** 3, "total": total / 1024 ** 3,
                      "temp": temp and temp / 1000, "watts": watts and watts / 1e6})
    return cards, []


def gpu():
    """All cards as one: memory and watts added up, the highest load and heat."""
    cards, apps = [], []
    for look in ([nvidia] if shutil.which("nvidia-smi") else []) + [amd]:
        try:
            found, used_by = look()
            cards += found
            apps += used_by
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
    if not cards:
        return None
    # Not the small graphics inside the processor next to a real card.
    cards = [c for c in cards if c["total"] * 4 >= max(x["total"] for x in cards)]
    temps, watts = ([c[k] for c in cards if c[k] is not None] for k in ("temp", "watts"))
    return {"name": " + ".join(c["name"] for c in cards), "util": max(c["util"] for c in cards),
            "vram_used_gb": round(sum(c["used"] for c in cards), 2),
            "vram_total_gb": round(sum(c["total"] for c in cards), 2),
            "temp": max(temps) if temps else None, "watts": round(sum(watts), 1) if watts else None, "apps": apps}


def streaming():
    for table in ("udp", "udp6"):
        try:
            lines = (PROC / "net" / table).read_text().splitlines()[1:]
        except OSError:
            continue
        if any(int(line.split()[1].rsplit(":", 1)[1], 16) == STREAM_PORT for line in lines):
            return True
    return False


def working_agents(home):
    newest = time.time() - AGENT_IDLE_S
    for folder, pattern, name in AGENTS:
        try:
            if any(f.stat().st_mtime > newest for f in (home / folder).glob(pattern)):
                yield name
        except OSError:   # not readable, or gone while we looked
            continue


def busy():
    reasons = ["a desktop stream"] if streaming() else []
    if "basalt" in engines and engines["basalt"].running():
        reasons.append("a model download")
    if WATCH_AGENTS:
        reasons += working_agents(Path.home())
    if PROGRAMS:
        running = {name_of(p.name).lower() for p in PROC.iterdir() if p.name.isdigit()}
        reasons += sorted(PROGRAMS & running)
    return reasons


class Handler(BaseHTTPRequestHandler):
    timeout = 10
    server_version, sys_version = "wol-llm-helper", ""

    def answer(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        given = self.headers.get("Authorization", "").encode("utf-8", "replace")
        address = self.client_address[0]
        if address.startswith("::ffff:"):
            address = address[7:]
        return address in ALLOWED and bool(TOKEN) and hmac.compare_digest(given, ("Bearer " + TOKEN).encode())

    def do_GET(self):
        if not self.allowed():
            return self.answer(403, {"error": "not allowed"})
        if self.path == "/busy":
            reasons = busy()
            return self.answer(200, {"busy": bool(reasons), "reasons": reasons})
        if self.path == "/status":
            return self.answer(200, {"version": VERSION, "cpu": cpu.percent, "mem": memory(), "gpu": gpu(),
                                     "busy": busy()})
        if self.path == "/models" and MANAGE:
            return self.answer(200, models.overview(engines))
        self.answer(404, {"error": "only /status and /busy"})

    def do_POST(self):
        if not self.allowed():
            return self.answer(403, {"error": "not allowed"})
        where, size = self.path.split("/"), self.headers.get("Content-Length", "")
        if not MANAGE or len(where) != 4 or where[1] != "models":
            return self.answer(404, {"error": "not here"})
        if not size.isdigit() or int(size) > MAX_BODY:
            return self.answer(413, {"error": "body missing or too large"})
        try:
            said = json.loads(self.rfile.read(int(size)))
        except ValueError:
            said = None
        if not isinstance(said, dict):
            return self.answer(400, {"error": "send a JSON object"})
        self.answer(*models.act(engines, where[2], where[3], said))

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        if self.address_family == socket.AF_INET6:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


cpu = Cpu()

if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("HELPER_TOKEN is not set")
    cpu.start()
    v6 = socket.has_ipv6 and Path("/proc/net/if_inet6").exists()
    Server.address_family = socket.AF_INET6 if v6 else socket.AF_INET
    Server(("::" if v6 else "0.0.0.0", int(os.environ.get("HELPER_PORT", "8771"))), Handler).serve_forever()
