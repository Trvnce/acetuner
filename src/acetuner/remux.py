"""De los bytes del motor al MPEG-TS que recibe Plex: ffmpeg `-c copy` (o tal cual, con mode="none").

Un hueco de más de `stall_close` segundos sin bytes del motor termina la salida.

Ritmo (`remux.pace`): el motor entrega a ráfagas (una pieza de 1 MiB cada pocos segundos) y arranca unos
segundos por detrás del directo. Con `-readrate 1`, ffmpeg da a Plex una ráfaga inicial y el resto a
velocidad normal; lo que el motor lleva de adelanto se queda esperando en el motor y cubre sus parones
cortos, en vez de pasar a Plex de golpe y dejarlo luego sin datos.
"""

import asyncio
import collections
import contextlib
import logging
import time
from collections.abc import AsyncIterator

log = logging.getLogger("acetuner")

CHUNK = 64 * 1024
# Parones del motor. Un P2P entrega por piezas: entre una y otra es normal que pasen segundos sin bytes.
# Solo cuenta como parón un hueco de más de `max(MIN_STALL, 3 × lo que tarda una pieza)`.
BURST_GAP = 0.5  # huecos menores: trozos de la misma pieza
MIN_STALL = 8.0
LED_GAP = 3.0  # el LED pasa a naranja antes: a partir de esto (o del doble de lo normal entre piezas)
PIECE_MAX = (
    5.0  # un hueco mayor no cuenta como «lo normal entre piezas» (una racha de huecos largos no lo infla)
)
STARVED_GAP = 2.0  # con ritmo, ffmpeg escribe de continuo: más de esto sin salida es Plex sin datos
LOST_AFTER = 15.0  # sin bytes del motor más tiempo: el LED pasa de naranja a rojo
WARN_LINES, WARN_WINDOW = 3, 30.0  # avisos de ffmpeg al log: como mucho tantas líneas cada tantos segundos

_pace_cache: dict[tuple, list[str]] = {}


def pace_options(rx: dict) -> list[str]:
    """Las opciones de entrada de ffmpeg que pide [remux] para el ritmo ([] = sin ritmo)."""
    if not rx.get("pace"):
        return []
    out = ["-readrate", "1"]
    if (burst := float(rx.get("pace_burst") or 0)) > 0:
        out += ["-readrate_initial_burst", f"{burst:g}"]
    if (catchup := float(rx.get("pace_catchup") or 0)) > 1:
        out += ["-readrate_catchup", f"{catchup:g}"]
    return out


async def _accepts(ffmpeg: str, opts: list[str]) -> bool:
    """¿Conoce este ffmpeg esas opciones? Con la entrada vacía termina enseguida en cualquier caso."""
    p = await asyncio.create_subprocess_exec(
        ffmpeg, "-hide_banner", "-loglevel", "error", *opts, "-f", "mpegts", "-i", "pipe:0", "-f", "null", "-",
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )  # fmt: skip
    try:
        _, err = await asyncio.wait_for(p.communicate(), 15)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            p.kill()
        await p.wait()
        return False
    text = err.decode(errors="replace").lower()
    return not any(x in text for x in ("unrecognized option", "option not found", "readrate"))


async def usable_pace(ffmpeg: str, opts: list[str]) -> list[str]:
    """`opts` si este ffmpeg las admite; si no, lo que admita de ellas (sin recuperación, sin ráfaga o
    nada). Se prueba una vez por ffmpeg y opciones."""
    key = (ffmpeg, *opts)
    if not opts or key in _pace_cache:
        return _pace_cache.get(key, [])
    tries = [opts]
    if "-readrate_catchup" in opts:
        i = opts.index("-readrate_catchup")
        tries.append(opts[:i] + opts[i + 2 :])
    tries.append([])  # sin ráfaga inicial no compensa: Plex tardaría en tener con qué empezar
    try:
        for cand in tries:
            if not cand or await _accepts(ffmpeg, cand):
                break
    except OSError:
        return []  # no hay ffmpeg: ya lo dirá al abrir un canal
    if cand != opts:
        log.warning(
            "este ffmpeg no admite %s: el ritmo queda en %s", " ".join(opts), " ".join(cand) or "nada"
        )
    _pace_cache[key] = cand
    return cand


def with_pace(args: list[str], pace: list[str]) -> list[str]:
    """Los argumentos de remux con el ritmo delante de `-i pipe:0`. Con ritmo la salida no se vacía paquete
    a paquete (`-flush_packets 0`): serían decenas de escrituras diminutas por segundo hacia Plex."""
    if not pace or "pipe:0" not in args or "-re" in args or "-readrate" in args:
        return args
    i = args.index("pipe:0") - 1
    if i < 0 or args[i] != "-i":
        return args
    out = [*args[:i], *pace, *args[i:]]
    for k in range(len(out) - 1):
        if out[k] == "-flush_packets" and out[k + 1] == "1":
            out[k + 1] = "0"
    return out


class Stalled(Exception):
    pass


