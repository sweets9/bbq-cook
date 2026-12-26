"""python -m bbq [--host 0.0.0.0] [--port 8765] [--data ./data] [--ssl-cert c.pem --ssl-key k.pem]

In the Home Assistant add-on (``SUPERVISOR_TOKEN`` set) the defaults become the ingress
port 8099 and ``/data``, and the log level comes from the add-on options.
"""
import argparse
import logging
import os

import uvicorn

from . import addon


def main() -> None:
    in_addon = addon.is_addon()
    ap = argparse.ArgumentParser(prog="bbq", description="BBQ Cook sidekick server")
    ap.add_argument("--host", default=os.environ.get("BBQ_HOST", "0.0.0.0"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("BBQ_PORT",
                                                                    addon.INGRESS_PORT if in_addon else 8765)))
    ap.add_argument("--data", default=os.environ.get("BBQ_DATA", "/data" if in_addon else "data"))
    ap.add_argument("--ssl-cert", default=os.environ.get("BBQ_SSL_CERT"))
    ap.add_argument("--ssl-key", default=os.environ.get("BBQ_SSL_KEY"))
    a = ap.parse_args()
    os.environ["BBQ_DATA"] = a.data
    level = addon.load_options().get("log_level", "info") if in_addon else os.environ.get("BBQ_LOG_LEVEL", "info")
    level = level.upper() if level.upper() in ("DEBUG", "INFO", "WARNING", "ERROR") else "INFO"
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if level != "DEBUG":
        logging.getLogger("httpx").setLevel(logging.WARNING)      # one line per HA request otherwise
    from .app import create_app
    # timeout_graceful_shutdown: open live streams (SSE) must not hold up a SIGTERM; the cook
    # state is saved in the lifespan shutdown well inside the Supervisor's stop timeout.
    uvicorn.run(create_app(a.data), host=a.host, port=a.port, ssl_certfile=a.ssl_cert, ssl_keyfile=a.ssl_key,
                log_level=level.lower(), timeout_graceful_shutdown=3,
                proxy_headers=False, access_log=(level == "DEBUG") if in_addon else True)


if __name__ == "__main__":
    main()
