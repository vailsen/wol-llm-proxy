#!/usr/bin/env bash
# Unattended acceptance test, run inside the proxy LXC as root. It covers
# cases 1, 2, 3 and 6; 4 (switched on by hand: never shut down) and 5 (someone at
# the seat: not shut down) need a person.
#
# Start it detached, then switch the GPU host off and leave it alone:
#   systemd-run --unit=wol-acceptance -E HOST_IP=192.168.1.20 /root/wol-llm-proxy-src/deploy/acceptance.sh
# Result: /root/acceptance.log  (journalctl -u wol-acceptance shows the same)
set -uo pipefail

P=http://127.0.0.1:11434
HOST_IP="${HOST_IP:?set HOST_IP to the GPU host address}"
export HOST_IP
LOG=/root/acceptance.log
MODEL="${MODEL:-qwen3.8:27b-mtp-q4_K_M}"
STT_MODEL="${STT_MODEL:-deepdml/faster-whisper-large-v3-turbo-ct2}"
WAIT_OFF_MIN="${WAIT_OFF_MIN:-180}"
PASS=0; FAIL=0

log()  { echo "$(date '+%F %T') $*" | tee -a "$LOG"; }
ok()   { PASS=$((PASS+1)); log "PASS  $*"; }
bad()  { FAIL=$((FAIL+1)); log "FAIL  $*"; }
st()   { curl -s -m 10 "$P/proxy/status" | python3 -c "import sys,json; print(json.load(sys.stdin).get('$1'))" 2>/dev/null; }
code() { curl -s -o /dev/null -m 20 -w '%{http_code}' "$@"; }
host_ping() { timeout 3 bash -c 'exec 3<>/dev/tcp/$HOST_IP/22' 2>/dev/null && echo up || echo down; }

: > "$LOG"
log "acceptance start; waiting up to $WAIT_OFF_MIN min for the GPU host to be off"
for _ in $(seq 1 $((WAIT_OFF_MIN * 4))); do
  [ "$(st host)" = asleep ] && [ "$(host_ping)" = down ] && break
  sleep 15
done
[ "$(st host)" = asleep ] || { bad "host never went off — aborting"; exit 1; }
log "host is off"
sleep 30   # let it settle fully

# ── 1: listing while asleep answers from cache and does not wake ─────────
c1=$(code "$P/api/tags"); c2=$(code "$P/api/version"); c3=$(code "$P/v1/models"); c4=$(code "$P/api/ps")
n=$(curl -s -m 10 "$P/api/tags" | python3 -c "import sys,json; print(len(json.load(sys.stdin)['models']))")
log "tags=$c1 version=$c2 v1/models=$c3 ps=$c4, cached models: $n"
sleep 90
if [ "$c1$c2$c3$c4" = 200200200200 ] && [ "$n" -gt 0 ] && [ "$(host_ping)" = down ] && [ "$(st woken_by_proxy)" = False ]; then
  ok "1 listing from cache, host stayed off"
else
  bad "1 listing: codes $c1/$c2/$c3/$c4, models $n, host $(host_ping), woken_by_proxy $(st woken_by_proxy)"
fi

# ── 2: a chat wakes the host and streams through ─────────────────────────
log "sending chat (background profile → 5 min idle) …"
t0=$(date +%s)
out=$(curl -sN -m 900 "$P/api/chat" -H 'X-Idle-Profile: background' \
  -d "{\"model\":\"$MODEL\",\"messages\":[{\"role\":\"user\",\"content\":\"Reply with one word: hello\"}],\"think\":false,\"stream\":true,\"options\":{\"num_predict\":10}}")
t1=$(date +%s)
lines=$(printf '%s\n' "$out" | grep -c '"message"')
done_=$(printf '%s\n' "$out" | tail -1 | python3 -c "import sys,json; print(json.load(sys.stdin).get('done'))" 2>/dev/null)
log "chat took $((t1-t0)) s, $lines stream lines, done=$done_"
if [ "$lines" -gt 1 ] && [ "$done_" = True ] && [ "$(st woken_by_proxy)" = True ]; then
  ok "2 chat woke the host ($((t1-t0)) s incl. boot + model load) and streamed"
else
  bad "2 chat: lines=$lines done=$done_ woken_by_proxy=$(st woken_by_proxy) body: $(printf '%s' "$out" | head -c 300)"
fi

# ── 2b: transcription through the proxy (Speaches) ───────────────────────
python3 - <<'EOF'
import math, struct, wave
with wave.open("/tmp/tone.wav", "wb") as w:
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
    w.writeframes(b"".join(struct.pack("<h", int(8000*math.sin(2*math.pi*440*i/16000))) for i in range(16000)))
EOF
c=$(curl -s -o /tmp/stt.json -m 300 -w '%{http_code}' -H 'X-Idle-Profile: background' \
  -F file=@/tmp/tone.wav -F "model=$STT_MODEL" "$P/v1/audio/transcriptions")
[ "$c" = 200 ] && ok "2b transcription via Speaches: $(head -c 120 /tmp/stt.json)" \
               || bad "2b transcription: HTTP $c $(head -c 300 /tmp/stt.json)"

# ── 6: a proxy restart keeps the wake ────────────────────────────────────
systemctl restart wol-llm-proxy; sleep 5
[ "$(st woken_by_proxy)" = True ] && ok "6 restart kept woken_by_proxy=True" \
                                  || bad "6 restart lost the wake: woken_by_proxy=$(st woken_by_proxy)"

# ── 3: idle shutdown after the (background) idle time, verified ──────────
log "waiting for the idle shutdown (5 min idle + watchdog + 180 s verify) …"
for _ in $(seq 1 100); do   # up to 25 min
  [ "$(st host)" = asleep ] && [ "$(host_ping)" = down ] && [ "$(st last_shutdown_reason)" != None ] && break
  sleep 15
done
reason=$(st last_shutdown_reason); err=$(st last_error)
jl=$(journalctl -u wol-llm-proxy --since "-40 min" --no-pager | grep -E "shutting down|is off|still answers|in use|failed" | tail -3)
log "journal: $jl"
if [ "$(host_ping)" = down ] && [ "$reason" != None ] && [ "$err" = None ]; then
  ok "3 idle shutdown: $reason"
else
  bad "3 idle shutdown: host $(host_ping), reason=$reason, last_error=$err"
fi

log "SUMMARY: $PASS passed, $FAIL failed"
