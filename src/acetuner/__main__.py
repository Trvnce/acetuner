"""`acetuner` arranca el servidor; `acetuner explain` enseña cómo se agrupan los canales."""

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

import httpx
import uvicorn

from .app import create_app
from .catalog import Catalog
from .settings import Settings
from .sources import Sources

DEFAULT_CONFIG = os.environ.get("ACETUNER_CONFIG", "/config/config.toml")
DEFAULT_DATA = os.environ.get("ACETUNER_DATA", "/data")


def setup_logging(level: str):
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)


async def explain(config: Path) -> str:
    settings = Settings(config)
    sources = Sources(None)
    sources.configure(settings["sources"]["lists"])
    async with httpx.AsyncClient() as client:
        await sources.refresh(client)
    catalog = Catalog(None)
    catalog.rebuild(sources.entries(), sources.order(), settings)
    n = len(sources.entries())
    return f"{n} entradas → {len(catalog.channels)} canales\n\n" + catalog.explain()


def main():
    ap = argparse.ArgumentParser(prog="acetuner", description=__doc__)
    ap.add_argument("command", nargs="?", choices=["serve", "explain"], default="serve")
    ap.add_argument(
        "-c", "--config", default=DEFAULT_CONFIG, help=f"config.toml (por defecto {DEFAULT_CONFIG})"
    )
    ap.add_argument(
        "-d", "--data", default=DEFAULT_DATA, help=f"directorio de estado (por defecto {DEFAULT_DATA})"
    )
    args = ap.parse_args()

    if args.command == "explain":
        setup_logging("warning")
        sys.stdout.reconfigure(encoding="utf-8")
        print(asyncio.run(explain(Path(args.config))))
        return

    settings = Settings(Path(args.config))
    setup_logging(settings["server"]["log_level"])
    app = create_app(Path(args.config), Path(args.data))
    uvicorn.run(app, host="0.0.0.0", port=int(settings["server"]["port"]), log_level="warning",
                access_log=False)  # fmt: skip


if __name__ == "__main__":
    main()
