#!/usr/bin/env bash
# EXPERIMENTAL: install Strata (https://github.com/Niko1221/Strata) on a GPU host
# as a systemd service with one model. Nobody has run a model with it yet.
#
# By hand, as root:  sudo SVC_USER=you PROXY_IP=192.168.1.10 ./install-strata.sh
# Remove it again:   sudo REMOVE=1 PROXY_IP=192.168.1.10 ./install-strata.sh   (keeps the models)
set -euo pipefail

PORT="${STRATA_PORT:-8080}"
DATA="${DATA_DIR:-/srv/strata}"                 # Strata itself, its engine and its models
CHOICE="${MODEL:-qwen4-35b-a3b/Compact}"        # family/build, see docs/MODELS.md of Strata
CONTEXT="${CONTEXT:-65536}"
PROXY_IP="${PROXY_IP:?set PROXY_IP to the address of the proxy}"   # the only client
UNIT=strata.service
ETC=/etc/strata

[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
[[ "$PORT" =~ ^[0-9]+$ ]] || { echo "not a port: $PORT" >&2; exit 1; }
[[ "$CONTEXT" =~ ^[0-9]+$ ]] || { echo "not a context size: $CONTEXT" >&2; exit 1; }
[[ "$CHOICE" =~ ^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$ ]] || { echo "MODEL is family/build, not: $CHOICE" >&2; exit 1; }

family=ipv4; case "$PROXY_IP" in *:*) family=ipv6;; esac
ufw_on() { command -v ufw >/dev/null && ufw status | grep -q "Status: active"; }
firewalld_on() { command -v firewall-cmd >/dev/null && firewall-cmd -q --state; }

if [ -n "${REMOVE:-}" ]; then
  [ ! -f "/etc/systemd/system/$UNIT" ] || {
    PORT="$(sed -n 's/^Environment=PORT=//p' "/etc/systemd/system/$UNIT")"
    DATA="$(sed -n 's/^WorkingDirectory=//p' "/etc/systemd/system/$UNIT")"; }
  rule="rule family=$family source address=$PROXY_IP port port=$PORT protocol=tcp accept"
  systemctl disable --now "$UNIT" 2>/dev/null || true
  rm -f "/etc/systemd/system/$UNIT"
  rm -rf "$ETC" /opt/wol-llm-strata
  systemctl daemon-reload
  if ufw_on; then ufw delete allow from "$PROXY_IP" to any port "$PORT" proto tcp >/dev/null || true; fi
  if firewalld_on; then firewall-cmd -q --permanent --remove-rich-rule="$rule" && firewall-cmd -q --reload; fi
  echo "removed the service. Strata's program and models are still in $DATA; delete that folder to free the space"
  exit 0
fi
rule="rule family=$family source address=$PROXY_IP port port=$PORT protocol=tcp accept"

