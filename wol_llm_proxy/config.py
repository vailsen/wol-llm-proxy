"""YAML config → dataclasses. One file, `/etc/wol-llm-proxy/config.yaml` by default
(override with `WOL_LLM_PROXY_CONFIG`)."""

from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from .wol import broadcast_for

DEFAULT_PATH = "/etc/wol-llm-proxy/config.yaml"

_HTTP_CALL = re.compile(r"^(GET|POST|PUT|DELETE) /\S*$")


@dataclass
class HostConfig:
    address: str
    mac: str
    broadcast: str = ""
    wol_port: int = 9
    ssh_user: str = ""
    ssh_key: str = ""
    ssh_port: int = 22
    known_hosts: str = ""
    #: TCP ports that prove the host itself is up (any one answering is enough).
    probe_ports: list[int] = field(default_factory=lambda: [11434, 22])
    #: Optional agent on the host. `GET <agent_url>/busy` says whether a desktop
    #: stream or a coding agent runs; no automatic shutdown while it does.
    agent_url: str = ""
    agent_token: str = ""


@dataclass
class PowerConfig:
    wake_timeout_s: float = 240
    poll_interval_s: float = 2
    resend_wol_every_s: float = 30
    idle_shutdown_minutes: float = 30
    background_idle_minutes: float = 5
    verify_after_s: float = 180
    retry_after_s: float = 300
    watchdog_interval_s: float = 60
    #: After the host is up, how long a service may take to come up by itself
    #: before the proxy starts its unit over SSH.
    service_boot_grace_s: float = 20
    service_start_timeout_s: float = 120
    #: `/proxy/status` and metadata routes re-probe the host at most this often.
    probe_cache_s: float = 5


@dataclass
class Upstream:
    name: str
    base_url: str
    health_path: str = "/"
    routes: list[str] = field(default_factory=list)
    #: Glob patterns on the request's `model`. A route served by several
    #: upstreams goes to the one whose pattern matches; the one without
    #: patterns is the default.
    model_match: list[str] = field(default_factory=list)
    #: Union this upstream's `/v1/models` into the proxy's answer.
    list_models: bool = True
    systemd_unit: str = ""
    idle_stop_minutes: float | None = None
    enabled: bool = True
    #: Upstreams to get ready in the background as soon as a request for this
    #: one arrives: start their units, and for the Ollama upstream load the
    #: model (with the num_ctx) the same client chatted with last. A voice
    #: message (transcription) means a chat and speech follow within seconds.
    warm_on_request: list[str] = field(default_factory=list)
    #: Make room in VRAM: stop this service before Ollama loads a model with a
    #: context above this many tokens, and before starting this service unload
    #: such a model from Ollama (e.g. the TTS next to a 147k-context LLM).
    stop_for_ctx_above: int | None = None
    #: Upstreams that cannot hold the GPU at the same time as this one (e.g.
    #: Ollama and a second engine that fills the whole card). Symmetric: A
    #: naming B is enough. Before a request goes to this upstream, the proxy
    #: waits for the others' requests in flight and frees their VRAM.
    exclusive_with: list[str] = field(default_factory=list)
    #: How this upstream frees its VRAM for an exclusive partner:
    #:   "unload"      – Ollama: unload every loaded model (keep_alive 0)
    #:   "stop"        – stop its systemd unit
    #:   "POST /sleep" – an HTTP call (body `{}`); falls back to "stop" if it fails
    #: Empty: "unload" for the default (Ollama) upstream, "stop" otherwise.
    release: str = ""
    #: HTTP call before a request is forwarded after a release, e.g.
    #: "POST /wake" for an engine whose sleep holds until told otherwise.
    acquire: str = ""
    #: The upstream's API key. The proxy sends it on its own calls (health,
    #: listings, release/acquire) and replaces a client's credentials with it on
    #: forwarded requests, so clients of the proxy need no key of their own.
    api_key: str = ""
    #: The engine frees its VRAM on its own after this many seconds unused
    #: (Basalt's `idle-sleep`). Only for the status `/v1/models` gives each
    #: model: one idle longer is marked "asleep" (kept in RAM, back in seconds).
    idle_sleep_s: float | None = None
    #: A port of its own on the proxy for this upstream: every request arriving
    #: there goes to it, whatever the path (an API that is no LLM, e.g.
    #: docling-serve). Wake and idle rules as for any inference request.
    listen_port: int | None = None
    #: Paths on that port that never wake the host and never count as activity
    #: (health checks): forwarded when the host is up, else 503.
    quiet_paths: list[str] = field(default_factory=list)

    def matches_model(self, model: str | None) -> bool:
        return bool(model) and any(fnmatch.fnmatch(model, p) for p in self.model_match)

    def auth_headers(self) -> dict[str, str]:
        return {"authorization": f"Bearer {self.api_key}"} if self.api_key else {}

    def release_method(self, default_upstream: str) -> str:
        return self.release or ("unload" if self.name == default_upstream else "stop")

    @property
    def port(self) -> int:
        p = urlsplit(self.base_url)
        return p.port or (443 if p.scheme == "https" else 80)


