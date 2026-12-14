"""Sesiones de sintonización: cupo de sintonizadores, elegir y abrir variantes, servirlas a Plex.

- Apertura escalonada: se abre la mejor variante; si en `hedge_after` s no hay vídeo se abre también
  la siguiente (hasta `max_parallel` a la vez); gana la primera que da vídeo. Un 503/502 pasa a la
  siguiente al momento. Agotado `timeout`, 503 a Plex.
- Re-sintonizar = siguiente variante: si Plex vuelve a pedir un canal poco después de cerrar una
  sesión suya que sí dio vídeo, la variante que se veía queda vetada un rato.
- Un canal que ya se está viendo no gasta otro sintonizador y reutiliza su variante.
- Las variantes IPTV no pasan por el motor: las abre ffmpeg (iptv.py) y compiten en la misma carrera.
"""

import asyncio
import contextlib
import itertools
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from . import iptv, net
from .catalog import Channel, Variant, separate_limit
from .engine import Engine, Opened
from .ranking import History, rank
from .remux import Remux, pace_options, usable_pace, with_pace

log = logging.getLogger("acetuner")

RECENT_OK = 2 * 3600  # una variante que abrió bien hace menos de esto vale como alternativa


class TunersFull(Exception):
    pass


class Unavailable(Exception):
    pass


@dataclass
class Session:
    id: int
    channel: Channel
    client: str
    fixed: Variant | None = None  # subcanal: una variante concreta, sin saltos
    started: float = field(default_factory=time.time)
    cid: str | None = None
    variant: str | None = None  # nombre en la lista de la variante que se sirve
    kind: str | None = None  # "p2p" o "iptv", el de la variante que se sirve
    closed: bool = False
    tried: list[str] = field(default_factory=list)
    state: str = "abriendo"  # abriendo → emitiendo
    first_byte_after: float | None = None
    emitting_since: float | None = None
    bytes_out: int = 0
    remux: Remux | None = None
    close_engine: Callable[[], Awaitable[None]] | None = None

    @property
    def slot(self) -> str:
        return slot_of(self.channel, self.fixed)

    @property
    def label(self):
        sub = f" (variante fija {self.cid[:8]})" if self.fixed and self.cid else ""
        return f"{self.channel.number} {self.channel.name}{sub}"

    def view(self, sub_limit: int = 0):
        number = str(self.channel.number)
        if self.fixed:
            cids = [v.cid for v in self.channel.subs(sub_limit)]
            if self.fixed.cid in cids:
                number += f".{cids.index(self.fixed.cid) + 1}"
        return {
            "id": self.id,
            "uid": self.channel.uid,
            "number": number,
            "channel": self.channel.name,
            "logo": self.channel.logo,
            "cid": self.cid,
            "variant": self.variant,
            "kind": self.kind,
            "emitting_since": self.emitting_since,
            "tried": self.tried,
            "client": self.client,
            "state": self.state,
            "for": round(time.time() - self.started),
            "first_byte_after": self.first_byte_after,
            "bytes_out": self.bytes_out,
            "bytes_in": self.remux.bytes_in if self.remux else 0,
            "stalled": round(self.remux.stalled) if self.remux else 0,
            "starved": round(self.remux.starved) if self.remux else 0,
            # LED: abriendo o sin datos unos segundos = "waiting"; más de 15 s sin datos = "lost"
            "health": self.remux.health() if self.remux and self.state == "emitiendo" else "waiting",
            "waiting": round(self.remux.waiting()) if self.remux else 0,
        }


def slot_of(channel: Channel, fixed: Variant | None) -> str:
    """Lo que ocupa un sintonizador: el canal (con saltos de variante) o un subcanal (variante fija)."""
    return f"{channel.uid}#{fixed.cid}" if fixed else channel.uid


class _NoState:
    def __init__(self):
        self.data = {}

    def save(self):
        pass


