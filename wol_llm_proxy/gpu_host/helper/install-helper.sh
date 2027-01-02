#!/usr/bin/env bash
# Install wol-llm-helper on a GPU host as a systemd service: it reports the load
# of the PC and whether somebody is working on it. The web UI makes the command
# with the token in it (Hosts, Set up helper). With MANAGE_MODELS=yes it also
# manages the models of Basalt and Strata.
#
# By hand, as root:  sudo PROXY_IP=192.168.1.10 HELPER_TOKEN=... ./install-helper.sh
# Remove it again:   sudo REMOVE=1 PROXY_IP=192.168.1.10 ./install-helper.sh
set -euo pipefail

PORT="${HELPER_PORT:-8771}"
PROXY_IP="${PROXY_IP:?set PROXY_IP to the address of the proxy}"   # the only client
UNIT=wol-llm-helper.service
APP=/opt/wol-llm-helper
ETC=/etc/wol-llm-helper

[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
[[ "$PORT" =~ ^[0-9]+$ ]] || { echo "not a port: $PORT" >&2; exit 1; }

family=ipv4; case "$PROXY_IP" in *:*) family=ipv6;; esac
rule="rule family=$family source address=$PROXY_IP port port=$PORT protocol=tcp accept"
ufw_on() { command -v ufw >/dev/null && ufw status | grep -q "Status: active"; }
firewalld_on() { command -v firewall-cmd >/dev/null && firewall-cmd -q --state; }

if [ -n "${REMOVE:-}" ]; then
  systemctl disable --now "$UNIT" 2>/dev/null || true
  rm -f "/etc/systemd/system/$UNIT"
  rm -rf "$APP" "$ETC" /var/lib/wol-llm-helper
  systemctl daemon-reload
  if ufw_on; then ufw delete allow from "$PROXY_IP" to any port "$PORT" proto tcp >/dev/null || true; fi
  if firewalld_on; then firewall-cmd -q --permanent --remove-rich-rule="$rule" && firewall-cmd -q --reload; fi
  echo "removed the helper"
  exit 0
fi

: "${HELPER_TOKEN:?make the command in the web UI, it holds the token}"
PY=/usr/bin/python3; [ -x "$PY" ] || PY="$(command -v python3 || true)"
[ -x "$PY" ] || { echo "python3 is missing, install it first" >&2; exit 1; }
"$PY" -c 'import sys; sys.exit(sys.version_info < (3, 8))' || { echo "needs Python 3.8 or newer" >&2; exit 1; }

# Your own user, as only that one can see whether Claude Code and others are at work in your home.
RUN_AS="${SSH_USER:-${SUDO_USER:-nobody}}"
[ "$RUN_AS" != root ] || RUN_AS=nobody
id "$RUN_AS" >/dev/null 2>&1 || { echo "no such user: $RUN_AS" >&2; exit 1; }

install -d -m 0755 "$APP"
install -d -m 0700 "$ETC"
install -m 0644 "$(dirname "$0")/wol_llm_helper.py" "$(dirname "$0")/wol_llm_models.py" "$APP/"

MANAGE="${MANAGE_MODELS:-no}"
net="IPAddressDeny=any
IPAddressAllow=localhost $PROXY_IP"
writes= dirs=
if [ "$MANAGE" = yes ]; then
  net=   # downloads come from the internet; the helper itself still answers only the proxy
  conf=/etc/basalt/basalt_config.json
  if [ -f "$conf" ]; then
    dirs="${MODEL_DIRS:-}"
    # No folder given: where Basalt's models are now.
    [ -n "$dirs" ] || dirs="$("$PY" -I - "$conf" <<'PYTHON' || true
import json, os, sys
try:
    models = json.load(open(sys.argv[1]))["models"]
    print(":".join(dict.fromkeys(os.path.dirname(m["model"]) for m in models if str(m["model"]).startswith("/"))))
except (ValueError, KeyError, TypeError):
    pass
PYTHON
)"
    [ -n "$dirs" ] || { echo "say which folder Basalt's models are in" >&2; exit 1; }
    IFS=: read -ra list <<< "$dirs"
    for d in "${list[@]}"; do
      case "$d" in /*/*|/[a-zA-Z0-9]*) ;; *) echo "not a folder for models: $d" >&2; exit 1;; esac
      case "$(realpath -m "$d")" in /|/etc*|/usr*|/bin*|/boot*|/root*|/home|"/home/$RUN_AS")
        echo "choose a folder of its own for the models, not $d" >&2; exit 1;; esac
      [ -d "$d" ] || install -d -o "$RUN_AS" -g "$(id -gn "$RUN_AS")" "$d"
      runuser -u "$RUN_AS" -- test -w "$d" || { echo "$RUN_AS cannot write to $d" >&2; exit 1; }
      writes="$writes
ReadWritePaths=\"$d\""
    done
    runuser -u "$RUN_AS" -- test -w "$conf" || { echo "$RUN_AS cannot write $conf (chgrp and chmod g+w it)" >&2; exit 1; }
    writes="$writes
ReadWritePaths=$conf"
  fi
  [ ! -f /etc/strata/model.env ] || writes="$writes
ReadWritePaths=/etc/strata/model.env"
  [ -n "$writes" ] || { echo "neither Basalt nor Strata is set up here, install one first or leave the models out" >&2; exit 1; }
fi
( umask 077
  cat > "$ETC/helper.env" <<ENV
HELPER_TOKEN=$HELPER_TOKEN
HELPER_PORT=$PORT
HELPER_ALLOWED=$PROXY_IP
WATCH_AGENTS=${WATCH_AGENTS:-yes}
BUSY_PROGRAMS="${BUSY_PROGRAMS:-}"
MANAGE_MODELS=$MANAGE
MODEL_DIRS="$dirs"
ENV
)
cat > "/etc/systemd/system/$UNIT" <<UNITFILE
[Unit]
Description=wol-llm-helper (load of this PC for wol-llm-proxy, port $PORT)
After=network.target

[Service]
EnvironmentFile=$ETC/helper.env
ExecStart=$PY -I $APP/wol_llm_helper.py
User=$RUN_AS
Restart=always
RestartSec=5
Nice=5

$net
StateDirectory=wol-llm-helper
$writes
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=read-only
PrivateTmp=yes
CapabilityBoundingSet=

[Install]
WantedBy=multi-user.target
UNITFILE
systemctl daemon-reload
systemctl enable -q "$UNIT"
systemctl restart "$UNIT"

if ufw_on; then ufw allow from "$PROXY_IP" to any port "$PORT" proto tcp comment wol-llm-helper >/dev/null; fi
if firewalld_on; then firewall-cmd -q --permanent --add-rich-rule="$rule" && firewall-cmd -q --reload; fi

ok=
for _ in $(seq 20); do
  if curl -fsS -m 5 -o /dev/null -K - 2>/dev/null <<CURL
url = "http://127.0.0.1:$PORT/status"
header = "Authorization: Bearer $HELPER_TOKEN"
CURL
  then ok=1; break; fi
  sleep 0.5
done
[ -n "$ok" ] || { echo "the helper does not answer:" >&2; journalctl -u "$UNIT" -n 15 --no-pager >&2 || true; exit 1; }
echo "the helper runs on port $PORT as $RUN_AS"
[ -z "$dirs" ] || echo "it manages Basalt's models in $dirs"
if [ -n "${DONE_URL:-}" ]; then curl -sS -m 30 -X POST "$DONE_URL" || true; fi
