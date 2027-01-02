"""API keys for the clients of the inference port: one per program, so each can
be switched off, or limited to some services, on its own.

Only a hash of a key is stored; the key itself is shown once, when it is made.
Without `access.require_api_key` the port stays open, as it was before."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import time
from pathlib import Path
from typing import TYPE_CHECKING

from .http import error
from .state import write_json_atomic

if TYPE_CHECKING:
    from .core import Core

log = logging.getLogger("wol_llm_proxy.access")

PREFIX = "wlp_"
#: `last_used` is written at most this often.
WRITE_EVERY_S = 60

#: No key needed: the status, and what has its own token.
_OPEN = re.compile(r"^/(proxy/(status|wake|shutdown|timer|events|hold/[A-Za-z0-9_-]+))?$")


class Keys:
    def __init__(self, path: Path):
        self.path = Path(path)
        try:
            self._keys: dict[str, dict] = json.loads(self.path.read_text())
        except FileNotFoundError:
            self._keys = {}
        self._written = 0.0

    @staticmethod
    def _digest(key: str) -> str:
        # A key is 256 random bits: nothing to guess, so no slow hash needed.
        return hashlib.sha256(key.encode()).hexdigest()

    def _save(self) -> None:
        write_json_atomic(self.path, self._keys)
        os.chmod(self.path, 0o600)
        self._written = time.monotonic()

    def list(self) -> list[dict]:
        return [{"id": i, **{k: v for k, v in r.items() if k != "hash"}} for i, r in self._keys.items()]

    def _new(self) -> tuple[str, dict]:
        """A fresh key, and what is kept of it."""
        key = PREFIX + secrets.token_urlsafe(32)
        return key, {"hint": key[:8] + "…" + key[-4:], "hash": self._digest(key)}

    def create(self, name: str, services: list[str] | None = None) -> tuple[str, str]:
        """Returns id and key."""
        key, kept = self._new()
        ident = secrets.token_hex(6)
        self._keys[ident] = {"name": name, **kept, "enabled": True, "services": services or [],
                             "created": time.time(), "last_used": None}
        self._save()
        return ident, key

    def change(self, ident: str, **changes) -> bool:
        if ident not in self._keys:
            return False
        self._keys[ident].update(changes)
        self._save()
        return True

    def rotate(self, ident: str) -> str | None:
        """A new key for the same entry; the old one stops working at once."""
        if ident not in self._keys:
            return None
        key, kept = self._new()
        self._keys[ident].update(kept, last_used=None)
        self._save()
        return key

    def delete(self, ident: str) -> bool:
        if self._keys.pop(ident, None) is None:
            return False
        self._save()
        return True

    def find(self, key: str) -> dict | None:
        if not key.startswith(PREFIX):
            return None
        digest = self._digest(key)
        rec = next((r for r in self._keys.values() if r["hash"] == digest), None)
        if rec and rec["enabled"]:
            rec["last_used"] = time.time()
            if time.monotonic() - self._written > WRITE_EVERY_S:
                try:
                    self._save()
                except OSError as exc:
                    log.warning("could not write %s: %s", self.path, exc)
        return rec


def may_use(key: dict | None, service: str) -> bool:
    return not key or not key["services"] or service in key["services"]


def _trusted(address: str, networks: list[str]) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return any(ip in ipaddress.ip_network(n, strict=False) for n in networks)


class KeyGate:
    """ASGI, not a Starlette middleware: that one would sit between the client
    and every streamed chunk."""

    def __init__(self, app, core: "Core"):
        self.app = app
        self.core = core

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = dict(scope["headers"])
        auth = headers.get(b"authorization", b"").decode("latin-1")
        given = auth[7:].strip() if auth[:7].lower() == "bearer " else headers.get(b"x-api-key", b"").decode("latin-1")
        key = self.core.keys.find(given) if given else None
        if key and not key["enabled"]:
            scope.get("state", {}).get("rec", {})["key"] = key["name"]
            return await error(401, f"the API key '{key['name']}' is switched off")(scope, receive, send)
        state = scope.setdefault("state", {})
        state["client_key"] = key
        if key and "rec" in state:
            state["rec"]["key"] = key["name"]
        if key:
            # Ours: no upstream gets to see it.
            scope = {**scope, "headers": [(k, v) for k, v in scope["headers"]
                                          if k not in (b"authorization", b"x-api-key")]}
        elif self._needed(scope):
            return await error(401, "an API key of this proxy is required (Authorization: Bearer wlp_…)")(
                scope, receive, send)
        return await self.app(scope, receive, send)

    def _needed(self, scope) -> bool:
        cfg = self.core.cfg
        if not cfg.access.require_api_key:
            return False
        path, port = scope["path"], (scope.get("server") or (None, None))[1]
        own = next((u for u in cfg.upstreams.values() if port and u.listen_port == port), None)
        if path in own.quiet_paths if own else _OPEN.match(path):
            return False
        return not _trusted((scope.get("client") or ("", 0))[0], cfg.access.trusted)
