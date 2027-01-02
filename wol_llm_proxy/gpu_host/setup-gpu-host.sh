#!/usr/bin/env bash
# One-time preparation of the GPU host for wol-llm-proxy. Run as root on the
# GPU host from the repo checkout:
#   sudo PROXY_IP=192.168.1.10 PROXY_PUBKEY="ssh-ed25519 AAAA… wol-llm-proxy@wol-llm-proxy" ./gpu-host/setup-gpu-host.sh
#
# Steps (each idempotent, each can be skipped with SKIP_<NAME>=1):
#   KEY      add the proxy's public key to ~$SSH_USER/.ssh/authorized_keys (restricted to the proxy's IP)
#   SUDOERS  install gpu-host/sudoers-wol-llm-proxy as /etc/sudoers.d/wol-llm-proxy (validated by visudo)
#   WOL      make Wake-on-LAN (magic packet) persistent on the wired NetworkManager connection
#   FIREWALL ufw or firewalld: allow the proxy to reach the services' ports
#
# UNITS  services the proxy may start and stop (default: all it knows)
# PORTS  ports for the firewall rule
#
# Optional: WITH_SPEACHES=1 UV_BIN=$(command -v uv) also installs Speaches as
#   speaches.service (gpu-host/speaches/install-speaches.sh)
#
# Does NOT touch the Ollama service settings (NUM_PARALLEL etc.) — see README.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
UNITS="${UNITS-ollama.service speaches.service qwen3-tts.service basalt.service strata.service docling.service}"
PORTS="${PORTS-11434 8000 8880 8090 5001}"
SSH_USER="${SSH_USER:-${SUDO_USER:-}}"   # the user the proxy logs in as
PROXY_IP="${PROXY_IP:?set PROXY_IP to the address of the proxy}"
IFACE="${IFACE:-$(ip route show default | awk '{print $5; exit}')}"   # the wired interface

[ "$(id -u)" = 0 ] || { echo "run as root (sudo)" >&2; exit 1; }
[ -n "$SSH_USER" ] && [ "$SSH_USER" != root ] || { echo "set SSH_USER to your normal user" >&2; exit 1; }

if [ -z "${SKIP_KEY:-}" ]; then
  [ -n "${PROXY_PUBKEY:-}" ] || { echo "PROXY_PUBKEY is required (or SKIP_KEY=1)" >&2; exit 1; }
  home="$(getent passwd "$SSH_USER" | cut -d: -f6)"
  ak="$home/.ssh/authorized_keys"
  install -d -o "$SSH_USER" -g "$(id -gn "$SSH_USER")" -m 0700 "$home/.ssh"
  touch "$ak"; chown "$SSH_USER:$(id -gn "$SSH_USER")" "$ak"; chmod 0600 "$ak"
  keybody="$(echo "$PROXY_PUBKEY" | awk '{print $2}')"
  if grep -q "$keybody" "$ak"; then
    echo "[key] already present"
  else
    echo "from=\"$PROXY_IP\",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty $PROXY_PUBKEY" >> "$ak"
    echo "[key] added (restricted to $PROXY_IP)"
  fi
fi

if [ -z "${SKIP_SUDOERS:-}" ]; then
  tmp="$(mktemp)"
  {
    echo "# /etc/sudoers.d/wol-llm-proxy, written by setup-gpu-host.sh"
    echo "# Lets the proxy's SSH user shut the host down and start/stop these services, nothing else."
    echo "$SSH_USER ALL=(root) NOPASSWD: $(command -v shutdown)"
    for unit in $UNITS; do
      [[ "$unit" =~ ^[A-Za-z0-9@._-]+$ ]] || { echo "not a unit name: $unit" >&2; exit 1; }
      echo "$SSH_USER ALL=(root) NOPASSWD: /usr/bin/systemctl start $unit, /usr/bin/systemctl stop $unit"
    done
  } > "$tmp"
  visudo -cf "$tmp" >/dev/null
  install -m 0440 -o root -g root "$tmp" /etc/sudoers.d/wol-llm-proxy
  rm -f "$tmp"
  echo "[sudoers] /etc/sudoers.d/wol-llm-proxy installed"
fi

if [ -z "${SKIP_WOL:-}" ]; then
  conn=""
  command -v nmcli >/dev/null && conn="$(nmcli -t -f NAME,DEVICE c show --active | awk -F: -v d="$IFACE" '$2==d{print $1}' || true)"
  if [ -n "$conn" ]; then
    nmcli c modify "$conn" 802-3-ethernet.wake-on-lan magic
    echo "[wol] '$conn' wake-on-lan = $(nmcli -g 802-3-ethernet.wake-on-lan c show "$conn") (applies from the next activation/boot)"
    command -v ethtool >/dev/null && ethtool -s "$IFACE" wol g && ethtool "$IFACE" | grep -i 'wake-on' || true
  elif command -v ethtool >/dev/null; then
    # No NetworkManager (Debian/Ubuntu servers): switch it on at every boot.
    cat > /etc/systemd/system/wake-on-lan.service <<UNIT
[Unit]
Description=Wake-on-LAN on $IFACE (wol-llm-proxy)
After=network.target

[Service]
Type=oneshot
ExecStart=$(command -v ethtool) -s $IFACE wol g

[Install]
WantedBy=multi-user.target
UNIT
    systemctl daemon-reload
    systemctl enable --now wake-on-lan.service
    ethtool "$IFACE" | grep -i 'wake-on' || true
  else
    echo "[wol] install ethtool and run this again" >&2
  fi
  echo "[wol] BIOS: enable 'Wake on LAN/PCIe', disable ErP / deep sleep (manual)"
fi

if [ -z "${SKIP_FIREWALL:-}" ] && command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  for port in $PORTS; do
    ufw allow from "$PROXY_IP" to any port "$port" proto tcp comment "wol-llm-proxy" >/dev/null
  done
  echo "[firewall] ufw: $PORTS allowed from $PROXY_IP"
fi

if [ -z "${SKIP_FIREWALL:-}" ] && command -v firewall-cmd >/dev/null && firewall-cmd -q --state; then
  family=ipv4; case "$PROXY_IP" in *:*) family=ipv6;; esac
  for port in $PORTS; do
    firewall-cmd -q --permanent --add-rich-rule="rule family=$family source address=$PROXY_IP port port=$port protocol=tcp accept"
  done
  firewall-cmd -q --reload
  echo "[firewall] firewalld: $PORTS allowed from $PROXY_IP"
fi

if [ -n "${WITH_SPEACHES:-}" ]; then
  "$HERE/speaches/install-speaches.sh"
fi

echo "done."
