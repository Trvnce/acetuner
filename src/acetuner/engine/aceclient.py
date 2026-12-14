"""aceclient como proceso hijo, en 127.0.0.1, y su HTTP como contrato.

No se importa nada de aceclient: solo se usan su CLI, su config.toml, `/ace/getstream?id=` y `/status.json`.
Así un cambio interno de aceclient no rompe AceTuner, y el motor oficial podría ocupar su lugar.
"""

import asyncio
import contextlib
import logging
import os
import re
import time
from pathlib import Path

import httpx

from ..settings import dump_toml, merge
from ..sources import CID_RE
from ..state import write_atomic
from .base import Engine, Opened

log = logging.getLogger("acetuner")
engine_log = logging.getLogger("aceclient")

BACKOFF = [1, 2, 5, 10, 30, 60]
STAMP_RE = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+ ")
# línea de estado periódica de aceclient: «<cid8>: out 488 KB/s, …, up 59 KB/s to 4, …» (sin «up» = no sube)
RATE_LINE_RE = re.compile(r"^[0-9a-f]{8}: out \d+ KB/s")
UP_RE = re.compile(r", up (\d+) KB/s to \d+")


def upload_rates(status: dict) -> dict[str, int]:
    """De /status.json: KB/s subidos según la última línea de estado de cada canal abierto."""
    out = {}
    for ch in status.get("channels") or []:
        if ch.get("closed") or not isinstance(ch.get("id"), str):
            continue
        for ev in reversed(ch.get("events") or []):
            text = ev.get("text") or ""
            if RATE_LINE_RE.match(text):
                m = UP_RE.search(text)
                out[ch["id"]] = int(m.group(1)) if m else 0
                break
        else:
            out[ch["id"]] = 0
    return out