class Tuner:
    def __init__(self, settings, engine: Engine, history: History | None = None, live=lambda: None):
        self.settings = settings
        self.engine = engine
        self.history = history or History(_NoState())
        self.live = live  # () -> set de content ids vivos, o None si no se sabe
        self.sessions: dict[int, Session] = {}
        self.ids = itertools.count(1)
        # uid → (cid, cerrada a las, s servidos, cliente)
        self.recent: dict[str, tuple[str, float, float, str]] = {}
        self._reaping: set[asyncio.Task] = set()  # cierres de variantes perdedoras en curso

    def slots_in_use(self) -> set[str]:
        return {s.slot for s in self.sessions.values()}

    async def open(
        self, channel: Channel, client: str, fixed: Variant | None = None
    ) -> tuple[bytes, "Stream"]:
        """(primer trozo, resto). `resto.aclose()` libera el sintonizador, se haya leído o no.
        Las cabeceras a Plex solo salen cuando hay vídeo, para poder responder 503 de verdad."""
        tune = self.settings["tune"]
        count = int(self.settings["server"]["tuner_count"])
        in_use = self.slots_in_use()
        slot = slot_of(channel, fixed)
        if slot not in in_use and len(in_use) >= count:
            raise TunersFull(f"{len(in_use)} de {count} sintonizadores en uso")
        recent = self.recent.pop(channel.uid, None)
        # zapear a otro canal no es pedir otra variante: ese cliente ya no "vuelve" a los que dejó
        for uid in [u for u, r in self.recent.items() if r[3] == client]:
            del self.recent[uid]
        if (
            not fixed
            and slot not in in_use
            and recent
            and time.time() - recent[1] < float(tune["retune_window"])
            and recent[2] >= float(tune["retune_min_served"])
        ):
            if self.has_alternative(channel, recent[0]):
                self.history.veto(recent[0], float(tune["retune_veto"]))
                log.info("%s %s: vuelves a entrar al canal: salto de la variante %s",
                         channel.number, channel.name, recent[0][:8])  # fmt: skip
            else:  # vetarla dejaría el canal dando 503 hasta que caduque el veto
                log.info("%s %s: vuelves a entrar al canal, pero %s es la única que parece viva: se repite",
                         channel.number, channel.name, recent[0][:8])  # fmt: skip
        s = Session(next(self.ids), channel, client, fixed)
        self.sessions[s.id] = s  # cuenta desde ya, aunque aún no haya vídeo
        try:
            first = await self._start(s)
        except BaseException:
            await self._close(s)
            raise
        return first, Stream(self, s)

    def has_alternative(self, channel: Channel, watched: str) -> bool:
        """¿Hay otra variante que probar en vez de la que se veía? Vale la que no está apartada, vetada ni
        enfriándose y además parece viva: está en el índice de vivos (o no hay índice) o abrió bien hace poco."""
        live, now = self.live(), time.time()
        for v in channel.variants:
            h = self.history.data.get(v.cid, {})
            if v.cid == watched or v.disabled:
                continue
            if (h.get("veto_until") or 0) > now or (h.get("cooldown_until") or 0) > now:
                continue
            ok, fail = h.get("last_ok") or 0, h.get("last_fail") or 0
            if live is None or v.cid in live or (ok and now - ok < RECENT_OK and ok >= fail):
                return True
        return False

    def order(self, channel: Channel, fixed: Variant | None = None) -> list[Variant]:
        if fixed:
            return [fixed]
        ranked = rank(channel.variants, self.history, self.live(), prefer=self.settings["tune"].get("prefer"))
        active = next(
            (x.cid for x in self.sessions.values() if x.slot == channel.uid and x.state == "emitiendo"),
            None,
        )
        if active:  # otro espectador ya lo ve: la misma variante, que aceclient comparte
            ranked.sort(key=lambda v: v.cid != active)
        return ranked

    async def _start(self, s: Session) -> bytes:
        tune = self.settings["tune"]
        deadline = time.monotonic() + float(tune["timeout"])
        variants = self.order(s.channel, s.fixed)
        if not variants:
            raise Unavailable(f"{s.label}: el canal no tiene variantes en las listas actuales")
        log.info("%s: abriendo para %s (%d variantes)", s.label, s.client, len(variants))
        if any(v.kind == "p2p" for v in variants):
            await self.engine.wait_ready(max(deadline - time.monotonic(), 0.1))
        variant, opened = await self._race(s, variants, deadline)
        s.cid = variant.cid
        s.variant = variant.entry.name
        s.kind = variant.kind
        s.close_engine = opened.close
        self.history.opened(variant.cid, time.time() - s.started)
        rx = self.settings["remux"]
        label = f"{s.label} [{variant.cid[:8]}]"
        # IPTV: el ffmpeg que lo abrió ya entrega MPEG-TS; no hace falta un segundo ffmpeg
        mode = "none" if variant.kind == "iptv" else rx["mode"]
        args = rx["args"]
        if mode == "ffmpeg":  # el ritmo es solo para lo que viene del motor (ver remux.py y iptv.py)
            args = with_pace(args, await usable_pace(rx["ffmpeg"], pace_options(rx)))
        s.remux = Remux(mode, rx["ffmpeg"], args, float(tune["stall_close"]), label)
        await s.remux.start(opened.chunks)
        try:
            first = await asyncio.wait_for(s.remux.read(), max(deadline - time.monotonic(), 3.0))
        except TimeoutError:
            raise Unavailable(f"{label}: ffmpeg no dio salida a tiempo") from None
        if not first:
            raise Unavailable(f"{label}: el stream terminó antes de empezar ({s.remux.ended})")
        if delay := float(tune.get("debug_first_byte_delay") or 0):
            log.info("%s: retraso de prueba de %.0f s antes del primer byte", label, delay)
            await asyncio.sleep(delay)
        s.bytes_out += len(first)
        s.first_byte_after = round(time.time() - s.started, 1)
        s.emitting_since = time.time()
        s.state = "emitiendo"
        log.info("%s: vídeo a Plex tras %.1f s (%d probadas de %d variantes)",
                 label, s.first_byte_after, len(s.tried), len(variants))  # fmt: skip
        return first

    async def _race(self, s: Session, variants: list[Variant], deadline: float) -> tuple[Variant, Opened]:
        tune = self.settings["tune"]
        hedge_after = float(tune["hedge_after"])
        max_parallel = max(1, int(tune["max_parallel"]))
        queue = list(variants)
        running: dict[asyncio.Task, Variant] = {}
        next_hedge = time.monotonic() + hedge_after
        winner: tuple[Variant, Opened] | None = None

        def launch():
            nonlocal next_hedge
            v = queue.pop(0)
            s.tried.append(v.cid)
            log.info("%s: probando %s", s.label, v.describe())
            running[asyncio.create_task(self._open(v))] = v
            next_hedge = time.monotonic() + hedge_after

        launch()
        expired = False
        try:
            while running and not winner:
                now = time.monotonic()
                if now >= deadline:
                    expired = True
                    break
                wait = deadline - now
                if queue and len(running) < max_parallel:
                    wait = min(wait, max(next_hedge - now, 0))
                done, _ = await asyncio.wait(running, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
                for t in done:
                    v = running.pop(t)
                    opened = None if t.exception() else t.result()
                    if winner is None and opened and opened.status == 200 and opened.chunks:
                        winner = (v, opened)
                        continue
                    if opened:
                        await opened.close()
                    why = f"respondió {opened.status}" if opened else f"error {t.exception()!r}"
                    log.info("%s: %s %s", s.label, v.cid[:8], why)
                    # solo cuenta contra la variante lo que es cosa suya: ni un error al lanzarla o del
                    # motor (502), ni haber dado vídeo cuando otra ya había ganado
                    if opened and opened.status not in (200, 502):
                        self.history.failed(v.cid, why)
                if winner:
                    break
                if queue and (
                    not running or (len(running) < max_parallel and time.monotonic() >= next_hedge)
                ):
                    launch()
        except BaseException:  # Plex colgó (o un error): la que ya había ganado no se queda abierta
            if winner:
                await asyncio.shield(winner[1].close())
            raise
        finally:
            for t, v in running.items():  # las que siguen abriendo pierden la carrera
                t.cancel()
                if expired and not winner:  # se acabó el plazo; si es Plex quien cuelga, no es un fallo
                    self.history.failed(v.cid, "sin vídeo a tiempo")
            if running:
                # en una tarea aparte: si Plex cuelga mientras mueren, se terminan de cerrar igual
                reaper = asyncio.create_task(self._reap(list(running)))
                self._reaping.add(reaper)
                reaper.add_done_callback(self._reaping.discard)
                try:
                    await asyncio.shield(reaper)
                except BaseException:
                    if winner:
                        await asyncio.shield(winner[1].close())
                    raise
        if not winner:
            raise Unavailable(
                f"{s.label}: ninguna variante dio vídeo en {tune['timeout']} s "
                f"({len(s.tried)} probadas de {len(variants)})"
            )
        return winner

    @staticmethod
    async def _reap(tasks: list[asyncio.Task]):
        for r in await asyncio.gather(*tasks, return_exceptions=True):
            if isinstance(r, Opened):
                with contextlib.suppress(Exception):
                    await r.close()

    def _open(self, v: Variant):
        if v.kind == "iptv":
            rx = self.settings["remux"]
            return iptv.open_stream(v.entry, rx["ffmpeg"], rx["args"], net.enabled(self.settings))
        return self.engine.open(v.cid)

    async def _close(self, s: Session):
        if s.closed:
            return
        s.closed = True
        # lo que se apunta va antes de cualquier await: si Plex corta, la tarea llega cancelada
        # y lo de después del primer await no se ejecutaría
        self.sessions.pop(s.id, None)
        if s.cid and s.emitting_since:
            served = time.time() - s.emitting_since
            self.history.session(s.cid, served, s.remux.stalled if s.remux else 0)
            if not s.fixed and s.slot not in self.slots_in_use():
                self.recent[s.channel.uid] = (s.cid, time.time(), served, s.client)
        self.history.save()
        try:
            if s.remux:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(s.remux.stop(), 10)
        finally:
            if s.close_engine:
                await asyncio.shield(s.close_engine())

    async def close_all(self):
        for s in list(self.sessions.values()):
            try:
                await self._close(s)
            except Exception:
                log.exception("%s: error al cerrar la sesión", s.label)

    async def kill(self, session_id: int) -> bool:
        """Cierra una sesión desde la interfaz (p. ej. un sintonizador colgado). Plex ve el corte."""
        s = self.sessions.get(session_id)
        if not s or s.state != "emitiendo":  # abriendo: se resuelve sola en `tune.timeout`
            return False
        await self._close(s)
        return True

    def view(self):
        sub = separate_limit(self.settings)
        return [s.view(sub) for s in self.sessions.values()]


class Stream:
    """Lo que sigue al primer trozo. Cerrarlo (o agotarlo) cierra la sesión una sola vez."""

    def __init__(self, tuner: Tuner, session: Session):
        self.tuner, self.s = tuner, session
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self) -> bytes:
        data = await self.s.remux.read() if self.s.remux and not self.closed else None
        if data is None:
            await self.aclose()
            raise StopAsyncIteration
        self.s.bytes_out += len(data)
        return data

    async def aclose(self):
        if self.closed:
            return
        self.closed = True
        s = self.s
        r = s.remux
        log.info("%s: fin de la sesión tras %.0f s, %.1f MB; motor parado %.0f s en %d parones "
                 "(pieza cada %.1f s); Plex sin datos %.0f s%s",
                 s.label, time.time() - s.started, s.bytes_out / 1e6, r.stalled if r else 0,
                 r.stalls if r else 0, r.piece_every if r else 0, r.starved if r else 0,
                 " (con ritmo)" if r and r.paced else "")  # fmt: skip
        await self.tuner._close(s)
