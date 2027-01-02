#!/usr/bin/env bash
# Install the Qwen3-TTS OpenAI-compatible server (qwen3_tts_server.py) on the
# GPU host as qwen3-tts.service — native (uv + systemd), no Docker.
#
# Run as root from the repo checkout:
#   sudo UV_BIN=$(command -v uv) ./gpu-host/qwen3-tts/install-qwen3-tts.sh
# Options (env): PORT=8880 MODEL=… TTS_LANGUAGE=German TORCH_INDEX=…/cu128 HF_SEED_DIR=<existing HF_HOME>
# Re-run to update (code, venv, unit). Settings live in /etc/qwen3-tts.env and
# are kept; delete that file to get the defaults back.
#
# Remove it with its models (own voices stay): sudo REMOVE=1 ./gpu-host/qwen3-tts/install-qwen3-tts.sh
#
# Requirements: NVIDIA driver with CUDA 12.8+ support (Blackwell / RTX 50xx needs
# the cu128 PyTorch build used here), uv, ~10 GB disk (venv ~6 GB + model ~4.5 GB).
set -euo pipefail

PORT="${PORT:-8880}"
MODEL="${MODEL-Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice}"  # MODEL= (empty): own voices only, half the VRAM
TTS_LANGUAGE="${TTS_LANGUAGE:-Auto}"  # not LANGUAGE: that is the locale variable
# Model for own voices (voice cloning); empty = no own voices.
CLONE_MODEL="${CLONE_MODEL-Qwen/Qwen3-TTS-12Hz-1.7B-Base}"
if [ -f /etc/qwen3-tts.env ]; then   # an update keeps these settings, so it also gets only these models
  kept() { sed -n "s/^$1=//p" /etc/qwen3-tts.env | tail -n 1; }
  if grep -q "^QWEN3_TTS_MODEL=" /etc/qwen3-tts.env; then MODEL="$(kept QWEN3_TTS_MODEL)"; fi
  if grep -q "^QWEN3_TTS_CLONE_MODEL=" /etc/qwen3-tts.env; then CLONE_MODEL="$(kept QWEN3_TTS_CLONE_MODEL)"; fi
  port="$(kept QWEN3_TTS_PORT)"; PORT="${port:-$PORT}"
fi
TORCH_INDEX="${TORCH_INDEX:-https://download.pytorch.org/whl/cu128}"
APP=/opt/qwen3-tts
STATE=/var/lib/qwen3-tts
SVC_USER=qwen3tts
HERE="$(cd "$(dirname "$0")" && pwd)"

[ "$(id -u)" = 0 ] || { echo "run as root (sudo)" >&2; exit 1; }

# PROXY_IP (set by the web UI): the one address that the firewall lets in.
PROXY_IP="${PROXY_IP:-}"
family=ipv4; case "$PROXY_IP" in *:*) family=ipv6;; esac
rule="rule family=$family source address=$PROXY_IP port port=$PORT protocol=tcp accept"
ufw_on() { [ -n "$PROXY_IP" ] && command -v ufw >/dev/null && ufw status | grep -q "Status: active"; }
firewalld_on() { [ -n "$PROXY_IP" ] && command -v firewall-cmd >/dev/null && firewall-cmd -q --state; }

if [ -n "${REMOVE:-}" ]; then
  systemctl disable --now qwen3-tts.service 2>/dev/null || true
  rm -f /etc/systemd/system/qwen3-tts.service /etc/qwen3-tts.env
  systemctl daemon-reload
  rm -rf "$APP"
  if [ -n "$(ls -A "$STATE/voices" 2>/dev/null)" ]; then
    find "$STATE" -mindepth 1 -maxdepth 1 ! -name voices -exec rm -rf {} +
    chown -R root:root "$STATE"
    echo "your own voices stay in $STATE/voices"
  else
    rm -rf "$STATE"
  fi
  if id "$SVC_USER" >/dev/null 2>&1; then userdel "$SVC_USER"; fi
  if ufw_on; then ufw delete allow from "$PROXY_IP" to any port "$PORT" proto tcp >/dev/null || true; fi
  if firewalld_on; then firewall-cmd -q --permanent --remove-rich-rule="$rule" && firewall-cmd -q --reload; fi
  echo "removed Qwen3-TTS, its models and its user"
  exit 0
