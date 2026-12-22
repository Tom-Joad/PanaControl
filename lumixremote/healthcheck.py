"""The container's health check: does /api/health of the app answer 200?

Asks the address the interface listens on. Standard library only, because it
runs in a process of its own every 30 seconds.

Usage:
    python3 -m lumixremote.healthcheck
"""

from __future__ import annotations

import os
import sys
import urllib.request


def health_url(host: str, port: str) -> str:
    # A wildcard is no address to ask; the loopback of the same family is.
    host = {"": "127.0.0.1", "0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{port}/api/health"


def main() -> int:
    # The Host header: a name the app answers to, whatever LUMIX_WEB_HOST is.
    request = urllib.request.Request(
        health_url(os.environ.get("LUMIX_WEB_HOST", ""),
                   os.environ.get("LUMIX_WEB_PORT", "8080")),
        headers={"Host": "localhost"})
    # Straight to the app, also when the container has a proxy configured.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=4) as reply:
            return 0 if reply.status == 200 else 1
    except OSError as exc:      # URLError and HTTPError included
        # `docker inspect` shows it.
        sys.stdout.write(f"{exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
