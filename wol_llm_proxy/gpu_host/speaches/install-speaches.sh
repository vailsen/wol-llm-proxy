#!/usr/bin/env bash
# Install Speaches (OpenAI-compatible Whisper STT/TTS) natively on the GPU host
# as a systemd service — no Docker, no NVIDIA container toolkit needed: the
# CUDA libs (cuBLAS/cuDNN) come as pip wheels inside the venv.
#
# Run as root on the GPU host:  sudo ./install-speaches.sh
# Re-run to update (set SPEACHES_REF to a newer tag).
# Remove it with its models:  sudo REMOVE=1 ./install-speaches.sh
set -euo pipefail

SPEACHES_REF="${SPEACHES_REF:-v0.8.3}"
STT_MODEL="${STT_MODEL:-deepdml/faster-whisper-large-v3-turbo-ct2}"
PORT="${PORT:-8000}"
APP=/opt/speaches
STATE=/var/lib/speaches
SVC_USER=speaches

[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }

# PROXY_IP (set by the web UI): the one address that the firewall lets in.
PROXY_IP="${PROXY_IP:-}"
family=ipv4; case "$PROXY_IP" in *:*) family=ipv6;; esac
rule="rule family=$family source address=$PROXY_IP port port=$PORT protocol=tcp accept"
ufw_on() { [ -n "$PROXY_IP" ] && command -v ufw >/dev/null && ufw status | grep -q "Status: active"; }
firewalld_on() { [ -n "$PROXY_IP" ] && command -v firewall-cmd >/dev/null && firewall-cmd -q --state; }

if [ -n "${REMOVE:-}" ]; then
  systemctl disable --now speaches.service 2>/dev/null || true
  rm -f /etc/systemd/system/speaches.service
  systemctl daemon-reload
  rm -rf "$APP" "$STATE"
  if id "$SVC_USER" >/dev/null 2>&1; then userdel "$SVC_USER"; fi
  if ufw_on; then ufw delete allow from "$PROXY_IP" to any port "$PORT" proto tcp >/dev/null || true; fi
  if firewalld_on; then firewall-cmd -q --permanent --remove-rich-rule="$rule" && firewall-cmd -q --reload; fi
  echo "removed Speaches, its models and its user"
  exit 0
fi
UV_BIN="${UV_BIN:-$(command -v uv || true)}"
[ -x "$UV_BIN" ] || { echo "uv is required; pass UV_BIN=/path/to/uv (https://docs.astral.sh/uv/)" >&2; exit 1; }
for c in git curl python3; do command -v "$c" >/dev/null || { echo "$c is missing, install it first" >&2; exit 1; }; done
command -v nvidia-smi >/dev/null && nvidia-smi -L 2>/dev/null | grep -q GPU ||
  { echo "no NVIDIA card with a working driver found (nvidia-smi)" >&2; exit 1; }

id "$SVC_USER" >/dev/null 2>&1 || useradd --system --home-dir "$STATE" --shell "$(command -v nologin || echo /bin/false)" "$SVC_USER"
# GPU device access (nvidia device nodes are usually 0666; video/render cover the rest)
for g in video render; do getent group "$g" >/dev/null && usermod -aG "$g" "$SVC_USER"; done
install -d -o "$SVC_USER" -g "$SVC_USER" -m 0750 "$STATE" "$STATE/hf"
install -d -o "$SVC_USER" -g "$SVC_USER" -m 0755 "$APP"
install -d -o "$SVC_USER" -g "$SVC_USER" -m 0755 "$STATE/bin"
install -m 0755 "$UV_BIN" "$STATE/bin/uv"   # the service user cannot read a uv under someone's \$HOME

export UV_NO_CONFIG=1
cd "$STATE"   # uv looks for its settings in the current folder, which the service user may not be allowed to read
if [ -d "$APP/.git" ]; then
  runuser -u "$SVC_USER" -- git -C "$APP" fetch --tags -q
else
  runuser -u "$SVC_USER" -- git clone -q https://github.com/speaches-ai/speaches.git "$APP"
fi
runuser -u "$SVC_USER" -- git -C "$APP" -c advice.detachedHead=false checkout -q "$SPEACHES_REF"

echo "installing Speaches $SPEACHES_REF (about 1 GB) ..."
# Python 3.12 (pinned by the project), in $APP: SELinux (Fedora) lets a service
# run programs from /opt, not from /var/lib.
runuser -u "$SVC_USER" -- env HOME="$STATE" UV_PYTHON_INSTALL_DIR="$APP/python" UV_CACHE_DIR="$STATE/uv-cache" \
  bash -c "cd '$APP' && '$STATE/bin/uv' python install 3.12 && '$STATE/bin/uv' sync -q --frozen --no-dev --python 3.12"

