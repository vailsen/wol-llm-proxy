"""`python -m wol_llm_proxy [--config PATH]`"""

from __future__ import annotations

import argparse
import asyncio
import logging

import uvicorn

from . import config
from .app import create_app


def main() -> None:
    ap = argparse.ArgumentParser(prog="wol-llm-proxy")
    ap.add_argument("--config", help=f"config file (default {config.DEFAULT_PATH})")
    ap.add_argument("--log-level", default="info")
    args = ap.parse_args()
    logging.basicConfig(level=args.log_level.upper(), format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    cfg = config.load(args.config)
    app = create_app(cfg)
    ports = [cfg.listen_port] + [u.listen_port for u in cfg.upstreams.values() if u.listen_port]
    # One app on every port; the app tells them apart by the port a request
    # came in on. Only the first server runs the lifespan (watchdog, client).
    servers = [uvicorn.Server(uvicorn.Config(
        app, host=cfg.listen_host, port=p, log_level=args.log_level, access_log=False,
        timeout_keep_alive=75, lifespan="on" if i == 0 else "off")) for i, p in enumerate(ports)]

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
