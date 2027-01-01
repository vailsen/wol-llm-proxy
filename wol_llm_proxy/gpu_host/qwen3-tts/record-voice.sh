#!/usr/bin/env bash
# Record an own voice for the Qwen3-TTS server (voice cloning) and install it.
#
#   ./gpu-host/qwen3-tts/record-voice.sh <name> [seconds]      # default 15 s
#   TEXT_FILE=mytext.txt ./gpu-host/qwen3-tts/record-voice.sh <name>   # read a text instead
#
# Made for the ICL clone mode, which continues the recording: it copies tempo
# and tone, and its transcript must be exactly what was said. So:
#   - talk freely (or read TEXT_FILE) for 10–15 s, at the pace the voice should have;
#   - Whisper (Speaches on this host) transcribes what you really said; you check
#     and can edit it before it is installed.
# Records from the default PipeWire/PulseAudio microphone (24 kHz mono WAV),
# installs <name>.wav + <name>.txt into the server's voices folder (sudo) and
# keeps a private copy in $KEEP_DIR (for measuring takes without sudo).
# Use it afterwards with "voice": "<name>". Only record voices whose owner
# agreed to being cloned.
set -euo pipefail

NAME="${1:?usage: record-voice.sh <name> [seconds]}"
SECS="${2:-15}"
VOICES_DIR="${VOICES_DIR:-/var/lib/qwen3-tts/voices}"
KEEP_DIR="${KEEP_DIR:-$HOME/.local/share/qwen3-tts-voices}"
SOURCE="${SOURCE:-default}"
STT_URL="${STT_URL:-http://127.0.0.1:8000/v1/audio/transcriptions}"
STT_MODEL="${STT_MODEL:-deepdml/faster-whisper-large-v3-turbo-ct2}"
STT_LANGUAGE="${STT_LANGUAGE:-en}"
[[ "$NAME" =~ ^[A-Za-z0-9_-]+$ ]] || { echo "name: letters, digits, _ and - only" >&2; exit 1; }
for c in ffmpeg ffprobe curl python3; do
  command -v "$c" >/dev/null || { echo "$c is required" >&2; exit 1; }
done

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

if [ -n "${TEXT_FILE:-}" ]; then
  cat <<EOF

Recording voice "$NAME" for up to $SECS s from microphone "$SOURCE".
Read this text the way you talk — at the pace the voice should have:

------------------------------------------------------------------------
$(cat "$TEXT_FILE")
------------------------------------------------------------------------

EOF
else
  cat <<EOF

Recording voice "$NAME" for up to $SECS s from microphone "$SOURCE".
Talk freely for 10–15 s, the way you would talk to someone — not read out.
The voice will copy your pace and tone. For example:
  - what you did today, or what you plan for the weekend
  - explain something you know well, with a question in it
Tips: quiet room, same distance to the microphone throughout, normal volume,
finish your last sentence before the time runs out. Slips are fine — the
transcript is made from what you actually say.

EOF
fi
read -r -p "Press Enter to start ... " _
for i in 3 2 1; do printf '%s ' "$i"; sleep 1; done; echo "GO"
# -t before -i limits the input: areverse buffers until the input ends.
ffmpeg -hide_banner -loglevel error -f pulse -t "$SECS" -i "$SOURCE" -ac 1 -ar 24000 \
  -af "silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.2,areverse,silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.3,areverse" \
  -c:a pcm_s16le "$WORK/$NAME.wav"
DUR=$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$WORK/$NAME.wav")
PEAK=$(ffmpeg -hide_banner -i "$WORK/$NAME.wav" -af volumedetect -f null - 2>&1 | sed -n 's/.*max_volume: \(.*\) dB/\1/p')
echo "recorded ${DUR%.*} s, peak ${PEAK} dB"
awk -v p="${PEAK:--99}" 'BEGIN{exit !(p < -20)}' && echo "warning: very quiet — move closer to the microphone or raise the input level"
awk -v p="${PEAK:--99}" 'BEGIN{exit !(p > -1)}' && echo "warning: (nearly) clipping — move back a bit or lower the input level"
awk -v d="${DUR:-0}" 'BEGIN{exit !(d < 5)}' && { echo "too short (<5 s) — try again" >&2; exit 1; }

if command -v ffplay >/dev/null; then
  read -r -p "Listen to it? [Y/n] " a
  [ "${a:-y}" = n ] || ffplay -hide_banner -loglevel error -autoexit -nodisp "$WORK/$NAME.wav"
fi
read -r -p "Keep this recording? [Y/n] " a
[ "${a:-y}" = n ] && { echo "discarded"; exit 0; }

echo "transcribing with Whisper ($STT_URL) ..."
if ! curl -fsS -m 120 "$STT_URL" -F "file=@$WORK/$NAME.wav" -F "model=$STT_MODEL" \
     -F "language=$STT_LANGUAGE" -F "response_format=json" -o "$WORK/stt.json"; then
  echo "transcription failed — is Speaches running? (systemctl status speaches)" >&2
  exit 1
fi
python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["text"].strip())' "$WORK/stt.json" > "$WORK/$NAME.txt"

while true; do
  cat <<EOF

Transcript — must be exactly what you said (words, not punctuation):
------------------------------------------------------------------------
$(cat "$WORK/$NAME.txt")
------------------------------------------------------------------------
EOF
  read -r -p "[O]k, [e]dit, [l]isten again, [d]iscard? " a
  case "${a:-o}" in
    o|O) break ;;
    e|E) "${EDITOR:-nano}" "$WORK/$NAME.txt" ;;
    l|L) ffplay -hide_banner -loglevel error -autoexit -nodisp "$WORK/$NAME.wav" || true ;;
    d|D) echo "discarded"; exit 0 ;;
  esac
done
[ -s "$WORK/$NAME.txt" ] || { echo "empty transcript — not installed" >&2; exit 1; }

install -d -m 0700 "$KEEP_DIR"
install -m 0600 "$WORK/$NAME.wav" "$WORK/$NAME.txt" "$KEEP_DIR/"
OWNER=$(stat -c %U "$(dirname "$VOICES_DIR")" 2>/dev/null || echo root)
sudo install -d -o "$OWNER" -g "$OWNER" -m 0750 "$VOICES_DIR"
sudo install -o "$OWNER" -g "$OWNER" -m 0640 "$WORK/$NAME.wav" "$WORK/$NAME.txt" "$VOICES_DIR/"
echo "installed $VOICES_DIR/$NAME.wav (+ .txt), copy in $KEEP_DIR. Use it with \"voice\": \"$NAME\"."
echo "Test:  curl -s localhost:8880/v1/audio/speech -H 'content-type: application/json' \\"
echo "         -d '{\"input\":\"Hello, this is my voice.\",\"voice\":\"$NAME\"}' -o /tmp/$NAME-test.mp3"
