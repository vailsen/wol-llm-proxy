#!/usr/bin/env bash
# Install docling-serve (github.com/docling-project/docling-serve: Docling as a
# server with an HTTP API) on the GPU host as a systemd service. The proxy
# forwards a port of its own to it and wakes the host as for Ollama.
#
# DEVICE=cpu     needs no graphics card and never fights over one with Ollama or
#                Basalt; about 2 s a page on a fast desktop processor.
# DEVICE=nvidia  several times faster, also for scans. Holds about 4 GB of
#                graphics memory while in use and takes about 8 GB of disk.
#
# Run as root on the GPU host:  sudo PROXY_IP=192.168.1.10 ./install-docling.sh
# Re-run to update (set DOCLING_SERVE_VERSION) or to change the device.
# Remove it with its models:    sudo REMOVE=1 PROXY_IP=192.168.1.10 ./install-docling.sh
set -euo pipefail

DOCLING_SERVE_VERSION="${DOCLING_SERVE_VERSION:-1.43.*}"
PORT="${PORT:-5001}"
PROXY_IP="${PROXY_IP:?set PROXY_IP to the address of the proxy}"   # the only client
APP=/opt/docling
STATE=/var/lib/docling
SVC_USER=docling
DEVICE="${DEVICE:-cpu}"

[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }

family=ipv4; case "$PROXY_IP" in *:*) family=ipv6;; esac
rule="rule family=$family source address=$PROXY_IP port port=$PORT protocol=tcp accept"
ufw_on() { command -v ufw >/dev/null && ufw status | grep -q "Status: active"; }
firewalld_on() { command -v firewall-cmd >/dev/null && firewall-cmd -q --state; }

if [ -n "${REMOVE:-}" ]; then
  systemctl disable --now docling.service 2>/dev/null || true
  rm -f /etc/systemd/system/docling.service
  systemctl daemon-reload
  rm -rf "$APP" "$STATE"
  if id "$SVC_USER" >/dev/null 2>&1; then userdel "$SVC_USER"; fi
  if ufw_on; then ufw delete allow from "$PROXY_IP" to any port "$PORT" proto tcp >/dev/null || true; fi
  if firewalld_on; then firewall-cmd -q --permanent --remove-rich-rule="$rule" && firewall-cmd -q --reload; fi
  echo "removed docling-serve, its models and its user"
  exit 0
fi

case "$DEVICE" in
  cpu)
    torch_device=cpu visible='Environment=CUDA_VISIBLE_DEVICES=' ocr=onnxruntime
    index=(--extra-index-url https://download.pytorch.org/whl/cpu --index-strategy unsafe-best-match);;
  nvidia)
    command -v nvidia-smi >/dev/null && nvidia-smi -L | grep -q GPU || { echo "no NVIDIA card found, use DEVICE=cpu" >&2; exit 1; }
    torch_device=cuda visible='' ocr=onnxruntime-gpu index=();;
  *) echo "DEVICE is cpu or nvidia" >&2; exit 1;;
esac
UV_BIN="${UV_BIN:-$(command -v uv || true)}"
[ -x "$UV_BIN" ] || { echo "uv is required; pass UV_BIN=/path/to/uv" >&2; exit 1; }

id "$SVC_USER" >/dev/null 2>&1 || useradd --system --home-dir "$STATE" --shell "$(command -v nologin || echo /bin/false)" "$SVC_USER"
install -d -o "$SVC_USER" -g "$SVC_USER" -m 0750 "$STATE" "$STATE/hf" "$STATE/scratch"
install -d -o "$SVC_USER" -g "$SVC_USER" -m 0755 "$APP" "$STATE/bin"
install -m 0755 "$UV_BIN" "$STATE/bin/uv"
# Run from the service's own directory, with no uv config of whoever calls
# this (a uv.toml in the caller's home is unreadable for the service user).
cd "$STATE"
export UV_NO_CONFIG=1

