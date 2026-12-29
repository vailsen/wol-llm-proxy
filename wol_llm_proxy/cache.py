"""Cached answers of the listing endpoints (`/api/tags`, `/api/version`,
`/v1/models`, `/api/show`), served while the host sleeps."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from .state import write_json_atomic

log = logging.getLogger("wol_llm_proxy.cache")


class MetaCache:
    def __init__(self, path: Path):
        self.path = Path(path)
        try:
            self.data: dict = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.data = {}

    def get(self, key: str):
        return self.data.get(key)

    def put(self, key: str, value) -> None:
        if self.data.get(key) == value:
            return
        self.data[key] = value
        self._save()

    def get_show(self, model: str):
        return (self.data.get("show") or {}).get(model)

    def put_show(self, model: str, value) -> None:
        if not model:
            return
        shows = self.data.setdefault("show", {})
        if shows.get(model) == value:
            return
        shows[model] = value
        self._save()

    def _save(self) -> None:
        self.data["updated"] = datetime.now(timezone.utc).isoformat()
        try:
            write_json_atomic(self.path, self.data)
        except OSError as exc:
            log.warning("could not write cache: %s", exc)
