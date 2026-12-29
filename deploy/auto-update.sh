#!/usr/bin/env bash
# Keep the proxy on the newest commit of main. Run as root on the proxy machine:
#   ./deploy/auto-update.sh --enable     clone to /opt/wol-llm-proxy/repo, check every 5 min
#   ./deploy/auto-update.sh --disable
# Without an argument (the timer): update once if there is something new.
#
# It restarts only while no request is running, and goes back to the previous
# commit if the new one does not answer. Your config is never touched.
# Everything on main runs as root here, so follow only a repo you trust.
set -euo pipefail

APP=/opt/wol-llm-proxy
REPO="$APP/repo"
URL="${REPO_URL:-https://github.com/vailsen/wol-llm-proxy.git}"
UNIT=wol-llm-proxy-update

port() {
  "$APP/venv/bin/python" -c 'from wol_llm_proxy import config; print(config.load("/etc/wol-llm-proxy/config.yaml").listen_port)'
}

healthy() {
  local p; p="$(port)" || return 1
  for _ in $(seq 1 15); do
    curl -fsS -m 5 "http://127.0.0.1:$p/proxy/status" >/dev/null 2>&1 && return 0
    sleep 2
  done
  return 1
}

deploy() {   # <commit>
  git -C "$REPO" checkout -q --force --detach "$1" \
    && WAIT_FOR_IDLE=1 "$REPO/deploy/install.sh" >/dev/null && healthy
}

enable() {
  command -v git >/dev/null || { echo "git is required (apt install git)" >&2; exit 1; }
  [ -x "$APP/venv/bin/python" ] || { echo "run ./deploy/install.sh first" >&2; exit 1; }
  [ -d "$REPO/.git" ] || git clone -q "$URL" "$REPO"
  cat > "/etc/systemd/system/$UNIT.service" <<UNIT_
[Unit]
Description=Update wol-llm-proxy from its repository
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=$REPO/deploy/auto-update.sh
UNIT_
  cat > "/etc/systemd/system/$UNIT.timer" <<UNIT_
[Unit]
Description=Check for a new wol-llm-proxy every 5 minutes

[Timer]
OnBootSec=2min
OnUnitInactiveSec=5min

[Install]
WantedBy=timers.target
UNIT_
  systemctl daemon-reload
  systemctl enable --now "$UNIT.timer"
  echo "enabled; log: journalctl -u $UNIT"
}

update() {
  exec 9>"$APP/.update.lock"
  flock -n 9 || exit 0
  git -C "$REPO" fetch -q origin main
  local new old
  new="$(git -C "$REPO" rev-parse origin/main)"
  old="$(cat "$APP/.deployed" 2>/dev/null || true)"
  [ "$new" != "$old" ] || exit 0
  [ "$new" != "$(cat "$APP/.failed" 2>/dev/null || true)" ] || exit 0   # tried, did not work
  echo "updating ${old:-(unknown)} -> $new"
  if deploy "$new"; then
    echo "$new" > "$APP/.deployed"
    rm -f "$APP/.failed"
    echo "running $new"
    exit 0
  fi
  echo "$new" > "$APP/.failed"
  echo "$new does not work" >&2
  if [ -n "$old" ]; then
    if deploy "$old"; then echo "back on $old" >&2; else echo "$old does not start either" >&2; fi
  fi
  exit 1
}

main() {
  [ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
  case "${1:-}" in
    --enable) enable ;;
    --disable) systemctl disable --now "$UNIT.timer" ;;
    "") update ;;
    *) echo "usage: auto-update.sh [--enable|--disable]" >&2; exit 2 ;;
  esac
  exit
}
main "$@"   # read whole before it runs: an update replaces this file