@dataclass
class PinningConfig:
    #: off | rewrite | reject
    mode: str = "off"
    model: str = ""
    allowed: list[str] = field(default_factory=list)

    def allowed_models(self) -> list[str]:
        return self.allowed or ([self.model] if self.model else [])


@dataclass
class Config:
    host: HostConfig
    upstreams: dict[str, Upstream]
    power: PowerConfig = field(default_factory=PowerConfig)
    pinning: PinningConfig = field(default_factory=PinningConfig)
    listen_host: str = "0.0.0.0"
    listen_port: int = 11434
    state_dir: str = "/var/lib/wol-llm-proxy"
    token: str = ""
    #: Upstream that serves the Ollama-native API and the catch-all.
    default_upstream: str = "ollama"

    @property
    def state_path(self) -> Path:
        return Path(self.state_dir) / "state.json"

    @property
    def events_path(self) -> Path:
        return Path(self.state_dir) / "events.jsonl"

    @property
    def cache_path(self) -> Path:
        return Path(self.state_dir) / "cache.json"

    def broadcast(self) -> str:
        return self.host.broadcast or broadcast_for(self.host.address)

    def ollama(self) -> Upstream:
        return self.upstreams[self.default_upstream]


def _build(cls, data: dict | None):
    data = dict(data or {})
    known = cls.__dataclass_fields__
    unknown = set(data) - set(known)
    if unknown:
        raise ValueError(f"{cls.__name__}: unknown keys {sorted(unknown)}")
    return cls(**data)


def _pinning(data: dict | None) -> dict | None:
    # YAML 1.1 reads a bare `off` as False.
    if data and data.get("mode") is False:
        data = {**data, "mode": "off"}
    return data


def from_dict(raw: dict) -> Config:
    raw = dict(raw or {})
    host = _build(HostConfig, raw.pop("host", None))
    if not host.address or not host.mac:
        raise ValueError("host.address and host.mac are required")
    ups: dict[str, Upstream] = {}
    for name, u in (raw.pop("upstreams", None) or {}).items():
        ups[name] = _build(Upstream, {"name": name, **(u or {})})
    listen = raw.pop("listen", None) or {}
    cfg = Config(
        host=host,
        upstreams=ups,
        power=_build(PowerConfig, raw.pop("power", None)),
        pinning=_build(PinningConfig, _pinning(raw.pop("pinning", None))),
        listen_host=listen.get("host", "0.0.0.0"),
        listen_port=int(listen.get("port", 11434)),
        state_dir=raw.pop("state_dir", "/var/lib/wol-llm-proxy"),
        token=str(raw.pop("token", "") or ""),
        default_upstream=raw.pop("default_upstream", "ollama"),
    )
    if raw:
        raise ValueError(f"config: unknown keys {sorted(raw)}")
    if cfg.default_upstream not in ups:
        raise ValueError(f"default_upstream {cfg.default_upstream!r} is not in upstreams")
    for u in ups.values():
        missing = [n for n in u.warm_on_request if n not in ups]
        if missing:
            raise ValueError(f"upstreams.{u.name}.warm_on_request: unknown upstreams {missing}")
    for u in ups.values():
        for spec in filter(None, (u.release, u.acquire)):
            if spec not in ("unload", "stop") and not _HTTP_CALL.match(spec):
                raise ValueError(f"upstreams.{u.name}: {spec!r} is not \"unload\", \"stop\" or \"POST /path\"")
        if u.acquire in ("unload", "stop"):
            raise ValueError(f"upstreams.{u.name}.acquire must be an HTTP call like \"POST /wake\"")
        missing = [n for n in u.exclusive_with if n not in ups or n == u.name]
        if missing:
            raise ValueError(f"upstreams.{u.name}.exclusive_with: unknown upstreams {missing}")
        for n in u.exclusive_with:   # symmetric
            if u.name not in ups[n].exclusive_with:
                ups[n].exclusive_with.append(u.name)
    for u in ups.values():
        if u.exclusive_with and u.release_method(cfg.default_upstream) == "stop" and not u.systemd_unit:
            raise ValueError(f"upstreams.{u.name}: release \"stop\" needs a systemd_unit")
    ports = [u.listen_port for u in ups.values() if u.listen_port]
    if len(ports) != len(set(ports)) or cfg.listen_port in ports:
        raise ValueError("upstreams.*.listen_port must be unique and differ from listen.port")
    for u in ups.values():
        if u.quiet_paths and not u.listen_port:
            raise ValueError(f"upstreams.{u.name}.quiet_paths needs a listen_port")
    if cfg.pinning.mode not in ("off", "rewrite", "reject"):
        raise ValueError("pinning.mode must be off, rewrite or reject")
    if cfg.pinning.mode == "rewrite" and not cfg.pinning.model:
        raise ValueError("pinning.mode rewrite needs pinning.model")
    return cfg


def load(path: str | None = None) -> Config:
    path = path or os.environ.get("WOL_LLM_PROXY_CONFIG") or DEFAULT_PATH
    with open(path) as f:
        return from_dict(yaml.safe_load(f))
