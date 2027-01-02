# Strata on the GPU host (experimental)

[Strata](https://github.com/Niko1221/Strata) (MIT; NVIDIA, AMD and Intel cards) behind wol-llm-proxy, port 8080.

**Experimental:** the installer was tried in a container without a graphics card. Nobody has run a model with it yet.

Install it from the web UI: Hosts, "Install on a host", Strata. It

- installs Strata's terminal program with the project's own installer into one folder (`/srv/strata`), as your user;
- makes `strata.service` with a key of its own; only the proxy gets through the firewall;
- runs one model: `/etc/strata/model.env` names it. Change it on the Models page (needs the helper with "Manage models"),
  or edit the file and restart the service. Strata downloads what is missing when it starts;
- loads the model at the first request and frees the card after 30 minutes (`.config/strata/run-defaults.json`).

Logs: `journalctl -u strata -f`. Remove: the same command with "Remove"; the folder with the models stays.
