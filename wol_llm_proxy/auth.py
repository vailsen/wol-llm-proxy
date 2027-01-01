"""The one admin of the web UI: name and password hash from the environment,
sessions as random tokens (only their hash is stored), a limit on wrong logins."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path

from .state import write_json_atomic

SESSION_S = 14 * 24 * 3600
#: Wrong logins per client address, and in total, within the window.
MAX_FAILS, MAX_FAILS_ALL, FAIL_WINDOW_S = 5, 50, 300

_N, _R, _P = 2 ** 15, 8, 1


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, maxmem=256 * 1024 * 1024, dklen=32)


def hash_password(password: str) -> str:
    """`scrypt:N:r:p:salt:hash`. No `$` in it: Docker Compose would expand that
    in an .env file."""
    salt = secrets.token_bytes(16)
    enc = [base64.urlsafe_b64encode(b).decode() for b in (salt, _scrypt(password, salt, _N, _R, _P))]
    return f"scrypt:{_N}:{_R}:{_P}:{enc[0]}:{enc[1]}"


def _parse(stored: str) -> tuple[int, int, int, bytes, bytes]:
    try:
        kind, n, r, p, salt, digest = stored.strip().split(":")
        out = int(n), int(r), int(p), base64.urlsafe_b64decode(salt), base64.urlsafe_b64decode(digest)
        if kind != "scrypt" or len(out[4]) != 32:
            raise ValueError
    except ValueError:
        raise ValueError("not a password hash of this program (make one with: wol-llm-proxy hash-password)") from None
    return out


class Auth:
    def __init__(self, username: str, password_hash: str, sessions_path: Path):
        self.username = username
        self._hash = _parse(password_hash)
        self._path = Path(sessions_path)
        # A new name or password ends all sessions.
        self._login = hashlib.sha256(f"{username}\0{password_hash}".encode()).hexdigest()
        self._sessions: dict[str, float] = {}
        try:
            saved = json.loads(self._path.read_text())
            if saved.get("login") == self._login:
                self._sessions = {str(k): float(v) for k, v in saved["sessions"].items()}
        except (OSError, ValueError, KeyError, AttributeError, TypeError):
            pass
        self._fails: dict[str, list[float]] = {}

    @classmethod
    def from_env(cls, state_dir: str | Path) -> "Auth | None":
        user, digest = os.environ.get("WOL_ADMIN_USER", ""), os.environ.get("WOL_ADMIN_PASSWORD_HASH", "")
        return cls(user, digest, Path(state_dir) / "sessions.json") if user and digest else None

    # ── login ───────────────────────────────────────────────────────────

    def _recent(self, client: str) -> list[float]:
        since = time.time() - FAIL_WINDOW_S
        self._fails = {c: kept for c, t in self._fails.items() if (kept := [x for x in t if x > since])}
        return self._fails.get(client, [])

    def blocked(self, client: str) -> bool:
        mine = len(self._recent(client))
        return mine >= MAX_FAILS or sum(map(len, self._fails.values())) >= MAX_FAILS_ALL

    def count_attempt(self, client: str) -> None:
        """Counted before the check, so parallel guesses do not slip through."""
        self._recent(client)
        self._fails.setdefault(client, []).append(time.time())

    def check(self, username: str, password: str) -> bool:
        """Slow on purpose: run it in a thread."""
        n, r, p, salt, digest = self._hash
        right = hmac.compare_digest(_scrypt(password[:1024], salt, n, r, p), digest)
        return hmac.compare_digest(username.encode(), self.username.encode()) and right

    def login(self, client: str) -> str:
        self._fails.pop(client, None)
        token = secrets.token_urlsafe(32)
        now = time.time()
        self._sessions = {k: t for k, t in self._sessions.items() if t > now}
        self._sessions[self._key(token)] = now + SESSION_S
        self._save()
        return token

    # ── sessions ────────────────────────────────────────────────────────

    @staticmethod
    def _key(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def valid(self, token: str | None) -> bool:
        return bool(token) and self._sessions.get(self._key(token), 0) > time.time()

    def logout(self, token: str | None) -> None:
        if token and self._sessions.pop(self._key(token), None):
            self._save()

    def _save(self) -> None:
        write_json_atomic(self._path, {"login": self._login, "sessions": self._sessions})
        os.chmod(self._path, 0o600)
