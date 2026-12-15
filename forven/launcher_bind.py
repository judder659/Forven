"""Resolve the API, dashboard listener and their local client addresses together.

Uses only the standard library so a source launcher can run this before
installing dependencies. The API's own startup authentication guard still
runs after preflight and before any process can accept a connection.
"""

from __future__ import annotations

import ipaddress
import os
import re
import sys
from collections.abc import Mapping


def launcher_addresses(env: Mapping[str, str], port: int) -> tuple[str, str]:
    """Return the unbracketed listener address and a URL-safe probe host."""
    if not 1 <= port <= 65535:
        raise ValueError("Choose a FORVEN_PORT between 1 and 65535.")
    # Same precedence as api_security.resolved_bind_host. Freeze the result
    # in FORVEN_BIND_HOST before either the API or Vite is started.
    host = env.get("FORVEN_BIND_HOST", "").strip() or env.get("FORVEN_HOST", "").strip() or "127.0.0.1"
    if host.lower() == "localhost":
        # Uvicorn, Node and health probes need the same address family.
        host = "127.0.0.1"
    invalid = "Use a single IP address or hostname for FORVEN_BIND_HOST, without a port or URL."
    if host.startswith("[") and host.endswith("]") and ":" in host:
        host = host[1:-1]
    if "%" in host:
        raise ValueError(invalid)
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if len(host) > 253 or not all(
            re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
            for label in host.split(".")
        ):
            raise ValueError(invalid) from None
        probe = host
        public = True
    else:
        host = str(address)
        public = not address.is_loopback
        if address.version == 6:
            probe = "[::1]" if address.is_unspecified else f"[{host}]"
        else:
            probe = "127.0.0.1" if address.is_unspecified else host

    if public:
        # Vite must never route a public dashboard to a separate keyless API.
        expected = f"http://{probe}:{port}"
        for key in ("FORVEN_CLIENT_BASE", "FORVEN_API_ORIGIN"):
            value = env.get(key, "")
            if value and value not in {expected, expected + "/"}:
                raise ValueError(
                    f"Remove the {key} override or point it at the API started by this launcher "
                    "before allowing dashboard access from other devices."
                )
    return host, probe


def main() -> int:
    try:
        raw = sys.argv[1] if len(sys.argv) == 2 else ""
        if not re.fullmatch(r"[0-9]{1,5}", raw):
            raise ValueError("Choose a FORVEN_PORT between 1 and 65535.")
        print(*launcher_addresses(os.environ, int(raw)))
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