[ "$(uname -m)" = x86_64 ] || { echo "only for x86-64 PCs" >&2; exit 1; }
for c in curl tar runuser; do command -v "$c" >/dev/null || { echo "$c is missing, install it first" >&2; exit 1; }; done
case "$DATA" in /*/?*) ;; *) echo "choose a folder of its own for Strata, not $DATA" >&2; exit 1;; esac

# Your own user: the helper runs as the same one and sets the model.
RUN_AS="${SVC_USER:-${SSH_USER:-${SUDO_USER:-}}}"
[ -n "$RUN_AS" ] && [ "$RUN_AS" != root ] || { echo "set SVC_USER to the user Strata runs as (not root)" >&2; exit 1; }
id "$RUN_AS" >/dev/null 2>&1 || { echo "no such user: $RUN_AS" >&2; exit 1; }
GROUP="$(id -gn "$RUN_AS")"

if command -v ss >/dev/null && ! systemctl -q is-active "$UNIT" && ss -ltnH "sport = :$PORT" | grep -q .; then
  echo "port $PORT is taken by another program, choose another one" >&2; exit 1
fi

[ -d "$DATA" ] || install -d -m 0755 -o "$RUN_AS" -g "$GROUP" "$DATA"
runuser -u "$RUN_AS" -- test -w "$DATA" || { echo "$RUN_AS cannot write to $DATA" >&2; exit 1; }

as_user() { runuser -u "$RUN_AS" -- env -u XDG_DATA_HOME -u XDG_CONFIG_HOME HOME="$DATA" "$@"; }
if [ ! -x "$DATA/.local/bin/strata" ]; then
  echo "installing Strata's terminal program with its own installer (it checks sum and signature)"
  got="$(mktemp -d)"; trap 'rm -rf "$got"' EXIT
  curl -fsSL --connect-timeout 15 --max-time 120 -o "$got/install.sh" \
    https://github.com/Niko1221/Strata/releases/latest/download/install.sh
  chmod 0755 "$got"; chmod 0644 "$got/install.sh"
  ( cd "$DATA" && as_user sh "$got/install.sh" )
fi
echo "checking the model"
( cd "$DATA" && as_user "$DATA/.local/bin/strata" launch --plan --no-tui --yes --family "${CHOICE%%/*}" --model "${CHOICE#*/}" \
    --context "$CONTEXT" --port "$PORT" )

# Let go of the card after 30 minutes, and load nothing before the first request.
as_user mkdir -p "$DATA/.config/strata"
[ -f "$DATA/.config/strata/run-defaults.json" ] ||
  as_user sh -c 'printf "%s\n" "{\"idle_unload_s\": 1800, \"lazy_load\": true}" > "$HOME/.config/strata/run-defaults.json"'

install -d -m 0750 -o root -g "$GROUP" "$ETC"
printf 'FAMILY=%s\nMODEL=%s\nCONTEXT=%s\n' "${CHOICE%%/*}" "${CHOICE#*/}" "$CONTEXT" |
  install -m 0660 -o root -g "$GROUP" /dev/stdin "$ETC/model.env"
if [ ! -f "$ETC/key.env" ]; then
  ( umask 077; printf 'STRATA_API_KEY=%s\n' "$(head -c 32 /dev/urandom | base64 | tr -d '/+=\n')" > "$ETC/key.env" )
fi
install -D -m 0755 "$(dirname "$0")/run-strata.sh" /opt/wol-llm-strata/run-strata.sh

cat > "/etc/systemd/system/$UNIT" <<UNITFILE
[Unit]
Description=Strata inference engine (OpenAI/Anthropic-compatible, port $PORT)
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=900
StartLimitBurst=3

[Service]
Type=exec
User=$RUN_AS
Group=$GROUP
WorkingDirectory=$DATA
Environment=HOME=$DATA
Environment=PORT=$PORT
EnvironmentFile=$ETC/key.env
EnvironmentFile=$ETC/model.env
ExecStart=/opt/wol-llm-strata/run-strata.sh
KillMode=mixed
TimeoutStopSec=120
LimitMEMLOCK=infinity
Restart=on-failure
RestartSec=30
NoNewPrivileges=yes
ProtectSystem=full

[Install]
WantedBy=multi-user.target
UNITFILE
systemctl daemon-reload
systemctl enable -q "$UNIT"
systemctl restart "$UNIT"

if ufw_on; then ufw allow from "$PROXY_IP" to any port "$PORT" proto tcp comment strata >/dev/null; fi
if firewalld_on; then firewall-cmd -q --permanent --add-rich-rule="$rule" && firewall-cmd -q --reload; fi

echo
echo "Strata now downloads its engine and the model. Watch it:  journalctl -u strata -f"
echo "In the web UI add the service Strata with port $PORT and this key:"
sed -n 's/^STRATA_API_KEY=/  /p' "$ETC/key.env"
echo "Then run the command under \"Access and wake-up\" again, so that the proxy may start and stop it."
