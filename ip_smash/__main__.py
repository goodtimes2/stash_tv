"""Entry point: serve the Flask app with waitress."""

from __future__ import annotations

import logging
import signal
import sys

from waitress import serve

from .config import Config
from .web import create_app

log = logging.getLogger("ip_smash")


def main() -> None:
    config = Config.from_env()
    app = create_app(config)
    state = app.config["IP_SMASH_STATE"]

    def _shutdown(signum, _frame):
        log.info("received signal %s; stopping streams", signum)
        state.shutdown()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    log.info("IP_SMASH %s", config.version)
    log.info("Stash: %s", config.stash_url)
    log.info("PUBLIC_URL: %s", config.public_url or "(request host)")
    log.info("mode: %s; channels: %s", "demo" if config.demo_mode else "live", ",".join(config.channel_modes))
    log.info("listening on 0.0.0.0:%s", config.port)
    try:
        serve(
            app,
            host="0.0.0.0",
            port=config.port,
            threads=24,
            ident="IP_SMASH",
            channel_timeout=180,
        )
    except SystemExit:
        raise
    except Exception:
        log.exception("server stopped unexpectedly")
        sys.exit(1)


if __name__ == "__main__":
    main()
