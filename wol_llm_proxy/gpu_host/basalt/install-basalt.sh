#!/bin/sh
# Install the Basalt service on the GPU host. Run as root, from this folder,
# with SVC_USER, MODELS_DIR and LAN set, after the package is installed (AUR basalt-inference-git, see README.md).
set -eu
SVC_USER="${SVC_USER:-${SUDO_USER:?set SVC_USER to the user Basalt runs as}}"
MODELS_DIR="${MODELS_DIR:?set MODELS_DIR to the folder with your .basalt packs}"
LAN="${LAN:?set LAN to your network, e.g. 192.168.1.0/24}"
[ -d "$MODELS_DIR" ] || { echo "no such folder: $MODELS_DIR" >&2; exit 1; }
fill() { sed -e "s|@USER@|$SVC_USER|g" -e "s|@MODELS_DIR@|$MODELS_DIR|g" -e "s|@LAN@|$LAN|g" "$1"; }
here=$(cd "$(dirname "$0")" && pwd)
install -d -m 0750 -o root -g "$SVC_USER" /etc/basalt
if [ ! -f /etc/basalt/basalt_config.json ]; then
  fill "$here/basalt_config.example.json" | install -m 0660 -o root -g "$SVC_USER" /dev/stdin /etc/basalt/basalt_config.json
fi
if [ ! -f /etc/basalt/api-key ]; then
  umask 027
  head -c 32 /dev/urandom | base64 | tr -d '/+=' > /etc/basalt/api-key
  chown "root:$SVC_USER" /etc/basalt/api-key
  echo "wrote /etc/basalt/api-key — put the same key into the proxy's upstreams.basalt.api_key"
fi
fill "$here/basalt.service" | install -m 0644 /dev/stdin /etc/systemd/system/basalt.service
systemctl daemon-reload
systemctl enable basalt.service   # "lazy": holds no model until the first request
if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  ufw allow from "$LAN" to any port 8090 proto tcp comment basalt
fi
echo "done: systemctl start basalt.service   (journalctl -u basalt -f)"
