# wol-llm-helper

A small read-only service on the GPU host. It tells the proxy the load of processor, memory and graphics card,
which service uses how much graphics memory, and whether somebody is working on the PC (a Sunshine stream,
Claude Code, OpenCode, Codex, or programs you name), so the proxy does not shut it down then.

Install it from the web UI: Hosts, "Set up helper". The proxy makes the token and connects itself.

- One Python file, no packages. `/opt/wol-llm-helper`, settings in `/etc/wol-llm-helper/helper.env`, port 8771.
- Runs as your user, without any rights to change something. Answers only the proxy's address, with the token.
