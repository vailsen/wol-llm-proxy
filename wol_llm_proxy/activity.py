"""Who used which service when, how fast the answers came, and how busy the
hosts were. Never what was asked or answered: only counts leave a response.

Kept in SQLite (`history.db`) for `history_days`. A failure here is logged and
never reaches a request."""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import time
from collections import defaultdict
from contextlib import suppress
from pathlib import Path
from statistics import fmean
from typing import TYPE_CHECKING

import httpx

if TYPE_CHECKING:
    from .core import Core, HostRuntime

log = logging.getLogger("wol_llm_proxy.activity")

SAMPLE_S = 15
#: The same refusal again within this time is not written again.
REFUSED_AGAIN_S = 60
#: Token counts stand at the end of an answer.
TAIL = 8192
SCHEMA = """
CREATE TABLE IF NOT EXISTS requests(id INTEGER PRIMARY KEY, at REAL, dur REAL, first REAL, ip TEXT, key TEXT,
    host TEXT, service TEXT, model TEXT, method TEXT, path TEXT, status INTEGER, tokens_in INTEGER,
    tokens_out INTEGER, tps REAL);
CREATE INDEX IF NOT EXISTS requests_at ON requests(at);
CREATE TABLE IF NOT EXISTS samples(at REAL, host TEXT, cpu REAL, mem REAL, gpu REAL, vram REAL, vram_total REAL,
    temp REAL, watts REAL);
CREATE INDEX IF NOT EXISTS samples_at ON samples(at);
"""
FIELDS = ("at", "dur", "first", "ip", "key", "host", "service", "model", "method", "path", "status",
          "tokens_in", "tokens_out", "tps")


