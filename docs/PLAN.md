# wol-llm-proxy v1: multi-host, Docker, web UI

The repo is public: no private IPs, names or keys in here.
All work happens on a branch. `main` stays as it is until the end, because auto-update installs whatever lands there.

## Fixed decisions
- Every host and service is optional: only Ollama, only Basalt or only Strata must work. A MAC address is needed only for wake.
- The same model on several hosts: use the awake host first, then your priority order. No splitting of one model across hosts.
- Linux hosts get everything. Windows hosts get proxying and wake only, marked experimental.
- Wake, shutdown and service control on Linux stay on SSH. Model files and metrics go through a new optional host helper.

## Progress
- Done: steps 1 to 5, and step 6 for access/wake-up, Speaches, Qwen3-TTS, docling and Basalt.
- The access installer was tried in containers of Debian 13, Ubuntu 24.04, Fedora and Arch (key and sudo rule, not Wake-on-LAN).
- Host helper (step 7): load, graphics memory per service, busy; the web UI makes its token and it connects itself. If allowed, it manages the models of Basalt (download, set up, context size, delete) and which model Strata runs.
- docling-serve: processor or NVIDIA card, can be removed by a command. Installed, used and removed in containers of Debian 13 and Fedora (processor only).
- Overview: what each service is doing, "Free GPU". Graphs and log by API key. `POST /proxy/shutdown` reaches every host that allows it.
- Strata: installer and choice of the model, marked experimental. Tried in a Fedora container up to the download of the engine; no model has run with it.
- Speaches and Qwen3-TTS: installers tried in containers with a real card (Speaches on Debian 13, Ubuntu 24.04 and Fedora, Qwen3-TTS on the same three), also over an older installation and with an own voice; they set the firewall and can be removed.
- Both installers also ran on the maintainer's host. Basalt is only tried there.
- Done from later steps: models of Ollama (download, delete, context size), request log, load and speed graphs.
- Dropped: translating /api/chat for models of other engines (programs speak the OpenAI API), and conversations.
- Step 12: README and `docs/UPGRADE.md` are written. Auto-update from 0.1 to this branch, and back after a broken commit, tried in a Debian 13 container. Open: merge to `main`, then the real setup moves to the normal paths.

## Steps
1. **Multi-host core.** Split `app.py` into routing, VRAM, warm-up and listings. Each host gets its own power state, idle timer, VRAM owner and services. Old `config.yaml` still loads as one host.
2. **Strata and blocks.** Add Strata (routed by name, freed with `POST /unload`). Block `/api/pull` and `/api/delete` on the open inference port by default, with a switch.
3. **Docker and login.** Image, compose file with host networking, one data volume. `.env` holds admin name and password hash. UI on its own port, with sessions and login rate limit. Import of the current config; `install.sh` keeps working.
4. **Web UI: control and settings.** Pages: Overview, Connect, Hosts, Services, Models, Performance, History, Settings. All of today's options are editable, rare ones under "Advanced". Changes are validated, backed up and applied without cutting off running answers.
   - **Connect page:** the address and port to type into other programs, ready to copy, per API style (OpenAI, Ollama, Anthropic) and for services with a port of their own. Below it a documentation of all endpoints with examples, showing which service answers and whether a call wakes a host.
   - **API keys:** one per program, made in the UI and shown once. Each can be switched off, deleted or limited to some services; the UI shows when it was last used. "Key required" is a switch, off after an upgrade so nothing breaks, with exceptions for the addresses of programs that cannot send a key.
5. **Host controls.** Wake, shut down, timer and a "keep off" switch per host. Warning before a shutdown that would cut off a running request.
6. **Installers in the UI.** One copyable command per service (Speaches, Qwen3-TTS, docling, Basalt, Strata, host helper), with requirements and a check that it answers. Sudo rules only for enabled services. Test on Debian/Ubuntu, Fedora and Arch.
7. **Host helper.** A generic version of your existing `pc-agent`: GPU, VRAM, temperature, watts, CPU, RAM, disk and "busy". It uses the same `/status` and `/busy` calls, its own port and a token. An agent of your own with the same two calls works too.
8. **Model management.** List, download with progress, delete and free-space check. Ollama first through its API, then Basalt and Strata through the helper. Model folder is selectable per host and engine; the helper only writes inside it. Ollama's folder is a setting of its own service, so changing it restarts Ollama. A running download keeps the host awake.
   - **Context size (Ollama):** after a download, or later for any model, choose the context size and sampling defaults. The proxy makes a named variant through `/api/create` (what a Modelfile does by hand). It shares the weights, so it needs almost no disk space. Changing the size writes the same name again. The UI shows the model's maximum.
   - **Context size (Basalt, Strata):** `max-context` and its like in their config file, through the helper; takes a restart of that service.
   - **Basalt stays reachable:** `idle-unload` in Basalt frees VRAM and RAM, and its server keeps answering. The proxy no longer stops the unit.
9. **History.** Each request: time, client, model, host, duration, tokens, result, plus wake, shutdown and model-switch events. Stored in SQLite with a retention limit.
10. **Conversations.** Optional, **off by default**, because it stores private text from everyone who uses the proxy. Own retention time, search, delete one or all. Images and audio are not stored.
11. **Performance dashboard.** Live: loaded models per host, VRAM, GPU/CPU, running and waiting requests. Over time: tok/s, time to first token, prompt speed, model load and switch times, wake times, usage per model and client, hours awake and estimated power use. Where an engine reports no token counts, values are marked as estimated.
12. **Release.** README, upgrade guide, then your real setup moves over. Real wake and shutdown tests only after asking you, since the host is the PC you work on.

## Web UI look
- Modern dark and light theme, calm colours, smooth live updates, works on phones.
- Overview shows each host as a live card: asleep, waking or up, with loaded model, GPU bar and quick actions.
- First-start wizard: add host, test connection, find services and models, done.
- Built with Svelte. The finished files ship in the repo, so neither Docker users nor `install.sh` need Node. You see a clickable design draft before I build all pages.

## Checks
- Existing tests stay green; new tests for two hosts, routing, config import, login, blocked calls and history.
- Test with fake hosts first, then Docker, then the real host.

## Later, not in v1
- Windows agent, Windows installers for speech and docling, addons with custom code. Services are already described in small files, so addons can build on that.