# A Python 3.12 of its own, owned by the service user. Everything that runs is in
# $APP: SELinux (Fedora) lets a service run programs from /opt, not from /var/lib.
systemctl stop docling.service 2>/dev/null || true
rm -rf "$APP/.venv"   # built anew: the packages for cpu and nvidia must not mix
as_service() {
  runuser -u "$SVC_USER" -- env HOME="$STATE" UV_NO_CONFIG=1 UV_PYTHON_INSTALL_DIR="$APP/python" \
    UV_CACHE_DIR="$STATE/uv-cache" HF_HOME="$STATE/hf" DOCLING_DEVICE="$torch_device" "$@"
}
echo "installing docling-serve for $DEVICE, this downloads $([ "$DEVICE" = cpu ] && echo "about 1 GB" || echo "several GB")"
as_service "$STATE/bin/uv" python install -q 3.12
as_service "$STATE/bin/uv" venv -q --managed-python --python 3.12 "$APP/.venv"
as_service "$STATE/bin/uv" pip install -q --python "$APP/.venv/bin/python" ${index[@]+"${index[@]}"} \
  "docling-serve==$DOCLING_SERVE_VERSION" rapidocr "$ocr"
as_service "$STATE/bin/uv" cache clean -q

# The models (layout, tables, picture classifier, RapidOCR per language) are
# fetched now, by one conversion per OCR language: docling keeps them under
# HF_HOME, RapidOCR inside its package. The service itself may not reach the
# internet (IPAddressAllow below), so a language not warmed here fails there.
OCR_LANGS="${OCR_LANGS:-en}"
echo "downloading the models"
[ "$DEVICE" = nvidia ] || export CUDA_VISIBLE_DEVICES=
as_service env OCR_LANGS="$OCR_LANGS" "$APP/.venv/bin/python" - <<'PY'
import io, os
import pypdfium2 as pdfium
from docling.datamodel.base_models import DocumentStream, InputFormat
from docling.datamodel.pipeline_options import PdfPipelineOptions, RapidOcrOptions
from docling.document_converter import DocumentConverter, PdfFormatOption
pdf = pdfium.PdfDocument.new(); pdf.new_page(595, 842); buf = io.BytesIO(); pdf.save(buf)
for lang in os.environ["OCR_LANGS"].split():
    o = PdfPipelineOptions(do_ocr=True, do_table_structure=True, do_picture_classification=True)
    o.ocr_options = RapidOcrOptions(lang=[lang], force_full_page_ocr=True)
    DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=o)}).convert(
        DocumentStream(name="warm.pdf", stream=io.BytesIO(buf.getvalue())))
    print("models ready for", lang)
PY

install -m 0644 /dev/stdin /etc/systemd/system/docling.service <<UNIT
# docling-serve, started and stopped by wol-llm-proxy. Written by install-docling.sh.
[Unit]
Description=docling-serve (reads documents, $DEVICE, port $PORT)
After=network-online.target
Wants=network-online.target

[Service]
Type=exec
User=$SVC_USER
Group=$SVC_USER
WorkingDirectory=$STATE
Environment=HOME=$STATE
Environment=HF_HOME=$STATE/hf
Environment=HF_HUB_OFFLINE=1
Environment=DOCLING_DEVICE=$torch_device
$visible
Environment=DOCLING_SERVE_SCRATCH_PATH=$STATE/scratch
Environment=DOCLING_SERVE_ENABLE_UI=false
# Unload the models after 15 min unused: memory back to the desktop.
Environment=DOCLING_SERVE_IDLE_UNLOAD_SECONDS=900
Environment=UVICORN_WORKERS=1
ExecStart=$APP/.venv/bin/docling-serve run --host 0.0.0.0 --port $PORT
TimeoutStartSec=300
Restart=on-failure
RestartSec=10
Nice=5

IPAddressDeny=any
IPAddressAllow=localhost $PROXY_IP
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=$STATE
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
if ufw_on; then ufw allow from "$PROXY_IP" to any port "$PORT" proto tcp comment docling >/dev/null; fi
if firewalld_on; then firewall-cmd -q --permanent --add-rich-rule="$rule" && firewall-cmd -q --reload; fi

echo "starting it once to check that it answers"
systemctl start docling.service
ok=
for _ in $(seq 60); do
  if curl -fsS -m 3 -o /dev/null "http://127.0.0.1:$PORT/health" 2>/dev/null; then ok=1; break; fi
  systemctl is-active -q docling.service || break
  sleep 2
done
[ -n "$ok" ] || { echo "docling-serve does not answer:" >&2; journalctl -u docling.service -n 20 --no-pager >&2 || true; exit 1; }
systemctl stop docling.service
echo "done. The proxy starts it with the first request."
echo "If it cannot, run the command under \"Set up access\" in the web UI once more."
