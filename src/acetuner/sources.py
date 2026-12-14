"""Listas M3U de origen: descarga, última copia buena en /data/sources y lectura de sus entradas.

Una entrada es de Ace (P2P) si su dirección lleva un content id; si es otra dirección http(s), es IPTV:
se abre con ffmpeg directamente (ver iptv.py). Su id es el SHA-1 de la dirección, con la misma forma que un
content id, para que el historial, los vetos y lo apartado a mano funcionen igual con los dos tipos.

Una dirección IPTV puede traer cabeceras al estilo de Kodi, `http://…|User-Agent=X&Referer=Y`: se separan
(la dirección queda limpia y el id sale solo de ella) y se le pasan a ffmpeg y a la comprobación.
"""

import asyncio
import hashlib
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

import httpx

from . import __version__, net
from .state import write_atomic

log = logging.getLogger("acetuner")

CID_RE = re.compile(r"(?:acestream://|[?&](?:id|content_id)=)([0-9a-fA-F]{40})(?![0-9a-fA-F])")
ANY_CID_RE = re.compile(r"(?<![0-9a-fA-F])([0-9a-fA-F]{40})(?![0-9a-fA-F])")
ATTR_RE = re.compile(r'([A-Za-z0-9_-]+)="([^"]*)"')
SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_LIST_MB = 20  # una M3U de 20 MB son ya decenas de miles de canales
USER_AGENT = f"Mozilla/5.0 (X11; Linux x86_64) AceTuner/{__version__}"


@dataclass(frozen=True)
class Entry:
    source: str  # nombre de la lista
    index: int  # posición en la lista
    name: str  # título de #EXTINF
    cid: str  # content id, 40 hex en minúsculas (IPTV: SHA-1 de la dirección)
    attrs: dict = field(default_factory=dict, compare=False, hash=False)
    url: str | None = field(default=None, compare=False)  # solo IPTV: la dirección del stream
    # solo IPTV con cabeceras de Kodi: el id que tenía antes de 0.10.3, cuando el `|…` contaba (catalog.py)
    old_cid: str | None = field(default=None, compare=False)

    @property
    def kind(self) -> str:
        return "iptv" if self.url else "p2p"

    @property
    def tvg_id(self):
        return self.attrs.get("tvg-id")

    @property
    def logo(self):
        return self.attrs.get("tvg-logo")

    @property
    def group(self):
        return self.attrs.get("group-title")


def content_id(url: str) -> str | None:
    """El content id de una línea de la lista. En una dirección http(s) solo vale el que va explícito
    (`id=`, `content_id=` o tras `/ace/`): 40 cifras hex sueltas pueden ser el token de un stream IPTV."""
    m = CID_RE.search(url)
    low = url.lower()
    if not m and (not low.startswith(("http://", "https://")) or "/ace/" in low):
        m = ANY_CID_RE.search(url)
    return m.group(1).lower() if m else None


def iptv_id(url: str) -> str:
    return hashlib.sha1(url.encode()).hexdigest()


# opciones de VLC que traen las listas IPTV para que el servidor sirva el stream
VLCOPT = {
    "http-user-agent": "http-user-agent",
    "http-referrer": "http-referrer",
    "http-referer": "http-referrer",
}


HEADER_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,63}$")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
MAX_HEADERS = 16
MAX_HEADER_LEN = 4096
# lo que Kodi admite tras el `|` y no es una cabecera, y las cabeceras que no se dejan poner desde una lista
NOT_HEADERS = frozenset({
    "verifypeer", "seekable", "acceptencoding", "acceptcharset", "failonerror", "cookies", "postdata", "auth",
    "active-ftp", "httpproxy", "customrequest", "sslcipherlist", "connection-timeout", "response-timeout",
    "host", "content-length", "transfer-encoding", "connection",
})  # fmt: skip


