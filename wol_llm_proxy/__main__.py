"""`python -m wol_llm_proxy [--config PATH]` runs the proxy,
`python -m wol_llm_proxy hash-password` makes the hash for the web UI's login."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import os
import sys

import httpx
import uvicorn

from . import config, setup
from .admin import create_admin_app
from .app import create_app
from .auth import Auth, hash_password
from .core import Core
from .settings import Settings

log = logging.getLogger("wol_llm_proxy")

ADMIN_PORT = 8484


def ask_password() -> int:
    if sys.stdin.isatty():
        password = getpass.getpass("Password: ")
        if password != getpass.getpass("Again: "):
            print("the passwords differ", file=sys.stderr)
            return 1
    else:
        password = sys.stdin.readline().rstrip("\n")
    if len(password) < 8:
        print("use at least 8 characters", file=sys.stderr)
        return 1
    print(f"WOL_ADMIN_PASSWORD_HASH={hash_password(password)}")
    return 0


def healthcheck(path: str) -> int:
    port = config.load(path).listen_port
    try:
        httpx.get(f"http://127.0.0.1:{port}/proxy/status?services=false", timeout=8).raise_for_status()
    except httpx.HTTPError as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(prog="wol-llm-proxy")
    ap.add_argument("command", nargs="?", choices=["run", "hash-password", "healthcheck"], default="run")
    ap.add_argument("--config", help=f"config file (default {config.DEFAULT_PATH})")
    ap.add_argument("--init", action="store_true", help="first start: write an empty config and an SSH key if missing")
    ap.add_argument("--log-level", default="info")
    args = ap.parse_args()
    if args.command == "hash-password":
        sys.exit(ask_password())
    logging.basicConfig(level=args.log_level.upper(), format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    path = config.find(args.config)
    if args.command == "healthcheck":
        sys.exit(healthcheck(path))
    if args.init:
        setup.init(path)
    cfg = config.load(path)
    core = Core(cfg)
    app = create_app(cfg, core=core)
    ports = [cfg.listen_port] + [u.listen_port for u in cfg.upstreams.values() if u.listen_port]
    # One app on every port; the app tells them apart by the port a request
    # came in on. Only the first server runs the lifespan (watchdog, client).
    servers = [uvicorn.Server(uvicorn.Config(
        app, host=cfg.listen_host, port=p, log_level=args.log_level, access_log=False,
        timeout_keep_alive=75, lifespan="on" if i == 0 else "off")) for i, p in enumerate(ports)]

    def restart() -> None:
        """Ends the program; Docker or systemd starts it again."""
        servers[0].should_exit = True

    auth = Auth.from_env(cfg.state_dir)
    if auth:
        port = int(os.environ.get("WOL_ADMIN_PORT") or ADMIN_PORT)
        if port in ports:
            sys.exit(f"WOL_ADMIN_PORT {port} is already used by the proxy")
        servers.append(uvicorn.Server(uvicorn.Config(
            create_admin_app(core, auth, Settings(path, reserved_port=port), port, restart), host=os.environ.get("WOL_ADMIN_HOST") or "0.0.0.0",
            port=port, log_level=args.log_level, access_log=False, lifespan="off")))
        log.info("web UI on port %d", port)
    else:
        log.info("web UI off: WOL_ADMIN_USER and WOL_ADMIN_PASSWORD_HASH are not set")

    async def serve() -> None:
        # Each server catches SIGTERM for itself, and only the last one's
        # handler sticks: whichever is told to stop, all stop.
        async def follow() -> None:
            while not any(s.should_exit for s in servers):
                await asyncio.sleep(0.5)
            for s in servers:
                s.should_exit = True

        await asyncio.gather(*(s.serve() for s in servers), follow())

    asyncio.run(serve())


if __name__ == "__main__":
    main()
