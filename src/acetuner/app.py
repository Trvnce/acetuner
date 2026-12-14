"""La aplicación: arranque, refresco periódico de listas y recarga de ajustes."""

import asyncio
import contextlib
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI

from . import iptv, net, remux
from .api import router as api_router
from .auth import Auth
from .catalog import Catalog
from .engine import Engine
from .engine.aceclient import AceclientEngine
from .guide import Guide
from .hdhr import router
from .ranking import History
from .settings import Settings
from .sources import Sources
from .state import State
from .tuner import Tuner
from .vpn import VpnProbe

log = logging.getLogger("acetuner")

RETRY = [60, 120, 300, 900]  # tras un fallo al leer las listas


class Refresher:
    """Relee las listas cada `sources.refresh_every` s (antes si falla) y el config.toml cuando cambia."""

    def __init__(self, app_state):
        self.st = app_state
        self.next_refresh = 0.0
        self.failures = 0

    def rebuild(self):
        st = self.st
        st.catalog.rebuild(st.sources.entries(), st.sources.order(), st.settings)
        st.catalog.save()
        st.engine.catalog_changed(
            [(v.entry.name, v.cid) for c in st.catalog.channels for v in c.variants if v.kind == "p2p"]
        )

    def apply_settings(self, lists_changed: bool = True):
        """Tras cambiar los ajustes (config.toml o la interfaz). Sin await: no se cruza con nada."""
        st = self.st
        st.sources.configure(st.settings["sources"]["lists"], st.settings.guarded_lists())
        if isinstance(st.engine, AceclientEngine):
            st.engine.write_config()
        self.rebuild()
        if lists_changed:
            self.next_refresh = 0
        st.guide.request_build()

    async def first_refresh(self):
        async with httpx.AsyncClient() as client:
            await self.refresh(client)

    async def run(self):
        async with httpx.AsyncClient() as client:
            while True:
                try:
                    if self.st.settings.reload_if_changed():
                        self.apply_settings()
                    if time.monotonic() >= self.next_refresh:
                        await self.refresh(client)
                except Exception:  # un ajuste con el tipo cambiado, el disco lleno…: se avisa y se sigue
                    log.exception("listas: error inesperado; se reintenta en 60 s")
                    self.next_refresh = max(self.next_refresh, time.monotonic() + 60)
                await asyncio.sleep(5)

    async def watch_live(self):
        """Pregunta al motor qué variantes de Ace están vivas y comprueba si responden las IPTV de los
        canales activos: cuenta al ordenar cuál se prueba primero."""
        async with httpx.AsyncClient() as client:
            while True:
                try:
                    every = await self.check_live(client)
                except Exception:
                    log.exception("canales vivos: error inesperado; se reintenta en 60 s")
                    every = 60.0
                await asyncio.sleep(every)

    async def check_live(self, client) -> float:
        """Una vuelta de `watch_live`. Devuelve los segundos hasta la siguiente."""
        st = self.st
        every = float(st.settings["tune"]["live_every"])
        if every <= 0:
            st.live = st.iptv_live = None
            return 60.0
        entries = [v.entry for c in st.catalog.channels if c.enabled for v in c.variants
                   if v.kind == "iptv" and not v.ghost]  # fmt: skip
        if entries:
            # lo que se está viendo o abriendo no se toca: hay proveedores de una sola conexión, y una
            # petición más cortaría la emisión (o saldría como «no responde»)
            playing, opening = iptv_in_use(st.tuner)
            before = st.iptv_live or set()
            idle = [e for e in entries if e.cid not in playing and e.cid not in opening]
            st.iptv_live = (
                await iptv.probe(client, idle, net.enabled(st.settings)) | playing | (opening & before)
            )
            log.info("IPTV: responden %d de %d%s", len(st.iptv_live), len(entries),
                     f" ({len(entries) - len(idle)} en uso, sin comprobar)" if len(idle) < len(entries) else "")  # fmt: skip
        else:
            st.iptv_live = None
        if await st.engine.wait_ready(60):
            live = await st.engine.live()
            if live is not None:
                st.live = live
                log.info("índice de Ace: %d variantes vivas ahora", len(live))
        st.live_at = time.time()
        return every

    async def refresh(self, client):
        ok = await self.st.sources.refresh(client)
        self.rebuild()
        known = {v.cid for c in self.st.catalog.channels for v in c.variants}
        if known and self.st.history.prune(known):  # sin listas leídas no se olvida nada
            self.st.history.save()
        if ok:
            self.failures = 0
            wait = float(self.st.settings["sources"]["refresh_every"])
        else:
            wait = RETRY[min(self.failures, len(RETRY) - 1)]
            self.failures += 1
        self.next_refresh = time.monotonic() + wait
        c = self.st.catalog.channels
        log.info("canales: %d (%d activos); siguiente lectura de listas en %.0f s",
                 len(c), sum(x.enabled for x in c), wait)  # fmt: skip


