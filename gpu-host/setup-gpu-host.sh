#!/usr/bin/env bash
# One-time preparation of the GPU host for wol-llm-proxy. Run as root on the
# GPU host from the repo checkout:
#   sudo PROXY_IP=192.168.1.10 PROXY_PUBKEY="ssh-ed25519 AAAA… wol-llm-proxy@wol-llm-proxy" ./gpu-host/setup-gpu-host.sh
#
# Steps (each idempotent, each can be skipped with SKIP_<NAME>=1):
#   KEY      add the proxy's public key to ~$SSH_USER/.ssh/authorized_keys (restricted to the proxy's IP)
#   SUDOERS  install gpu-host/sudoers-wol-llm-proxy as /etc/sudoers.d/wol-llm-proxy (validated by visudo)
#   WOL      make Wake-on-LAN (magic packet) persistent on the wired NetworkManager connection
#   FIREWALL ufw: allow the proxy to reach Ollama (11434), Speaches (8000) and the TTS port (8880)
#
# Optional: WITH_SPEACHES=1 UV_BIN=$(command -v uv) also installs Speaches as
#   speaches.service (gpu-host/speaches/install-speaches.sh)
#
# Does NOT touch the Ollama service settings (NUM_PARALLEL etc.) — see README.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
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
  sed "s/^youruser /$SSH_USER /" "$HERE/sudoers-wol-llm-proxy" > "$tmp"
  visudo -cf "$tmp" >/dev/null
  install -m 0440 -o root -g root "$tmp" /etc/sudoers.d/wol-llm-proxy
  rm -f "$tmp"
  echo "[sudoers] /etc/sudoers.d/wol-llm-proxy installed"
fi

if [ -z "${SKIP_WOL:-}" ]; then
  conn="$(nmcli -t -f NAME,DEVICE c show --active | awk -F: -v d="$IFACE" '$2==d{print $1}')"
  if [ -n "$conn" ]; then
    nmcli c modify "$conn" 802-3-ethernet.wake-on-lan magic
    echo "[wol] '$conn' wake-on-lan = $(nmcli -g 802-3-ethernet.wake-on-lan c show "$conn") (applies from the next activation/boot)"
    command -v ethtool >/dev/null && ethtool -s "$IFACE" wol g && ethtool "$IFACE" | grep -i 'wake-on' || true
  else
    echo "[wol] no active connection on $IFACE — skipped" >&2
  fi
  echo "[wol] BIOS: enable 'Wake on LAN/PCIe', disable ErP / deep sleep (manual)"
fi

if [ -z "${SKIP_FIREWALL:-}" ] && command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  for port in 11434 8000 8880; do
    ufw allow from "$PROXY_IP" to any port "$port" proto tcp comment "wol-llm-proxy" >/dev/null
  done
  echo "[firewall] ufw: 11434, 8000, 8880 allowed from $PROXY_IP"
fi

if [ -n "${WITH_SPEACHES:-}" ]; then
  "$HERE/speaches/install-speaches.sh"
fi

echo "done."
