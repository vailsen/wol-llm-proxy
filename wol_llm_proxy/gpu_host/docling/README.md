# docling-serve on the GPU host

Reads PDFs and Office files (text, layout, tables, OCR of scans). This is docling-serve, Docling as a server with its
standard HTTP API, so any program that speaks it can use the proxy's port for it.

The web UI makes the command (Services, "Install on a host"), and another one that removes it again. By hand:

```
sudo PROXY_IP=192.168.1.10 ./install-docling.sh   # program in /opt/docling, models in /var/lib/docling
# DEVICE=nvidia          on the graphics card instead of the processor: several times faster, about 4 GB of its memory
# OCR_LANGS="en de fr"   other OCR languages (default: en)
# REMOVE=1               remove everything again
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
