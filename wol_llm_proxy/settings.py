"""The config file as the web UI edits it: read, check, back up, replace.

Works on the plain YAML data, so a file written by hand keeps its structure
(its comments are lost on the first save; the backup next to it has them)."""

from __future__ import annotations

import copy
import hashlib
import os
import shutil
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

import yaml

from . import config
from .config import DEFAULT_HOST, Config, PowerConfig

#: Stands for a secret in what the UI gets; sent back, it means "unchanged".
HIDDEN = "__hidden__"
SECRET_KEYS = {"token", "api_key", "agent_token"}
KEEP_BACKUPS = 10


class Conflict(Exception):
    """The file changed since it was read."""


def _hide(node):
    if isinstance(node, dict):
        return {k: HIDDEN if k in SECRET_KEYS and v else _hide(v) for k, v in node.items()}
    return [_hide(v) for v in node] if isinstance(node, list) else node


def _reveal(node, old, where: str = ""):
    """Put the stored secrets back where the UI sent the placeholder."""
    if not isinstance(node, dict):
        return node
    old = old if isinstance(old, dict) else {}
    out = {}
    for k, v in node.items():
        if k in SECRET_KEYS and v == HIDDEN:
            if k not in old:
                raise ValueError(f"{where}{k}: enter the secret again")
            v = old[k]
        out[k] = _reveal(v, old.get(k), f"{where}{k}.")
    return out


def needs_restart(old: Config, new: Config) -> bool:
    """Ports and the state folder are taken at the start only."""
    def fixed(c: Config):
        return (c.listen_host, c.listen_port, c.state_dir,
                sorted(u.listen_port for u in c.upstreams.values() if u.listen_port))
    return fixed(old) != fixed(new)


def several_hosts(data: dict) -> dict:
    """A config with a single `host:` in the form with `hosts:`. Its name keeps
    the power state where it is."""
    data = copy.deepcopy(data)
    single = data.pop("host", None)
    if single:
        data["hosts"] = {DEFAULT_HOST: single}
    for key in ("hosts", "upstreams"):
        data[key] = data.get(key) or {}
    first = next(iter(data["hosts"]), None)
    for u in data["upstreams"].values():
        if first and isinstance(u, dict):
            u.setdefault("host", first)
    return data


class Settings:
    def __init__(self, path: str | Path, reserved_port: int | None = None):
        self.path = Path(path)
        #: The web UI's own port. A proxy port set to it would keep the proxy
        #: from starting, and the UI that could repair it with it.
        self.reserved_port = reserved_port

    def _read(self) -> tuple[dict, str]:
        raw = self.path.read_bytes()
        return yaml.safe_load(raw) or {}, hashlib.sha256(raw).hexdigest()[:16]

    def revision(self) -> str:
        """Changes with the file, so an open page notices."""
        try:
            return self._read()[1]
        except OSError:
            return ""

    def writable(self) -> bool:
        return os.access(self.path, os.W_OK) and os.access(self.path.parent, os.W_OK)

    def read(self) -> dict:
        data, revision = self._read()
        data = several_hosts(data)
        ssh = Path(data.get("state_dir") or Config(hosts={}, upstreams={}).state_dir) / ".ssh"
        return {"settings": _hide(data), "revision": revision, "writable": self.writable(), "defaults": {
            "power": asdict(PowerConfig()), "host": {"ssh_key": str(ssh / "id_ed25519"),
                                                     "known_hosts": str(ssh / "known_hosts")}}}

    def save(self, data: dict, revision: str) -> Config:
        """Check and write. ValueError: not valid; nothing was written."""
        old, current = self._read()
        if revision != current:
            raise Conflict
        if not isinstance(data, dict):
            raise ValueError("settings must be an object")
        data = _reveal(data, several_hosts(old))
        try:
            cfg = config.from_dict(copy.deepcopy(data))
        except (TypeError, AttributeError, KeyError) as exc:
            raise ValueError(f"settings are not valid: {exc}") from exc
        for port in [cfg.listen_port] + [u.listen_port for u in cfg.upstreams.values() if u.listen_port]:
            if not isinstance(port, int) or not 0 < port < 65536:
                raise ValueError(f"{port!r} is not a port")
            if port == self.reserved_port:
                raise ValueError(f"port {port} belongs to the web UI")
        self._backup()
        st = self.path.stat()
        tmp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write("# Written by the web UI. Earlier versions: config.yaml.<time>.bak\n")
            yaml.safe_dump(data, f, sort_keys=False, allow_unicode=True)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chown(tmp, -1, st.st_gid)
        except OSError:
            pass
        os.chmod(tmp, st.st_mode & 0o777)
        os.replace(tmp, self.path)
        return cfg

    def _backup(self) -> None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
        shutil.copy2(self.path, self.path.with_name(f"{self.path.name}.{stamp}.bak"))
        for p in sorted(self.path.parent.glob(f"{self.path.name}.*.bak"))[:-KEEP_BACKUPS]:
            p.unlink(missing_ok=True)
