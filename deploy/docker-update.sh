#!/usr/bin/env bash
# Keep the proxy in Docker on the newest image. Run as root on the proxy machine,
# from the folder with compose.yaml and .env:
#   ./docker-update.sh --enable     check every 5 minutes
#   ./docker-update.sh --disable
# Without an argument (the timer): update once if there is a new image.
#
# WOL_IMAGE_TAG in .env chooses what to follow: latest (releases, the default) or
# dev (every merge to main). The proxy restarts only while no request is running,
# and goes back to the previous image if the new one does not answer.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[ -f "$HERE/compose.yaml" ] || HERE="$(dirname "$HERE")"   # it lies in deploy/ of a clone
UNIT=wol-llm-proxy-update
SERVICE=wol-llm-proxy
FAILED="$HERE/.failed-image"

inside() { docker compose exec -T "$SERVICE" "$@"; }

healthy() {
  for _ in $(seq 1 20); do
    inside wol-llm-proxy healthcheck >/dev/null 2>&1 && return 0
    sleep 2
  done
  return 1
}

busy() {   # a request is running; a proxy that does not answer is not busy
  inside python -c '
import os, sys, httpx
from wol_llm_proxy import config
port = config.load(os.environ["WOL_LLM_PROXY_CONFIG"]).listen_port
sys.exit(0 if httpx.get(f"http://127.0.0.1:{port}/proxy/status?services=false", timeout=8).json()["inflight"] else 1)
' >/dev/null 2>&1
}

enable() {
  cat > "/etc/systemd/system/$UNIT.service" <<UNIT_
[Unit]
Description=Update wol-llm-proxy to the newest image
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=$(realpath "${BASH_SOURCE[0]}")
UNIT_
  cat > "/etc/systemd/system/$UNIT.timer" <<UNIT_
[Unit]
Description=Check for a new wol-llm-proxy image every 5 minutes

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
  cd "$HERE"
  exec 9>"$HERE/.update.lock"
  flock -n 9 || exit 0
  local container image new old
  container="$(docker compose ps -q "$SERVICE")"
  [ -n "$container" ] || { echo "the proxy is not running: docker compose up -d" >&2; exit 1; }
  image="$(docker compose config --images | head -n 1)"
  old="$(docker inspect -f '{{.Image}}' "$container")"
  docker compose pull -q "$SERVICE"
  new="$(docker image inspect -f '{{.Id}}' "$image")"
  [ "$new" != "$old" ] || exit 0
  [ "$new" != "$(cat "$FAILED" 2>/dev/null || true)" ] || exit 0   # tried, did not work
  for _ in $(seq 1 1800); do busy || break; sleep 2; done   # at most an hour
  echo "updating to $(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$new")"
  if docker compose up -d --no-build "$SERVICE" && healthy; then
    rm -f "$FAILED"
    docker image prune -f >/dev/null
    echo "running"
    exit 0
  fi
  echo "$new" > "$FAILED"
  echo "the new image does not work, going back" >&2
  docker compose logs --tail 20 "$SERVICE" >&2 || true
  docker tag "$old" "$image"
  docker compose up -d --no-build "$SERVICE" && healthy && echo "back on the previous image" >&2
  exit 1
}

main() {
  [ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
  case "${1:-}" in
    --enable) enable ;;
    --disable) systemctl disable --now "$UNIT.timer" ;;
    "") update ;;
    *) echo "usage: docker-update.sh [--enable|--disable]" >&2; exit 2 ;;
  esac
  exit
}
main "$@"
