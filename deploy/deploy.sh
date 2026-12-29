#!/usr/bin/env bash
# Push the working tree to the LXC and (re)install. Run from the workstation:
#   ./deploy/deploy.sh root@<proxy address>
set -euo pipefail
TARGET="${1:?usage: deploy.sh root@<proxy address>}"
cd "$(dirname "$0")/.."
tar czf - --exclude=.venv --exclude=.git --exclude=__pycache__ --exclude=.pytest_cache \
    wol_llm_proxy deploy pyproject.toml \
  | ssh "$TARGET" 'rm -rf /root/wol-llm-proxy-src && mkdir -p /root/wol-llm-proxy-src && tar xzf - -C /root/wol-llm-proxy-src && /root/wol-llm-proxy-src/deploy/install.sh'
