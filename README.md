# wol-llm-proxy

**Let your GPU PC sleep, and still use it as an always-on AI server.**

A small proxy for homelabs. It runs on a machine that is always on (a Raspberry Pi,
a NAS, a container) and offers one Ollama/OpenAI-compatible address, port **11434**.
Behind it, the PC with the GPU may sleep.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/overview-dark.png">
  <img src="docs/images/overview-light.png" alt="The web UI: one PC is up and answering a request, another one is asleep and wakes on the next request">
</picture>

- A request arrives and the PC is off: the proxy wakes it (Wake-on-LAN), holds the
  request until the model server answers, and streams the reply through.
- Listing models or checking status never wakes the PC. Those answers come from a cache.
- After an idle time the PC is shut down again, but **only if the proxy woke it**. A PC
  that you switched on yourself, or that someone is sitting at, stays on.
- Optional: several GPU PCs, and several services on each (speech, document reading, a
  second inference engine), started when needed and stopped when idle.
- A web UI for everything: hosts, services, models, API keys, a log of who used what
  (never the conversations), load and speed.

Made for [PaperlessBrain](https://github.com/vailsen/paperless-brain), which shows
the asleep / waking / up state in its dashboard. Works with any client that can talk
to Ollama or an OpenAI-compatible server, for example Open WebUI.

Coming from version 0.1? Read [the upgrade guide](docs/UPGRADE.md).

> A personal homelab project, shared as-is. **Keep it inside your own network**: like
> Ollama itself, the inference endpoint has no login until you require API keys, and
> nothing here is encrypted.

## What you need

| | |
|---|---|
| The proxy machine | always on, Linux with Docker (or with systemd and Python 3.11+), in the **same network segment** as the GPU PC (the wake packet is a broadcast) |
| The GPU PC | Linux with systemd and an SSH server, wired network, Wake-on-LAN, a model server such as [Ollama](https://ollama.com/) |

The examples use `192.168.1.10` for the proxy and `192.168.1.20` for the GPU PC.

## Setup with Docker and web UI

On a Linux machine that is always on (not the GPU PC itself):

```bash
mkdir wol-llm-proxy && cd wol-llm-proxy
base=https://raw.githubusercontent.com/vailsen/wol-llm-proxy/main
curl -fsSO $base/compose.yaml -O $base/deploy/docker-update.sh
curl -fsS $base/.env.example -o .env && chmod +x docker-update.sh
docker compose run --rm wol-llm-proxy hash-password   # put the printed line into .env
docker compose up -d
```

Open `http://<this machine>:8484`, log in and add your GPU PC while it is switched on: the
proxy finds its services. **Set up access** gives you one command to run on the GPU PC, so
that the proxy may shut it down; **Services** has such commands for speech and documents too.
**Connect** shows the address for your programs and makes their API keys.

To update: `docker compose pull && docker compose up -d`. Or let it update itself, as root with
`./docker-update.sh --enable`: it checks every 5 minutes, waits until no request is running, and
goes back to the previous image if the new one does not answer. `WOL_IMAGE_TAG` in `.env` chooses
between releases (`latest`) and every merge to `main` (`dev`).

Everything worth a backup is this folder and the volume `wol-llm-proxy`: config, SSH key, API
keys and history. Every power decision is in `docker compose logs`, with its reason.

Moving an older installation into Docker: see [the upgrade guide](docs/UPGRADE.md#moving-to-docker).
The first section below, on the GPU PC, applies to Docker as well.

## Setup without Docker

### 1. Prepare the GPU PC

- BIOS: enable "Wake on LAN/PCIe", disable "ErP" and deep sleep.
- Give it a fixed IP address and note the MAC address of its wired card (`ip link`).
- Ollama must listen on the network. Run `sudo systemctl edit ollama` and add:

  ```ini
  [Service]
  Environment=OLLAMA_HOST=0.0.0.0
  ```

  Then `sudo systemctl restart ollama`.

### 2. Install the proxy

On the proxy machine, as root:

```bash
apt install git python3 python3-venv openssh-client curl   # Debian/Ubuntu
git clone https://github.com/vailsen/wol-llm-proxy.git
cd wol-llm-proxy
./deploy/install.sh
```

It prints an SSH public key; you need it in step 4. On Proxmox, `deploy/create-lxc.sh`
creates a small container for the proxy first (see the top of the file).

### 3. Edit the config

`/etc/wol-llm-proxy/config.yaml`: set `host.address`, `mac`, `broadcast` and `ssh_user`
(your normal user on the GPU PC), and `base_url` of the `ollama` upstream. Everything
else can stay. The token for the power endpoints was generated for you.

### 4. Let the proxy shut the PC down

On the GPU PC, with the key from step 2:

```bash
git clone https://github.com/vailsen/wol-llm-proxy.git && cd wol-llm-proxy
sudo PROXY_IP=192.168.1.10 PROXY_PUBKEY="ssh-ed25519 AAAA... wol-llm-proxy@proxy" ./gpu-host/setup-gpu-host.sh
```

This adds the key (accepted from the proxy's address only), allows your user to run
`shutdown` and to start and stop the listed services without a password, and makes
Wake-on-LAN permanent (NetworkManager). Read the script first; each step can be skipped.

### 5. Start and test

On the proxy machine (replace `youruser`):

```bash
runuser -u wol-llm-proxy -- ssh -i /var/lib/wol-llm-proxy/.ssh/id_ed25519 \
  -o StrictHostKeyChecking=accept-new youruser@192.168.1.20 true && echo "SSH ok"
systemctl start wol-llm-proxy
curl http://127.0.0.1:11434/api/tags       # your models, and fills the cache
curl http://127.0.0.1:11434/proxy/status   # "host": "up"
```

Now switch the PC off and send a chat request to `http://192.168.1.10:11434`. The PC
starts, and the answer arrives. `journalctl -u wol-llm-proxy` shows every power
decision with its reason.

In your clients, replace the address of the GPU PC with the address of the proxy.

### 6. Web UI (optional)

It is off until it has a login. As root on the proxy machine:

```bash
( umask 077; { echo WOL_ADMIN_USER=admin
  /opt/wol-llm-proxy/venv/bin/wol-llm-proxy hash-password; } > /etc/wol-llm-proxy/admin.env )
systemctl restart wol-llm-proxy
```

Then open `http://192.168.1.10:8484`.

### Updating

`git pull && ./deploy/install.sh` in your clone keeps your config. Or let the proxy
follow `main` by itself:

```bash
./deploy/auto-update.sh --enable     # checks every 5 minutes; --disable stops it
```

It waits until no request is running, and goes back to the previous commit if the new
one does not answer. Log: `journalctl -u wol-llm-proxy-update`.

### If it does not wake up

- Does `ethtool <interface>` on the GPU PC show `Wake-on: g`?
- Is the proxy in the same network segment, and is `broadcast` right (usually `x.x.x.255`)?
- Some boards only wake from a clean shutdown, not after the power was cut.

## Routing

| Path | Upstream | Wakes? | Activity? |
|---|---|---|---|
| `/api/chat`, `/api/generate`, `/api/embed(dings)`, `/v1/chat/completions`, `/v1/completions`, `/v1/embeddings` | Ollama | yes | yes |
| `/api/pull`, `/api/delete`, `/api/create`, `/api/copy`, `/api/push` | refused, unless `allow_model_management: true`; the web UI can do it | – | – |
| any other path | Ollama (`default_upstream`) | yes | yes |
| `/v1/chat/completions`, `/v1/messages`, `/v1/responses` with a `basalt-*` model | Basalt (second engine, takes turns with Ollama) | yes | yes |
| `/v1/audio/transcriptions`, `/v1/audio/translations` | Speaches | yes | yes |
| `/v1/audio/speech` | `model` matches `qwen3-tts*` → TTS wrapper, otherwise Speaches | yes | yes |
| `/api/version`, `/api/tags`, `/api/show`, `/v1/models` | upstream when awake, cache when asleep | no | no |
| `/api/ps` | Ollama when awake, otherwise `{"models": []}` | no | no |
| `/proxy/status` | proxy | no | no |
| `/proxy/wake`, `/proxy/shutdown`, `/proxy/timer`, `/proxy/hold/{name}`, `/proxy/events` | proxy, bearer token | – | – |

Routes per upstream live in the config (`routes`, `model_match`). `/v1/models` is the union of all enabled upstreams, each model marked the way llama.cpp's router marks them: `"status": {"value": "loaded" | "unloaded"}`, and `"asleep": true` for a loaded model whose engine freed its VRAM (kept in RAM). Ollama's models come from its `/api/ps`; an engine without such a listing (Basalt) from what the proxy last sent it — dropped when the proxy frees its VRAM, its unit stops or the host boots; `idle_sleep_s` (Basalt's own `idle-sleep`) marks it asleep after that long unused. A client needs only the standard model list to know what is in memory.

## More services on the same PC (optional)

In the web UI, **Services → Install on a host** gives you one command per service to run on
the GPU PC. Without it, each is an upstream in the config, off by default, and the installers
are in `gpu-host/`.

| | |
|---|---|
| [Speaches](https://github.com/speaches-ai/speaches) | speech to text, `gpu-host/speaches/` |
| Qwen3-TTS | text to speech, [gpu-host/qwen3-tts](gpu-host/qwen3-tts/README.md) |
| [docling-serve](https://github.com/docling-project/docling-serve) | document reading for PaperlessBrain, [gpu-host/docling](gpu-host/docling/README.md) |
| [Basalt](https://github.com/jesdga95/basalt) | a second inference engine, [gpu-host/basalt](gpu-host/basalt/README.md) |
| [Strata](https://github.com/Niko1221/Strata) | one large model, **experimental**: never run with a model so far, [gpu-host/strata](gpu-host/strata/README.md) |
| Helper | load and graphics memory for the web UI, models of Basalt and Strata, keeps the PC on while it is in use, [gpu-host/helper](gpu-host/helper/README.md) |

- **Two engines, one card.** Ollama and Basalt both want the whole GPU, so they take
  turns (`exclusive_with`). The proxy waits until the other one has finished, frees its
  memory and then forwards the request. An answer is never cut off. Models are told apart by name
  (`model_match: ["basalt-*"]`).
- **A port of its own.** A service with its own paths, such as docling-serve, gets a
  `listen_port` on the proxy. Its `quiet_paths` (health checks) never wake the PC.
- **Idle services.** `idle_stop_minutes` stops one service to free its memory while the PC stays on.
- **Warm-up.** `warm_on_request` loads the chat model and the voice while a
  voice message is still being transcribed.

## Headers (optional for clients — a plain Ollama ignores them)

- `X-Idle-Profile: background` — a wake by such a request sleeps again after `background_idle_minutes` (5). One normal request returns the host to `idle_shutdown_minutes` (30).
- `X-No-Wake: 1` — if the host is asleep, answer `503` immediately instead of waking it.

## Proxy endpoints

- `GET /proxy/status` (`?services=false` skips the health checks, which cost up to 2 s when a service is stopped) → `{"host": "asleep|waking|up|shutting_down", "woken_by_proxy", "last_activity", "idle_profile", "idle_minutes", "inflight", "gpu_holder", "services": {"ollama": "up|down|disabled", …}, "last_error", "last_shutdown_reason", "shutdown_retry_at", "shutdown_at", "holds"}`
- `POST /proxy/wake` (Bearer token) → wake; without a body it counts as woken by the proxy if the host was off. `{"mode": "manual"}`: no idle shutdown; `"hours": 5` sets the timer; `"wait": false` answers `202` at once.
- `POST /proxy/shutdown` (Bearer token) → manual shutdown with the same logind safeguard (`409` if someone is at the seat). A locked session is nobody at the seat. `{"force": true}` skips the check. Without `?host=` it reaches every host that allows it (`remote_shutdown`, on by default; "Programs may shut it down" in the web UI).
- `PUT /proxy/timer` `{"hours": 2}` or `{"extend_hours": 1}`, `DELETE /proxy/timer` → shutdown timer (at most 48 h). It skips the seat check; a request in flight, a hold or a busy host postpones it. It is void once the host has been off for 5 minutes.
- `PUT /proxy/hold/{name}` `{"hours": 12, "why": "…"}`, `DELETE /proxy/hold/{name}` → no idle shutdown and no timer while a hold is active (at most 24 h).
- `GET /proxy/events` → power log, newest first: `at`, `action`, `by`, `why`. Bodies of the calls above take `"by"`.
- `host.agent_url` + `host.agent_token` (optional): before an automatic shutdown the proxy asks a small service of your own on the host (`GET /busy`), so that a desktop stream or a long job can keep the host on.

Errors: a wake timeout or an unavailable service returns `503` with `Retry-After: 30` and `{"error": "…"}`.

## Power rules (summary)

- `wol_active` only when the proxy sent the packet **and** the host did not answer before.
- State persists in `/var/lib/wol-llm-proxy/state.json` (file lock + atomic replace) — a restart keeps the wake.
- No shutdown while any request is in flight (long streams, pulls).
- Shutdown runs over SSH (`BatchMode=yes`, `ConnectTimeout=5`, 15 s) with a logind check first: an active, non-idle seat session → exit 75 → host left on, `wol_active=false`.
- 180 s after an accepted shutdown: still answering → someone switched it on → left on, never retried.
- Failed shutdown → retry after 300 s, error kept in the state.
- Watchdog runs every 60 s and survives failed checks. `journalctl -u wol-llm-proxy` shows each decision with its reason (Docker: `docker compose logs`).

## Development

```bash
uv venv -p 3.11 .venv && uv pip install -p .venv -e '.[test]'
.venv/bin/pytest -q tests
.venv/bin/python -m wol_llm_proxy --config deploy/config.example.yaml
cd ui && npm install && npx vite build      # the web UI; the built files are in the repo
```

A merge to `main` publishes the image `:dev`, a tag `v1.2.3` publishes `:latest` and a release.

`deploy/deploy.sh root@<proxy>` pushes a working copy to the proxy machine.
`deploy/acceptance.sh` tests a real wake and shutdown.

## License

[MIT](LICENSE)
