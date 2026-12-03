"""`python -m bridge_abs`: run the bridge."""

from __future__ import annotations

import logging
import os
import sys

from aiohttp import web

from . import config
from .app import make_app


def main() -> int:
    logging.basicConfig(level=os.environ.get("BRIDGE_LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        cfg = config.load()
    except config.ConfigError as exc:
        print(f"bridge: configuration error: {exc}", file=sys.stderr)
        return 2
    if cfg.host in ("0.0.0.0", "::"):
        logging.getLogger("bridge").warning(
            "listening on all interfaces (%s): the bridge is plain HTTP and LAN only, never expose it to the internet", cfg.host)
    web.run_app(make_app(cfg), host=cfg.host, port=cfg.port, access_log=None, print=None,
                # SIGTERM (docker stop) ends open streams after a few seconds instead of waiting the default 60
                shutdown_timeout=3)
    return 0


if __name__ == "__main__":
    sys.exit(main())