echo "installing the CUDA libraries (about 1.5 GB to download, this takes a while) ..."
# Speaches' lockfile has no CUDA runtime wheels (its Docker image gets them from
# the CUDA base image). Without cuBLAS 12 / cuDNN 9 the first GPU transcription
# aborts the process: "Unable to load any of {libcudnn_ops.so.9...}". Install
# them into the venv; they are found via LD_LIBRARY_PATH below.
runuser -u "$SVC_USER" -- env HOME="$STATE" UV_CACHE_DIR="$STATE/uv-cache" \
  "$STATE/bin/uv" pip install -q --python "$APP/.venv/bin/python" nvidia-cublas-cu12 "nvidia-cudnn-cu12==9.*"

# ctranslate2 4.5.0's wheel marks its .so as needing an executable stack; glibc
# >= 2.41 refuses to load that ("cannot enable executable stack ... Invalid
# argument"). The flag is spurious — clear it.
find "$APP/.venv" -path '*/ctranslate2.libs/*.so*' -type f | while read -r so; do
  runuser -u "$SVC_USER" -- env HOME="$STATE" UV_CACHE_DIR="$STATE/uv-cache" \
    "$STATE/bin/uv" tool run --from patchelf patchelf --clear-execstack "$so"
done

runuser -u "$SVC_USER" -- env HOME="$STATE" UV_CACHE_DIR="$STATE/uv-cache" "$STATE/bin/uv" cache clean -q   # several GB, not needed any more

# The pip-installed CUDA libs live inside the venv and are not on the loader path.
LIBDIRS="$(find "$APP/.venv" -maxdepth 7 -path '*/nvidia/*/lib' -type d | sort | paste -sd: -)"
[ -n "$LIBDIRS" ] || { echo "no nvidia/*/lib dirs in the venv — CUDA wheels missing" >&2; exit 1; }

install -m 0644 /dev/stdin /etc/systemd/system/speaches.service <<EOF
[Unit]
Description=Speaches (OpenAI-compatible Whisper STT/TTS)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$SVC_USER
Group=$SVC_USER
WorkingDirectory=$APP
Environment=HOME=$STATE
Environment=HF_HUB_CACHE=$STATE/hf
Environment=LD_LIBRARY_PATH=$LIBDIRS
Environment=WHISPER__INFERENCE_DEVICE=cuda
Environment=WHISPER__COMPUTE_TYPE=float16
# Unload the STT model after 10 min unused (frees VRAM for Ollama); reload takes seconds.
Environment=STT_MODEL_TTL=600
Environment=LOG_LEVEL=info
Environment=ENABLE_UI=false
ExecStart=$APP/.venv/bin/uvicorn --factory --host 0.0.0.0 --port $PORT speaches.main:create_app
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

if ufw_on; then ufw allow from "$PROXY_IP" to any port "$PORT" proto tcp >/dev/null; fi
if firewalld_on; then firewall-cmd -q --permanent --add-rich-rule="$rule" && firewall-cmd -q --reload; fi
systemctl daemon-reload
systemctl enable speaches.service
systemctl restart speaches.service   # a running instance must pick up the new unit/env

echo "waiting for speaches on :$PORT ..."
for _ in $(seq 1 60); do
  curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1 && break
  sleep 2
done
curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null || { journalctl -u speaches -n 50 --no-pager; exit 1; }

echo "downloading $STT_MODEL ..."
curl -fsS -X POST "http://127.0.0.1:$PORT/v1/models/$STT_MODEL" && echo
curl -fsS "http://127.0.0.1:$PORT/v1/models" | head -c 300; echo

# Self-test: a real GPU transcription (the CUDA libs only load on first use).
tone="$(mktemp --suffix=.wav)"
trap 'rm -f "$tone"' EXIT
python3 - "$tone" <<'PY'
import math, struct, sys, wave
with wave.open(sys.argv[1], "wb") as w:
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
    w.writeframes(b"".join(struct.pack("<h", int(8000*math.sin(2*math.pi*440*i/16000))) for i in range(16000)))
PY
if curl -fsS -m 120 -F file=@"$tone" -F "model=$STT_MODEL" \
     "http://127.0.0.1:$PORT/v1/audio/transcriptions" >/dev/null && systemctl is-active -q speaches; then
  echo "self-test: GPU transcription OK"
else
  echo "self-test FAILED" >&2; journalctl -u speaches -n 30 --no-pager; exit 1
fi
echo "done. Test: curl -F file=@sample.wav -F model=$STT_MODEL http://127.0.0.1:$PORT/v1/audio/transcriptions"
