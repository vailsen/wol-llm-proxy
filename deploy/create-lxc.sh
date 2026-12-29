#!/usr/bin/env bash
# Create an unprivileged Debian LXC on the Proxmox host for wol-llm-proxy.
# Run on the Proxmox host as root:
#   CTID=120 IP=192.168.1.10 GW=192.168.1.1 PUBKEY_FILE=/root/me.pub ./create-lxc.sh
# It must be in the same network segment as the GPU host: the wake packet is a broadcast.
set -euo pipefail

CTID="${CTID:?set CTID to a free container id}"
HOSTNAME="${CT_HOSTNAME:-wol-llm-proxy}"
IP="${IP:?set IP to a free address in the GPU host network}"
CIDR="${CIDR:-24}"
GW="${GW:?set GW to your router address}"
BRIDGE="${BRIDGE:-vmbr0}"
STORAGE="${STORAGE:-local-lvm}"
TEMPLATE="${TEMPLATE:-debian-13-standard_13.6-1_amd64.tar.zst}"
PUBKEY_FILE="${PUBKEY_FILE:-}"
CORES="${CORES:-1}"
MEMORY="${MEMORY:-512}"
SWAP="${SWAP:-256}"
DISK="${DISK:-4}"
PACKAGES="${PACKAGES:-python3 python3-venv curl ca-certificates}"
DESCRIPTION="${DESCRIPTION:-wol-llm-proxy: wake-on-request Ollama/OpenAI proxy (LAN only)}"

if pct status "$CTID" >/dev/null 2>&1; then
  echo "CT $CTID already exists — refusing to touch it" >&2
  exit 1
fi

if ! pveam list local | grep -q "$TEMPLATE"; then
  pveam update
  pveam download local "$TEMPLATE"
fi

args=(
  --hostname "$HOSTNAME"
  --unprivileged 1
  --features nesting=1          # systemd in Debian 13 unprivileged CTs needs it
  --cores "$CORES" --memory "$MEMORY" --swap "$SWAP"
  --rootfs "$STORAGE:$DISK"
  --net0 "name=eth0,bridge=$BRIDGE,firewall=1,gw=$GW,ip=$IP/$CIDR,type=veth"
  --nameserver "$GW" --searchdomain lan
  --onboot 1
  --ostype debian
  --description "$DESCRIPTION"
)
[ -n "$PUBKEY_FILE" ] && args+=(--ssh-public-keys "$PUBKEY_FILE")

pct create "$CTID" "local:vztmpl/$TEMPLATE" "${args[@]}"
pct start "$CTID"
sleep 5
pct exec "$CTID" -- bash -c "apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq openssh-client openssh-server $PACKAGES >/dev/null"
pct exec "$CTID" -- bash -c 'sed -ri "s/^#?PasswordAuthentication.*/PasswordAuthentication no/" /etc/ssh/sshd_config && systemctl restart ssh'
echo "CT $CTID ($HOSTNAME) up at $IP"