fi
UV_BIN="${UV_BIN:-$(command -v uv || true)}"
[ -x "$UV_BIN" ] || { echo "uv is required; pass UV_BIN=/path/to/uv (https://docs.astral.sh/uv/)" >&2; exit 1; }
command -v curl >/dev/null || { echo "curl is missing, install it first" >&2; exit 1; }
command -v nvidia-smi >/dev/null && nvidia-smi -L 2>/dev/null | grep -q GPU ||
  { echo "no NVIDIA card with a working driver found (nvidia-smi)" >&2; exit 1; }
command -v sox >/dev/null || echo "note: the 'sox' binary is not installed (qwen-tts warns about it; synthesis works without it)"

id "$SVC_USER" >/dev/null 2>&1 || useradd --system --home-dir "$STATE" --shell "$(command -v nologin || echo /bin/false)" "$SVC_USER"
for g in video render; do getent group "$g" >/dev/null && usermod -aG "$g" "$SVC_USER"; done
install -d -o "$SVC_USER" -g "$SVC_USER" -m 0750 "$STATE" "$STATE/hf" "$STATE/bin" "$STATE/voices"
install -d -o root -g root -m 0755 "$APP"
chown -R "$SVC_USER:$SVC_USER" "$STATE/voices"   # voices kept from an earlier installation
install -m 0755 "$UV_BIN" "$STATE/bin/uv"
install -m 0644 "$HERE/qwen3_tts_server.py" "$APP/qwen3_tts_server.py"

cd "$STATE"   # uv looks for its settings in the current folder, which the service user may not be allowed to read
UVENV=(env HOME="$STATE" UV_PYTHON_INSTALL_DIR="$APP/python" UV_NO_CONFIG=1 UV_CACHE_DIR="$STATE/uv-cache"
       UV_HTTP_TIMEOUT=900 UV_HTTP_RETRIES=5)
chown "$SVC_USER:$SVC_USER" "$APP"
runuser -u "$SVC_USER" -- "${UVENV[@]}" "$STATE/bin/uv" python install 3.12
echo "installing PyTorch and Qwen3-TTS (about 4 GB to download, this takes a while) ..."
[ -d "$APP/venv" ] || runuser -u "$SVC_USER" -- "${UVENV[@]}" "$STATE/bin/uv" venv -q -p 3.12 "$APP/venv"
runuser -u "$SVC_USER" -- "${UVENV[@]}" "$STATE/bin/uv" pip install -q -p "$APP/venv/bin/python" \
  torch torchaudio --index-url "$TORCH_INDEX"
runuser -u "$SVC_USER" -- "${UVENV[@]}" "$STATE/bin/uv" pip install -q -p "$APP/venv/bin/python" \
  qwen-tts fastapi "uvicorn[standard]" soundfile lameenc numpy "numba>=0.68"
# Without the lower bound a numpy newer than numba knows brings an old numba that
# does not load. Only own voices need it, so look now instead of at the first one.
runuser -u "$SVC_USER" -- "${UVENV[@]}" "$APP/venv/bin/python" -c "import numba, librosa.core.spectrum"

runuser -u "$SVC_USER" -- "${UVENV[@]}" "$STATE/bin/uv" cache clean -q   # several GB, not needed any more

echo "getting the models (up to 9 GB) ..."
# Optional: seed the HF cache from an existing download (HF_SEED_DIR=<dir with hub/>).
if [ -n "${HF_SEED_DIR:-}" ] && [ -d "$HF_SEED_DIR/hub" ]; then
  cp -a --no-preserve=ownership "$HF_SEED_DIR/hub" "$STATE/hf/" && chown -R "$SVC_USER:$SVC_USER" "$STATE/hf"
