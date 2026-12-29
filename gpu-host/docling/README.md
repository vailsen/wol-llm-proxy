# docling-serve on the GPU host

PDF reading (text layer, layout, tables, OCR of scans) for PaperlessBrain's
"Hybrid" ingestion profile ([PaperlessBrain](https://github.com/vailsen/paperless-brain)). Runs on the
GPU host's **CPU** — ~1.9 s a page on a Ryzen 9950X3D, with
no fight over the card that Ollama and Basalt take turns on.

```
sudo PROXY_IP=192.168.1.10 ./install-docling.sh   # venv in /opt/docling, models in /var/lib/docling
# add OCR_LANGS="en de fr" for other OCR languages (default: en)
sudo systemctl start docling.service
```

Then, in order:

1. Sudoers on the GPU host (`../sudoers-wol-llm-proxy`, check with `visudo -cf`):
   the proxy may start and stop `docling.service`.
2. The proxy's config (`/etc/wol-llm-proxy/config.yaml`), upstream
   `docling` with a port of its own (see `deploy/config.example.yaml`), and
   restart the proxy.
3. PaperlessBrain's `.env`: `DOCLING_URL=http://192.168.1.10:5001` (the proxy).

The unit answers only localhost and the proxy (`IPAddressAllow`), downloads
nothing at run time (`HF_HUB_OFFLINE=1`; the installer fetches the models with one
conversion per OCR language — set `OCR_LANGS` for others than English) and
unloads its models after 15 min without a request. The proxy's idle logic is
what shuts the host down; a request on the Docling port wakes it like any
inference request, `GET /health` there never does.
