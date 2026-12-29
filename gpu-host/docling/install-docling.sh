#!/usr/bin/env bash
# Install docling-serve (github.com/docling-project/docling-serve) natively on
# the GPU host as a systemd service, reading PDFs on the CPU for
# PaperlessBrain's hybrid ingestion. The proxy forwards its own port to it
# (upstreams.docling.listen_port) and wakes / idles the host as for Ollama.
#
# CPU on purpose: a fast desktop CPU reads ~1.9 s a page; on the card it is 0.7 s but
# holds ~3 GB VRAM, and Ollama and Basalt take turns on the whole card.
#
# Run as root on the GPU host:  sudo PROXY_IP=192.168.1.10 ./install-docling.sh
# Re-run to update (set DOCLING_SERVE_VERSION).
set -euo pipefail

DOCLING_SERVE_VERSION="${DOCLING_SERVE_VERSION:-1.43.*}"
PORT="${PORT:-5001}"
PROXY_IP="${PROXY_IP:?set PROXY_IP to the address of the proxy}"   # the only client
APP=/opt/docling
STATE=/var/lib/docling
SVC_USER=docling

[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
UV_BIN="${UV_BIN:-$(command -v uv || true)}"
[ -x "$UV_BIN" ] || { echo "uv is required; pass UV_BIN=/path/to/uv" >&2; exit 1; }

id "$SVC_USER" >/dev/null 2>&1 || useradd --system --home-dir "$STATE" --shell /usr/bin/nologin "$SVC_USER"
install -d -o "$SVC_USER" -g "$SVC_USER" -m 0750 "$STATE" "$STATE/hf" "$STATE/scratch"
install -d -o "$SVC_USER" -g "$SVC_USER" -m 0755 "$APP" "$STATE/bin"
install -m 0755 "$UV_BIN" "$STATE/bin/uv"
# Run from the service's own directory, with no uv config of whoever calls
# this (a uv.toml in the caller's home is unreadable for the service user).
cd "$STATE"
export UV_NO_CONFIG=1

# Python 3.12 venv owned by the service user; CPU wheels of torch (no CUDA libs).
runuser -u "$SVC_USER" -- env HOME="$STATE" UV_NO_CONFIG=1 UV_PYTHON_INSTALL_DIR="$STATE/python" UV_CACHE_DIR="$STATE/uv-cache" \
  bash -c "'$STATE/bin/uv' python install 3.12 && '$STATE/bin/uv' venv -q --allow-existing --python 3.12 '$APP/.venv' && \
           '$STATE/bin/uv' pip install -q --python '$APP/.venv/bin/python' \
             --extra-index-url https://download.pytorch.org/whl/cpu --index-strategy unsafe-best-match \
             'docling-serve==$DOCLING_SERVE_VERSION' rapidocr onnxruntime"

# The models (layout, tables, picture classifier, RapidOCR per language) are
# fetched now, by one conversion per OCR language: docling keeps them under
# HF_HOME, RapidOCR inside its package. The service itself may not reach the
# internet (IPAddressAllow below), so a language not warmed here fails there.
OCR_LANGS="${OCR_LANGS:-en}"
runuser -u "$SVC_USER" -- env HOME="$STATE" HF_HOME="$STATE/hf" CUDA_VISIBLE_DEVICES= OCR_LANGS="$OCR_LANGS" \
  "$APP/.venv/bin/python" - <<'PY'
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
# /etc/systemd/system/docling.service — docling-serve for PaperlessBrain's
# hybrid ingestion. Started and stopped by wol-llm-proxy over SSH like Ollama.
[Unit]
Description=docling-serve (PDF reading for PaperlessBrain, port $PORT)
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
Environment=CUDA_VISIBLE_DEVICES=
Environment=DOCLING_SERVE_SCRATCH_PATH=$STATE/scratch
Environment=DOCLING_SERVE_ENABLE_UI=false
Environment=DOCLING_SERVE_MAX_SOURCES_PER_REQUEST=1
# Unload the models after 15 min unused: RAM back to the desktop.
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
if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  ufw allow from "$PROXY_IP" to any port "$PORT" proto tcp comment docling
fi
echo "done: systemctl start docling.service   (journalctl -u docling -f)"
echo "then add to /etc/sudoers.d/wol-llm-proxy:"
echo "  youruser ALL=(root) NOPASSWD: /usr/bin/systemctl start docling.service, /usr/bin/systemctl stop docling.service"