fi
# Model into the HF cache now, so the first service start does not download 4.5 GB.
# The unit runs with HF_HUB_OFFLINE=1, so the clone model must be here too.
for m in ${MODEL:+"$MODEL"} ${CLONE_MODEL:+"$CLONE_MODEL"}; do
  runuser -u "$SVC_USER" -- env HOME="$STATE" HF_HOME="$STATE/hf" HF_HUB_DOWNLOAD_TIMEOUT=120 \
    "$APP/venv/bin/python" -c "from huggingface_hub import snapshot_download as d; print(d('$m'))"
done

if [ ! -f /etc/qwen3-tts.env ]; then
  install -m 0644 /dev/stdin /etc/qwen3-tts.env <<EOF
# Qwen3-TTS server settings (see qwen3_tts_server.py for all of them)
QWEN3_TTS_MODEL=$MODEL
QWEN3_TTS_PORT=$PORT
QWEN3_TTS_DEFAULT_VOICE=Ryan
# Fixed language is faster and steadier than "Auto" (which detects per request).
# Clients can still send "language" per request.
QWEN3_TTS_DEFAULT_LANGUAGE=$TTS_LANGUAGE
QWEN3_TTS_DEFAULT_INSTRUCT=
QWEN3_TTS_ATTN=sdpa
# Own voices: <name>.wav + <name>.txt here (record-voice.sh), model loaded on first use.
QWEN3_TTS_CLONE_MODEL=$CLONE_MODEL
QWEN3_TTS_VOICES_DIR=$STATE/voices
# xvector = speaker embedding only (steady voice); icl = also recording + transcript
# (closer imitation, but the voice can drift between calls).
QWEN3_TTS_CLONE_MODE=xvector
EOF
fi

install -m 0644 /dev/stdin /etc/systemd/system/qwen3-tts.service <<EOF
[Unit]
Description=Qwen3-TTS (OpenAI-compatible /v1/audio/speech)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$SVC_USER
Group=$SVC_USER
WorkingDirectory=$APP
Environment=HOME=$STATE
Environment=HF_HOME=$STATE/hf
Environment=HF_HUB_OFFLINE=1
EnvironmentFile=/etc/qwen3-tts.env
ExecStart=$APP/venv/bin/python $APP/qwen3_tts_server.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

if ufw_on; then ufw allow from "$PROXY_IP" to any port "$PORT" proto tcp >/dev/null; fi
if firewalld_on; then firewall-cmd -q --permanent --add-rich-rule="$rule" && firewall-cmd -q --reload; fi
systemctl daemon-reload
# Not enabled at boot: wol-llm-proxy starts it on demand and stops it when idle
# to free the VRAM. Enable it yourself for standalone use.
systemctl restart qwen3-tts.service

echo "waiting for qwen3-tts on :$PORT (model load + warm-up) ..."
for _ in $(seq 1 90); do
  curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1 && break
  systemctl is-active -q qwen3-tts.service || break
  case "$(curl -s "http://127.0.0.1:$PORT/health")" in *'"error"'*) break;; esac
  sleep 2
done
curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null || { journalctl -u qwen3-tts -n 40 --no-pager; exit 1; }

# Self-test: a real synthesis on the GPU.
mp3="$(mktemp --suffix=.mp3)"
trap 'rm -f "$mp3"' EXIT
code=$(curl -s -o "$mp3" -w '%{http_code}' -m 120 "http://127.0.0.1:$PORT/v1/audio/speech" \
  -H 'content-type: application/json' \
  -d '{"model":"qwen3-tts","input":"Hello! The speech output works.","language":"English"}')
size=$(stat -c %s "$mp3" 2>/dev/null || echo 0)
if [ "$code" = 200 ] && [ "$size" -gt 1000 ]; then
  echo "self-test OK: HTTP 200, $size bytes mp3"
else
  echo "self-test FAILED: HTTP $code, $size bytes" >&2; journalctl -u qwen3-tts -n 40 --no-pager; exit 1
fi
# It holds several GB of graphics memory. Leave it running only for standalone use.
if ! systemctl is-enabled -q qwen3-tts.service; then
  systemctl stop qwen3-tts.service
  echo "done. The proxy starts it with the first request."
fi
