# Basalt on the GPU host

[Basalt](https://github.com/jesdga95/basalt) (MIT, Blackwell only) behind wol-llm-proxy, port 8090.

## Install

1. Package (AUR `basalt-inference-git`, pinned to a release tag rather than `main`):
   ```sh
   paru -G basalt-inference-git && cd basalt-inference-git
   sed -i 's|#branch=main|#tag=v0.7.3|' PKGBUILD
   BASALT_JOBS=16 makepkg -si
   ```
2. Service, config and API key: `sudo MODELS_DIR=/srv/basalt-models LAN=192.168.1.0/24 ./install-basalt.sh` (keeps an existing config and key).
3. sudoers: `../sudoers-wol-llm-proxy` → `/etc/sudoers.d/wol-llm-proxy` (`visudo -cf` first).
4. A pack: `HF_HUB_DISABLE_XET=1 uvx --from huggingface_hub hf download jesdga/<repo> <file>.basalt --local-dir /srv/basalt-models`
   (if Xet downloads stall, plain HTTP works), then an entry in `/etc/basalt/basalt_config.json`
   with an alias starting `basalt-`.
5. Proxy: `upstreams.basalt.enabled: true` and `api_key` = `/etc/basalt/api-key`.

## What the unit does

- Runs as your user (`SVC_USER`), API on `0.0.0.0:8090` **with a key** (`--api-key-file`).
- A firewall on the host must let the LAN reach 8090 (the installer adds the ufw rule when ufw is active). Without it the proxy starts the service, sees it unhealthy and answers 503 after the start timeout.
- `IPAddressAllow=localhost <your LAN>`, `IPAddressDeny=any`: the LAN reaches it, it reaches
  nothing on the internet (it downloads nothing at run time). Tailscale clients are not let in.
- `"lazy": true`: nothing is loaded until the first request, so enabling it at boot costs nothing.
- `idle-sleep` frees the VRAM after 5 min idle (experts stay in RAM, wakes in seconds);
  `idle-unload` frees the RAM too after 30 min. The server itself stays up and keeps answering
  status and model-list requests. Coming from an older setup: add `"idle-unload": 1800` to each
  model in `/etc/basalt/basalt_config.json` and remove `idle_stop_minutes` from the proxy's config.
- `min-free-vram-mib`: a request that reaches Basalt directly while Ollama holds the card gets a
  503 instead of a model squeezed half into RAM.

## RAM

Example: a host with 60 GB RAM and a 32 GB card. A pack has to fit VRAM (32 GB) + RAM with room for the OS:
Qwen4-35B-A3B NVFP4 (34 GB) is easy; Qwen3.8-Flash-Next fits only as UD-IQ1_S/IQ1_M/IQ2_XS
(70–80 GB), and `idle-sleep` needs the RAM copy plus 8 GB to spare. 128 GB would allow
UD-IQ4_XS / UD-Q4_K_XL (98–115 GB).
