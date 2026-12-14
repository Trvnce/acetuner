"""¿Sale AceTuner por Cloudflare WARP? Lo dice la página de diagnóstico de Cloudflare.

`/cdn-cgi/trace` devuelve unas líneas `clave=valor` (unos 300 bytes), entre ellas `warp=on|plus|off` y `colo=MAD`
(el centro de datos). Una petición cada `vpn.check_every` segundos; no depende de gluetun ni de su API.
Si gluetun corta el tráfico porque el túnel cayó, la petición falla y el estado pasa a "down".
"""

import asyncio
import logging
import time

import httpx

log = logging.getLogger("acetuner")


def parse_trace(text: str) -> dict:
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


class VpnProbe:
    def __init__(self, settings):
        self.settings = settings
        # state: None = sin comprobar aún; "on"/"plus" = WARP; "off" = sale sin WARP; "down" = sin salida
        self.state: str | None = None
        self.colo: str | None = None
        self.checked_at: float | None = None
        self.error: str | None = None

    def view(self) -> dict:
        every = float(self.settings["vpn"]["check_every"])
        return {
            "enabled": every > 0,
            "state": self.state,
            "colo": self.colo,
            "checked_ago": round(time.time() - self.checked_at) if self.checked_at else None,
            "error": self.error,
        }

    async def check(self, client: httpx.AsyncClient) -> None:
        try:
            r = await client.get(self.settings["vpn"]["trace_url"], timeout=10)
            r.raise_for_status()
            info = parse_trace(r.text[:4096])
            state, self.error = info.get("warp", "off"), None
            self.colo = info.get("colo")
        except httpx.HTTPError as e:
            state, self.error, self.colo = "down", type(e).__name__, None
        if state != self.state:
            log.info("vpn: %s", {"on": "WARP", "plus": "WARP+", "off": "sin WARP"}.get(state, "sin salida"))
        self.state, self.checked_at = state, time.time()

    async def run(self):
        await asyncio.sleep(float(self.settings["vpn"]["first_delay"]))
        while True:
            every = float(self.settings["vpn"]["check_every"])
            if every > 0:
                try:
                    async with httpx.AsyncClient() as client:  # sin conexión abierta entre comprobaciones
                        await self.check(client)
                except Exception:
                    log.exception("vpn: error inesperado al comprobar")
            await asyncio.sleep(every if every > 0 else 300)
