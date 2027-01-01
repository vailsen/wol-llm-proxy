"""What has to be installed on a GPU host, as one command to copy.

The web UI's port hands out a short script (no login: it holds no secret) that
fetches the files of one installer from the proxy and runs it with the proxy's
address and public key filled in."""

from __future__ import annotations

import io
import ipaddress
import re
import shlex
import tarfile
from pathlib import Path

FILES = Path(__file__).parent / "gpu_host"

#: name -> title, text, needs, folder ("" = the files at the top), command, uses uv, options
INSTALLERS: dict[str, dict] = {
    "host": {"title": "Access and wake-up", "folder": "", "run": "./setup-gpu-host.sh", "uv": False,
             "text": "Lets the proxy shut this host down and start its services, and switches Wake-on-LAN on.",
             "needs": "Linux with systemd and an SSH server", "options": {}},
    "speaches": {"title": "Speaches", "folder": "speaches", "run": "./install-speaches.sh", "uv": True,
                 "text": "Speech to text.", "needs": "NVIDIA card, git, about 8 GB of disk", "options": {}},
    "qwen3-tts": {"title": "Qwen3-TTS", "folder": "qwen3-tts", "run": "./install-qwen3-tts.sh", "uv": True,
                  "text": "Text to speech, with your own voices.",
                  "needs": "NVIDIA card with 5 to 9 GB of free memory, about 15 GB of disk",
                  "options": {"TTS_LANGUAGE": {"title": "Language", "default": "Auto", "choices": [
                      "Auto", "English", "German", "French", "Spanish", "Italian", "Portuguese", "Russian",
                      "Chinese", "Japanese", "Korean"]}}},
    "docling": {"title": "docling", "folder": "docling", "run": "./install-docling.sh", "uv": True,
                "text": "Reads PDFs on the processor, no graphics card needed.", "needs": "about 5 GB of disk",
                "options": {"OCR_LANGS": {"title": "Languages in scans, such as: en de fr", "default": "en"}}},
    "basalt": {"title": "Basalt", "folder": "basalt", "run": "./install-basalt.sh", "uv": False,
               "text": "Sets up the service and its key. Install the Basalt program itself first.",
               "needs": "NVIDIA RTX 50 card, the program basalt-inference",
               "options": {"MODELS_DIR": {"title": "Folder with the models", "default": "/srv/basalt-models"}}},
}
_VALUE = re.compile(r"^[A-Za-z0-9/._ -]{1,200}$")


def archive(name: str) -> bytes:
    """The installer's files as .tar.gz."""
    spec = INSTALLERS[name]
    base = FILES / spec["folder"]
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for p in sorted(base.iterdir()):
            if p.is_file() and not p.name.startswith("test_"):
                info = tar.gettarinfo(p, arcname=p.name)
                info.uid = info.gid = 0
                info.uname = info.gname = "root"
                info.mode = 0o755 if p.suffix == ".sh" else 0o644
                with p.open("rb") as f:
                    tar.addfile(info, f)
    return buf.getvalue()


def options_of(name: str, given: dict) -> dict[str, str]:
    """Known options with harmless values only: they end up in a root shell."""
    out = {}
    for key, spec in INSTALLERS[name]["options"].items():
        value = str(given.get(key) or spec["default"])
        if not _VALUE.match(value) or ("choices" in spec and value not in spec["choices"]):
            raise ValueError(f"{key}: letters, digits and / . _ - only")
        out[key] = value
    return out


def script(name: str, base_url: str, env: dict[str, str]) -> str:
    """What `curl ... | sudo bash` runs."""
    spec = INSTALLERS[name]
    exports = "\n".join(f"export {k}={shlex.quote(v)}" for k, v in env.items())
    uv = """
if [ -z "${UV_BIN:-}" ]; then
  UV_BIN="$(command -v uv || true)"
  home="$(getent passwd "${SUDO_USER:-root}" | cut -d: -f6)"
  [ -n "$UV_BIN" ] || ! [ -x "$home/.local/bin/uv" ] || UV_BIN="$home/.local/bin/uv"
  if [ -z "$UV_BIN" ]; then
    echo "installing uv (https://docs.astral.sh/uv/) to /usr/local/bin"
    curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
    UV_BIN=/usr/local/bin/uv
  fi
  export UV_BIN
fi""" if spec["uv"] else ""
    return f"""#!/usr/bin/env bash
# wol-llm-proxy: {spec['title']}. {spec['text']}
# Read the files first:  curl -fsS {base_url}/install/{name}.tar.gz | tar -tz
set -euo pipefail
main() {{
[ "$(id -u)" = 0 ] || {{ echo "run it with sudo" >&2; exit 1; }}
{exports}{uv}
dir="$(mktemp -d)"
trap 'rm -rf "$dir"' EXIT
curl -fsS {shlex.quote(f'{base_url}/install/{name}.tar.gz')} | tar -xz -C "$dir"
cd "$dir"
{spec['run']} < /dev/null
}}
main   # read whole before it runs
"""


def lan_of(address: str) -> str:
    """The /24 an address is in."""
    return str(ipaddress.ip_network(f"{address}/24", strict=False))
