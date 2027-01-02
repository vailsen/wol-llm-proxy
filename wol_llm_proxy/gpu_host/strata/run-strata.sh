#!/usr/bin/env bash
# Runs Strata in the foreground for systemd: `strata launch` starts its server in
# the background and returns, so wait here as long as that server answers.
# MODEL, FAMILY and CONTEXT come from /etc/strata/model.env, the rest from the unit.
set -u
strata="$HOME/.local/bin/strata"
stop() { trap - TERM INT; "$strata" launch --stop; exit 0; }
trap stop TERM INT

# Downloads the engine and the model the first time, which takes long.
"$strata" launch --family "$FAMILY" --model "$MODEL" --context "$CONTEXT" --access lan --port "$PORT" \
  --api-key-env STRATA_API_KEY --yes --no-tui --restart &
wait $! || { echo "strata launch failed, see above" >&2; exit 1; }

answers() { curl -s -m 10 -o /dev/null "http://127.0.0.1:$PORT/health"; }   # any answer counts
missed=0
while [ "$missed" -lt 6 ]; do
  if answers; then missed=0; else missed=$((missed + 1)); fi
  sleep 10 & wait $!
done
echo "Strata does not answer on port $PORT. Did it find an engine for this card? See above." >&2
"$strata" launch --stop
exit 1