class AceclientEngine(Engine):
    def __init__(self, settings, data_dir: Path):
        self.settings = settings
        self.dir = Path(data_dir)
        self.config_path = self.dir / "aceclient.toml"
        # todas las variantes del catálogo, para que aceclient diga cuáles están vivas
        self.all_list = self.dir / "sources" / "_all.m3u"
        self.proc: asyncio.subprocess.Process | None = None
        self.task: asyncio.Task | None = None
        self.restarts = 0
        self.started_at: float | None = None
        self.last_exit: str | None = None
        self.client: httpx.AsyncClient | None = None
        self.ready = False

    @property
    def port(self) -> int:
        return int(self.settings["engine"]["port"])

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def write_config(self):
        """config.toml de aceclient: la tabla [aceclient] de AceTuner, con el servidor forzado a loopback.
        aceclient lo vuelve a leer solo cuando cambia."""
        cfg = merge(
            self.settings["aceclient"],
            {
                "server": {"port": self.port, "bind": "127.0.0.1"},
                "playlists": {"sources": {"acetuner": str(self.all_list)}},
            },
        )
        text = "# generado por AceTuner a partir de [aceclient] de su config.toml: no editar\n\n"
        text += dump_toml(cfg)
        self.dir.mkdir(parents=True, exist_ok=True)
        if not self.config_path.exists() or self.config_path.read_text(encoding="utf-8") != text:
            write_atomic(self.config_path, text)  # aceclient lo relee al cambiar: nunca a medio escribir

    async def start(self):
        self.write_config()
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(10.0, read=None))
        self.task = asyncio.create_task(self._supervise(), name="aceclient")

    async def stop(self):
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
        await self._kill()
        if self.client:
            await self.client.aclose()

    async def _kill(self):
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), 5)
            except TimeoutError:
                self.proc.kill()
                await self.proc.wait()

    async def _supervise(self):
        failures = 0
        while True:
            cmd = [*self.settings["engine"]["command"], "-c", str(self.config_path),
                   "--http", str(self.port), "--bind", "127.0.0.1"]  # fmt: skip
            env = {**os.environ, "STATE_DIRECTORY": str(self.dir / "aceclient")}
            env.pop("ACETUNER_PASSWORD", None)  # la contraseña de la interfaz no es cosa del motor
            (self.dir / "aceclient").mkdir(parents=True, exist_ok=True)
            try:
                self.proc = await asyncio.create_subprocess_exec(
                    *cmd, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
                )
            except OSError as e:
                self.last_exit = f"no se pudo lanzar {cmd[0]}: {e}"
                log.error("motor: %s", self.last_exit)
            else:
                self.started_at = time.time()
                self.ready = False
                log.info("motor: aceclient arrancado (pid %d)", self.proc.pid)
                try:
                    await self._pump_logs()
                except Exception:  # p. ej. una línea de log enorme: el supervisor no se cae por eso
                    log.exception("motor: error leyendo el log de aceclient; se reinicia")
                    await self._kill()
                code = await self.proc.wait()
                self.last_exit = f"salió con código {code}"
                lived = time.time() - self.started_at
                log.warning("motor: aceclient %s tras %.0f s", self.last_exit, lived)
                if lived > 300:
                    failures = 0
            wait = BACKOFF[min(failures, len(BACKOFF) - 1)]
            failures += 1
            self.restarts += 1
            await asyncio.sleep(wait)

    async def _pump_logs(self):
        assert self.proc and self.proc.stdout
        async for raw in self.proc.stdout:
            # aceclient pone su propia fecha: sobra, ya va en la línea de AceTuner
            line = STAMP_RE.sub("", raw.decode(errors="replace").rstrip())
            if line:
                engine_log.info("%s", line)

    @property
    def running(self) -> bool:
        return bool(self.proc and self.proc.returncode is None)

    async def open(self, cid: str) -> Opened:
        assert self.client
        req = self.client.build_request("GET", f"{self.base}/ace/getstream", params={"id": cid})
        try:
            resp = await self.client.send(req, stream=True)
        except httpx.TransportError as e:
            log.warning("motor: no responde (%s)", e)

            async def nothing():
                return None

            return Opened(502, None, nothing)
        if resp.status_code != 200:
            await resp.aclose()
            return Opened(resp.status_code, None, resp.aclose)
        return Opened(200, resp.aiter_raw(64 * 1024), resp.aclose)

    def catalog_changed(self, items: list[tuple[str, str]]):
        lines = ["#EXTM3U"]
        for name, cid in items:
            lines += [f"#EXTINF:-1,{name}", f"acestream://{cid}"]
        text = "\n".join(lines) + "\n"
        self.all_list.parent.mkdir(parents=True, exist_ok=True)
        if not self.all_list.exists() or self.all_list.read_text(encoding="utf-8") != text:
            write_atomic(self.all_list, text)

    async def wait_ready(self, within: float) -> bool:
        """aceclient tarda en escuchar tras arrancar (y en un NAS cargado, segundos)."""
        if self.ready:
            return True
        deadline = time.monotonic() + within
        while time.monotonic() < deadline:
            if self.running and await self.status_json() is not None:
                self.ready = True
                return True
            await asyncio.sleep(0.25)
        log.warning("motor: aceclient sigue sin responder tras %.0f s", within)
        return False

    async def live(self) -> set[str] | None:
        """La lista de AceTuner filtrada por el índice de canales vivos de Ace. La primera vez aceclient
        tiene que resolver todos los ids: puede tardar."""
        if not self.client or not self.running or not self.all_list.exists():
            return None
        try:
            r = await self.client.get(f"{self.base}/ace/playlist/acetuner.m3u", timeout=180)
        except httpx.HTTPError as e:
            log.info("motor: no se pudo leer el índice de canales vivos (%r)", e)
            return None
        if r.status_code != 200:
            log.info("motor: el índice de canales vivos respondió %d", r.status_code)
            return None
        return {c.lower() for c in CID_RE.findall(r.text)}

    async def status_json(self) -> dict | None:
        if not self.client or not self.running:
            return None
        try:
            r = await self.client.get(f"{self.base}/status.json", timeout=3)
            return r.json()
        except (httpx.HTTPError, ValueError):
            return None

    async def upload(self) -> dict[str, int] | None:
        status = await self.status_json()
        return None if status is None else upload_rates(status)

    def status(self) -> dict:
        return {
            "kind": "aceclient",
            "running": self.running,
            "pid": self.proc.pid if self.running and self.proc else None,
            "restarts": self.restarts,
            "up_for": round(time.time() - self.started_at) if self.running and self.started_at else None,
            "last_exit": self.last_exit,
        }