def iptv_in_use(tuner) -> tuple[set[str], set[str]]:
    """Ids de las variantes IPTV con sesión abierta: (las que emiten, las que se están abriendo)."""
    playing, opening = set(), set()
    for s in tuner.sessions.values():
        if s.state == "emitiendo":
            if s.kind == "iptv" and s.cid:
                playing.add(s.cid)
        else:
            opening.update(s.tried)
    return playing, opening - playing


def live_now(st) -> set[str] | None:
    """Ids vivos de los dos tipos: en el índice de Ace o IPTV que responden. None si no se sabe nada."""
    if st.live is None and st.iptv_live is None:
        return None
    return (st.live or set()) | (st.iptv_live or set())


async def warm_ffmpeg(settings):
    """Lanza ffmpeg una vez al arrancar: en un NAS con el disco frío, la primera ejecución
    puede tardar más que el plazo de sintonización."""
    if settings["remux"]["mode"] != "ffmpeg":
        return
    try:
        p = await asyncio.create_subprocess_exec(
            settings["remux"]["ffmpeg"], "-hide_banner", "-version",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        await p.wait()
        rx = settings["remux"]
        await remux.usable_pace(rx["ffmpeg"], remux.pace_options(rx))  # se prueba ya: no al abrir un canal
    except OSError as e:
        log.error("no se puede lanzar ffmpeg (%s): los canales no se podrán ver", e)


def create_app(config_path: Path | None, data_dir: Path, engine: Engine | None = None) -> FastAPI:
    data_dir = Path(data_dir)
    settings = Settings(config_path, data_dir / "settings.json")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        st = app.state
        st.settings = settings
        st.auth = Auth(settings, data_dir)
        st.log = log
        st.state = State(data_dir)
        st.sources = Sources(data_dir)
        st.sources.configure(settings["sources"]["lists"], settings.guarded_lists())
        st.catalog = Catalog(data_dir)
        st.engine = engine or AceclientEngine(settings, data_dir)
        st.live, st.live_at, st.iptv_live = None, None, None
        st.history = History(st.state)
        st.tuner = Tuner(settings, st.engine, st.history, lambda: live_now(st))
        st.refresher = Refresher(st)
        st.guide = Guide(st, data_dir)
        st.vpn = VpnProbe(settings)
        st.refresher.rebuild()  # con las copias en disco: Plex tiene canales desde el primer segundo
        if not st.sources.entries():  # primer arranque: sin copias en disco, se espera a la primera lectura
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(st.refresher.first_refresh(), 60)
        await st.engine.start()
        task = asyncio.create_task(st.refresher.run(), name="refresher")
        warm = asyncio.create_task(warm_ffmpeg(settings))
        live = asyncio.create_task(st.refresher.watch_live(), name="live")
        guide = asyncio.create_task(st.guide.run(), name="guide")
        vpn = asyncio.create_task(st.vpn.run(), name="vpn")
        try:
            yield
        finally:
            tasks = (task, warm, live, guide, vpn)
            for t in tasks:
                t.cancel()
            # una tarea que hubiera muerto con un error no impide cerrar las sesiones ni parar el motor
            await asyncio.gather(*tasks, return_exceptions=True)
            try:
                await st.tuner.close_all()
            finally:
                await st.engine.stop()

    app = FastAPI(title="AceTuner", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.include_router(api_router)
    app.include_router(router)
    return app
