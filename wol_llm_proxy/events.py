"""Power log: who switched the host on or off, when and why. One JSON object per
line in `events.jsonl`, cut back to the newest entries when it grows."""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("wol_llm_proxy.events")

KEEP = 500


class EventLog:
    def __init__(self, path: Path):
        self.path = Path(path)

    def add(self, action: str, by: str = "", why: str = "") -> None:
        """Never raises: a full disk must not stop a shutdown."""
        entry = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                 "action": action, "by": by, "why": why}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a") as f:
                f.write(json.dumps(entry) + "\n")
            lines = self.path.read_text().splitlines()
            if len(lines) > 2 * KEEP:
                tmp = self.path.with_name(self.path.name + ".tmp")
                tmp.write_text("\n".join(lines[-KEEP:]) + "\n")
                os.replace(tmp, self.path)
        except OSError as exc:
            log.warning("could not write the power log: %s", exc)

    def last(self, limit: int = 50) -> list[dict]:
        """Newest first."""
        try:
            lines = self.path.read_text().splitlines()
        except OSError:
            return []
        out = []
        for line in reversed(lines):
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
            if len(out) >= limit:
                break
        return out
