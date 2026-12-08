"""The Callvilo customer dashboard (app.callvilo.tech), on 127.0.0.1:8090 behind Caddy.

    venv/bin/python dashboard_app.py [--port 8090]

Its own process and service (deploy/callvilo-dashboard.service), apart from the phone agent
(exotel_app.py): restarting one never touches the other. Settings come from the environment
(dashboard/config.py); on a laptop, dev/run_dashboard.sh sets them.
"""

import argparse
import logging
import sys

import uvicorn

from dashboard.config import ConfigError, load_dashboard_settings
from dashboard.web import create_app

HOST = "127.0.0.1"
DEFAULT_PORT = 8090


class HideQueryStrings(logging.Filter):
    """The access log keeps paths, never query strings: Google's callback carries a one-time
    sign-in code, and nothing in a query string belongs in the journal."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str) and "?" in args[2]:
            record.args = (args[0], args[1], args[2].split("?", 1)[0] + "?…", args[3], args[4])
        return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Callvilo customer dashboard")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        settings = load_dashboard_settings()
    except ConfigError as exc:
        print(f"dashboard not started: {exc}", file=sys.stderr)
        return 1
    # Caddy is the only client; its X-Forwarded-For and -Proto are trusted, nobody else's.
    # A short graceful shutdown: a restart never waits long on an open page.
    config = uvicorn.Config(create_app(settings), host=HOST, port=args.port, proxy_headers=True,
                            forwarded_allow_ips="127.0.0.1", timeout_graceful_shutdown=5, server_header=False)
    logging.getLogger("uvicorn.access").addFilter(HideQueryStrings())  # after Config set logging up
    uvicorn.Server(config).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
