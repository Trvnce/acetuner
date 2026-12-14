"""La tarea de la guía: descargar las guías cuando toca y reconstruir /data/epg/guide.xml cuando hay guía
nueva o cambia el lineup. Las piezas (leer, casar, escribir) están en epg.py."""

import asyncio
import contextlib
import logging
import time
from pathlib import Path

import httpx

from . import epg
from .catalog import lineup, separate_limit
from .state import read_json, write_json

log = logging.getLogger("acetuner")

DEBOUNCE = 60.0  # tras un cambio del lineup, se espera esto antes de reconstruir (agrupa cambios)


class Guide:
    def __init__(self, app_state, data_dir: Path):
        self.st = app_state
        self.dir = Path(data_dir) / "epg"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.dir / "index.json"
        self.meta: dict[str, dict] = read_json(self.index_path, {}) or {}
        self.matches: dict[str, epg.Match] = {}
        self.built_at: float | None = None
        self.built_sig = None
        self.changed_at: float | None = None
        self.new_data = False
        self.urgent = False  # un cambio a mano (epg_id, activar): sin esperar el DEBOUNCE
        self.wake = asyncio.Event()
        self.building = False
        self.last_error: str | None = None
        self.known: set[str] | None = None

    # ------------------------------------------------------------ qué guías

    def announced(self) -> list[str]:
        """Guías que anuncian las listas (url-tvg), estén o no ignoradas."""
        headers = [s.header for s in self.st.sources.states.values()]
        return epg.split_urls([h.get("url-tvg") or h.get("x-tvg-url") or "" for h in headers])

    def urls(self) -> list[str]:
        e = self.st.settings["epg"]
        urls = list(e["sources"])
        if e["use_url_tvg"]:
            urls += self.announced()
        ignored = set(e.get("ignored") or [])
        return [u for u in epg.split_urls(urls) if u not in ignored]

    def file_of(self, url: str) -> Path:
        if not url.startswith(("http://", "https://")):
            return Path(url)
        return self.dir / (epg.slug(url) + ".xml")

    @property
    def path(self) -> Path:
        return self.dir / "guide.xml"

    # ------------------------------------------------------------ bucle

    def signature(self):
        sub = separate_limit(self.st.settings)
        return tuple(
            (it.number, it.name, it.channel.logo, it.channel.epg_id, it.channel.tvg_id)
            for it in lineup(self.st.catalog.channels, sub)
        )

    async def run(self):
        await self._sleep(float(self.st.settings["epg"]["first_delay"]))
        async with httpx.AsyncClient() as client:
            while True:
                if self.st.settings["epg"]["enabled"]:
                    try:
                        await self.fetch_due(client)
                        if self.needs_build():
                            await self.build()
                    except Exception as e:
                        self.last_error = repr(e)
                        log.exception("guía: error inesperado")
                await self._sleep(30)

    async def _sleep(self, seconds: float):
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.wake.wait(), seconds)
        self.wake.clear()

    def needs_build(self) -> bool:
        if self.new_data or self.urgent or not self.path.exists():
            return True
        sig = self.signature()
        if sig == self.built_sig:
            self.changed_at = None
            return False
        if self.built_sig is None:  # primer arranque con guía en disco: se rehace para tener emparejados
            return True
        self.changed_at = self.changed_at or time.monotonic()
        return time.monotonic() - self.changed_at >= DEBOUNCE

    async def fetch_due(self, client: httpx.AsyncClient):
        e = self.st.settings["epg"]
        now = time.time()
        for url in self.urls():
            if not url.startswith(("http://", "https://")):
                continue
            m = self.meta.setdefault(url, {})
            if now < m.get("next", 0):
                continue
            dest = self.file_of(url)
            try:
                guard = self.st.settings.guarded_guide(url)
                if await epg.download(client, url, dest, m, int(e["max_download_mb"]) * 2**20, guard=guard):
                    part = dest.with_name(dest.name + ".part")
                    n = await asyncio.to_thread(self._validate, part, int(e["max_xml_mb"]) * 2**20)
                    if not n:
                        part.unlink(missing_ok=True)
                        raise ValueError("la guía descargada no trae programas")
                    part.replace(dest)
                    self.new_data = True
                    log.info("guía: %s descargada (%.1f MB, %d programas)", url, m["size"] / 1e6, n)
                m.update(error=None, fails=0, last_ok=now)
                unused = m.get("used") == 0 and not m.get("helped")  # ni guía de un canal ni sus imágenes
                m["next"] = now + (epg.UNUSED_EVERY if unused else float(e["refresh_every"]))
            except Exception as ex:  # noqa: BLE001
                fails = m.get("fails", 0)
                m.update(error=f"{type(ex).__name__}: {ex}", fails=fails + 1)
                m["next"] = now + epg.RETRY[min(fails, len(epg.RETRY) - 1)]
                log.warning("guía: no se pudo descargar %s (%s); sigue la copia anterior", url, m["error"])
            write_json(self.index_path, self.meta)

    @staticmethod
    def _validate(part: Path, max_bytes: int) -> int:
        epg._lower_priority()
        return epg.validate(part, max_bytes)

    def request_build(self):
        self.urgent = True
        self.wake.set()

    async def build(self):
        self.building = True
        # se limpian al empezar: lo que llegue mientras se construye pide otra vuelta
        new_data, self.new_data, self.urgent = self.new_data, False, False
        try:
            await self._build()
        except BaseException:
            self.new_data = self.new_data or new_data
            raise
        finally:
            self.building = False

    async def _build(self):
        st, e = self.st, self.st.settings["epg"]
        t0 = time.monotonic()
        win = epg.window(st.settings)
        channels = [c for c in st.catalog.channels if c.enabled]
        files = [(u, self.file_of(u)) for u in self.urls()]
        files = [(u, f) for u, f in files if f.exists()]
        max_bytes = int(e["max_xml_mb"]) * 2**20

        def parse_all():
            epg._lower_priority()
            out = []
            for url, f in files:
                try:
                    out.append(
                        (url, epg.parse_file(f, lambda ch: epg.wanted_ids(channels, ch), win, max_bytes))
                    )
                except Exception as ex:  # noqa: BLE001
                    self.meta.setdefault(url, {})["error"] = f"no se pudo leer: {ex}"
                    log.warning("guía: no se pudo leer %s: %s", f, ex)
            return out, epg.match(channels, out)

        # leer y casar, en un hilo: por el bucle de asyncio pasa el vídeo
        guides, matches = await asyncio.to_thread(parse_all)
        by_url = dict(guides)

        # nombre y logo de la guía como capa automática del canal
        changed = False
        for c in channels:
            m = matches.get(c.uid)
            info = None
            if m and m.by in ("epg_id", "tvg-id"):
                gc = by_url[m.source].channels[m.id]
                own = (st.catalog.records[c.uid].get("auto") or {}).get("name") or c.name
                info = {
                    "name": next(
                        (n for n in sorted(gc.names, key=lambda n: "." in n) if epg.same_name(n, own)), None
                    ),
                    "logo": gc.icon,
                    "source": m.source,
                    "id": m.id,
                }
            elif m is None:
                info = (st.catalog.records.get(c.uid) or {}).get("guide")  # si la guía cae, no se pierde
            changed |= st.catalog.set_guide(c.uid, info)
        if changed:
            st.refresher.rebuild()

        sub = separate_limit(st.settings)
        items = lineup(st.catalog.channels, sub)
        sig = self.signature()

        def write() -> tuple[int, int]:
            """Limpia, completa con otras guías y escribe; también en un hilo. Devuelve (imágenes, bytes)."""
            epg._lower_priority()
            cleaned = {uid: epg.clean(by_url[m.source].programmes[m.id], win) for uid, m in matches.items()}
            # imágenes (y descripciones) que le faltan a la guía de cada canal, de ese canal en otras guías
            icons = 0
            for uid, m in matches.items():
                if m.donors:
                    icons += epg.enrich(cleaned[uid], [by_url[src].programmes[i] for src, i in m.donors])
            text = epg.render(items, lambda ch: cleaned.get(ch.uid), win)
            epg.write_guide(self.dir, text)
            return icons, len(text)

        icons, size = await asyncio.to_thread(write)

        used, helped = {}, {}
        for m in matches.values():
            used[m.source] = used.get(m.source, 0) + 1
            for src, _ in m.donors:
                helped[src] = helped.get(src, 0) + 1
        for url, parsed in guides:
            meta = self.meta.setdefault(url, {})
            meta.update(
                channels=len(parsed.channels),
                used=used.get(url, 0),
                helped=helped.get(url, 0),
                programmes=parsed.total_programmes,
            )
        write_json(self.index_path, self.meta)
        write_json(self.dir / "channels.json", [
            {"source": url, "id": c.id, "names": c.names, "icon": c.icon}
            for url, parsed in guides for c in parsed.channels.values()
        ])  # fmt: skip
        self.known = None
        self.tidy()

        self.matches = matches
        self.built_at = time.time()
        self.built_sig = sig
        self.changed_at = None
        self.last_error = None
        log.info("guía: %d de %d canales con programación (%s); %d imágenes de otras guías; %.1f MB, hecha en %.0f s",
                 len(matches), len(channels), ", ".join(f"{epg.slug(u)}: {n}" for u, n in used.items()) or "-",
                 icons, size / 1e6, time.monotonic() - t0)  # fmt: skip

    def tidy(self):
        """Fuera las copias de guías que ya no se usan (quitadas de los ajustes o de la lista que las
        anunciaba) y lo que se sabía de ellas: cada copia puede pesar decenas de MB."""
        urls = set(self.urls())
        keep = {self.file_of(u).name for u in urls} | {"guide.xml"}
        for f in self.dir.glob("*.xml*"):
            name = f.name.removesuffix(".part")
            if name.endswith(".xml") and name not in keep:
                with contextlib.suppress(OSError):
                    f.unlink()
                    log.info("guía: se borra %s, que ya no se usa", f.name)
        for u in [u for u in self.meta if u not in urls]:
            del self.meta[u]
        write_json(self.index_path, self.meta)

    def status(self) -> dict:
        now = time.time()
        return {
            "enabled": bool(self.st.settings["epg"]["enabled"]),
            "built_ago": round(now - self.built_at) if self.built_at else None,
            "building": self.building,
            "with_guide": len(self.matches),
            "without_guide": sum(c.enabled for c in self.st.catalog.channels) - len(self.matches),
            "error": self.last_error,
            "sources": [
                {
                    "url": u,
                    "size": (m := self.meta.get(u, {})).get("size"),
                    "channels": m.get("channels"),
                    "used": m.get("used"),
                    "helped": m.get("helped"),
                    "error": m.get("error"),
                    "next_in": round(m["next"] - now) if m.get("next") else None,
                }
                for u in self.urls()
            ],
        }

    def known_ids(self) -> set[str]:
        """Ids de canal de todas las guías descargadas (con o sin programas)."""
        if self.known is None:
            self.known = {c["id"] for c in read_json(self.dir / "channels.json", []) or []}
        return self.known

    def search(self, q: str, limit: int = 50) -> list[dict]:
        items = read_json(self.dir / "channels.json", []) or []
        key = epg.tvg_key(q) or ""
        return [c for c in items if key in (epg.tvg_key(" ".join([c["id"], *c["names"]])) or "")][:limit]