def split_headers(line: str) -> tuple[str, dict[str, str]] | None:
    """(dirección limpia, cabeceras) de `url|Nombre=valor&Otro=valor` (estilo Kodi, valores en URL-encoding).
    None si lo que sigue al `|` no tiene esa forma: entonces la línea es la dirección tal cual.

    Un valor que al decodificarlo trae un salto de línea u otro carácter de control se descarta: colaría
    cabeceras de más en la petición (`%0d%0a`)."""
    url, bar, tail = line.partition("|")
    if not bar:
        return None
    headers = {}
    for part in tail.split("&"):
        name, eq, value = part.partition("=")
        name = name.strip()
        if not part.strip():
            continue
        if not eq or not HEADER_NAME_RE.match(name):
            return None
        value = unquote(value).strip()
        if (
            name.lower() in NOT_HEADERS
            or not value
            or len(value) > MAX_HEADER_LEN
            or CONTROL_RE.search(value)
        ):
            continue
        if len(headers) < MAX_HEADERS:
            headers[name] = value
    return url.strip(), headers


def header_attrs(headers: dict[str, str]) -> dict:
    """Las cabeceras de la línea como atributos de la entrada, igual que las de #EXTVLCOPT."""
    attrs, extra = {}, {}
    for name, value in headers.items():
        low = name.lower()
        if low == "user-agent":
            attrs["http-user-agent"] = value
        elif low in ("referer", "referrer"):
            attrs["http-referrer"] = value
        else:
            extra[name] = value
    if extra:
        attrs["http-headers"] = extra
    return attrs


def split_extinf(extinf: str) -> tuple[str, str]:
    """(atributos, título): el título va tras la primera coma que no está entre comillas."""
    quoted = False
    for i, c in enumerate(extinf):
        if c == '"':
            quoted = not quoted
        elif c == "," and not quoted:
            return extinf[:i], extinf[i + 1 :].strip()
    return extinf, ""


def parse_m3u(text: str, source: str) -> tuple[list[Entry], dict]:
    """(entradas de Ace e IPTV, atributos de la cabecera #EXTM3U). Lo demás (rtmp, rutas…) se ignora."""
    header, entries, extinf, opts = {}, [], None, {}
    for raw in text.splitlines():
        line = raw.strip().lstrip("﻿")
        if line.startswith("#EXTM3U"):
            header = dict(ATTR_RE.findall(line))
        elif line.startswith("#EXTINF"):
            extinf, opts = line, {}
        elif line.startswith("#EXTVLCOPT:"):
            k, _, v = line[11:].partition("=")
            if k.strip().lower() in VLCOPT and v.strip():
                opts[VLCOPT[k.strip().lower()]] = v.strip()
        elif line and not line.startswith("#"):
            cid, url, old, inline = content_id(line), None, None, {}
            if not cid and line.lower().startswith(("http://", "https://")):
                cid, url = iptv_id(line), line
                if split := split_headers(line):
                    url, old, inline = split[0], cid, header_attrs(split[1])
                    cid = iptv_id(url)
            if cid and extinf:
                head, title = split_extinf(extinf)
                attrs = {**dict(ATTR_RE.findall(head)), **opts, **inline}
                name = title or attrs.get("tvg-name") or cid
                entries.append(Entry(source, len(entries), name, cid, attrs, url, old))
            extinf, opts = None, {}
    return entries, header


def counts(entries: list[Entry]) -> str:
    iptv = sum(e.kind == "iptv" for e in entries)
    return f"{len(entries) - iptv} de Ace" + (f" y {iptv} IPTV" if iptv else "")


@dataclass
class SourceState:
    name: str
    location: str
    entries: list = field(default_factory=list)
    header: dict = field(default_factory=dict)
    etag: str | None = None
    last_ok: float | None = None  # última descarga buena (epoch)
    last_error: str | None = None
    from_disk: bool = False
    guard: bool = False  # no es de config.toml: no puede apuntar a esta máquina (net.py)


