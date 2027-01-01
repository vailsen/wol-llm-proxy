#!/usr/bin/env bash
# Install or update wol-llm-proxy inside the LXC. Run as root from an unpacked
# copy of the repo:  ./deploy/install.sh
# Idempotent: keeps an existing /etc/wol-llm-proxy/config.yaml and SSH key.
set -euo pipefail

SRC="$(cd "$(dirname "$0")/.." && pwd)"
APP=/opt/wol-llm-proxy
ETC=/etc/wol-llm-proxy
STATE=/var/lib/wol-llm-proxy
USER_=wol-llm-proxy

id "$USER_" >/dev/null 2>&1 || useradd --system --home-dir "$STATE" --shell /usr/sbin/nologin "$USER_"
install -d -o "$USER_" -g "$USER_" -m 0750 "$STATE" "$STATE/.ssh"
install -d -o root -g "$USER_" -m 0770 "$ETC"   # the web UI replaces config.yaml here
install -d -m 0755 "$APP"

# Code
rm -rf "$APP/src"
mkdir -p "$APP/src"
cp -r "$SRC/wol_llm_proxy" "$SRC/pyproject.toml" "$APP/src/"
[ -d "$APP/venv" ] || python3 -m venv "$APP/venv"
"$APP/venv/bin/pip" install -q --upgrade pip
"$APP/venv/bin/pip" install -q "$APP/src"

# Config (never overwritten)
if [ ! -f "$ETC/config.yaml" ]; then
  token="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
  sed "s/CHANGE-ME/$token/" "$SRC/deploy/config.example.yaml" > "$ETC/config.yaml"
  echo "wrote $ETC/config.yaml with a fresh token"
  fresh=1
fi
chown root:"$USER_" "$ETC/config.yaml"
chmod 0660 "$ETC/config.yaml"

# SSH key for the shutdown / systemctl calls on the GPU host
if [ ! -f "$STATE/.ssh/id_ed25519" ]; then
  runuser -u "$USER_" -- ssh-keygen -q -t ed25519 -N "" -C "wol-llm-proxy@$(hostname)" -f "$STATE/.ssh/id_ed25519"
fi
echo "public key for the GPU host's authorized_keys:"
cat "$STATE/.ssh/id_ed25519.pub"

# Service
install -m 0644 "$SRC/deploy/wol-llm-proxy.service" /etc/systemd/system/wol-llm-proxy.service
systemctl daemon-reload
systemctl enable wol-llm-proxy.service >/dev/null
if [ -n "${fresh:-}" ]; then
  echo
  echo "NOT started yet. Next: edit $ETC/config.yaml (host address, mac, broadcast, ssh_user, base_url),"
  echo "then: systemctl start wol-llm-proxy"
  exit 0
fi
# An update in the background (auto-update.sh) must not cut off an answer.
if [ -n "${WAIT_FOR_IDLE:-}" ]; then
  port="$("$APP/venv/bin/python" -c 'from wol_llm_proxy import config; print(config.load("/etc/wol-llm-proxy/config.yaml").listen_port)')"
  for _ in $(seq 1 1800); do   # at most an hour
    curl -fsS -m 5 "http://127.0.0.1:$port/proxy/status" 2>/dev/null | grep -q '"inflight":[1-9]' || break
    sleep 2
  done
fi
systemctl restart wol-llm-proxy.service
sleep 2
systemctl --no-pager --lines=5 status wol-llm-proxy.service || true
