# Upgrading from 0.1 to 1.0

Your `config.yaml`, the SSH key and the state keep working as they are: an old config is read as
one host named `default`. Nothing on the GPU PC has to change. Programs keep their address, and
API keys are not required until you switch that on.

## What is different

- **Programs can no longer change models through port 11434.** That port has no login, so
  `/api/pull`, `/api/delete`, `/api/create`, `/api/copy` and `/api/push` are refused. Use the page
  **Models** of the web UI, or set `allow_model_management: true` in the config to get the old
  behaviour back.
- **There is a web UI** on port 8484. It stays off until you give it a login (below).
- **The web UI writes `config.yaml`.** The service may now change that file. Comments in it are
  lost with the first change you save.
- **Basalt** is no longer stopped after a failed sleep, but restarted: its server keeps answering.
  If your config has `idle_stop_minutes` for it, you can remove that line and use Basalt's own
  `idle-unload`.

## Upgrade

With auto-update on, it happens by itself: the proxy waits until no request is running, and goes
back to the old version if the new one does not answer. Without it, as root in your clone:

```bash
cp -a /etc/wol-llm-proxy /root/wol-llm-proxy-config-0.1
git pull && ./deploy/install.sh
curl http://127.0.0.1:11434/proxy/status
```

## Switch the web UI on

As root on the proxy machine. It asks for a password of at least 8 characters:

```bash
( umask 077; { echo WOL_ADMIN_USER=admin
  /opt/wol-llm-proxy/venv/bin/wol-llm-proxy hash-password; } > /etc/wol-llm-proxy/admin.env )
systemctl restart wol-llm-proxy
```

Then open `http://<proxy machine>:8484`. Worth a look there:

1. **Hosts → Set up access** again, if you want to start and stop services that you add later.
2. **Hosts → Set up helper**, optional: load and graphics memory in the overview, and the models of
   Basalt and Strata.
3. **Connect**: one API key per program. Switch "key required" on once all of them have one.

## Going back

```bash
./deploy/auto-update.sh --disable          # only if you use it, or it updates again
git checkout e4248b3 && ./deploy/install.sh
cp /root/wol-llm-proxy-config-0.1/config.yaml /etc/wol-llm-proxy/config.yaml
systemctl restart wol-llm-proxy
```

The copy of the config is needed if you saved something in the web UI: 0.1 does not know several
hosts.

## Moving to Docker

On the same machine, as root. Set up the folder with `compose.yaml` and `.env` as the README says
(the login from `admin.env` can go into `.env`), then copy config, SSH key and state into the volume:

```bash
systemctl disable --now wol-llm-proxy
docker volume create wol-llm-proxy
V="$(docker volume inspect -f '{{.Mountpoint}}' wol-llm-proxy)"
cp -a /var/lib/wol-llm-proxy/. "$V"/
cp /etc/wol-llm-proxy/config.yaml "$V"/config.yaml
chown -R 990:990 "$V"                     # the user inside the image
docker compose up -d
```

In an unprivileged Proxmox container Docker needs the feature `nesting=1`.
