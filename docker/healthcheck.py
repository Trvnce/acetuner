"""HEALTHCHECK de la imagen: /healthz en el puerto de [server].port (5004 si no se ha cambiado)."""

import os
import sys
import tomllib
import urllib.request

port = 5004
try:
    with open(os.environ.get("ACETUNER_CONFIG", "/config/config.toml"), "rb") as f:
        port = int(tomllib.load(f).get("server", {}).get("port", port))
except (OSError, ValueError, AttributeError):
    pass
try:
    urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3)
except OSError:
    sys.exit(1)