class Activity:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._db: sqlite3.Connection | None = None
        self._refused: dict[tuple, float] = {}
        #: Requests being answered: id -> what is known so far.
        self.running: dict[int, dict] = {}
        #: Per host, for `usage_soon`: the last answer and the question under way.
        self.usage_seen: dict[str, dict | None] = {}
        self.asking: dict[str, asyncio.Task] = {}

    def _open(self) -> sqlite3.Connection:
        if self._db is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(self.path, timeout=2, check_same_thread=False)
            self._db.row_factory = sqlite3.Row
            # WAL without a flush per write: a power cut may cost the last rows.
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.executescript(SCHEMA)
            self.path.chmod(0o600)
        return self._db

    def _write(self, sql: str, values=()) -> None:
        try:
            with self._open() as db:
                db.execute(sql, values)
        except (sqlite3.Error, OSError) as exc:
            log.warning("could not write %s: %s", self.path, exc)

    def _read(self, sql: str, values=()) -> list[dict]:
        try:
            return [dict(r) for r in self._open().execute(sql, values)]
        except (sqlite3.Error, OSError) as exc:
            log.warning("could not read %s: %s", self.path, exc)
            return []

    def close(self) -> None:
        if self._db:
            self._db.close()
            self._db = None

    def add(self, rec: dict) -> None:
        if rec.get("status") in (401, 403):
            what, now = (rec.get("ip"), rec.get("path"), rec["status"]), time.monotonic()
            if now - self._refused.get(what, -REFUSED_AGAIN_S) < REFUSED_AGAIN_S:
                return
            if len(self._refused) > 1000:
                self._refused.clear()
            self._refused[what] = now
        self._write(f"INSERT INTO requests({','.join(FIELDS)}) VALUES({','.join('?' * len(FIELDS))})",
                    [rec.get(f) for f in FIELDS])

    def sample(self, host: str, use: dict | None) -> None:
        use = use or {}
        gpu = use.get("gpu") if isinstance(use.get("gpu"), dict) else {}
        values = [use.get("cpu"), use.get("mem"), *(gpu.get(k) for k in (
            "util", "vram_used_gb", "vram_total_gb", "temp", "watts"))]
        self._write("INSERT INTO samples VALUES(?,?,?,?,?,?,?,?,?)",
                    [time.time(), host, *(v if isinstance(v, (int, float)) else None for v in values)])

    def prune(self, days: float) -> None:
        for table in ("requests", "samples"):
            self._write(f"DELETE FROM {table} WHERE at < ?", (time.time() - days * 86400,))

    # ── for the web UI ──────────────────────────────────────────────────

    @staticmethod
    def _of(key: str | None) -> tuple[str, list[str]]:
        """SQL for one API key's requests. "": those without a key; None: all."""
        return (" AND ifnull(key, '') = ?", [key]) if key is not None else ("", [])

    def keys(self) -> list[str]:
        """Names of the API keys in the log. "" stands for requests without one."""
        return [r["key"] for r in self._read("SELECT DISTINCT ifnull(key, '') AS key FROM requests ORDER BY key")]

    def history(self, hours: float, points: int = 180, key: str | None = None) -> dict:
        """Load per host, speed per service, and when each service was in use.
        With `key` the services' part is of its requests only."""
        now = time.time()
        start = now - hours * 3600
        step = max(float(SAMPLE_S), (now - start) / points)
        hosts: dict[str, list] = defaultdict(list)
        for r in self._read(
                "SELECT host, CAST((at - ?) / ? AS INTEGER) AS b, avg(cpu) cpu, avg(mem) mem, avg(gpu) gpu, "
                "avg(vram) vram, max(vram_total) vram_total, avg(temp) temp, avg(watts) watts "
                "FROM samples WHERE at >= ? GROUP BY host, b ORDER BY b", (start, step, start)):
            hosts[r.pop("host")].append({"at": start + (r.pop("b") + 0.5) * step, **r})
        speed: dict[str, dict[int, list]] = defaultdict(lambda: defaultdict(list))
        lanes: dict[str, list] = defaultdict(list)
        only, name = self._of(key)
        rows = self._read("SELECT at, dur, service, tps FROM requests WHERE at + dur >= ? AND service != ''"
                          + only + " ORDER BY at", (start, *name))
        rows += [{"at": r["at"], "dur": now - r["at"], "service": r["service"], "tps": None}
                 for r in self.running.values() if r.get("service") and key in (None, r["key"])]
        for r in rows:
            begin, end = max(r["at"], start), r["at"] + r["dur"]
            lane = lanes[r["service"]]
            if lane and begin - lane[-1][1] < step:   # no gap to be seen
                lane[-1][1] = max(lane[-1][1], end)
                lane[-1][2] += 1
            else:
                lane.append([begin, end, 1])
            if r["tps"]:
                speed[r["service"]][int((begin - start) / step)].append(r["tps"])
        return {"from": start, "to": now, "step": step, "hosts": hosts, "lanes": lanes, "speed": {
            s: [{"at": start + (b + 0.5) * step, "tps": fmean(v)} for b, v in sorted(buckets.items())]
            for s, buckets in speed.items()}}

    def log(self, before: int | None = None, find: str = "", limit: int = 100,
            key: str | None = None) -> list[dict]:
        only, values = self._of(key)
        sql = "SELECT * FROM requests WHERE 1" + only
        if before:
            sql += " AND id < ?"
            values.append(before)
        if find:
            like = "%" + re.sub(r"([%_\\])", r"\\\1", find) + "%"
            sql += " AND (" + " OR ".join(f"{c} LIKE ? ESCAPE '\\'" for c in (
                "ip", "key", "service", "model", "path", "CAST(status AS TEXT)")) + ")"
            values += [like] * 6
        return self._read(sql + " ORDER BY id DESC LIMIT ?", [*values, limit])

    def clients(self, hours: float, key: str | None = None) -> list[dict]:
        only, name = self._of(key)
        return self._read(
            "SELECT ip, key, count(*) requests, sum(status IN (401, 403)) refused, max(at) last, min(at) first, "
            "sum(tokens_out) tokens_out, group_concat(DISTINCT nullif(service, '')) services "
            "FROM requests WHERE at >= ?" + only + " GROUP BY ip, key ORDER BY last DESC LIMIT 200",
            (time.time() - hours * 3600, *name))