class Sources:
    """Las listas de [sources.lists]. Si una descarga falla o viene sin canales de Ace,
    se sigue con la última copia buena (en memoria o en disco)."""

    def __init__(self, data_dir: Path | None):
        self.dir = Path(data_dir) / "sources" if data_dir else None  # None: sin copias en disco
        self.states: dict[str, SourceState] = {}
        self.max_bytes = MAX_LIST_MB * 2**20

    def configure(self, lists: dict, guarded=()):
        """`guarded`: nombres de las listas que no pueden apuntar a esta máquina (las que no son de
        config.toml, salvo con server.allow_loopback)."""
        for name in list(self.states):
            if name not in lists:
                del self.states[name]
        for name, location in lists.items():
            if not SAFE_NAME_RE.match(name):
                log.error("nombre de lista no válido (solo letras, cifras, _ y -): %r", name)
                continue
            st = self.states.get(name)
            if st is None or st.location != location:
                st = self.states[name] = SourceState(name, location)
                self._load_disk(st)
            st.guard = name in guarded
        # el orden de `lists` es la preferencia entre listas (Sources.order)
        self.states = {n: self.states[n] for n in lists if n in self.states}

    def _load_disk(self, st: SourceState):
        path = self.dir / f"{st.name}.m3u" if self.dir else None
        if path and path.exists():
            st.entries, st.header = parse_m3u(path.read_text(encoding="utf-8", errors="replace"), st.name)
            st.from_disk = True
            log.info("lista %s: %s de la copia en disco", st.name, counts(st.entries))

    async def refresh(self, client: httpx.AsyncClient) -> bool:
        """Vuelve a leer todas las listas. True si todas han ido bien."""
        results = await asyncio.gather(*(self._refresh_one(client, st) for st in self.states.values()))
        return all(results)

    async def _refresh_one(self, client: httpx.AsyncClient, st: SourceState) -> bool:
        try:
            text = await self._fetch(client, st)
        except Exception as e:  # noqa: BLE001 - se informa y se sigue con la copia buena
            st.last_error = f"{type(e).__name__}: {e}"
            log.warning("lista %s: no se pudo leer (%s); sigo con la copia anterior", st.name, st.last_error)
            return False
        if text is None:  # 304: sin cambios
            st.last_ok, st.last_error = time.time(), None
            return True
        entries, header = parse_m3u(text, st.name)
        if not entries:
            st.last_error = "la lista no trae ningún canal de Ace ni IPTV"
            log.warning("lista %s: %s; sigo con la copia anterior", st.name, st.last_error)
            return False
        st.entries, st.header, st.from_disk = entries, header, False
        st.last_ok, st.last_error = time.time(), None
        if self.dir:
            write_atomic(self.dir / f"{st.name}.m3u", text)
        log.info("lista %s: %s", st.name, counts(entries))
        return True

    async def _fetch(self, client: httpx.AsyncClient, st: SourceState) -> str | None:
        loc = st.location
        if not loc.startswith(("http://", "https://")):
            return await asyncio.to_thread(Path(loc).read_text, encoding="utf-8", errors="replace")
        headers = {"User-Agent": USER_AGENT}
        if st.etag and st.entries:
            headers["If-None-Match"] = st.etag
        # en streaming y con tope: una dirección que devuelve gigas no se lleva la memoria del contenedor
        async with net.stream(client, loc, guard=st.guard, headers=headers, timeout=30) as r:
            if r.status_code == 304:
                return None
            r.raise_for_status()
            raw = bytearray()
            async for chunk in r.aiter_bytes():
                raw += chunk
                if len(raw) > self.max_bytes:
                    raise ValueError(f"la lista pasa de {self.max_bytes // 2**20} MB")
            st.etag = r.headers.get("etag")
            try:
                return raw.decode(r.charset_encoding or "utf-8", errors="replace")
            except LookupError:
                return raw.decode("utf-8", errors="replace")

    def entries(self) -> list[Entry]:
        return [e for st in self.states.values() for e in st.entries]

    def order(self) -> list[str]:
        return list(self.states)
