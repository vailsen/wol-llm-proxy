# wol-llm-helper

A small service on the GPU host. It tells the proxy the load of processor, memory and graphics card,
which service uses how much graphics memory, and whether somebody is working on the PC (a Sunshine stream,
Claude Code, OpenCode, Codex, or programs you name), so the proxy does not shut it down then.

Install it from the web UI: Hosts, "Set up helper". The proxy makes the token and connects itself.

- One Python file, no packages. `/opt/wol-llm-helper`, settings in `/etc/wol-llm-helper/helper.env`, port 8771.
- Runs as your user. Answers only the proxy's address, with the token.
- Without "Manage models" it only reads. With it, it downloads `.basalt` files from Hugging Face into the folders you
  name (checksum verified, can be continued), deletes them, and edits the models in `/etc/basalt/basalt_config.json`
  (checked by Basalt first, earlier versions in `/var/lib/wol-llm-helper`). It also sets which model Strata runs.
  It cannot write anywhere else; restarting the service is done by the proxy over SSH.
- An agent of your own on another port does not get in its way.
