"""Variantes IPTV: un stream http(s) (casi siempre HLS, .m3u8) que ffmpeg lee directamente.

No pasan por aceclient ni por la red P2P: ffmpeg descarga el stream y lo entrega ya en MPEG-TS, así que
la sesión no necesita un segundo ffmpeg (el Remux va en modo "none"). Salen por la misma red que el resto
del contenedor (WARP), así que los canales «geo-bloqueados» a España se pueden ver.
"""

import asyncio
import collections
import contextlib
import logging

import httpx

from . import net
from .engine import Opened
from .sources import CONTROL_RE, Entry

log = logging.getLogger("acetuner")

CHUNK = 64 * 1024
# muchos servidores de IPTV no sirven a quien no parece un navegador
BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
PROBE_CONCURRENCY = 8
PROBE_TIMEOUT = 10.0
DEFAULT_OUT = [
    "-c", "copy", "-sn", "-dn",
    "-muxdelay", "0", "-muxpreload", "0", "-flush_packets", "1",
    "-mpegts_flags", "+resend_headers", "-f", "mpegts", "pipe:1",
]  # fmt: skip


def headers_of(entry: Entry) -> dict[str, str]:
    """Las cabeceras con las que se pide el stream: las de #EXTVLCOPT y las de `url|Nombre=valor` (Kodi).
    Ningún valor lleva saltos de línea: van tal cual a la línea de órdenes de ffmpeg."""
    a = entry.attrs
    h = {"User-Agent": a.get("http-user-agent") or a.get("user-agent") or BROWSER_UA}
    if ref := a.get("http-referrer"):
        h["Referer"] = ref
    extra = a.get("http-headers")
    for name, value in extra.items() if isinstance(extra, dict) else ():
        if name.lower() not in ("user-agent", "referer"):
            h[name] = value
    return {k: v for k, v in h.items() if isinstance(v, str) and not CONTROL_RE.search(k + v)} or {
        "User-Agent": BROWSER_UA
    }


def output_args(remux_args: list[str]) -> list[str]:
    """La parte de salida de los argumentos de remux (lo que va tras `-i pipe:0`), sin sus `-map`:
    un HLS con varias calidades las trae todas, y `-map 0:v:0 -map 0:a` se quedaría con la primera (a
    menudo la peor) y con el audio de todas. Sin `-map`, ffmpeg elige el mejor vídeo y un audio."""
    if "pipe:0" not in remux_args:
        return list(DEFAULT_OUT)
    out, args = [], iter(remux_args[remux_args.index("pipe:0") + 1 :])
    for a in args:
        if a == "-map":
            next(args, None)
        else:
            out.append(a)
    return out


def command(entry: Entry, ffmpeg: str, remux_args: list[str]) -> list[str]:
    h = headers_of(entry)
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-fflags", "+genpts+discardcorrupt",
           "-user_agent", h.pop("User-Agent", BROWSER_UA)]  # fmt: skip
    if h:
        cmd += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in h.items())]
    cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
            "-rw_timeout", "15000000", "-i", entry.url]  # fmt: skip
    return cmd + output_args(remux_args)


async def _kill(proc: asyncio.subprocess.Process):
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), 2)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()


async def _nothing():
    pass


async def open_stream(entry: Entry, ffmpeg: str, remux_args: list[str], guard: bool = True) -> Opened:
    """Como `Engine.open`: espera al primer trozo de MPEG-TS (200) o a que ffmpeg se rinda (503).
    Con `guard`, una dirección que apunta a esta máquina o a enlace local no se abre (net.py)."""
    if guard:
        try:
            await net.check(entry.url)
        except net.Blocked as e:
            log.warning("IPTV %s: no se abre, %s", entry.name, e)
            return Opened(503, None, _nothing)
    proc = await asyncio.create_subprocess_exec(
        *command(entry, ffmpeg, remux_args),
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )  # fmt: skip
    errors = collections.deque(maxlen=5)

    async def drain():
        assert proc.stderr
        async for raw in proc.stderr:
            if line := raw.decode(errors="replace").strip():
                errors.append(line)

    drainer = asyncio.create_task(drain())

    async def close():
        await _kill(proc)
        drainer.cancel()
        await asyncio.gather(drainer, return_exceptions=True)

    try:
        assert proc.stdout
        first = await proc.stdout.read(CHUNK)
    except BaseException:  # la carrera la canceló (ganó otra o se acabó el plazo)
        await asyncio.shield(close())
        raise
    if not first:
        await close()
        log.info("IPTV %s: ffmpeg no dio vídeo (%s)", entry.name, " | ".join(errors) or "sin mensaje")
        return Opened(503, None, close)

    async def chunks():
        yield first
        assert proc.stdout
        while data := await proc.stdout.read(CHUNK):
            yield data

    return Opened(200, chunks(), close)


def looks_like_video(head: bytes, content_type: str) -> bool:
    return (
        head.lstrip(b"\xef\xbb\xbf \r\n").startswith(b"#EXTM3U")
        or head[:1] == b"\x47"  # MPEG-TS
        or content_type.startswith(("video/", "application/octet-stream"))
    )


async def probe(client: httpx.AsyncClient, entries: list[Entry], guard: bool = True) -> set[str]:
    """Ids de las entradas IPTV que responden ahora con algo que parece vídeo (pide solo el principio).
    Con `guard`, a las que apuntan a esta máquina o a enlace local ni se les pregunta (net.py)."""
    sem = asyncio.Semaphore(PROBE_CONCURRENCY)
    checked = {}  # un proveedor suele traer cientos de canales en el mismo servidor: se resuelve una vez

    async def one(e: Entry) -> str | None:
        async with sem:
            try:
                async with net.stream(
                    client, e.url, guard=guard, cache=checked, headers=headers_of(e), timeout=PROBE_TIMEOUT
                ) as r:
                    if r.status_code != 200:
                        return None
                    async for head in r.aiter_bytes():
                        ok = looks_like_video(head[:512], r.headers.get("content-type", "").lower())
                        return e.cid if ok else None
            except Exception:  # noqa: BLE001 - una dirección o cabecera rara no tumba la comprobación
                return None
        return None

    results = await asyncio.gather(*(one(e) for e in entries))
    return {cid for cid in results if cid}