class Remux:
    def __init__(self, mode: str, ffmpeg: str, args: list[str], stall_close: float, label: str = ""):
        self.mode, self.ffmpeg, self.args = mode, ffmpeg, args
        self.stall_close = stall_close
        self.label = label
        self.proc: asyncio.subprocess.Process | None = None
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=64)
        self.tasks: list[asyncio.Task] = []
        self.stderr = collections.deque(maxlen=40)
        self.bytes_in = 0
        self.paced = mode == "ffmpeg" and "-readrate" in args
        self.piece_every = 0.0  # lo normal entre dos piezas del motor (media móvil), en segundos
        self.stalled = 0.0  # segundos que el motor estuvo parado de más (ver `stall_gap`)
        self.stalls = 0
        self.starved = 0.0  # segundos que Plex estuvo sin recibir nada, ya emitiendo
        self.reads = 0
        self.warned: list[float] = []  # cuándo salieron al log los últimos avisos de ffmpeg
        self.muted = 0  # avisos de ffmpeg que no salieron al log por ir demasiado seguidos
        self.waiting_since: float | None = None  # esperando el siguiente trozo del motor desde (monotonic)
        self.ended: str | None = None  # por qué terminó la entrada
        self.stopping = False  # cerrada desde fuera (Plex colgó): no es un fallo

    async def start(self, chunks: AsyncIterator[bytes]):
        if self.mode == "ffmpeg":
            self.proc = await asyncio.create_subprocess_exec(
                self.ffmpeg, *self.args,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )  # fmt: skip
            self.tasks.append(asyncio.create_task(self._drain_stderr()))
        self.tasks.append(asyncio.create_task(self._feed(chunks)))

    async def _next(self, it: AsyncIterator[bytes]) -> bytes | None:
        t0 = self.waiting_since = time.monotonic()
        try:
            data = await asyncio.wait_for(anext(it), self.stall_close)
            self._gap(time.monotonic() - t0)
            return data
        except StopAsyncIteration:
            self.ended = "el motor cerró el stream"
            return None
        except TimeoutError:
            self.ended = f"{self.stall_close:.0f} s sin datos del motor"
            self.stalled += max(self.stall_close - self.piece_every, 0)
            self.stalls += 1
            return None
        finally:
            self.waiting_since = None

    def _gap(self, gap: float):
        """Apunta lo que tardó en llegar un trozo: un parón, o una muestra de lo normal entre piezas."""
        if gap > self.stall_gap():
            self.stalled += gap - self.piece_every  # lo que tardó de más
            self.stalls += 1
        elif BURST_GAP < gap <= PIECE_MAX:
            self.piece_every = gap if not self.piece_every else 0.8 * self.piece_every + 0.2 * gap

    def stall_gap(self) -> float:
        """A partir de cuántos segundos sin bytes del motor es un parón y no la espera entre piezas."""
        return max(MIN_STALL, 3 * self.piece_every)

    def waiting(self) -> float:
        """Segundos que lleva sin recibir nada del motor (0 si los trozos llegan con normalidad)."""
        return time.monotonic() - self.waiting_since if self.waiting_since is not None else 0.0

    def health(self) -> str:
        """Para el LED del sintonizador: "ok" (verde), "waiting" (naranja) o "lost" (rojo)."""
        w = self.waiting()
        return "lost" if w > LOST_AFTER else "waiting" if w > max(LED_GAP, 2 * self.piece_every) else "ok"

    async def _feed(self, chunks: AsyncIterator[bytes]):
        try:
            while (data := await self._next(chunks)) is not None:
                self.bytes_in += len(data)
                if self.proc:
                    assert self.proc.stdin
                    self.proc.stdin.write(data)
                    await self.proc.stdin.drain()
                else:
                    await self.queue.put(data)
        except (ConnectionError, BrokenPipeError) as e:
            self.ended = self.ended or f"ffmpeg dejó de leer ({e})"
        except Exception as e:  # noqa: BLE001 - el motor puede cortar de muchas formas
            self.ended = self.ended or f"error leyendo del motor: {e!r}"
        finally:
            if self.proc and self.proc.stdin:
                with contextlib.suppress(Exception):
                    self.proc.stdin.close()
            else:
                try:
                    self.queue.put_nowait(None)
                except asyncio.QueueFull:
                    # cola llena (Plex no lee): al cerrar desde fuera no se espera, `stop` la vacía
                    if not self.stopping:
                        await self.queue.put(None)
            if self.ended and not self.stopping:
                log.info("%s: %s", self.label, self.ended)

    async def _drain_stderr(self):
        assert self.proc and self.proc.stderr
        async for raw in self.proc.stderr:
            line = raw.decode(errors="replace").rstrip()
            if line:
                self.stderr.append(line)
                self._warn(line)

    def _warn(self, line: str):
        """Los avisos de ffmpeg a mitad de emisión (cortes, timestamps rotos) van al log, sin inundarlo."""
        now = time.monotonic()
        self.warned = [t for t in self.warned if now - t < WARN_WINDOW]
        if len(self.warned) >= WARN_LINES:
            self.muted += 1
            log.debug("%s ffmpeg: %s", self.label, line)
            return
        self.warned.append(now)
        more, self.muted = (f" (y {self.muted} avisos más sin mostrar)" if self.muted else ""), 0
        log.info("%s ffmpeg: %s%s", self.label, line, more)

    async def read(self) -> bytes | None:
        """El siguiente trozo para Plex; None cuando se acaba."""
        t0 = time.monotonic()
        if self.proc:
            assert self.proc.stdout
            data = await self.proc.stdout.read(CHUNK) or None
        else:
            data = await self.queue.get()
        # sin ritmo la salida sigue a la entrada: la espera normal entre piezas no es dejar a Plex sin datos
        gap = time.monotonic() - t0
        if data and self.reads and gap > (STARVED_GAP if self.paced else self.stall_gap()):
            self.starved += gap
        self.reads += 1
        return data

    async def stop(self):
        self.stopping = True
        if self.proc and self.proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), 2)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    self.proc.kill()
                await self.proc.wait()
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        if not self.proc:  # lo que quedaba por servir ya no va a ningún sitio; quien lea ve el final
            while not self.queue.empty():
                self.queue.get_nowait()
            self.queue.put_nowait(None)
        if self.proc and self.proc.returncode not in (0, None, -15, 1) and self.stderr:
            log.warning("%s: ffmpeg salió con %s: %s", self.label, self.proc.returncode,
                        " | ".join(list(self.stderr)[-3:]))  # fmt: skip