def _last(pattern: bytes, data: bytes) -> float | None:
    found = re.findall(pattern, data)
    return float(found[-1]) if found else None


class Meter:
    """Token counts and speed out of an answer as it passes by."""

    def __init__(self) -> None:
        self.status, self.streamed = 0, False
        self.first: float | None = None
        self.last = 0.0
        self.tail = b""

    def see(self, message: dict) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
            ctype = dict(message.get("headers") or []).get(b"content-type", b"")
            self.streamed = b"event-stream" in ctype or b"ndjson" in ctype
        elif message.get("body"):
            self.last = time.monotonic()
            self.first = self.first or self.last
            self.tail = (self.tail + message["body"][-TAIL:])[-TAIL:]

    def result(self, started: float) -> dict:
        out = _last(rb'"(?:completion_tokens|output_tokens|eval_count)"\s*:\s*(\d+)', self.tail)
        given = _last(rb'"(?:prompt_tokens|input_tokens|prompt_eval_count)"\s*:\s*(\d+)', self.tail)
        tps = _last(rb'"predicted_per_second"\s*:\s*([\d.]+)', self.tail)
        took = _last(rb'"eval_duration"\s*:\s*(\d+)', self.tail)   # Ollama: nanoseconds
        if out and took:
            tps = out / took * 1e9
        elif not tps and out and out > 8 and self.streamed and self.last - (self.first or 0) > 0.05:
            tps = (out - 1) / (self.last - self.first)
        return {"status": self.status, "first": self.first and round(self.first - started, 3),
                "tokens_in": given and int(given), "tokens_out": out and int(out), "tps": tps and round(tps, 1)}


class Recorder:
    """ASGI, outermost: sees refused requests too. The app says in
    `state["rec"]` which service a request went to; lists and status calls name
    none and are not written."""

    def __init__(self, app, core: "Core"):
        self.app = app
        self.core = core

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        rec = {"at": time.time(), "ip": (scope.get("client") or ("", 0))[0], "method": scope["method"],
               "path": scope["path"][:200], "service": "", "host": "", "key": ""}
        scope.setdefault("state", {})["rec"] = rec
        started, meter, activity = time.monotonic(), Meter(), self.core.activity

        async def watched(message):
            meter.see(message)
            await send(message)

        activity.running[id(rec)] = rec
        try:
            await self.app(scope, receive, watched)
        finally:
            activity.running.pop(id(rec), None)
            if rec["service"] or meter.status in (401, 403):
                activity.add({**rec, **meter.result(started), "dur": round(time.monotonic() - started, 3)})


async def usage(h: "HostRuntime") -> dict | None:
    """GPU, memory, processor as the host's helper (or agent) reports them."""
    host = h.cfg.host
    if not host.agent_url or h.power.host_status() != "up":
        return None
    try:
        r = await h.core.client.get(host.agent_url.rstrip("/") + "/status", timeout=3,
                                    headers={"authorization": f"Bearer {host.agent_token}"})
        data = r.json() if r.status_code == 200 else {}
    except (httpx.HTTPError, ValueError):
        return None
    return {k: data.get(k) for k in ("cpu", "mem", "gpu", "busy")} if isinstance(data, dict) and data else None


async def usage_soon(h: "HostRuntime", wait: float = 0.25) -> dict | None:
    """The same for the web UI, which must not wait for a helper that does not
    answer: what it said last, if it takes longer than `wait` seconds."""
    a = h.core.activity

    async def ask() -> None:
        a.usage_seen[h.name] = await usage(h)

    task = a.asking.get(h.name)
    if task is None or task.done():
        task = a.asking[h.name] = asyncio.create_task(ask())
    await asyncio.wait({task}, timeout=wait)
    return a.usage_seen.get(h.name)


async def sample_all(core: "Core") -> None:
    for name, h in list(core.hosts.items()):
        with suppress(OSError):
            if await h.power.is_up_cached():
                core.activity.sample(name, await usage(h))
