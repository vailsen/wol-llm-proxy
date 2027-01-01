"""First start without `install.sh` (Docker): an empty config with a fresh
token and the SSH key for the GPU hosts. Keeps whatever exists."""

from __future__ import annotations

import logging
import os
import secrets
import subprocess
from pathlib import Path

import yaml

log = logging.getLogger("wol_llm_proxy.setup")

STATE_DIR = "/var/lib/wol-llm-proxy"


def init(config_path: str | Path, state_dir: str | Path = STATE_DIR) -> None:
    path, state = Path(config_path), Path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
        with os.fdopen(fd, "w") as f:
            yaml.safe_dump({"state_dir": str(state), "token": secrets.token_urlsafe(32),
                            "hosts": {}, "upstreams": {}}, f, sort_keys=False)
        log.info("wrote an empty config to %s", path)
    key = state / ".ssh" / "id_ed25519"
    if not key.exists():
        key.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "wol-llm-proxy", "-f", str(key)],
                       check=True)
        log.info("made an SSH key for the GPU hosts: %s", key.with_suffix(".pub").read_text().strip())
